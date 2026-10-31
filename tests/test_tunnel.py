"""Phase 3 tunnel integration test (§16.3 acceptance).

Runs the router, a mock engine, and the real agent client in one event loop, then
issues a proxied GET /v1/models through the tunnel via TunnelTransport. The last
test pins #168 gap 1: tombstoning a server (via its owner's account deletion) must
close the live agent socket, not wait for the agent's next handshake.
"""
from __future__ import annotations

import asyncio
import os
import socket
import uuid

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from sqlmodel import select

from llm_agent.client import connect_and_run
from llm_router.auth.tokens import generate_admin_token, generate_tunnel_token, hash_token
from llm_router.db import get_session_factory
from llm_router.main import app as router_app
from llm_router.models import AdminApiToken, ConnectMode, Server, User
from llm_router.security import hash_password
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
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass


async def test_tunnel_transport_offline_raises():
    # A server id with no live connection must surface a connect error, not hang.
    transport = TunnelTransport(server_id=999999)
    async with httpx.AsyncClient(transport=transport, base_url="http://tunnel.invalid") as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("/v1/models")


async def test_user_delete_closes_live_tunnel_socket():
    """#168 gap 1: deleting an account closes its servers' live agent sockets at once.

    The agent is online when the admin deletes the owning user. `tombstone_server`
    (run by the user-delete cascade) closes the WS, so the endpoint's disconnect
    cleanup — unregister, fail_all, offline badge — runs immediately instead of the
    socket lingering until the agent's next handshake re-auth.
    """
    engine_port = _free_port()
    router_port = _free_port()
    engine_server, engine_task = await _start(engine_app, engine_port)
    router_server, router_task = await _start(router_app, router_port)
    agent_task = None

    try:
        admin_raw = generate_admin_token()
        tunnel_raw = generate_tunnel_token()
        factory = get_session_factory()

        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None
            session.add(AdminApiToken(
                user_id=admin.id, created_by=admin.id, name="gap1-tunnel",
                token_hash=hash_token(admin_raw),
            ))
            victim = User(
                username=f"tomb-victim-{uuid.uuid4().hex[:8]}",
                password_hash=hash_password("passw0rd123"),
            )
            session.add(victim)
            await session.commit()
            await session.refresh(victim)
            victim_id = victim.id

            server = Server(
                owner_id=victim_id,
                name=f"tomb-tunnel-{uuid.uuid4().hex[:8]}",
                connect_mode=ConnectMode.tunnel,
                engine_url=f"http://127.0.0.1:{engine_port}",
                tunnel_token_hash=hash_token(tunnel_raw),
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            server_id = server.id

        # The victim's agent connects and comes online.
        agent_task = asyncio.create_task(
            connect_and_run(
                f"ws://127.0.0.1:{router_port}/tunnel",
                tunnel_raw,
                f"http://127.0.0.1:{engine_port}",
            )
        )
        for _ in range(200):
            if registry.is_online(server_id):
                break
            await asyncio.sleep(0.05)
        else:
            raise RuntimeError("agent never came online")

        # The admin deletes the account (real REST path, session-scoped cascade).
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
            resp = await client.delete(
                f"/admin/api/v1/users/{victim_id}",
                headers={"Authorization": f"Bearer {admin_raw}"},
            )
            assert resp.status_code == 204

        # The tombstone closed the socket: the endpoint's finally unregisters the
        # connection, so the registry entry disappears rather than lingering closed.
        for _ in range(200):
            if registry.get(server_id) is None:
                break
            await asyncio.sleep(0.05)
        else:
            raise RuntimeError("live tunnel socket was not closed by the tombstone")
        assert not registry.is_online(server_id)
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
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass


def test_the_router_sets_the_tunnel_frame_cap_on_its_own_server(monkeypatch) -> None:
    """#268: the documented frame cap has to be the router's limit, not the ASGI server's default.

    `tunnel/protocol.py` declares `MAX_MESSAGE_BYTES` and `docs/api.md` tells operators it bounds a
    tunneled connection, but nothing passed it to the server: the limit that actually held was
    uvicorn's own `ws_max_size`, which equals the constant today by coincidence. A deployment started
    with `--ws-max-size 64MB` therefore removed the documented cap without saying so, and what was
    left refusing an oversized frame was the *reading peer's* limit — the agent's `max_size` — which
    is not a boundary, since a hand-written agent chooses its own framing. Asserting the kwarg is
    what keeps that from drifting back: the value must come from the protocol module.
    """
    from llm_router import main as main_module
    from llm_router.tunnel.protocol import MAX_MESSAGE_BYTES

    captured: dict = {}

    def fake_run(target: str, **kwargs: object) -> None:
        captured["target"] = target
        captured.update(kwargs)

    monkeypatch.setattr(main_module.uvicorn, "run", fake_run)
    main_module.run()

    assert captured["ws_max_size"] == MAX_MESSAGE_BYTES == 16 * 1024 * 1024
    assert captured["target"] == "llm_router.main:app"
