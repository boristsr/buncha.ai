"""Phase 5 streaming tests (§16.5 acceptance).

Exercises SSE passthrough over both transports:
- keep-alive comment injection when the upstream is silent > keepalive interval
- a terminal SSE error event on mid-stream upstream failure
- client-disconnect cancellation that aborts the in-flight engine request
- failover to the next candidate when the upstream fails before the first byte

The mock engine records its generator's terminal state in ENGINE_STATE so tests can
assert whether it completed, errored, or was cancelled.
"""
from __future__ import annotations

import asyncio
import os
import socket

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlmodel import select

from buncha_ai.auth.tokens import generate_client_key, generate_tunnel_token, hash_token
from buncha_ai.db import get_session_factory
from buncha_ai.main import app as router_app
from buncha_ai.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    ModelStatus,
    RequestLog,
    Server,
    ServerModel,
    ShareScope,
    User,
)
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.tunnel.registry import registry
from buncha_ai_tunnel.client import connect_and_run

# Long set (#354): 9.9 s measured — the tests wait on real router timers and stub-engine latency.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]

# test_id -> "completed" | "error" | "cancelled"
ENGINE_STATE: dict[str, str] = {}

engine_app = FastAPI()


@engine_app.get("/v1/models")
async def _models(request: Request):
    port = request.url.port
    return {"object": "list", "data": [
        {"id": f"chat-{port}", "object": "model", "owned_by": "mock", "context_length": 4096},
    ]}


@engine_app.post("/v1/chat/completions")
async def _chat(request: Request):
    body = await request.json()
    if not body.get("stream"):
        return {
            "id": "c", "object": "chat.completion", "model": body.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"},
                         "finish_reason": "stop"}],
        }
    tid = body.get("test_id", "x")
    gap = float(body.get("gap", 0))
    fail_mid = bool(body.get("fail_mid"))

    async def gen():
        try:
            yield b'data: {"choices":[{"delta":{"content":"Hello"}}]}\n\n'
            if fail_mid:
                raise RuntimeError("engine exploded mid-stream")
            if gap:
                await asyncio.sleep(gap)
            yield b'data: {"choices":[{"delta":{"content":" world"}}]}\n\n'
            if body.get("include_usage"):
                # OpenAI stream_options.include_usage style: a final usage-only chunk,
                # now also carrying cached input (#66) under prompt_tokens_details.
                yield b'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":2,"total_tokens":7,"prompt_tokens_details":{"cached_tokens":3}}}\n\n'
            yield b"data: [DONE]\n\n"
            ENGINE_STATE[tid] = "completed"
        except (GeneratorExit, asyncio.CancelledError):
            ENGINE_STATE[tid] = "cancelled"
            raise
        except Exception:
            ENGINE_STATE[tid] = "error"
            raise

    return StreamingResponse(gen(), media_type="text/event-stream")


# A second engine that advertises models fine but always fails chat with 500 — used to
# prove failover-before-first-byte (it stays online, so it is a valid candidate).
bad_engine_app = FastAPI()


@bad_engine_app.get("/v1/models")
async def _bad_models(request: Request):
    port = request.url.port
    return {"object": "list", "data": [
        {"id": f"chat-{port}", "object": "model", "owned_by": "mock"},
    ]}


@bad_engine_app.post("/v1/chat/completions")
async def _bad_chat(request: Request):
    return JSONResponse(
        {"error": {"message": "boom", "type": "server_error", "code": "engine_500"}},
        status_code=500,
    )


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
            user_id=user_id, name="stream-key", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium,
        ))
        await session.commit()
    return raw


async def _create_direct_server(owner_id: int, engine_port: int, name: str = "direct") -> int:
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", share_scope=ShareScope.owner,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    await discover_server(server_id)
    return server_id


async def _seed_server_model(server_id: int, model_id: str) -> None:
    """Insert a ready ServerModel row directly (no engine discovery)."""
    factory = get_session_factory()
    async with factory() as session:
        session.add(ServerModel(
            server_id=server_id, model_id=model_id, status=ModelStatus.ready,
        ))
        await session.commit()


