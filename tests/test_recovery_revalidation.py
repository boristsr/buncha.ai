"""Recovery revalidation (#132): a server back online is not warm until re-proven.

A degraded/offline server that discovers successfully has its models re-listed — but the
engine process behind it may have restarted. LM Studio keeps every installed model in its
OpenAI list while hosting none of them, so plain rediscovery manufactures `ready` from the
list alone, and a pre-outage `proven warm` entry in the guard (#103) would let the first
dispatch land in the cold-engine swap window. The post-recovery burst on the B2 soak
(#156) measured exactly this. Since #132 a recovery transition:

* forces a native-state reprobe of every advertised model (an engine that publishes load
  state republishes the truth, not a best-effort `ready`), and
* drops all learned warmth for that server (warm, cooldown, cached native map), so the
  guard re-derives instead of trusting a stale flag.

Steady-state discovery keeps its old semantics for metadata: known models are not re-enriched and
the family is not re-detected every health cycle, and learned warmth survives while the server
stays online. #227 changed one part of that: an ordinary cycle reads the engine's native load state
once, because a stored verdict must not outlive what the engine says.
"""
from __future__ import annotations

import asyncio
import os
import socket
import time
import uuid

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlmodel import SQLModel, select

from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.models import (
    ConnectMode,
    ModelStatus,
    Server,
    ServerModel,
    ServerStatus,
    ShareScope,
    User,
)
from buncha_ai.proxy.discovery import discover_server, set_server_status
from buncha_ai.proxy.engine_state import LOADED
from buncha_ai.routing import warmth
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]


# --------------------------------------------------------------------------- mock engine
def _lmstudio_like(states: dict[str, str], native_calls: list[int]) -> FastAPI:
    """The exact split a recovery must not paper over: the OpenAI ``/v1/models`` list
    carries no load state, the native ``/api/v0/models`` does — and a completion to a
    cold model fails instantly (swap-window signature)."""
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [
            {"id": "chat-a", "object": "model", "owned_by": "lmstudio"},
            {"id": "embed-b", "object": "model", "owned_by": "lmstudio"},
        ]}

    @app.get("/api/v0/models")
    async def native():
        native_calls.append(1)
        return {"object": "list", "version": "0.3.9", "data": [
            {"id": "chat-a", "type": "llm", "max_context_length": 8192, "state": states["chat-a"]},
            {"id": "embed-b", "type": "embeddings", "max_context_length": 512, "state": states["embed-b"]},
        ]}

    @app.post("/v1/chat/completions")
    async def completions(request: Request):
        model = str((await request.json()).get("model") or "")
        if states.get(model, "loaded") != "loaded":
            return JSONResponse({"error": {"message": "model not loaded"}}, status_code=500)
        return {"id": "c1", "object": "chat.completion", "created": 0, "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}

    return app


# --------------------------------------------------------------------------- harness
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
    raise RuntimeError(f"engine on port {port} failed to start")


async def _shutdown(*pairs) -> None:
    for server, task in pairs:
        if server is not None:
            server.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5)
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass


async def _ensure_tables() -> None:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)


async def _owner_id() -> int:
    await _ensure_tables()
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        if admin is not None and admin.id is not None:
            return admin.id
        # The router app bootstraps ADMIN_USER only on a startup that finds an empty user
        # table. If this file runs before those modules in a session, create that user here
        # rather than a foreign owner — a foreign owner would hide the empty-table signal
        # and leave later modules without their bootstrap admin.
        user = User(
            username=ADMIN_USER,
            password_hash=hash_password(os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]),
            is_admin=True,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user.id


async def _seed_server(port: int) -> int:
    owner = await _owner_id()
    factory = get_session_factory()
    async with factory() as session:
        srv = Server(
            owner_id=owner, name=f"rec-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{port}", share_scope=ShareScope.owner,
        )
        session.add(srv)
        await session.commit()
        await session.refresh(srv)
        return srv.id


async def _statuses(server_id: int) -> dict[str, ModelStatus]:
    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.exec(select(ServerModel).where(ServerModel.server_id == server_id))).all()
        return {r.model_id: r.status for r in rows}


async def _server_row(server_id: int) -> Server:
    factory = get_session_factory()
    async with factory() as session:
        return await session.get(Server, server_id)


# --------------------------------------------------------------------------- tests
def test_recovery_republishes_cold_models_as_unloaded():
    """Rediscovery after an outage must take the engine's native verdict, not the OpenAI
    list's manufactured default: a rebooted engine that hosts nothing yields unloaded."""
    states = {"chat-a": "loaded", "embed-b": "loaded"}
    native_calls: list[int] = []

    async def _go() -> None:
        port = _free_port()
        server, task = await _start(_lmstudio_like(states, native_calls), port)
        try:
            sid = await _seed_server(port)
            warmth.reset()

            # Healthy first discovery: native reports both loaded → rows land as ready.
            assert await discover_server(sid)
            assert await _statuses(sid) == {"chat-a": ModelStatus.ready, "embed-b": ModelStatus.ready}
            calls_after_healthy = len(native_calls)

            # The engine restarts — its list still advertises both models, it hosts
            # neither — and the health loop has already marked the server degraded.
            states["chat-a"] = states["embed-b"] = "not-loaded"
            await set_server_status(sid, ServerStatus.degraded)
            # The router also still holds learned state from before the outage.
            future = time.monotonic() + 3600.0
            warmth._warm[(sid, "chat-a")] = future
            warmth._cooldown[(sid, "embed-b")] = (future, warmth.LOAD_COOLDOWN)
            warmth._native[sid] = (time.monotonic(), {"chat-a": LOADED, "embed-b": LOADED})

            # The recovery discovery must re-probe every model, known ones included.
            assert await discover_server(sid)
            assert await _statuses(sid) == {"chat-a": ModelStatus.unloaded, "embed-b": ModelStatus.unloaded}, \
                "rediscovery must not manufacture ready from the model list alone"
            assert len(native_calls) > calls_after_healthy, "recovery forces a native-state reprobe"
            # …and must not inherit the pre-outage warmth across the restart.
            assert (sid, "chat-a") not in warmth._warm
            assert (sid, "embed-b") not in warmth._cooldown
            assert sid not in warmth._native
        finally:
            await _shutdown((server, task))

    asyncio.run(_go())


