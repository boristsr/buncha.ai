"""Phase 4 proxy-core integration tests (§16.4 acceptance).

Runs the router + a mock engine in one event loop and exercises:
- direct-mode chat completion + embedding round-trip (byte-for-byte, model rewritten)
- tunnel-mode chat completion round-trip (real agent, discovery-populated models)
- /v1/models reflecting key authorization (share scope)
- OpenAI error envelope for auth failures and model_not_found

Each test binds its own engine port, and the mock engine advertises port-unique model
ids, so servers created by one test never collide with another's routing.
"""
from __future__ import annotations

import asyncio
import os
import socket

import httpx
import uvicorn
from fastapi import FastAPI, Request
from sqlmodel import select

from buncha_ai.auth.tokens import generate_client_key, generate_tunnel_token, hash_token
from buncha_ai.db import get_session_factory, session_scope
from buncha_ai.main import app as router_app
from buncha_ai.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    Server,
    ServerModel,
    ShareScope,
    User,
)
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.tunnel.registry import registry
from buncha_ai_tunnel.client import connect_and_run

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]


# A stand-in inference engine exposing the OpenAI subset Phase 4 proxies. Model ids are
# keyed by the serving port so each test's servers advertise distinct, non-colliding models.
engine_app = FastAPI()


@engine_app.get("/v1/models")
async def _models(request: Request):
    port = request.url.port
    return {"object": "list", "data": [
        {"id": f"chat-{port}", "object": "model", "owned_by": "mock", "context_length": 4096},
        {"id": f"embed-{port}", "object": "model", "owned_by": "mock"},
    ]}