async def _create_tunnel_server(owner_id: int, engine_port: int):
    token = generate_tunnel_token()
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name="tun", connect_mode=ConnectMode.tunnel,
            engine_url=f"http://127.0.0.1:{engine_port}", tunnel_token_hash=hash_token(token),
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    return server_id, token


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


async def _bring_agent_online(router_port: int, token: str, engine_port: int, server_id: int):
    agent_task = asyncio.create_task(connect_and_run(
        f"ws://127.0.0.1:{router_port}/tunnel", token, f"http://127.0.0.1:{engine_port}",
    ))
    for _ in range(200):
        if registry.is_online(server_id):
            break
        await asyncio.sleep(0.05)
    else:
        raise RuntimeError("agent never came online")
    assert await _wait_models(server_id), "discovery did not populate models"
    return agent_task


async def _collect_stream(client: httpx.AsyncClient, payload: dict) -> bytes:
    collected = b""
    async with client.stream(
        "POST", "/v1/chat/completions", json=payload
    ) as resp:
        assert resp.status_code == 200
        assert resp.headers.get("x-accel-buffering") == "no"
        async for chunk in resp.aiter_bytes():
            collected += chunk
    return collected


# --------------------------------------------------------------------------- keep-alive
async def test_sse_keepalive_injection_direct():
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {key}"},
        ) as client:
            # gap (2.5 s) exceeds the 1 s keepalive interval → at least one comment injected.
            body = await _collect_stream(client, {
                "model": f"chat-{engine_port}", "messages": [{"role": "user", "content": "hi"}],
                "stream": True, "gap": 2.5, "test_id": "ka-direct",
            })
        assert b": keep-alive" in body
        assert b"Hello" in body and b"world" in body and b"[DONE]" in body
        assert ENGINE_STATE["ka-direct"] == "completed"
    finally:
        await _shutdown(engine, router)


async def test_sse_keepalive_injection_tunnel():
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    agent_task = None
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_id, token = await _create_tunnel_server(admin_id, engine_port)
        agent_task = await _bring_agent_online(router_port, token, engine_port, server_id)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {key}"},
        ) as client:
            body = await _collect_stream(client, {
                "model": f"chat-{engine_port}", "messages": [{"role": "user", "content": "hi"}],
                "stream": True, "gap": 2.5, "test_id": "ka-tunnel",
            })
        assert b": keep-alive" in body
        assert b"Hello" in body and b"world" in body and b"[DONE]" in body
        assert ENGINE_STATE["ka-tunnel"] == "completed"
    finally:
        if agent_task is not None:
            agent_task.cancel()
            try:
                await asyncio.wait_for(agent_task, timeout=5)
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass
        await _shutdown(engine, router)


# --------------------------------------------------------------------------- terminal error
async def test_terminal_error_event_direct():
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {key}"},
        ) as client:
            body = await _collect_stream(client, {
                "model": f"chat-{engine_port}", "messages": [{"role": "user", "content": "hi"}],
                "stream": True, "fail_mid": True, "test_id": "err-direct",
            })
        # First chunk forwarded, then a terminal error event so the client records failure.
        assert b"Hello" in body
        assert b'"error"' in body and b"stream_error" in body
        assert ENGINE_STATE["err-direct"] == "error"
    finally:
        await _shutdown(engine, router)


async def test_terminal_error_event_tunnel():
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    agent_task = None
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_id, token = await _create_tunnel_server(admin_id, engine_port)
        agent_task = await _bring_agent_online(router_port, token, engine_port, server_id)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {key}"},
        ) as client:
            body = await _collect_stream(client, {
                "model": f"chat-{engine_port}", "messages": [{"role": "user", "content": "hi"}],
                "stream": True, "fail_mid": True, "test_id": "err-tunnel",
            })
        assert b"Hello" in body
        assert b'"error"' in body and b"stream_error" in body
        assert ENGINE_STATE["err-tunnel"] == "error"
    finally:
        if agent_task is not None:
            agent_task.cancel()
            try:
                await asyncio.wait_for(agent_task, timeout=5)
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass
        await _shutdown(engine, router)