def test_first_dispatch_after_recovery_rederives_warmth():
    """The old bypass: a pre-outage `_warm` entry made ensure_warm admit the first request
    onto a restarted engine without any check. After #132 the guard pays the re-derivation
    (native read → probe) instead, and the cold engine cannot swallow a client dispatch."""
    states = {"chat-a": "loaded", "embed-b": "loaded"}
    native_calls: list[int] = []

    async def _go() -> None:
        port = _free_port()
        server, task = await _start(_lmstudio_like(states, native_calls), port)
        try:
            sid = await _seed_server(port)
            warmth.reset()
            assert await discover_server(sid)

            states["chat-a"] = states["embed-b"] = "not-loaded"
            await set_server_status(sid, ServerStatus.degraded)
            warmth._warm[(sid, "chat-a")] = time.monotonic() + 3600.0  # stale pre-outage flag

            assert await discover_server(sid)  # the recovery clears it
            assert (sid, "chat-a") not in warmth._warm

            probe_body = {"model": "chat-a", "messages": [{"role": "user", "content": "warmup"}],
                          "max_tokens": 1}
            srv = await _server_row(sid)
            ok, reason = await warmth.ensure_warm(srv, "chat-a", "/v1/chat/completions", probe_body)
            assert (ok, reason) == (False, "probe_failed"), \
                "the gate must re-prove warmth against the cold engine, not admit the request"

            # The engine finishes loading; once the re-derivation caches expire, the fresh
            # native read admits the next arrival without touching client traffic.
            states["chat-a"] = "loaded"
            warmth._cooldown.pop((sid, "chat-a"), None)
            warmth._native.pop(sid, None)
            ok, reason = await warmth.ensure_warm(srv, "chat-a", "/v1/chat/completions", probe_body)
            assert (ok, reason) == (True, "native_loaded")
        finally:
            await _shutdown((server, task))

    asyncio.run(_go())


def test_steady_cycles_read_load_state_once_and_never_invalidate_warmth():
    """#132 must not widen: while the server stays online, steady discovery re-enriches nothing and
    learned warmth survives. What #227 added to a steady cycle is one native load-state read per
    server — one request whatever the model count — because a stored verdict that cannot be
    refreshed stops being true the moment the engine swaps a model.

    This test used to assert the opposite (`native_calls` unchanged), which was #132's cadence
    assumption written before anyone had noticed that the same cadence erased verdicts (#227).
    """
    states = {"chat-a": "loaded", "embed-b": "loaded"}
    native_calls: list[int] = []

    async def _go() -> None:
        port = _free_port()
        server, task = await _start(_lmstudio_like(states, native_calls), port)
        try:
            sid = await _seed_server(port)
            warmth.reset()
            assert await discover_server(sid)
            first_cycle_calls = len(native_calls)

            warmth._warm[(sid, "chat-a")] = time.monotonic() + 3600.0
            assert await discover_server(sid)  # steady cycle: server is already online
            assert (sid, "chat-a") in warmth._warm, "learned warmth survives while the server is online"
            assert len(native_calls) == first_cycle_calls + 1, \
                "one load-state read per server per cycle — not per model, and not none"
            # `ready` here is an observed verdict, not §6.9's default: the engine says both are
            # resident. (Before #227 this assertion passed for the wrong reason — the cycle wrote
            # the default over whatever it had read.)
            assert await _statuses(sid) == {"chat-a": ModelStatus.ready, "embed-b": ModelStatus.ready}

            states["chat-a"] = "not-loaded"
            assert await discover_server(sid)
            assert await _statuses(sid) == {"chat-a": ModelStatus.unloaded, "embed-b": ModelStatus.ready}, \
                "a steady cycle must track the engine's verdict, not hold the old one"
        finally:
            await _shutdown((server, task))

    asyncio.run(_go())


def test_invalidate_server_only_clears_its_own_server():
    warmth.reset()
    try:
        future = time.monotonic() + 600.0
        warmth._warm[(1, "a")] = future
        warmth._warm[(2, "a")] = future
        warmth._cooldown[(1, "b")] = (future, warmth.LOAD_COOLDOWN)
        warmth._native[1] = (time.monotonic(), {"a": LOADED})

        warmth.invalidate_server(1)

        assert (1, "a") not in warmth._warm
        assert (1, "b") not in warmth._cooldown
        assert 1 not in warmth._native
        assert (2, "a") in warmth._warm, "other servers' learned state must be untouched"
    finally:
        warmth.reset()
