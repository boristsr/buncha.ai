"""Stateless single-shot requests are exempt from conversation residency (#690, #984).

The maintainer's ruling of 2026-12-13: *"exempt until we see evidence that something is going wrong
here."* A stateless single-shot request — one image, one transcription — has no turns to accumulate
and no prompt cache to keep warm across them, so a residency hold on it occupies a machine and buys
nothing. #984 (2026-12-23, "for now") extended the same exemption to embeddings and the structured-
decision doors (/v1/systemone, /v1/decisions); moderations was not named and stays a turn.

The exemption is implemented at **one** place, the conversation identity lookup in `proxy/router.py`,
because every residency question is asked *of* a conversation: the shadow, the hold, the dispatch
note, and the resident record a completion leaves behind all take `conv`, and NULL there means "no
conversation" rather than "a short one" (#66). That is what the request test proves from the outside:
a request the walk served on a residency-enabled machine records no residency answer at all.

What the change actually closes is a JSON body on one of these routes that carries `messages`. The
identity instrument read that field on every route (#514), so an image request shaped like a chat
became a resident conversation holding a machine for a conversation nobody continues. The chat arm of
the request test is the control: the same body on `/v1/chat/completions` does carry an identity, and on
this machine does get a residency answer recorded.

#984 extended it to embeddings and the structured-decision doors; moderations is deliberately still
on the conversation-turn default because neither ruling named it.
"""
from __future__ import annotations

import contextlib
import os

import httpx
from fastapi import FastAPI, Request
from sqlmodel import select

import live_uvicorn
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app as router_app
from buncha_ai.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    ShareScope,
    User,
)
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.proxy.router import _ENDPOINTS
from buncha_ai.routing.log_writer import flush_logs

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]

engine_app = FastAPI()

# Three ids on one box, one per route under test. `RequestLog` records the model, not the route, so a
# distinct id per route is what makes each request's own row findable afterwards.
MODEL_FOR_ROUTE = {"chat": "shot-chat", "image": "shot-image", "speech": "shot-speech",
                   "embedding": "shot-embed", "systemone": "shot-sys", "decisions": "shot-dec"}


@engine_app.get("/v1/models")
async def _models(request: Request):
    port = request.url.port
    return {"object": "list", "data": [
        {"id": f"{name}-{port}", "object": "model", "owned_by": "mock", "context_length": 4096}
        for name in MODEL_FOR_ROUTE.values()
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


@engine_app.post("/v1/images/generations")
async def _images(request: Request):
    body = await request.json()
    return {"created": 1, "data": [{"b64_json": "aGVsbG8="}], "model": body.get("model")}


@engine_app.post("/v1/audio/speech")
async def _speech(request: Request):
    body = await request.json()
    return {"data": "not-a-wav", "model": body.get("model")}


@engine_app.post("/v1/embeddings")
async def _embeddings(request: Request):
    body = await request.json()
    return {"object": "list", "model": body.get("model"),
            "data": [{"object": "embedding", "embedding": [0.1, 0.2], "index": 0}]}


@engine_app.post("/v1/systemone")
async def _systemone(request: Request):
    body = await request.json()
    return {"model": body.get("model"), "diagnostics": {}}


@engine_app.post("/v1/decisions")
async def _decisions(request: Request):
    body = await request.json()
    return {"model": body.get("model"), "diagnostics": {}}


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


# Aliased to the helper that reads the port back from the socket uvicorn bound (#939): the servers a test
# needs are still started by the test, it just stops picking numbers nothing held afterwards.
_start = live_uvicorn.start
_shutdown = live_uvicorn.stop


async def _admin_id() -> int:
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return admin.id


async def _create_key(user_id: int, name: str) -> str:
    raw = generate_client_key()
    factory = get_session_factory()
    async with factory() as session:
        session.add(ClientKey(user_id=user_id, name=name, key_hash=hash_token(raw),
                              key_prefix="sk-lr-test", priority=KeyPriority.medium))
        await session.commit()
    return raw


async def _create_residency_server(owner_id: int, engine_port: int, name: str) -> int:
    """A machine with residency enforcement on, two slots so nothing in these tests queues."""
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", share_scope=ShareScope.owner,
            residency_enabled=True, max_concurrent=2,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    await discover_server(server_id)
    return server_id


async def _row(model: str) -> RequestLog:
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model).order_by(RequestLog.id)
        )).all()
    assert rows, f"no ledger row for {model}"
    return rows[-1]


# The fingerprint columns #165 Phase 1 writes, and the residency answer #439 records.
IDENTITY_COLS = ("conversation_id", "conv_turn_no", "conv_prefix_blocks", "conv_chain_chars",
                 "conv_parent_verdict")
