"""Phase 3 tunnel integration test (§16.3 acceptance).

Runs the router, a mock engine, and the real agent client in one event loop, then
issues a proxied GET /v1/models through the tunnel via TunnelTransport.
"""
from __future__ import annotations

import asyncio
import os
import socket

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from sqlmodel import select

from llm_agent.client import connect_and_run
from llm_router.auth.tokens import generate_tunnel_token, hash_token
from llm_router.db import get_session_factory
from llm_router.main import app as router_app
from llm_router.models import ConnectMode, Server, User
from llm_router.tunnel.registry import registry
from llm_router.tunnel.transport import TunnelTransport

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]


# A stand-in for a privately hosted inference engine (only /v1/models needed here).
engine_app = FastAPI()


@engine_app.get("/v1/models")
async def _models():
    return {"object": "list", "data": [{"id": "mock-model", "object": "model", "owned_by": "test"}]}


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def _start(app: FastAPI, port: int):
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            return server, task
        await asyncio.sleep(0.05)
    raise RuntimeError(f"server on port {port} failed to start")


async def test_tunnel_round_trip_models():
    engine_port = _free_port()
    router_port = _free_port()

    engine_server, engine_task = await _start(engine_app, engine_port)
    router_server, router_task = await _start(router_app, router_port)
    agent_task = None

    try:
        # Register a tunnel server owned by the bootstrap admin.
        token = generate_tunnel_token()
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None
            server = Server(
                owner_id=admin.id,
                name="tunnel-test",
                connect_mode=ConnectMode.tunnel,
                engine_url=f"http://127.0.0.1:{engine_port}",
                tunnel_token_hash=hash_token(token),
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            server_id = server.id

        # The real agent connects outbound to the router's /tunnel endpoint.
        agent_task = asyncio.create_task(
            connect_and_run(
                f"ws://127.0.0.1:{router_port}/tunnel",
                token,
                f"http://127.0.0.1:{engine_port}",
            )
        )

        # Wait for the hello/welcome handshake to bring the server online.
        for _ in range(200):
            if registry.is_online(server_id):
                break
            await asyncio.sleep(0.05)
        else:
            raise RuntimeError("agent never came online")

        # A proxied GET /v1/models round-trips: transport → tunnel → agent → engine.
        transport = TunnelTransport(server_id)
        async with httpx.AsyncClient(transport=transport, base_url="http://tunnel.invalid") as client:
            resp = await client.get("/v1/models")

        assert resp.status_code == 200
        body = resp.json()
        assert body["object"] == "list"
        assert body["data"][0]["id"] == "mock-model"
    finally:
        if agent_task is not None:
            agent_task.cancel()
        router_server.should_exit = True
        engine_server.should_exit = True
        for task in (agent_task, router_task, engine_task):
            if task is None:
                continue
            try:
                await asyncio.wait_for(task, timeout=5)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass


async def test_tunnel_transport_offline_raises():
    # A server id with no live connection must surface a connect error, not hang.
    transport = TunnelTransport(server_id=999999)
    async with httpx.AsyncClient(transport=transport, base_url="http://tunnel.invalid") as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("/v1/models")
