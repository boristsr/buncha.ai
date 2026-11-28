"""Conversation identity telemetry (#165 Phase 1): the request-path wiring.

End-to-end through the proxy: served RequestLog rows carry the conversation identity
(stable id, turn number, matched prefix depth, chain size), refusal rows carry it too,
non-chat bodies leave the identity columns NULL, and the web-UI kill switch turns the
instrument off completely — no hashing at all, NULL columns, routing byte-identical.

The fingerprint semantics themselves are covered in test_conversation_identity.py.
Design record: #165 consolidated body (§5 discardability, §8 Phase-1 acceptance).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket

import httpx
import uvicorn
from fastapi import FastAPI, Request
from sqlmodel import select

from llm_router.auth.keys import KeyPrincipal
from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.config import get_settings
from llm_router.db import get_session_factory
from llm_router.main import app as router_app
from llm_router.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    ShareScope,
    User,
)
from llm_router.proxy.discovery import discover_server
from llm_router.proxy.router import _record_refusal
from llm_router.routing.conversation import ConvIdentity, IdentityResolution, conversation_registry
from llm_router.routing.log_writer import flush_logs
from llm_router.settings_runtime import RUNTIME_SETTINGS

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]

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
    return {
        "id": "c", "object": "chat.completion", "model": body.get("model"),
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


@engine_app.post("/v1/embeddings")
async def _embeddings(request: Request):
    body = await request.json()
    return {"object": "list", "model": body.get("model"),
            "data": [{"object": "embedding", "embedding": [0.1, 0.2, 0.3], "index": 0}],
            "usage": {"prompt_tokens": 3, "total_tokens": 3}}


# --------------------------------------------------------------------------- harness
@contextlib.contextmanager
def _settings(**overrides):
    """Override live settings on the cached instance (restored afterwards)."""
    s = get_settings()
    prev = {k: getattr(s, k) for k in overrides}
    for k, v in overrides.items():
        setattr(s, k, v)
    try:
        yield
    finally:
        for k, v in prev.items():
            setattr(s, k, v)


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


async def _create_key(user_id: int, name: str = "conv-key") -> tuple[str, int]:
    """Create a client key and return (raw key, key_id)."""
    raw = generate_client_key()
    factory = get_session_factory()
    async with factory() as session:
        ck = ClientKey(
            user_id=user_id, name=name, key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium,
        )
        session.add(ck)
        await session.commit()
        await session.refresh(ck)
        assert ck.id is not None
        return raw, ck.id


async def _create_direct_server(owner_id: int, engine_port: int) -> int:
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=f"conv-{engine_port}", connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", share_scope=ShareScope.owner,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    await discover_server(server_id)
    return server_id


async def _rows(model: str) -> list[RequestLog]:
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        return list((await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model).order_by(RequestLog.id)
        )).all())


def _chain_len(messages: list[dict]) -> int:
    """Mirror of the instrument's measure: canonicalized characters of the client's messages."""
    return sum(len(json.dumps(m, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
               for m in messages)


IDENTITY_COLS = ("conversation_id", "conv_turn_no", "conv_prefix_blocks", "conv_chain_chars",
                 "conv_parent_verdict")


# --------------------------------------------------------------------------- tests
def test_identity_knobs_are_runtime_tunable():
    # #165 control plane: all three knobs join the web-editable allow-list, read per request.
    assert "conv_telemetry_enabled" in RUNTIME_SETTINGS
    assert "conv_block_chars" in RUNTIME_SETTINGS
    assert "conv_ttl_s" in RUNTIME_SETTINGS


async def test_request_log_carries_conversation_identity():
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        model = f"chat-{engine_port}"
        await _create_direct_server(admin_id, engine_port)

        history = [{"role": "system", "content": "S" * 150}, {"role": "user", "content": "first question"}]
        sent: list[list[dict]] = []
        with _settings(conv_block_chars=100):
            async with httpx.AsyncClient(timeout=30) as client:
                for content in ("first question", "second question", "third question"):
                    messages = [*history, {"role": "user", "content": content}]
                    r = await client.post(
                        f"http://127.0.0.1:{router_port}/v1/chat/completions",
                        json={"model": model, "messages": messages},
                        headers={"authorization": f"Bearer {key}"},
                    )
                    assert r.status_code == 200, r.text
                    sent.append(messages)
                    history = [*messages, {"role": "assistant", "content": "answer"}]

        rows = await _rows(model)
        assert len(rows) == 3
        ids = {r.conversation_id for r in rows}
        assert len(ids) == 1 and next(iter(ids)) is not None  # one conversation, three turns
        assert [r.conv_turn_no for r in rows] == [1, 2, 3]
        assert [r.conv_prefix_blocks for r in rows] == [0, 1, 2]  # known leading blocks grow
        assert [r.conv_chain_chars for r in rows] == [_chain_len(m) for m in sent]
        assert all(r.status == 200 and r.server_id is not None for r in rows)
        # The instrument fed the registry exactly one conversation.
        assert conversation_registry.stats()[0] == 1
    finally:
        await _shutdown(engine, router)


async def test_identity_instrument_off_is_null_and_does_zero_work():
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    try:
        conversation_registry.clear()
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        model = f"chat-{engine_port}"
        await _create_direct_server(admin_id, engine_port)

        messages = [{"role": "system", "content": "S" * 150}, {"role": "user", "content": "hi"}]
        with _settings(conv_telemetry_enabled=False):
            async with httpx.AsyncClient(timeout=30) as client:
                for turn in range(2):
                    body = {"model": model, "messages": [*messages[:2 - turn], {"role": "user", "content": f"hi {turn}"}]}
                    r = await client.post(
                        f"http://127.0.0.1:{router_port}/v1/chat/completions",
                        json=body, headers={"authorization": f"Bearer {key}"},
                    )
                    assert r.status_code == 200, r.text

        rows = await _rows(model)
        assert len(rows) == 2
        for row in rows:
            assert all(getattr(row, col) is None for col in IDENTITY_COLS)  # NULL, never 0 (#66)
            assert row.status == 200 and row.pin_state is not None  # routing ran exactly as before
        assert conversation_registry.stats() == (0, 0)  # off means nothing hashed at all
    finally:
        await _shutdown(engine, router)


async def test_non_chat_bodies_leave_identity_null():
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        model = f"chat-{engine_port}"
        await _create_direct_server(admin_id, engine_port)

        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(  # embeddings: no `messages` at all
                f"http://127.0.0.1:{router_port}/v1/embeddings",
                json={"model": model, "input": "hello"},
                headers={"authorization": f"Bearer {key}"},
            )
            assert r.status_code == 200, r.text
            r = await client.post(  # malformed chat messages: not all message objects
                f"http://127.0.0.1:{router_port}/v1/chat/completions",
                json={"model": model, "messages": ["just a string"]},
                headers={"authorization": f"Bearer {key}"},
            )
            assert r.status_code == 200, r.text

        rows = await _rows(model)
        assert len(rows) == 2
        for row in rows:
            assert all(getattr(row, col) is None for col in IDENTITY_COLS)
        assert conversation_registry.stats()[1] == 0  # no tree nodes from non-chat bodies
    finally:
        await _shutdown(engine, router)


async def test_refusal_rows_carry_conversation_identity():
    # A conversation that *waited* (queue refusal) must be visible to Phase 2's thrash
    # analysis alongside the served rows: identity rides into the null-server refusal row (#133).
    admin_id = await _admin_id()
    _, key_id = await _create_key(admin_id, name="conv-refusal")
    principal = KeyPrincipal(
        key_id=key_id, user_id=admin_id, priority=KeyPriority.medium,
        privacy_mode=False, is_admin=False, client_ip="127.0.0.1",
    )
    conv = ConvIdentity(conversation_id="abc123def4567890", turn_no=4, prefix_blocks=2, chain_chars=52000)
    # #514: a refusal row carries the *resolved* identity, and the parent verdict rides with it. Built
    # here with no parent, which is the shape a queue refusal on an ordinary chat turn has.
    resolved = IdentityResolution(conversation_id=conv.conversation_id, turn_no=conv.turn_no,
                                  prefix_blocks=conv.prefix_blocks, chain_chars=conv.chain_chars,
                                  parent_verdict=None)
    _record_refusal(principal, "some-model", None, status=504, error_class="queue_timeout",
                    request_priority=KeyPriority.medium, queue_wait_ms=700, identity=resolved,
                    streamed=False)  # #215: every refusal names its transport; this one is JSON
    _record_refusal(principal, "some-model", None, status=504, error_class="queue_timeout",
                    request_priority=KeyPriority.medium, queue_wait_ms=100,
                    streamed=False)  # instrument-off analogue
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        rows = list((await session.exec(
            select(RequestLog).where(RequestLog.error_class == "queue_timeout").order_by(RequestLog.id)
        )).all())
    assert len(rows) == 2
    carried, plain = rows
    assert carried.server_id is None and plain.server_id is None  # #133 semantics unchanged
    assert carried.conversation_id == conv.conversation_id
    assert (carried.conv_turn_no, carried.conv_prefix_blocks, carried.conv_chain_chars) == (4, 2, 52000)
    assert all(getattr(plain, col) is None for col in IDENTITY_COLS)