RESIDENCY_COLS = ("residency_asked_server_id", "residency_reask_server_id", "residency_wait_ms",
                  "residency_reask_wait_ms", "residency_declined_by")

# A chat-shaped body the stateless routes accept unchanged: §2 forwards the envelope to the engine as
# sent, so `messages` on an image request is a body a client can really send, not a fixture invention.
MESSAGES = [{"role": "user", "content": "a red square on a white field"}]


# --------------------------------------------------------------------------- the table
def test_stateless_routes_are_declared_as_no_conversation_turn():
    """`_ENDPOINTS` is the single source of truth, so an added route cannot opt back in by omission.

    The six routes #690 exempted are the image and audio surface this router mounts. A new route on
    either family has to be declared one way or the other, and the declaration is what the identity
    lookup reads.
    """
    stateless = ("/v1/images/generations", "/v1/images/variations", "/v1/images/edits",
                 "/v1/audio/speech", "/v1/audio/transcriptions", "/v1/audio/translations",
                 # #984: embeddings and the structured-decision doors
                 "/v1/embeddings", "/v1/systemone", "/v1/decisions")
    for path in stateless:
        assert path in _ENDPOINTS, f"{path} is not mounted any more; update this census"
        assert _ENDPOINTS[path].conversation_turn is False, f"{path} still holds residency"


def test_the_conversation_routes_keep_their_turns():
    """The chat surfaces are untouched, and moderations stays on the conversation default because
    neither #690 nor #984 named it (#984 named embeddings and the structured-decision doors only)."""
    for path in ("/v1/chat/completions", "/v1/completions", "/v1/responses",
                 "/v1/responses/compact", "/v1/messages", "/v1/moderations"):
        assert path in _ENDPOINTS, f"{path} is not mounted any more; update this census"
        assert _ENDPOINTS[path].conversation_turn is True, f"{path} stopped carrying conversations"


# --------------------------------------------------------------------------- the request path
async def test_stateless_requests_carry_no_identity_and_ask_no_residency():
    engine = await _start(engine_app)
    engine_port = engine.port
    router = await _start(router_app)
    router_port = router.port
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id, "stateless-key")
        await _create_residency_server(admin_id, engine_port, f"stateless-{engine_port}")

        # Enforcement on, floor at nothing, grace at nothing: a residency question is asked of every
        # conversation the router recognises and answered immediately, so the control arm proves these
        # columns are written when an identity exists — without any test waiting on a hold.
        with _settings(conv_telemetry_enabled=True, conv_shadow_enabled=True,
                       conv_residency_enabled=True, conv_residency_floor_chars=0,
                       conv_residency_grace_s=0.0):
            async with httpx.AsyncClient(timeout=30) as client:
                auth = {"Authorization": f"Bearer {key}"}
                for route, path in (("chat", "/v1/chat/completions"),
                                    ("image", "/v1/images/generations"),
                                    ("speech", "/v1/audio/speech"),
                                    ("embedding", "/v1/embeddings"),
                                    ("systemone", "/v1/systemone"),
                                    ("decisions", "/v1/decisions")):
                    r = await client.post(f"http://127.0.0.1:{router_port}{path}", headers=auth,
                                          json={"model": f"{MODEL_FOR_ROUTE[route]}-{engine_port}",
                                                "messages": MESSAGES})
                    assert r.status_code == 200, f"{path}: {r.status_code} {r.text[:200]}"

        chat = await _row(f"{MODEL_FOR_ROUTE['chat']}-{engine_port}")
        # The control: this body on the chat route is a conversation, and on this machine the
        # residency planner was asked about it.
        assert chat.conversation_id is not None, "the chat arm lost its identity — the harness is wrong"
        assert chat.residency_asked_server_id is not None, (
            "the chat arm asked residency nothing — the control cannot prove the exemption")

        for route in ("image", "speech", "embedding", "systemone", "decisions"):
            row = await _row(f"{MODEL_FOR_ROUTE[route]}-{engine_port}")
            assert row.status == 200, f"{route} was not served, so its NULLs prove nothing"
            assert all(getattr(row, col) is None for col in IDENTITY_COLS), (
                f"{route} carried a conversation identity: "
                f"{[(c, getattr(row, c)) for c in IDENTITY_COLS]}")
            assert all(getattr(row, col) is None for col in RESIDENCY_COLS), (
                f"{route} was asked about residency: "
                f"{[(c, getattr(row, c)) for c in RESIDENCY_COLS]}")
    finally:
        await _shutdown(engine, router)