# --------------------------------------------------------------------------- cancellation
async def _assert_disconnect_cancels(router_port: int, key: str, model: str, tid: str) -> None:
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{router_port}",
        headers={"Authorization": f"Bearer {key}"},
    ) as client:
        async with client.stream("POST", "/v1/chat/completions", json={
            "model": model, "messages": [{"role": "user", "content": "hi"}],
            "stream": True, "gap": 5.0, "test_id": tid,
        }) as resp:
            assert resp.status_code == 200
            async for _ in resp.aiter_bytes():
                break  # read the first chunk, then disconnect
    # Engine should observe the abort (not run to completion).
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5.0
    while loop.time() < deadline:
        if ENGINE_STATE.get(tid) == "cancelled":
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"engine was not cancelled (state={ENGINE_STATE.get(tid)})")


async def test_disconnect_cancels_upstream_direct():
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port)
        await _assert_disconnect_cancels(router_port, key, f"chat-{engine_port}", "cancel-direct")
    finally:
        await _shutdown(engine, router)


async def test_disconnect_cancels_upstream_tunnel():
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    agent_task = None
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_id, token = await _create_tunnel_server(admin_id, engine_port)
        agent_task = await _bring_agent_online(router_port, token, engine_port, server_id)
        await _assert_disconnect_cancels(router_port, key, f"chat-{engine_port}", "cancel-tunnel")
    finally:
        if agent_task is not None:
            agent_task.cancel()
            try:
                await asyncio.wait_for(agent_task, timeout=5)
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass
        await _shutdown(engine, router)


# --------------------------------------------------------------------------- failover
async def test_failover_before_first_byte():
    bad_port, good_port, router_port = _free_port(), _free_port(), _free_port()
    bad = await _start(bad_engine_app, bad_port)
    good = await _start(engine_app, good_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        # Lower server id first so the failing server is the primary candidate. Distinct
        # names keep both active servers legal under the active-scoped unique index; failover
        # is driven by the shared model, not the server name.
        bad_server = await _create_direct_server(admin_id, bad_port, name="direct-bad")
        good_server = await _create_direct_server(admin_id, good_port, name="direct-good")
        model = "chat-failover"
        await _seed_server_model(bad_server, model)
        await _seed_server_model(good_server, model)

        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {key}"},
        ) as client:
            resp = await client.post(
                "/v1/chat/completions",
                json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
            )
            # The 500 on the first candidate is retried once on the next candidate.
            assert resp.status_code == 200
            assert resp.json()["model"] == model
            assert resp.json()["choices"][0]["message"]["content"] == "hello"
    finally:
        await _shutdown(bad, good, router)


# --------------------------------------------------------------------------- routing analytics fields
async def test_streaming_usage_and_routing_fields():
    """A streamed request with a usage chunk records token counts plus the new
    routing-analytics fields (client IP, queue wait, pin state, model status)."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    model = f"chat-{engine_port}"
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port)  # discovery marks the model ready
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {key}"},
        ) as client:
            body = await _collect_stream(client, {
                "model": model, "messages": [{"role": "user", "content": "hi"}],
                "stream": True, "include_usage": True, "test_id": "usage-fields",
            })
        assert b"[DONE]" in body
        assert ENGINE_STATE["usage-fields"] == "completed"
    finally:
        await _shutdown(engine, router)  # lifespan shutdown flushes the log writer

    factory = get_session_factory()
    async with factory() as session:
        row = (await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model).order_by(RequestLog.id.desc())
        )).first()
    assert row is not None
    # Usage captured from the SSE usage chunk.
    assert row.completion_tokens == 2
    assert row.prompt_tokens == 5
    assert row.cached_tokens == 3          # cached input captured from the usage chunk (#66)
    # Routing-analytics fields captured on the hot path.
    assert row.pin_state == "created"      # first request for this key + model
    assert row.model_status == "ready"     # discovery-populated ServerModel
    assert row.client_ip                    # 127.0.0.1 (direct TCP peer)
    assert row.queue_wait_ms is not None
    assert row.streamed is True
