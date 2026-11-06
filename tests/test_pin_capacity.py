"""Connection pins must not stack requests on a saturated server (#122).

`_pin_has_capacity` used to only mean "not queue_full": a pinned server at its
`max_concurrent` still took the request and queued it behind the batch — exactly the
"requests stack behind a pinned model load" failure the soak showed. Now the pin only
wins when it has *usable* headroom and no waiters ahead; a saturated pinned server falls
through to the candidate ranking, which prefers the idle server (live load + active
tiebreak).

Before the fix this test's second request would land on the busy pinned server A with
`pin_state="hit"`, queued behind the in-flight request, and finish *after* it. After the
fix it goes to idle server B immediately with `pin_state="renewed"`.
"""
from __future__ import annotations

import asyncio
import os
import socket
import time
import uuid

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from sqlmodel import select

from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.db import get_session_factory
from llm_router.main import app as router_app
from llm_router.models import ClientKey, ConnectMode, KeyPriority, RequestLog, Server, ServerModel, User
from llm_router.proxy.discovery import discover_server
from llm_router.routing.log_writer import flush_logs

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]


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


async def _shutdown(*pairs) -> None:
    for server, task in pairs:
        if server is not None:
            server.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5)
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass


async def _admin_id() -> int:
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return admin.id


async def _create_key(user_id: int) -> str:
    raw = generate_client_key()
    factory = get_session_factory()
    async with factory() as session:
        session.add(ClientKey(
            user_id=user_id, name="pc-key", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False,
        ))
        await session.commit()
    return raw


async def _create_server(owner_id: int, engine_port: int, *, name: str) -> int:
    """max_concurrent=1 on both servers: the pinned one is *saturated* by a single
    in-flight request — the situation the soak hit, kept small and deterministic."""
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=f"{name}-{engine_port}", connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", max_concurrent=1,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    await discover_server(server_id)
    return server_id


async def _wait_models(server_id: int, timeout_s: float = 10.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    factory = get_session_factory()
    while loop.time() < deadline:
        async with factory() as session:
            rows = (await session.exec(
                select(ServerModel).where(ServerModel.server_id == server_id)
            )).all()
        if rows:
            return True
        await asyncio.sleep(0.05)
    return False


def _make_engine(model: str, served_by: str, slow_s: float) -> FastAPI:
    app = FastAPI(openapi_version=None)

    @app.get("/v1/models")
    async def _models():
        return {"object": "list", "data": [{"id": model, "object": "model", "owned_by": "mock"}]}

    @app.post("/v1/chat/completions")
    async def _chat(request: Request):
        await request.json()
        await asyncio.sleep(slow_s)
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:8]}", "object": "chat.completion",
            "created": int(time.time()), "model": model, "served_by": served_by,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    return app


async def _log_rows(model: str) -> list[RequestLog]:
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model)
        )).all()
    return list(rows)


async def _chat(client: httpx.AsyncClient, key: str, model: str) -> httpx.Response:
    return await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "messages": [{"role": "user", "content": "hello"}]},
    )


@pytest.mark.slow  # long set (#354): >= 1 s measured
async def test_saturated_pinned_server_falls_through_to_the_idle_one():
    model = f"pin-{uuid.uuid4().hex[:8]}"
    slow_s = 0.8
    port_a, port_b, router_port = _free_port(), _free_port(), _free_port()
    engine_a = await _start(_make_engine(model, "A", slow_s), port_a)   # pinned target: slow
    engine_b = await _start(_make_engine(model, "B", 0.05), port_b)    # the idle candidate
    router = await _start(router_app, router_port)
    client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=30)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_a = await _create_server(admin_id, port_a, name="pina")
        server_b = await _create_server(admin_id, port_b, name="pinb")
        assert server_a < server_b  # everything else tied: A ranks first → the warm-up pins to A
        assert await _wait_models(server_a) and await _wait_models(server_b)

        warm = await _chat(client, key, model)
        assert warm.status_code == 200 and warm.json()["served_by"] == "A", warm.text

        slow_task = asyncio.create_task(_chat(client, key, model))  # pinned to A: hits A's only slot
        await asyncio.sleep(0.25)                                   # …A is now saturated, mid-engine
        fast = await _chat(client, key, model)                      # pin A has no headroom → must not queue
        slow = await slow_task

        assert fast.status_code == 200 and slow.status_code == 200, (fast.text, slow.text)
        assert fast.json()["served_by"] == "B", f"pin jumped the queue: {fast.text}"
        assert slow.json()["served_by"] == "A"
        rows = await _log_rows(model)
        # Rows land in completion order: warm-up, then the fast request (which *finished
        # while A was still busy*), then the slow pinned one.
        assert [(r.server_id, r.pin_state) for r in rows] == [
            (server_a, "created"),   # warm-up created the pin on A
            (server_b, "renewed"),   # saturated pin skipped → served elsewhere (#122)
            (server_a, "hit"),       # the in-flight pinned request, queued nothing
        ], [(r.server_id, r.pin_state, r.status) for r in rows]
        fast_row, slow_row = rows[1], rows[2]
        assert fast_row.queue_wait_ms == 0, f"request queued instead of falling through: {fast_row.queue_wait_ms} ms"
        assert fast_row.latency_ms < slow_row.latency_ms  # served immediately, not behind the batch
        assert slow_row.latency_ms >= int(slow_s * 1000) * 0.9
    finally:
        await client.aclose()
        await _shutdown(engine_a, engine_b, router)