@engine_app.post("/v1/chat/completions")
async def _chat(request: Request):
    body = await request.json()
    return {
        "id": "chatcmpl-1", "object": "chat.completion", "model": body.get("model"),
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


@engine_app.post("/v1/embeddings")
async def _embed(request: Request):
    body = await request.json()
    return {"object": "list", "model": body.get("model"),
            "data": [{"object": "embedding", "embedding": [0.1, 0.2, 0.3], "index": 0}]}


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


async def _create_key(user_id: int, privacy: bool = False) -> str:
    raw = generate_client_key()
    factory = get_session_factory()
    async with factory() as session:
        session.add(ClientKey(
            user_id=user_id, name="test-key", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=privacy,
        ))
        await session.commit()
    return raw


async def _create_direct_server(owner_id: int, engine_port: int,
                                share_scope: ShareScope = ShareScope.owner) -> int:
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name="direct", connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", share_scope=share_scope,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    await discover_server(server_id)  # first health check doubles as discovery (§6.6)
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


async def test_direct_chat_completion_and_embedding_round_trip():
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
            chat = await client.post(
                "/v1/chat/completions",
                json={"model": f"chat-{engine_port}", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert chat.status_code == 200
            assert chat.json()["model"] == f"chat-{engine_port}"
            assert chat.json()["choices"][0]["message"]["content"] == "hello"

            emb = await client.post(
                "/v1/embeddings", json={"model": f"embed-{engine_port}", "input": "hi"}
            )
            assert emb.status_code == 200
            assert emb.json()["data"][0]["embedding"] == [0.1, 0.2, 0.3]

            models = await client.get("/v1/models")
            assert models.status_code == 200
            ids = {m["id"] for m in models.json()["data"]}
            # Model ids are namespaced `server/model` (server name is "direct").
            assert {f"direct/chat-{engine_port}", f"direct/embed-{engine_port}"} <= ids
    finally:
        await _shutdown(engine, router)


async def test_tunnel_chat_completion_round_trip():
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    agent_task = None
    server_id = None
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        token = generate_tunnel_token()

        factory = get_session_factory()
        async with factory() as session:
            server = Server(
                owner_id=admin_id, name="tun", connect_mode=ConnectMode.tunnel,
                engine_url=f"http://127.0.0.1:{engine_port}", tunnel_token_hash=hash_token(token),
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            server_id = server.id

        agent_task = asyncio.create_task(connect_and_run(
            f"ws://127.0.0.1:{router_port}/tunnel", token, f"http://127.0.0.1:{engine_port}",
        ))
        for _ in range(200):
            if registry.is_online(server_id):
                break
            await asyncio.sleep(0.05)
        else:
            raise RuntimeError("agent never came online")

        # Discovery on connect must populate the model before routing can select it.
        assert await _wait_models(server_id), "discovery did not populate models"

        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {key}"},
        ) as client:
            chat = await client.post(
                "/v1/chat/completions",
                json={"model": f"chat-{engine_port}", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert chat.status_code == 200
            assert chat.json()["model"] == f"chat-{engine_port}"
            assert chat.json()["choices"][0]["message"]["content"] == "hello"
    finally:
        if agent_task is not None:
            agent_task.cancel()
            try:
                await asyncio.wait_for(agent_task, timeout=5)
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass
        await _shutdown(engine, router)


async def test_authorization_reflects_share_scope():
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        factory = get_session_factory()
        async with factory() as session:
            bob = User(username="bob-authz", password_hash="x", is_admin=False, is_active=True)
            session.add(bob)
            await session.commit()
            await session.refresh(bob)
            bob_id = bob.id

        # Owner-scoped server owned by admin: only admin's key may use it.
        await _create_direct_server(admin_id, engine_port, share_scope=ShareScope.owner)

        admin_key = await _create_key(admin_id)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {admin_key}"},
        ) as client:
            models = await client.get("/v1/models")
            assert f"direct/chat-{engine_port}" in {m["id"] for m in models.json()["data"]}

        bob_key = await _create_key(bob_id)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {bob_key}"},
        ) as client:
            models = await client.get("/v1/models")
            assert f"direct/chat-{engine_port}" not in {m["id"] for m in models.json()["data"]}

            resp = await client.post(
                "/v1/chat/completions",
                json={"model": f"chat-{engine_port}", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert resp.status_code == 404
            assert resp.json()["error"]["code"] == "model_not_found"
    finally:
        await _shutdown(engine, router)


# --- #395 step 4: the request session must not span the upstream dispatch --------------

# The proxy door takes one `session_scope` per request (shared by auth and eligibility) and used to
# carry it — open, holding a live SQLite connection checked out of the pool for the whole of it —
# through a queue wait of up to `queue_wait_timeout_s` and then the engine's whole answer time. #395
# commits the session at the end of admission instead. This is the guard that keeps it that way.
#
# It can only be tested from inside the dispatch: the fact is "at the instant an engine is dialled,
# does the request still hold a database connection?", and nothing outside the hop can see it. So the
# mock engine below answers the question as it answers the request. It reads the *session object*,
# not a global connection counter, on purpose: the log writer and pin flusher open and close their own
# connections on their own schedule, and a process-wide count would read their traffic as the
# request's and fail on a busy run.
#
# `_traced_session_scope` wraps the production dependency rather than replacing it: it drives the real
# generator to completion, so the #175 shielded teardown still runs and the session under observation
# is the same object the door actually used.

_traced_sessions: list = []


async def _traced_session_scope():
    """The real `session_scope`, with the session it yields recorded for the mock engine to inspect."""
    inner = session_scope()
    session = await inner.__anext__()
    _traced_sessions.append(session)
    try:
        yield session
    finally:
        # Resume the production generator past its yield so its own commit/rollback/close teardown
        # runs; the StopAsyncIteration that follows is how it ends.
        try:
            await inner.__anext__()
        except StopAsyncIteration:
            pass


probe_engine = FastAPI()
# What the engine saw, as it was dialled: the router session's transaction state, plus a control
# sample proving the probe can read a held transaction at all.
_probe_state: dict[str, object] = {}


@probe_engine.get("/v1/models")
async def _probe_models(request: Request):
    port = request.url.port
    return {"object": "list", "data": [
        {"id": f"probe-chat-{port}", "object": "model", "owned_by": "mock", "context_length": 4096},
    ]}


@probe_engine.post("/v1/chat/completions")
async def _probe_chat(request: Request):
    body = await request.json()
    _probe_state["held_at_dispatch"] = (
        _traced_sessions[-1].in_transaction() if _traced_sessions else None
    )
    # Control: the same attribute on a session that is mid-read must say True. Without this, the
    # assertion below would pass equally well on a probe that always answers False.
    factory = get_session_factory()
    async with factory() as control:
        await control.exec(select(Server.id).limit(1))
        _probe_state["held_control"] = control.in_transaction()
    return {
        "id": "chatcmpl-probe", "object": "chat.completion", "model": body.get("model"),
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "held"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


async def test_proxy_releases_its_db_session_before_dialling_the_engine():
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(probe_engine, engine_port)
    _traced_sessions.clear()
    _probe_state.clear()
    router_app.dependency_overrides[session_scope] = _traced_session_scope
    router = None
    try:
        router = await _start(router_app, router_port)
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port)

        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {key}"},
        ) as client:
            chat = await client.post(
                "/v1/chat/completions",
                json={"model": f"probe-chat-{engine_port}",
                      "messages": [{"role": "user", "content": "hi"}]},
            )
            # The walk still answers after its session was committed away — the ORM rows it carries
            # (`choices`, and through them `ch.server` / `ch.sm`) are the risk the seam carries, and
            # they stay readable because the session factory uses `expire_on_commit=False`.
            assert chat.status_code == 200
            assert chat.json()["choices"][0]["message"]["content"] == "held"
    finally:
        router_app.dependency_overrides.pop(session_scope, None)
        await _shutdown(engine, router)

    assert _probe_state.get("held_at_dispatch") is False, (
        "the request still held a DB transaction when the engine was dialled: the proxy door is "
        "carrying its session across the queue wait and the upstream hop again (#395)"
    )
    assert _probe_state.get("held_control") is True, "the probe cannot see a held transaction"


async def test_missing_and_invalid_key_use_openai_envelope():
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
            missing = await client.get("/v1/models")
            assert missing.status_code == 401
            assert missing.json()["error"]["type"] == "authentication_error"

            bad = await client.get(
                "/v1/models", headers={"Authorization": "Bearer sk-lr-does-not-exist"}
            )
            assert bad.status_code == 401
            assert bad.json()["error"]["code"] == "invalid_api_key"
    finally:
        await _shutdown(engine, router)
