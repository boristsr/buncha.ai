"""Realtime WebSocket path tests (/v1/realtime, #100).

Exercises the client-facing turn protocol end to end against a mock engine:
- handshake: client-key auth (header + query fallback), denials carry the OpenAI error
  envelope (401 / 404 / 503 + Retry-After), blocked models (#99) never connect;
- a streaming turn: response.created → output_text.delta(s) → output_text.done →
  completed with Realtime-style usage, mirrored into RequestLog + scheduler accounting;
- admission: turns hold queue slots like HTTP streaming requests;
- session.update model switch + sampling overrides reach the engine;
- clean failures: engine 5xx, engine 4xx relay, engines without a chat route, mid-stream
  engine death — all end the turn with an error event and keep the session usable. An engine
  with no chat route is remembered like the HTTP door remembers it (#233, #234), so a later
  turn skips it instead of asking again.
- a key revoked mid-session ends the session (1008), not the socket hanging.
- the credential a browser puts in the upgrade URL never reaches uvicorn's access log (#269).
- session bounds (#270): how many sockets one key or one address may hold open, refused before
  the upgrade; and what one session may bank while its turn runs, refused as an error event.
- the #616 request ceiling per turn (#877): one turn's queue wait and its waits for an engine's head
  spend one `request_timeout_s`, and a turn refused by it leaves the session open for the next turn.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import time
from pathlib import Path

import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlmodel import select
from starlette.websockets import WebSocket
from structlog.testing import capture_logs
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.typing import Subprotocol

from buncha_ai.auth.keys import clear_key_cache
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.config import Settings, get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app as router_app
from buncha_ai.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    ModelAccessMode,
    RequestLog,
    Server,
    ServerModel,
    ServerStatus,
    ShareScope,
    User,
    utcnow,
)
from buncha_ai.proxy import ratelimit, realtime, upstream_clients
from buncha_ai.proxy.body_limit import ANSWER_TOO_LARGE
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.proxy.protocols import OPENAI
from buncha_ai.proxy.realtime import _CHAT_PATH
from buncha_ai.proxy.realtime_sessions import (
    live_session_total,
    live_sessions_per_key,
    reset_live_sessions,
)
from buncha_ai.proxy.route_gaps import (
    GAP_ENDPOINT,
    GAP_NEVER_TRIED,
    GAP_ROUTE_ANSWERED,
    note_gap,
    route_gaps,
)
from buncha_ai.routing.log_writer import flush_logs
from buncha_ai.routing.scheduler import scheduler_registry
from buncha_ai.settings_runtime import RUNTIME_SETTINGS

# Long set (#354): 30.4 s measured — the tests wait on real router timers and stub-engine latency.
# The four #877 ceiling tests are most of the growth: each boots a router and then really waits on a
# 1.2 s stream or a 0.6 s head, because "the sum of a wait and an attempt" cannot be faked.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]

# Model ids are "{kind}-{serving port}", so each test's servers advertise distinct,
# non-colliding models and the engine picks its behaviour from the kind prefix.
_KINDS = ("rt", "rt-slow", "rt-boom", "rt-json", "rt-500", "rt-reject", "rt-echo",
          "rt-hugejson", "rt-rejecthuge", "rt-late", "rt-busy", "rt-cold")

# The route-gap memory a test wants written **while a turn is being answered** — `(server_id, path)`,
# consumed by the next chat answer and then reset. It exists because of the memory's own rule: a pair
# remembered before the candidate walk is skipped before dispatch (#233), so the only version of "an
# answer arrived for a pair the router believed broken" is one that arrives after that walk. The stub
# engines run in this same process as the router, which is what lets one write the router's memory as
# part of answering: that is the race, not a stand-in for it.
_racing_gap: tuple[int, str] | None = None

engine_app = FastAPI()


def _frame(payload: dict) -> str:
    return "data: " + json.dumps(payload) + "\n\n"


def _sse(model: str, pieces: list[str], *, delay: float = 0.0) -> StreamingResponse:
    async def gen():
        for piece in pieces:
            yield _frame({
                "id": "chunk-1", "object": "chat.completion.chunk", "model": model,
                "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
            })
            if delay:
                await asyncio.sleep(delay)
        yield _frame({
            "id": "chunk-1", "object": "chat.completion.chunk", "model": model, "choices": [],
            "usage": {"prompt_tokens": 7, "completion_tokens": len(pieces),
                      "total_tokens": 7 + len(pieces)},
        })
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


@engine_app.get("/v1/models")
async def _models(request: Request):
    port = request.url.port
    return {"object": "list", "data": [
        {"id": f"{kind}-{port}", "object": "model", "owned_by": "mock", "context_length": 4096}
        for kind in _KINDS
    ]}


@engine_app.post("/v1/chat/completions")
async def _chat(request: Request):
    body = await request.json()
    model = body.get("model") or ""
    kind = model.rsplit("-", 1)[0]

    global _racing_gap
    if _racing_gap is not None:  # another request learned this pair's gap while this answer was in flight
        server_id, gap_path = _racing_gap
        _racing_gap = None
        note_gap(server_id, gap_path, error_class=GAP_ENDPOINT, caller_named=False)

    if kind == "rt-500":  # engine fault before any byte of answer
        return JSONResponse(
            {"error": {"message": "engine exploded", "type": "server_error",
                       "code": "internal_error", "param": None}}, status_code=500)
    if kind == "rt-reject":  # engine answers a 4xx in OpenAI format (not a fault)
        return JSONResponse(
            {"error": {"message": "context too long", "type": "invalid_request_error",
                       "code": "context_length_exceeded", "param": "messages"}}, status_code=400)
    if kind == "rt-json":  # engine ignores "stream": answers with a JSON completion
        return JSONResponse({
            "id": "chatcmpl-1", "object": "chat.completion", "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })
    if kind == "rt-hugejson":  # ignores "stream" and answers far past any cap (#266): realtime's one
        # buffered read must refuse rather than hold the answer the client cannot be given
        return JSONResponse({
            "id": "chatcmpl-1", "object": "chat.completion", "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"},
                         "finish_reason": "stop"}],
            "filler": "y" * 262_144,
        })
    if kind == "rt-rejecthuge":  # a 4xx whose error body is past any cap: §7 relays it verbatim, and
        # a verbatim relay needs the body in the router first, so there is nothing to relay
        return JSONResponse({
            "error": {"message": "context too long", "type": "invalid_request_error",
                      "code": "context_length_exceeded", "param": "messages"},
            "filler": "y" * 262_144,
        }, status_code=400)
    if kind == "rt-boom":  # dies mid-stream after one delivered delta
        async def gen():
            yield _frame({
                "id": "chunk-1", "object": "chat.completion.chunk", "model": model,
                "choices": [{"index": 0, "delta": {"content": "first"}, "finish_reason": None}],
            })
            await asyncio.sleep(0.05)
            raise RuntimeError("engine died mid-stream")

        return StreamingResponse(gen(), media_type="text/event-stream")
    if kind == "rt-cold":  # not resident on the engine: 503 carrying the drain hint, like a warming model (§6.9)
        return JSONResponse({"error": {"message": "model is loading", "type": "server_error"}},
                            status_code=503, headers={"Retry-After": "7"})
    if kind == "rt-late":  # takes the turn and is still composing when the router's read window closes
        await asyncio.sleep(5)
        return _sse(model, ["too late"])
    if kind == "rt-echo":  # echoes what the router actually sent, for wire-shape assertions
        return _sse(model, [f"t={body.get('temperature')}", f"stream={body.get('stream')}"])
    if kind == "rt-slow":  # slow stream so admission/queueing is observable
        return _sse(model, ["slow", "stream"], delay=0.35)
    if kind == "rt-busy":  # holds its slot for ~1.2 s without the queue test needing 5 s of wall clock
        return _sse(model, ["b"] * 8, delay=0.15)
    return _sse(model, ["Hel", "lo", " there"])


# An engine that advertises a model but has no chat route at all (embedding-only stand-in):
# realtime must fail the turn cleanly, not hang or blame the server's health.
nochat_app = FastAPI()


@nochat_app.get("/v1/models")
async def _nochat_models(request: Request):
    port = request.url.port
    return {"object": "list", "data": [{"id": f"rt-nochat-{port}", "object": "model",
                                        "owned_by": "mock"}]}


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def _start(app: FastAPI, port: int, log_level: str = "warning"):
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level=log_level, lifespan="on")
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


async def _create_key(user_id: int) -> tuple[str, int]:
    raw = generate_client_key()
    factory = get_session_factory()
    async with factory() as session:
        key = ClientKey(
            user_id=user_id, name="rt-key", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium,
        )
        session.add(key)
        await session.commit()
        await session.refresh(key)
        return raw, key.id


async def _create_direct_server(owner_id: int, engine_port: int, name: str,
                                app: FastAPI = engine_app,
                                max_concurrent: int | None = None) -> int:
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", share_scope=ShareScope.all,
            **({"max_concurrent": max_concurrent} if max_concurrent else {}),
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    await discover_server(server_id)
    return server_id


async def _log_rows(model_requested: str) -> list[RequestLog]:
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        return list((await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model_requested)
        )).all())


def _ws_uri(port: int, model: str, **params) -> str:
    query = "&".join([f"model={model}"] + [f"{k}={v}" for k, v in params.items()])
    return f"ws://127.0.0.1:{port}/v1/realtime?{query}"


async def _connect(router_port: int, model: str, key: str | None = None,
                   **params):
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    return await connect(_ws_uri(router_port, model, **params),
                         additional_headers=headers, close_timeout=3)


async def _denial(router_port: int, model: str, key: str | None = None, **params):
    """Attempt a handshake that must be denied; returns (status, error-object, headers)."""
    try:
        ws = await _connect(router_port, model, key, **params)
    except InvalidStatus as exc:
        return exc.response.status_code, json.loads(exc.response.body)["error"], exc.response.headers
    await ws.close()
    raise AssertionError("expected the handshake to be denied")


async def _recv(ws, wait_s: float = 15.0) -> dict:
    async with asyncio.timeout(wait_s):
        return json.loads(await ws.recv())


async def _turn(ws, *, terminal: tuple[str, ...] = ("response.completed",
                                                    "response.failed", "error"), **fields) -> list[dict]:
    """Send a response.create and collect events until the turn's terminal event."""
    await ws.send(json.dumps({"type": "response.create", **fields}))
    events: list[dict] = []
    async with asyncio.timeout(25):
        while True:
            ev = json.loads(await ws.recv())
            events.append(ev)
            if ev.get("type") in terminal:
                return events


def _text(events: list[dict]) -> str:
    return "".join(ev["delta"] for ev in events if ev.get("type") == "response.output_text.delta")


async def test_realtime_stream_round_trip():
    """Happy path: session.created, streamed deltas, done + completed with usage, and the
    turn lands in RequestLog + scheduler accounting exactly like an HTTP streaming request."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, "rt-direct")

        ws = await connect(
            _ws_uri(router_port, f"rt-{engine_port}"),
            additional_headers={"Authorization": f"Bearer {key}"},
            subprotocols=[Subprotocol("realtime.v1.lr")], close_timeout=3,
        )
        async with ws:
            assert ws.subprotocol == "realtime.v1.lr"  # our subprotocol is echoed
            created = await _recv(ws)
            assert created["type"] == "session.created"
            assert created["session"]["model"] == f"rt-{engine_port}"
            assert created["session"]["protocol"] == "realtime.v1.lr"

            events = await _turn(ws, input="hi there")
            types = [e["type"] for e in events]
            assert types[0] == "response.created"
            assert events[0]["response"]["server"] == "rt-direct"
            assert types[-1] == "response.completed"
            assert _text(events) == "Hello there"
            done = next(e for e in events if e["type"] == "response.output_text.done")
            assert done["text"] == "Hello there"
            completed = events[-1]["response"]
            assert completed["status"] == "completed"
            assert completed["model"] == f"rt-{engine_port}"
            assert completed["usage"] == {"input_tokens": 7, "output_tokens": 3}

        rows = await _log_rows(f"rt-{engine_port}")
        assert len(rows) == 1
        row = rows[0]
        assert (row.status, row.error_class) == (200, None)
        assert row.streamed is True
        assert row.model_resolved == f"rt-{engine_port}"
        assert row.prompt_tokens == 7 and row.completion_tokens == 3
        assert row.queue_wait_ms is not None
        sched = scheduler_registry.peek(server_id)
        assert sched is not None and sched.active == 0 and sched.queued == 0  # slot released
    finally:
        await _shutdown(engine, router)


async def test_realtime_handshake_denials():
    """Every rejection that prevents a session lands before the upgrade, carrying the usual
    OpenAI error envelope — no socket opens only to die."""
    engine_port, dead_port, router_port = _free_port(), _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, "rt-denial")
        # Blocked model (#99): an allow-list that excludes rt-{port} from this server.
        factory = get_session_factory()
        async with factory() as session:
            server = await session.get(Server, server_id)
            server.model_access_mode = ModelAccessMode.allowlist
            server.model_selection_json = json.dumps([f"rt-slow-{engine_port}"])
            session.add(server)
            await session.commit()
        # A model known only to a degraded server → 503 + Retry-After, like HTTP (§8, #32).
        async with factory() as session:
            session.add(Server(
                owner_id=admin_id, name="rt-degraded", connect_mode=ConnectMode.direct,
                engine_url=f"http://127.0.0.1:{dead_port}", share_scope=ShareScope.all,
                status=ServerStatus.degraded,
            ))
            await session.commit()
            degraded = (await session.exec(
                select(Server).where(Server.name == "rt-degraded")
            )).first()
            session.add(ServerModel(server_id=degraded.id, model_id="rt-dead-model"))
            await session.commit()

        status, err, _headers = await _denial(router_port, f"rt-{engine_port}")
        assert (status, err["code"]) == (401, "missing_key")

        status, err, _headers = await _denial(router_port, f"rt-{engine_port}", "sk-lr-not-a-key")
        assert (status, err["code"]) == (401, "invalid_api_key")

        status, err, _headers = await _denial(router_port, "model-that-does-not-exist", key)
        assert (status, err["code"]) == (404, "model_not_found")

        status, err, _headers = await _denial(router_port, f"rt-{engine_port}", key)  # blocked by allow-list
        assert (status, err["code"]) == (404, "model_not_found")

        status, err, headers = await _denial(router_port, "rt-dead-model", key)
        assert (status, err["code"]) == (503, "model_unavailable")
        assert "retry-after" in headers  # the denial carries it as a real HTTP header, like /v1

        # A session must name a model on the upgrade: 400, not an open-then-die socket.
        try:
            ws = await connect(f"ws://127.0.0.1:{router_port}/v1/realtime",
                               additional_headers={"Authorization": f"Bearer {key}"})
        except InvalidStatus as exc:
            body = json.loads(exc.response.body)["error"]
            assert (exc.response.status_code, body["type"], body["param"]) == (
                400, "invalid_request_error", "model")
        else:
            await ws.close()
            raise AssertionError("expected a model-less handshake to be denied")
    finally:
        await _shutdown(engine, router)


async def test_realtime_handshake_respects_the_address_cap():
    """#212: the unauthenticated cap applies at the upgrade, so a keyless flood cannot keep
    opening denied handshakes for free — and the flooded address still gets a session with a key
    the router already knows, because a cached credential costs no lookup and is never charged."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    settings = get_settings()
    prev = settings.rate_limit_per_ip_unauth_per_min
    settings.rate_limit_per_ip_unauth_per_min = 2
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, "rt-addr")
        model = f"rt-{engine_port}"

        # First session pays for the lookup and gets the token back; the key is cached now.
        ws = await _connect(router_port, model, key)
        async with ws:
            assert (await _recv(ws))["type"] == "session.created"

        for _ in range(2):
            status, err, _headers = await _denial(router_port, model)
            assert (status, err["code"]) == (401, "missing_key")

        status, err, headers = await _denial(router_port, model)
        assert (status, err["code"]) == (429, "rate_limit_exceeded_unauth_ip")
        assert "retry-after" in headers  # the denial carries it like every other pre-upgrade denial

        # The same address, same exhausted bucket: a cached credential is free, so it connects.
        ws = await _connect(router_port, model, key)
        async with ws:
            assert (await _recv(ws))["type"] == "session.created"
    finally:
        settings.rate_limit_per_ip_unauth_per_min = prev
        ratelimit.reset_rate_limiter()
        clear_key_cache()
        await _shutdown(engine, router)


async def test_realtime_access_token_query_auth():
    """Browsers cannot set headers on an upgrade; ?access_token= authenticates too."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, "rt-query")

        ws = await _connect(router_port, f"rt-{engine_port}", access_token=key)  # no header at all
        async with ws:
            assert (await _recv(ws))["type"] == "session.created"
            events = await _turn(ws, input="hi")
            assert events[-1]["type"] == "response.completed"
            assert _text(events) == "Hello there"
    finally:
        await _shutdown(engine, router)


# --------------------------------------------------------------------------- the access log (#269)
def _ws_scope(query: bytes) -> dict:
    """The ASGI scope uvicorn hands a WebSocket route, as far as the scrub needs it."""
    return {
        "type": "websocket", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1", "method": "GET", "scheme": "ws",
        "path": "/v1/realtime", "raw_path": b"/v1/realtime", "root_path": "",
        "query_string": query, "headers": [(b"host", b"127.0.0.1")],
        "client": ("127.0.0.1", 5555), "server": ("127.0.0.1", 1),
        "subprotocols": [], "extensions": {"websocket.http.response": {}},
    }


async def _no_receive() -> dict:
    return {"type": "websocket.disconnect", "code": 1000}


async def _no_send(message: dict) -> None:
    return None


def _scrub(query: bytes) -> bytes:
    ws = WebSocket(_ws_scope(query), _no_receive, _no_send)
    realtime._drop_query_credential(ws)
    return ws.scope["query_string"]


def test_the_query_credential_is_dropped_and_everything_else_is_left_verbatim() -> None:
    """The scrub must remove the secret and nothing else.

    The remaining parameters are what makes the access line useful, so they are compared byte for
    byte, in order, with their original percent-escaping: rewriting them would trade one bug for a
    log line that no longer matches what the client sent.
    """
    assert _scrub(b"model=rt-7&access_token=sk-lr-se%20cret&other=x") == b"model=rt-7&other=x"
    assert _scrub(b"access_token=sk-lr-x&model=rt-7") == b"model=rt-7"
    assert _scrub(b"access_token=sk-lr-x") == b""
    assert _scrub(b"ACCESS_TOKEN=sk-lr-x&model=rt-7") == b"model=rt-7"  # refused anyway: names are case-sensitive
    assert _scrub(b"model=rt-7") == b"model=rt-7"  # header auth: no credential to find
    assert _scrub(b"") == b""


def test_the_scrub_still_holds_when_the_credential_is_the_whole_query() -> None:
    """A query that is only the credential must leave an empty target, not a stray separator."""
    assert _scrub(b"access_token=") == b""
    assert _scrub(b"&access_token=sk-lr-x&") == b""


async def test_the_query_credential_never_reaches_the_access_log() -> None:
    """#269, asserted against a real uvicorn rather than a stub.

    Uvicorn builds the access-log target from `scope["query_string"]` at the moment it writes the
    line, from the same scope object it passed to the app, and each WebSocket implementation prints
    one for `[accepted]`, a refusal and a denial response. Before the scrub a key a browser put in
    the URL appeared in the router's own stdout — `docs/security.md:32` promises a client key's
    plaintext is never persisted, and stdout is a log file, a container log driver and a support
    attachment. Asserted on both an accepted session and a refused one, because a mistyped key in a
    demo page's URL used to land in the log too.
    """
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port, log_level="info")  # access log on, as deployed
    lines: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record.getMessage())

    handler = _Capture()
    try:
        # Attached after the server has started: uvicorn's dictConfig runs inside `serve()` and
        # replaces the handlers on its own loggers, so attaching earlier would be undone.
        for name in ("uvicorn.error", "uvicorn.access"):
            logging.getLogger(name).addHandler(handler)
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, "rt-logline")
        model = f"rt-{engine_port}"

        ws = await _connect(router_port, model, access_token=key)
        async with ws:
            assert (await _recv(ws))["type"] == "session.created"
        status, _, _ = await _denial(router_port, model, access_token="sk-lr-not-a-real-key")
        assert status == 401

        joined = "\n".join(lines)
        assert key not in joined, "an accepted session must not print the key it authenticated with"
        assert "sk-lr-not-a-real-key" not in joined, "a refused upgrade must not print the key either"
        assert f"/v1/realtime?model={model}" in joined, (
            f"the access line must still name the route and the model asked for: {joined!r}"
        )
    finally:
        for name in ("uvicorn.error", "uvicorn.access"):
            logging.getLogger(name).removeHandler(handler)
        await _shutdown(engine, router)


async def test_realtime_admission_serializes_turns():
    """Turns hold a queue slot on their server for their duration (§6.2): with
    max_concurrent=1, a second session's turn queues behind the first — the queue wait is
    recorded in RequestLog, and the accounting ends at zero."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, "rt-admit",
                                                 max_concurrent=1)

        ws1 = await _connect(router_port, f"rt-slow-{engine_port}", key)
        ws2 = await _connect(router_port, f"rt-slow-{engine_port}", key)
        async with ws1, ws2:
            await _recv(ws1)
            await _recv(ws2)
            turn1 = asyncio.create_task(_turn(ws1, input="one"))
            await asyncio.sleep(0.15)  # turn 1 is mid-stream (0.7 s), holding the only slot

            await ws2.send(json.dumps({"type": "response.create", "input": "two"}))
            await asyncio.sleep(0.15)
            sched = scheduler_registry.peek(server_id)
            assert sched is not None and sched.active == 1 and sched.queued == 1

            events1 = await turn1
            events2 = await _until(ws2, "response.completed")
            assert _text(events1) == "slowstream"
            assert _text(events2) == "slowstream"

        sched = scheduler_registry.peek(server_id)
        assert sched.active == 0 and sched.queued == 0
        rows = await _log_rows(f"rt-slow-{engine_port}")
        assert len(rows) == 2
        waits = sorted(r.queue_wait_ms or 0 for r in rows)
        assert waits[0] == 0            # the first turn took the slot immediately
        assert waits[1] >= 100          # the second queued behind it (≈0.4 s of stream left)
    finally:
        await _shutdown(engine, router)


async def _until(ws, event_type: str, wait_s: float = 25.0) -> list[dict]:
    events: list[dict] = []
    async with asyncio.timeout(wait_s):
        while True:
            ev = json.loads(await ws.recv())
            events.append(ev)
            if ev.get("type") == event_type:
                return events


async def test_realtime_session_update_and_overrides():
    """session.update sets session-scoped sampling defaults; a per-turn override wins.
    The engine echoes what the router actually forwarded, so the wire shape is verified."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, "rt-update")

        async with await _connect(router_port, f"rt-echo-{engine_port}", key) as ws:
            await _recv(ws)
            await ws.send(json.dumps({"type": "session.update", "session": {"temperature": 0.7}}))
            events = await _turn(ws, input="a")
            assert _text(events) == "t=0.7stream=True"  # session default + forced stream

            events = await _turn(ws, input="b", temperature=0.2)  # per-turn override wins
            assert _text(events) == "t=0.2stream=True"

            # A model switch is validated immediately; a bad one errors and keeps the old model.
            await ws.send(json.dumps({"type": "session.update", "model": "no-such-model"}))
            err = await _recv(ws)
            assert (err["type"], err["error"]["code"]) == ("error", "model_not_found")
            events = await _turn(ws, input="c")  # still on rt-echo
            assert _text(events) == "t=0.7stream=True"

            await ws.send(json.dumps({"type": "session.update", "model": f"rt-{engine_port}"}))
            events = await _turn(ws, input="d")
            assert _text(events) == "Hello there"
    finally:
        await _shutdown(engine, router)


async def test_realtime_unsupported_engine_fails_the_turn_not_the_session():
    """An engine that advertises a model but has no chat route: the turn ends with a clean
    endpoint_not_supported error event (capability gap, not a health fault — no penalty) and
    the session recovers by switching to a capable engine.

    #234 Part 2 covers the other half of the same fact: the turn writes the route-gap memory the HTTP
    door uses (a turn is sent on `/v1/chat/completions`, #163), so the next turn skips that host before
    its slot and asks it no more — and the row the first refusal produced says why it happened."""
    nochat_port, engine_port, router_port = _free_port(), _free_port(), _free_port()
    nochat = await _start(nochat_app, nochat_port)
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    route_gaps.clear()
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        nochat_id = await _create_direct_server(admin_id, nochat_port, "rt-nochat", app=nochat_app)
        await _create_direct_server(admin_id, engine_port, "rt-capable")

        async with await _connect(router_port, f"rt-nochat-{nochat_port}", key) as ws:
            await _recv(ws)
            events = await _turn(ws, input="hi")
            assert events[0]["type"] == "error"
            assert events[0]["error"]["code"] == "endpoint_not_supported"
            assert route_gaps.has(nochat_id, _CHAT_PATH)

            # The next turn pays none of that again: the host is skipped before its slot, so the client
            # gets the same capability answer with no round trip and no attempt row behind it (#233).
            events = await _turn(ws, input="again")
            assert events[0]["type"] == "error"
            assert events[0]["error"]["code"] == "endpoint_not_supported"

            await ws.send(json.dumps({"type": "session.update", "model": f"rt-{engine_port}"}))
            events = await _turn(ws, input="now then")
            assert events[-1]["type"] == "response.completed"
            assert _text(events) == "Hello there"

        rows = await _log_rows(f"rt-nochat-{nochat_port}")
        assert len(rows) == 1, "the second turn asked the incapable host instead of skipping it"
        assert rows[0].error_class == "unsupported_endpoint"  # recorded, not counted (§7)
        assert rows[0].gap_reason == GAP_NEVER_TRIED  # #234: this attempt is what taught the router
        await _pool_handed_back("the capability refusal")  # #529: that arm gives the client back too
    finally:
        route_gaps.clear()
        await _shutdown(nochat, engine, router)


async def test_a_remembered_gap_does_not_outweigh_a_real_engine_fault():
    """A skipped candidate must not turn somebody's real failure into "nobody has this route".

    One model is offered by two servers: an engine with no chat route at all, and one that answers the
    route and fails with a 500. The first turn teaches the memory about the first host; the second turn
    skips it and must still relay the engine that actually broke, as the HTTP walk does (§7). Preferring
    the remembered gap here would tell the client its model is unimplementable when an engine is down.
    """
    nochat_port, boom_port, router_port = _free_port(), _free_port(), _free_port()
    nochat = await _start(nochat_app, nochat_port)
    boom = await _start(engine_app, boom_port)
    router = await _start(router_app, router_port)
    shared = f"rt-500-{boom_port}"
    route_gaps.clear()
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        nochat_id = await _create_direct_server(admin_id, nochat_port, "rt-gap-first", app=nochat_app)
        await _create_direct_server(admin_id, boom_port, "rt-boom")
        # The incapable host is made a candidate for the capable one's model, so one turn sees both.
        factory = get_session_factory()
        async with factory() as session:
            session.add(ServerModel(server_id=nochat_id, model_id=shared))
            await session.commit()

        async with await _connect(router_port, shared, key) as ws:
            await _recv(ws)
            events = await _turn(ws, input="hi")
            assert events[-1]["type"] == "error"
            assert route_gaps.has(nochat_id, _CHAT_PATH)  # the first turn taught the memory

            events = await _turn(ws, input="again")
            assert events[-1]["type"] == "error"
            assert events[-1]["error"]["code"] == "upstream_error", (
                "a skipped gap outranged the engine that really failed")
    finally:
        route_gaps.clear()
        await _shutdown(nochat, boom, router)


async def test_a_served_realtime_turn_clears_a_gap_the_memory_learned_mid_flight():
    """An answer that proves the route must end the skip, on this door too (#927).

    The gap memory is shared with the HTTP walk because both surfaces send `/v1/chat/completions` (#163), and the
    HTTP walk clears a pair on every answer that is not a gap — served, streaming, rejection, cold (#234 Part 2).
    The served turn here clears through the same code the HTTP door uses (`_make_completion` does it when the
    2xx headers land), which is *why* this is a test and not a fix: the door's own statement of the rule existed
    nowhere, and the shared helper is invisible to anyone reading `realtime.py` — including to this ticket's
    author, who came looking for a bug and found one only on the cold path.

    The gap has to be armed **during** the turn, not before it. A pair remembered before the candidate walk is
    skipped before dispatch (#233), so there would be no answer to test — which is the whole reason the memory
    could keep a lie traffic had disproved.
    """
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    route_gaps.clear()
    global _racing_gap
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, "rt-gap-clear")
        _racing_gap = (server_id, _CHAT_PATH)  # written by the engine as this answer is produced

        with capture_logs() as logs:
            async with await _connect(router_port, f"rt-{engine_port}", key) as ws:
                await _recv(ws)
                events = await _turn(ws, input="hi")
                assert events[-1]["type"] == "response.completed"
                assert _text(events) == "Hello there"

        assert not route_gaps.has(server_id, _CHAT_PATH), (
            "the turn that served this route left the gap believed, so the next turn skips a healthy machine")
        assert route_gaps.forgotten_paths(server_id) == {_CHAT_PATH: GAP_ROUTE_ANSWERED}
        ends = [one for one in logs if one["event"] == "route_gap_answered"]
        assert [(one["server_id"], one["path"]) for one in ends] == [(server_id, _CHAT_PATH)], (
            "#924: the end of a skip is the one line in this pair that tells an operator the machine is back")
    finally:
        _racing_gap = None
        route_gaps.clear()
        await _shutdown(engine, router)


async def test_a_cold_realtime_turn_clears_a_gap_the_memory_learned_mid_flight():
    """"The model is not resident" is an answer about the route (#234 Part 2), and this door says it too.

    The engine mounted `/v1/chat/completions` and returned a refusal naming the model, with the drain hint —
    the same fact the HTTP walk treats as clearing. A cold turn that left the gap standing would mean the
    router stops asking a machine whose only crime was warming up.
    """
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    route_gaps.clear()
    global _racing_gap
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, "rt-gap-cold")
        _racing_gap = (server_id, _CHAT_PATH)

        async with await _connect(router_port, f"rt-cold-{engine_port}", key) as ws:
            await _recv(ws)
            events = await _turn(ws, input="hi")
            assert events[0]["type"] == "error"
            assert events[0]["error"]["code"] == "model_unavailable", events[0]

        assert not route_gaps.has(server_id, _CHAT_PATH), "a cold answer was read as a missing route"
        assert route_gaps.forgotten_paths(server_id) == {_CHAT_PATH: GAP_ROUTE_ANSWERED}
    finally:
        _racing_gap = None
        route_gaps.clear()
        await _shutdown(engine, router)


async def test_a_realtime_engine_fault_leaves_a_route_gap_believed():
    """The other half of #927: what clears nothing must still clear nothing.

    A 5xx and a transport failure say nothing about whether a route is mounted, so neither drops a remembered
    gap, and the pair still waits for a re-derived verdict (#233). A fix that cleared on every upstream answer
    would put the probe back on the per-turn path this memory exists to remove.
    """
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    route_gaps.clear()
    global _racing_gap
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, "rt-gap-stands")
        _racing_gap = (server_id, _CHAT_PATH)

        with capture_logs() as logs:
            async with await _connect(router_port, f"rt-500-{engine_port}", key) as ws:
                await _recv(ws)
                events = await _turn(ws, input="hi")
                assert events[-1]["type"] == "error"
                assert events[-1]["error"]["code"] == "upstream_error", events[-1]

        assert route_gaps.has(server_id, _CHAT_PATH), (
            "an engine fault was read as evidence about the route")
        assert [one for one in logs if one["event"] == "route_gap_answered"] == []
    finally:
        _racing_gap = None
        route_gaps.clear()
        await _shutdown(engine, router)


async def test_realtime_upstream_5xx_ends_turn_with_upstream_error():
    """A fault before the first byte: every candidate is attempted, then the turn closes
    with an upstream_error event; the session survives for the next model."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, "rt-500")

        async with await _connect(router_port, f"rt-500-{engine_port}", key) as ws:
            await _recv(ws)
            events = await _turn(ws, input="hi")
            assert events[0]["type"] == "error"
            assert events[0]["error"]["code"] == "upstream_error"
            assert events[0]["error"]["message"] == "Upstream failed before the turn could start"

            events = await _turn(ws, input="retry me", model=f"rt-{engine_port}")
            assert events[-1]["type"] == "response.completed"  # per-turn model override

        sched = scheduler_registry.peek(server_id)
        assert sched is not None and sched.active == 0 and sched.queued == 0
        rows = await _log_rows(f"rt-500-{engine_port}")
        assert len(rows) == 1  # one candidate: failover is across candidates, not per server
        assert all(r.error_class == "upstream_5xx" and r.status == 500 for r in rows)
    finally:
        await _shutdown(engine, router)


async def test_realtime_engine_rejection_is_relayed_verbatim():
    """An engine 4xx is an answer, not a fault (§7): its own error object rides into the
    error event, the log records upstream_4xx, and the session keeps serving."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, "rt-reject")

        async with await _connect(router_port, f"rt-reject-{engine_port}", key) as ws:
            await _recv(ws)
            events = await _turn(ws, input="hi")
            err = events[0]["error"]
            assert events[0]["type"] == "error"
            assert (err["code"], err["message"]) == ("context_length_exceeded", "context too long")

            events = await _turn(ws, input="ok now", model=f"rt-{engine_port}")
            assert events[-1]["type"] == "response.completed"

        rows = await _log_rows(f"rt-reject-{engine_port}")
        assert len(rows) == 1
        assert (rows[0].status, rows[0].error_class) == (400, "upstream_4xx")
        await _pool_handed_back("a relayed engine 4xx")  # #529: so does the rejection arm
    finally:
        await _shutdown(engine, router)


async def test_realtime_midstream_failure_closes_the_turn_honestly():
    """Engine dies after one delivered delta: no server swap over delivered output —
    error event + response.failed, slot released, log shows the stream_error, and the
    session stays usable for the next turn."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, "rt-boom")

        async with await _connect(router_port, f"rt-boom-{engine_port}", key) as ws:
            await _recv(ws)
            with capture_logs() as logs:
                events = await _turn(ws, terminal=("response.failed",), input="hi")
            types = [e["type"] for e in events]
            assert types[0] == "response.created"
            assert "response.output_text.delta" in types  # the first delta was delivered
            assert types[-2] == "error" and types[-1] == "response.failed"
            assert events[-2]["error"]["code"] == "stream_error"

            # The caller's sentence names the kind of failure and quotes the transport nowhere
            # (#650, the same ruling #613 made for the 502 envelope). This door used to interpolate
            # the exception, and the engine dying here hands its caller a
            # `RemoteProtocolError("peer closed connection without sending complete message body
            # (incomplete chunked read)")` — engine plumbing, in the answer of whoever sent a prompt
            # to a machine they share with other people (#206). Asserting the whole sentence, so a
            # rewording is a decision and a leak is a failure.
            said = events[-2]["error"]["message"]
            assert said == "Upstream stream failed: the connection to the engine failed mid-stream", said

            # And the reason went to the operator rather than nowhere: the class on the row says a
            # stream died, this line says which machine and why.
            died = [e for e in logs if e["event"] == "engine_stream_died"]
            assert len(died) == 1, [e["event"] for e in logs]
            assert died[0]["server"] == "rt-boom", died[0]
            assert "incomplete chunked read" in died[0]["error"], died[0]

            events = await _turn(ws, input="still alive", model=f"rt-{engine_port}")
            assert events[-1]["type"] == "response.completed"  # session never hung

        sched = scheduler_registry.peek(server_id)
        assert sched is not None and sched.active == 0 and sched.queued == 0
        rows = await _log_rows(f"rt-boom-{engine_port}")
        assert len(rows) == 1
        assert (rows[0].status, rows[0].error_class) == (502, "stream_error")
    finally:
        await _shutdown(engine, router)


async def test_realtime_nonstreaming_engine_answer_emulates_a_turn():
    """An engine that ignores "stream" still answers the turn: the JSON completion becomes
    a single delta, and its usage lands in response.completed."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, "rt-json")

        async with await _connect(router_port, f"rt-json-{engine_port}", key) as ws:
            await _recv(ws)
            events = await _turn(ws, input="hi")
            assert _text(events) == "hello"
            completed = events[-1]["response"]
            assert completed["status"] == "completed"
            assert completed["usage"] == {"input_tokens": 1, "output_tokens": 1}
            # #529: the buffered-answer path is a different exit from the streamed one, and it is
            # the one a per-attempt client used to give back by accident of `async with`.
            await _pool_handed_back("an engine that answered with a JSON body")
    finally:
        await _shutdown(engine, router)


async def test_a_turn_whose_answer_is_over_the_response_cap_is_refused_not_buffered():
    """#266 on the realtime surface: an engine that ignores "stream" answers the turn with a body the
    router is not allowed to hold. That read is the surface's one buffered read, so the turn ends with
    the router's own refusal — no delta, no `completed` — and the session goes on serving turns, which
    is the same shape as every other clean failure here. The streamed path is not the cap's business:
    deltas are relayed as they arrive and nothing accumulates, so a long generation still works."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    settings = get_settings()
    prev_cap = settings.max_response_body_bytes
    settings.max_response_body_bytes = 4096
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, "rt-hugejson")

        async with await _connect(router_port, f"rt-hugejson-{engine_port}", key) as ws:
            await _recv(ws)
            events = await _turn(ws, terminal=("response.failed",), input="hi")
            assert [e["type"] for e in events] == ["response.created", "error", "response.failed"]
            err = events[1]["error"]
            assert (err["code"], err["type"]) == (ANSWER_TOO_LARGE, "upstream_error"), err
            assert "4 KB" in err["message"], err
            assert _text(events) == "", "a refused answer must not deliver any of it"
            assert events[2]["response"]["status"] == "failed"

            # The socket survives: the next turn is served normally.
            events = await _turn(ws, input="still alive", model=f"rt-{engine_port}")
            assert events[-1]["type"] == "response.completed"

        sched = scheduler_registry.peek(server_id)
        assert sched is not None and sched.active == 0 and sched.queued == 0, "the refusal released the slot"
        rows = await _log_rows(f"rt-hugejson-{engine_port}")
        assert len(rows) == 1
        assert (rows[0].status, rows[0].error_class) == (502, ANSWER_TOO_LARGE)
        await _pool_handed_back("a body the response cap refused")  # #529: refused mid-read, client back
    finally:
        settings.max_response_body_bytes = prev_cap
        await _shutdown(engine, router)


async def test_an_oversized_engine_rejection_ends_the_turn_before_it_is_announced():
    """§7 relays an engine's 4xx as an error event, and that relay needs the body in the router first.
    Over the cap there is nothing to relay, so the refusal replaces it — and it arrives before
    `response.created`, because the answer was refused before the turn could be announced."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    settings = get_settings()
    prev_cap = settings.max_response_body_bytes
    settings.max_response_body_bytes = 4096
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, "rt-rejecthuge")

        async with await _connect(router_port, f"rt-rejecthuge-{engine_port}", key) as ws:
            await _recv(ws)
            events = await _turn(ws, terminal=("error",), input="hi")
            assert [e["type"] for e in events] == ["error"], events
            assert events[0]["error"]["code"] == ANSWER_TOO_LARGE, events[0]

            events = await _turn(ws, input="ok now", model=f"rt-{engine_port}")
            assert events[-1]["type"] == "response.completed"

        rows = await _log_rows(f"rt-rejecthuge-{engine_port}")
        assert len(rows) == 1
        assert (rows[0].status, rows[0].error_class) == (502, ANSWER_TOO_LARGE)
        await _pool_handed_back("a body the response cap refused")  # #529: refused mid-read, client back
    finally:
        settings.max_response_body_bytes = prev_cap
        await _shutdown(engine, router)


async def test_realtime_bad_frames_error_but_do_not_kill_the_session():
    """Garbage in: invalid JSON, an unknown event type, and an oversized frame each get an
    error event; the session keeps serving turns."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    settings = get_settings()
    original_limit = settings.max_request_body_bytes
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, "rt-badframes")
        settings.max_request_body_bytes = 4096  # a frame cap the session can trip

        async with await _connect(router_port, f"rt-{engine_port}", key) as ws:
            await _recv(ws)

            await ws.send("this is not json")
            err = (await _recv(ws))["error"]
            assert err["type"] == "invalid_request_error"

            await ws.send(json.dumps({"type": "conversation.item.create", "whatever": 1}))
            err = (await _recv(ws))["error"]
            assert err["code"] == "unknown_event_type"

            await ws.send(json.dumps({"type": "response.create", "input": "x" * 5000}))
            err = (await _recv(ws))["error"]
            assert err["code"] == "request_too_large"
            # #271: the sentence has to quote the cap that was actually enforced. This door used to
            # print `max(1, cap // 1 MiB) MB`, so a 4 KiB cap answered "1 MB" — a client that
            # believed it kept sending 4 KiB frames it would be refused for, and the operator's own
            # setting contradicted the refusal.
            assert "4 KB limit" in err["message"], err["message"]

            settings.max_request_body_bytes = 2 * 1_048_576  # the MB band of the same formatter
            await ws.send(json.dumps({"type": "response.create", "input": "y" * 2_200_000}))
            err = (await _recv(ws))["error"]
            assert err["code"] == "request_too_large" and "2 MB limit" in err["message"], err["message"]

            events = await _turn(ws, input="still fine")
            assert events[-1]["type"] == "response.completed"
    finally:
        settings.max_request_body_bytes = original_limit
        await _shutdown(engine, router)


async def test_realtime_revoked_key_ends_the_session_immediately():
    """A key revoked mid-session is caught at the next turn: error event, close 1008 —
    the session does not keep riding the handshake."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key, key_id = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, "rt-revoke")

        async with await _connect(router_port, f"rt-{engine_port}", key) as ws:
            await _recv(ws)
            events = await _turn(ws, input="first works")
            assert events[-1]["type"] == "response.completed"

            factory = get_session_factory()
            async with factory() as session:
                row = await session.get(ClientKey, key_id)
                row.revoked_at = utcnow()
                session.add(row)
                await session.commit()
            clear_key_cache()

            await ws.send(json.dumps({"type": "response.create", "input": "revoked"}))
            err = (await _recv(ws))["error"]
            assert err["code"] == "invalid_api_key"
            try:
                async with asyncio.timeout(5):
                    await ws.recv()
            except ConnectionClosedError as exc:
                assert exc.rcvd.code == 1008  # policy violation, cleanly
            else:
                raise AssertionError("expected the session to close with 1008")
    finally:
        await _shutdown(engine, router)


# --------------------------------------------------------------------------- session bounds (#270)
def test_the_shipped_session_bounds_are_the_documented_defaults() -> None:
    """The numbers #270 decided on, pinned against what the docs and the registry say.

    Per key **8**, per address **0** (off, for the #212 reason that one address is often a whole
    office behind one exit), queued events per session **32**. A bound that ships off protects
    nobody, which is the exact complaint the ticket came from, so the per-key default being above
    zero is itself the assertion. The queue bound's *lower* bound of 1 matters too: 0 would refuse
    every second event in a conversation, i.e. a broken session rather than a bounded one.
    """
    fields = Settings.model_fields
    assert fields["realtime_max_sessions_per_key"].default == 8
    assert fields["realtime_max_sessions_per_ip"].default == 0
    assert fields["realtime_max_queued_events"].default == 32
    for key in ("realtime_max_sessions_per_key", "realtime_max_sessions_per_ip",
                "realtime_max_queued_events"):
        assert key in RUNTIME_SETTINGS, f"{key} must be runtime-editable"
    assert RUNTIME_SETTINGS["realtime_max_queued_events"][1] == 1
    assert RUNTIME_SETTINGS["realtime_max_sessions_per_ip"][1] == 0

    doc = (Path(__file__).resolve().parents[1] / "docs" / "api.md").read_text()
    bounds = doc.split("## 8. Realtime sessions")[1].split("## 9.")[0]
    assert "realtime_max_sessions_per_key` (default **8**" in bounds
    assert "realtime_max_sessions_per_ip` is the per-address variant, **off by default**" in bounds
    assert "realtime_max_queued_events` (default **32**" in bounds
    # No idle timeout, deliberately: the caps are what make the accumulation finite.
    assert "no idle timeout" in bounds


async def test_a_second_socket_past_the_per_key_cap_is_refused_before_the_upgrade():
    """#270's headline: a key that keeps sockets open used to be limited only by how *often* it
    could knock — the per-key request bucket charges one token per handshake, so 4 requests/minute
    still meant 4 new sessions a minute forever. Now the count itself is capped, and closing one
    returns the slot."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    settings = get_settings()
    prev = settings.realtime_max_sessions_per_key
    settings.realtime_max_sessions_per_key = 1
    try:
        admin_id = await _admin_id()
        key, key_id = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, "rt-cap")
        model = f"rt-{engine_port}"
        reset_live_sessions()

        ws = await _connect(router_port, model, key)
        async with ws:
            assert (await _recv(ws))["type"] == "session.created"
            assert live_sessions_per_key() == {key_id: 1}

            status, err, headers = await _denial(router_port, model, key)
            assert (status, err["code"]) == (429, "realtime_session_limit_exceeded")
            assert err["type"] == "rate_limit_error", err  # readable in the error histogram
            # No Retry-After: a slot frees when a session closes, not when a clock refills. A client
            # that slept on this header would wait for nothing.
            assert "retry-after" not in headers, dict(headers)
            assert "(1)" in err["message"], err["message"]
            # The refused handshake spent nothing.
            assert live_session_total() == 1

        # The socket is closed, so the slot is free again — nothing had to time out.
        assert live_session_total() == 0
        ws2 = await _connect(router_port, model, key)
        async with ws2:
            assert (await _recv(ws2))["type"] == "session.created"
    finally:
        settings.realtime_max_sessions_per_key = prev
        reset_live_sessions()
        await _shutdown(engine, router)


async def test_a_session_dying_mid_turn_returns_its_slot():
    """The release lives in the handler's `finally`, not in a turn's: a client that vanishes
    mid-stream must not keep a slot that no live socket occupies."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    settings = get_settings()
    prev = settings.realtime_max_sessions_per_key
    settings.realtime_max_sessions_per_key = 1
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, "rt-dying")
        model = f"rt-slow-{engine_port}"  # ~0.7 s of stream, so the turn is still running
        reset_live_sessions()

        ws = await _connect(router_port, model, key)
        await ws.send(json.dumps({"type": "response.create", "input": "one"}))
        await asyncio.sleep(0.15)
        assert live_session_total() == 1
        await ws.close()  # abandons the in-flight turn
        for _ in range(100):
            if live_session_total() == 0:
                break
            await asyncio.sleep(0.05)
        assert live_session_total() == 0, "the slot outlived the socket"
        await _pool_handed_back("a session abandoned mid-turn")  # #529: so does the client

        ws2 = await _connect(router_port, model, key)
        async with ws2:
            assert (await _recv(ws2))["type"] == "session.created"
    finally:
        settings.realtime_max_sessions_per_key = prev
        reset_live_sessions()
        await _shutdown(engine, router)


async def _wait_for_free_slot(server_id: int, expect: int = 0) -> None:
    """Poll a machine's live scheduler until its in-flight count reaches `expect`.

    Bounded like `_pool_handed_back`: a release that happens runs within a frame or two of the socket
    closing, and a release that never happens never will, which is exactly the failure being tested.
    """
    for _ in range(60):
        sched = scheduler_registry.peek(server_id)
        if sched is not None and sched.active == expect:
            return
        await asyncio.sleep(0.05)
    sched = scheduler_registry.peek(server_id)
    pytest.fail(f"scheduler still reports active={sched.active if sched else None}, wanted {expect}")


async def test_a_turn_abandoned_mid_stream_gives_its_queue_slot_back():
    """#901: the queue slot a turn holds is the server's capacity, and this path dropped it.

    The session count next door (#270) is not this. That one is a socket the router is holding open and
    is released by the handler's `finally`; this one is one of `max_concurrent` slots granted by
    `acquire_slot`, and it is returned by the completion hook — which only the attempt's own exits run.
    The exit written for a vanishing client caught `WebSocketDisconnected`, and a client vanishing raises
    `WebSocketDisconnect` (Starlette turns the send's `OSError` into that class), so the exit never ran:
    the slot stayed spent, the engine streamed into a dead response, and the turn left no ledger row at
    all. What `docs/routing.md` already promises for this door is that a vanishing client "aborts the
    upstream and logs the turn as a completed stream", so a row exists and the capacity returns.
    """
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, "rt-abandon", max_concurrent=1)
        model = f"rt-slow-{engine_port}"  # ~0.7 s of stream, so the turn is still running
        reset_live_sessions()

        ws = await _connect(router_port, model, key)
        await ws.send(json.dumps({"type": "response.create", "input": "one"}))
        await asyncio.sleep(0.15)
        assert scheduler_registry.peek(server_id).active == 1, "the turn never held a slot"
        await ws.close()  # abandons the in-flight turn

        # The session ending is not the assertion — it passed before this ticket too. The queue slot is.
        for _ in range(100):
            if live_session_total() == 0:
                break
            await asyncio.sleep(0.05)
        await _wait_for_free_slot(server_id)
        await _pool_handed_back("a turn abandoned mid-stream")

        rows = await _log_rows(model)
        assert len(rows) == 1, f"an abandoned turn left {len(rows)} rows, wanted its one completed row"
        # `docs/routing.md`: a vanishing client aborts the upstream and logs the turn as a *completed
        # stream* — there is deliberately no `499 client_cancelled` row on this door (#322's scope).
        assert (rows[0].status, rows[0].streamed) == (200, True), (
            f"the row this door is ruled to write is a completed stream, got "
            f"status={rows[0].status} streamed={rows[0].streamed} error={rows[0].error_class}")
    finally:
        reset_live_sessions()
        await _shutdown(engine, router)


async def test_the_next_turn_is_admitted_after_one_is_abandoned():
    """The operator-visible half of #901: a spent slot has to come back or the machine is gone.

    One-slot server, so the leak is one abandonment wide. Before the fix the second turn queues behind a
    slot no live socket holds and the door answers its own queue refusal — an engine that is idle, healthy
    and in the panel, permanently unable to serve, one closed browser tab at a time.
    """
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    settings = get_settings()
    prev_wait = settings.queue_wait_timeout_s
    settings.queue_wait_timeout_s = 5  # so a leaked slot answers quickly rather than holding the line
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, "rt-after", max_concurrent=1)
        model = f"rt-slow-{engine_port}"
        reset_live_sessions()

        ws = await _connect(router_port, model, key)
        await ws.send(json.dumps({"type": "response.create", "input": "one"}))
        await asyncio.sleep(0.15)
        await ws.close()
        await _wait_for_free_slot(server_id)

        ws2 = await _connect(router_port, f"rt-{engine_port}", key)
        async with ws2:
            assert (await _recv(ws2))["type"] == "session.created"
            events = await _turn(ws2, input="two")
            types = [e["type"] for e in events]
            assert "error" not in types, f"the next turn was refused: {events[-1]}"
            assert "response.completed" in types
            assert _text(events)
        await _wait_for_free_slot(server_id)
    finally:
        settings.queue_wait_timeout_s = prev_wait
        reset_live_sessions()
        await _shutdown(engine, router)



async def test_the_per_address_cap_bounds_sockets_across_keys_sharing_one_address():
    """The per-address half is off by default and opt-in: two different keys from one NAT used to
    accumulate sockets without any shared bound, and the per-key cap alone cannot see that."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    settings = get_settings()
    prev_ip = settings.realtime_max_sessions_per_ip
    prev_key = settings.realtime_max_sessions_per_key
    settings.realtime_max_sessions_per_ip = 1
    settings.realtime_max_sessions_per_key = 5  # so the address bucket is the one that bites
    try:
        admin_id = await _admin_id()
        key_a, _ = await _create_key(admin_id)
        key_b, _ = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, "rt-addr-cap")
        model = f"rt-{engine_port}"
        reset_live_sessions()

        ws = await _connect(router_port, model, key_a)
        async with ws:
            assert (await _recv(ws))["type"] == "session.created"
            status, err, _headers = await _denial(router_port, model, key_b)
            assert (status, err["code"]) == (429, "realtime_session_limit_exceeded_ip")
            assert err["type"] == "rate_limit_error"
            assert "source address" in err["message"], err["message"]
        reset_live_sessions()
    finally:
        settings.realtime_max_sessions_per_ip = prev_ip
        settings.realtime_max_sessions_per_key = prev_key
        reset_live_sessions()
        await _shutdown(engine, router)


async def test_a_session_that_floods_itself_is_told_and_still_serves():
    """The turn backlog used to be unlimited: #106 banked 120 `response.create` frames in 0.00 s
    while one turn ran, and every banked frame is a later engine request that takes a queue slot
    and is billed to the key. Now the excess is refused as an error event and dropped, while the
    events already accepted still run in order."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    settings = get_settings()
    prev = settings.realtime_max_queued_events
    settings.realtime_max_queued_events = 1  # read when the session opens, so set it before
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, "rt-flood")
        model = f"rt-slow-{engine_port}"

        async with await _connect(router_port, model, key) as ws:
            await _recv(ws)
            await ws.send(json.dumps({"type": "response.create", "input": "one"}))
            await asyncio.sleep(0.12)  # turn 1 is mid-stream, so what follows queues or drops
            for i in range(6):
                await ws.send(json.dumps({"type": "response.create", "input": f"flood {i}"}))

            events: list[dict] = []
            completed = 0
            async with asyncio.timeout(25):
                while completed < 2:
                    ev = await _recv(ws)
                    events.append(ev)
                    if ev["type"] == "response.completed":
                        completed += 1

            errors = [e for e in events if e["type"] == "error"]
            assert errors, "a flooded session must be told, not silently truncated"
            assert all(e["error"]["code"] == "realtime_queue_full" for e in errors), errors
            assert errors[0]["error"]["type"] == "rate_limit_error", errors[0]
            assert "1 waiting" in errors[0]["error"]["message"], errors[0]

            # Accepted events ran, in order; the dropped ones never became turns.
            assert len([e for e in events if e["type"] == "response.created"]) == 2, events
            assert _text(events) == "slowstreamslowstream", _text(events)

            # The session survives its own flood.
            events = await _turn(ws, input="after the flood", model=f"rt-{engine_port}")
            assert events[-1]["type"] == "response.completed"
            assert _text(events) == "Hello there"

        # Billing proof: seven frames sent, two engine requests logged.
        rows = await _log_rows(model)
        assert len(rows) == 2, [r.model_requested for r in rows]
    finally:
        settings.realtime_max_queued_events = prev
        await _shutdown(engine, router)


async def test_a_turn_that_waited_out_the_read_window_says_what_it_waited_for():
    """#613 on the socket, ruled: an engine that takes the turn and answers nothing inside the window.

    The turn's last rung used to interpolate the transport exception into the `error` event, and
    `httpx.ReadTimeout` has an empty `str()`, so this turn was refused with `Upstream request failed: ` —
    a terminal event whose message stopped at a colon. `rt-late` is the shape the window exists for: the
    engine accepts the request, spends longer than `upstream_read_timeout` composing, and the router's own
    patience closes first, before `response.created` could be announced.

    The ruling (maintainer, 2026-12-13) decided the half this test used to pin as an open state: a
    direct read timeout with no first byte is the same fact as a tunnel head timeout, so the turn is
    refused `upstream_timeout` — the streamed wording, this mode's own knob, and no number, because the
    read window rides on no exception — and the attempt charges the machine nothing. The socket shares
    every fact about the engine in front of its first delta (#615), so the flip lands on this door too.
    """
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    settings = get_settings()
    original = settings.upstream_read_timeout
    settings.upstream_read_timeout = 0.4
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, "rt-late")

        async with await _connect(router_port, f"rt-late-{engine_port}", key) as ws:
            await _recv(ws)
            events = await _turn(ws, input="hi")
            assert [e["type"] for e in events] == ["error"], events
            err = events[0]["error"]
            assert (err["type"], err["code"]) == ("server_error", "upstream_timeout"), err
            assert err["message"] == (
                "No server sent any data after accepting this request; its engine may be busy or "
                "wedged. The wait closed on the router's upstream read timeout"), err["message"]
            # No figure, because the window is runtime-editable and rides on no exception, so the
            # number a client is told could be one their request was never held to (#432's rule); and
            # no engine address, because #206.
            assert not any(ch.isdigit() for ch in err["message"]), err["message"]
            assert f"{engine_port}" not in err["message"], err["message"]

            settings.upstream_read_timeout = original
            events = await _turn(ws, input="still usable", model=f"rt-{engine_port}")
            assert events[-1]["type"] == "response.completed", events  # the session outlived the refusal

        sched = scheduler_registry.peek(server_id)
        assert sched is not None and sched.active == 0 and sched.queued == 0
        rows = await _log_rows(f"rt-late-{engine_port}")
        assert [(r.status, r.error_class) for r in rows] == [(0, "upstream_timeout")], [
            (r.status, r.error_class) for r in rows]
    finally:
        settings.upstream_read_timeout = original
        await _shutdown(engine, router)


async def test_a_turns_own_ceiling_ends_its_queue_wait_and_the_session_lives() -> None:
    """#877 (option A, maintainer 2026-12-17): `request_timeout_s` attaches per realtime turn.

    One slot, and a turn holding it for ~1.2 s. The second socket's turn queues behind it under a
    ceiling of 0.4 s, and `queue_wait_timeout_s` is deliberately left at its 600 s default: the only way
    to tell that the refusal came from the turn's own clock rather than the queue's is for the queue's
    window to be somewhere else entirely. Before this ticket the turn walked into `acquire_slot` with no
    patience, so this caller waited the queue out and was served — the sum #616 closed at the HTTP door
    and #877 rules is the same on this surface.

    The answer is an `error` event, because a socket has no status line, and the ledger row is the
    queue's own shape: `server_id` NULL (#133, no machine was ever asked) carrying the wait that ended.
    And the session lives: "per turn" is the ruling's scope, so the next `response.create` takes a fresh
    ceiling and is served, which is what a conversation that means to outlive an hour needs.
    """
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    settings = get_settings()
    original = settings.request_timeout_s
    busy = f"rt-busy-{engine_port}"
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, "rt-patience-q",
                                                 max_concurrent=1)

        ws1 = await _connect(router_port, busy, key)
        ws2 = await _connect(router_port, busy, key)
        async with ws1, ws2:
            await _recv(ws1)
            await _recv(ws2)
            held = asyncio.create_task(_turn(ws1, input="hold the slot", model=busy))
            await asyncio.sleep(0.15)  # turn 1 is mid-stream, holding the only slot

            settings.request_timeout_s = 0.4
            started = time.monotonic()
            events = await _turn(ws2, input="queued", model=busy)
            waited = time.monotonic() - started

            assert [e["type"] for e in events] == ["error"], events
            err = events[0]["error"]
            assert (err["type"], err["code"]) == ("server_error", "request_timeout"), err
            assert "request_timeout_s" in err["message"], err["message"]
            assert waited < 1.5, f"waited out the queue's 600 s window, not the turn's 0.4 s: {waited:.2f}s"
            # A `Retry-After` is #642's rule for the clock that is blocking you, and this is not it:
            # a retry rejoins the line at the back and pays it fresh. `_send_error` surfaces a hint as
            # a `retry_after` field, so its absence is this door's version of "no header".
            assert "retry_after" not in err, err

            # The turn that held the slot still finishes: this refusal is one caller's clock, not an
            # eviction, and the machine keeps the answer it was already composing.
            assert await held

        sched = scheduler_registry.peek(server_id)
        assert sched is not None and sched.active == 0 and sched.queued == 0
        rows = [r for r in await _log_rows(busy) if r.error_class == "request_timeout"]
        assert len(rows) == 1, [(r.status, r.error_class, r.server_id) for r in rows]
        row = rows[0]
        assert row.status == 504 and row.server_id is None, (
            "the queue refused this with no machine asked, so no machine owns the row (#133)")
        assert row.queue_wait_ms is not None and row.queue_wait_ms >= 100, row.queue_wait_ms
        assert row.queue_bound is None, "this is not a depth refusal; do not borrow the bound column"

        settings.request_timeout_s = original
        async with await _connect(router_port, f"rt-{engine_port}", key) as ws3:
            await _recv(ws3)
            events = await _turn(ws3, input="the queue moved on")
            assert events[-1]["type"] == "response.completed", events
    finally:
        settings.request_timeout_s = original
        await _shutdown(engine, router)


async def test_a_turns_ceiling_ends_the_wait_for_an_engines_head() -> None:
    """The other half of the sum: an engine that takes the turn and withholds its head is inside it too.

    `rt-late` accepts the request and composes for 5 s, so the only clocks in the run are
    `upstream_read_timeout` at its 300 s default and this turn's 0.6 s ceiling. #613 rules that a head
    wait the *read window* ends is `upstream_timeout` naming the machine's window; #877 puts the
    caller's own clock in front of it, and #616's rule decides which row it writes: an engine really
    was asked and really spent the time, so the row names the machine with `status` 0 (the ledger's
    spelling of "nothing answered") and charges no fault column, rather than the null-server row a queue
    refusal gets. Keeping the two apart is the whole point of the ruling's refusal code, and this is
    where a reader could reasonably expect the engine's window to still own the answer.
    """
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    settings = get_settings()
    original = settings.request_timeout_s
    late = f"rt-late-{engine_port}"
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, "rt-patience-head")

        async with await _connect(router_port, late, key) as ws:
            await _recv(ws)
            settings.request_timeout_s = 0.6
            started = time.monotonic()
            events = await _turn(ws, input="take your time")
            waited = time.monotonic() - started

            assert [e["type"] for e in events] == ["error"], events
            err = events[0]["error"]
            assert (err["type"], err["code"]) == ("server_error", "request_timeout"), err
            assert waited < 2.0, f"the read window answered this turn, not its ceiling: {waited:.2f}s"
            # #613's sentence, which would mean the machine's window spoke instead of this caller's.
            assert "No server sent any data" not in err["message"], err["message"]

            settings.request_timeout_s = original
            events = await _turn(ws, input="still usable", model=f"rt-{engine_port}")
            assert events[-1]["type"] == "response.completed", events  # the session outlived the refusal

        sched = scheduler_registry.peek(server_id)
        assert sched is not None and sched.active == 0 and sched.queued == 0
        rows = [(r.status, r.error_class, r.server_id) for r in await _log_rows(late)]
        assert rows == [(0, "request_timeout", server_id)], rows
        await _pool_handed_back("a ceiling that ended the wait for a head")  # #529: the helper gives
        # the handle back before it raises, which is what makes the door's own arm a belt
    finally:
        settings.request_timeout_s = original
        await _shutdown(engine, router)


async def test_a_turn_with_no_ceiling_left_is_refused_before_any_engine_is_asked() -> None:
    """The between-candidates stop on this door: a walk with no time left starts no engine.

    `request_timeout_s` of 0 is a ceiling with nothing to spend, and `RequestPatience.spent()` is
    `left_s() <= 0`, so the first candidate is refused with certainty — the state #616 draws as "the
    walk had a candidate and no time to start it", reached here without racing a millisecond timer
    against the frame's auth and eligibility work. Three things are worth pinning together, because a
    realtime turn that stops before its first dispatch touches nothing else in the turn path: the queue
    never counts the caller (the refusal is ahead of the park, as it is at the HTTP door, which is what
    keeps #513's displacement honest), no engine is made to generate for a caller the router has already
    answered, and the only row is the router's own null-server refusal (#133) rather than an attempt row
    naming a machine that was never asked. The session survives, and the next turn is served.
    """
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    settings = get_settings()
    original = settings.request_timeout_s
    asked = f"rt-{engine_port}"
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, "rt-patience-walk")

        async with await _connect(router_port, asked, key) as ws:
            await _recv(ws)
            settings.request_timeout_s = 0.0
            events = await _turn(ws, input="no time at all")
            assert [e["type"] for e in events] == ["error"], events
            assert events[0]["error"]["code"] == "request_timeout", events[0]

            # No line was ever made for this machine: the refusal sits ahead of `acquire_slot`, so the
            # queue does not see the turn. An untouched scheduler would be the same fact one step on from
            # this door, so both shapes are accepted rather than pinning lazy construction.
            sched = scheduler_registry.peek(server_id)
            assert sched is None or (sched.active == 0 and sched.queued == 0), (
                "a turn refused ahead of the park must not join the line it was refused at")

            settings.request_timeout_s = original
            events = await _turn(ws, input="back for more")
            assert events[-1]["type"] == "response.completed", events

        rows = [(r.status, r.error_class, r.server_id) for r in await _log_rows(asked)]
        assert len(rows) == 2, rows
        assert set(rows) == {(504, "request_timeout", None), (200, None, server_id)}, (
            f"one refusal naming no machine, one served turn naming it: {rows}")
    finally:
        settings.request_timeout_s = original
        await _shutdown(engine, router)


async def test_the_queue_still_answers_for_a_realtime_turn_it_times_out() -> None:
    """The control on the new hand-off: a ceiling a turn will never reach leaves the queue in charge.

    Passing `patience` to `acquire_slot` is a `min`, never a lengthening and never a replacement — but a
    door that got the wiring wrong in the other direction (a hardcoded short patience, or one built
    without the queue's window in the comparison) would refuse this caller `request_timeout` and take the
    queue's answer with it, along with the fact that it was the line that timed out. So: a generous
    ceiling, `queue_wait_timeout_s` cut to 0.3 s, and the caller behind a busy slot is still refused
    `queue_timeout`. SPEC-Q5's two clocks, one budget, and the answer naming whichever stopped it.
    """
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    settings = get_settings()
    patience_s, queue_s = settings.request_timeout_s, settings.queue_wait_timeout_s
    busy = f"rt-busy-{engine_port}"
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, "rt-patience-ctl",
                                                 max_concurrent=1)

        ws1 = await _connect(router_port, busy, key)
        ws2 = await _connect(router_port, busy, key)
        async with ws1, ws2:
            await _recv(ws1)
            await _recv(ws2)
            held = asyncio.create_task(_turn(ws1, input="hold the slot", model=busy))
            await asyncio.sleep(0.1)

            settings.request_timeout_s = 3600.0
            settings.queue_wait_timeout_s = 0.3
            started = time.monotonic()
            events = await _turn(ws2, input="queued", model=busy)
            waited = time.monotonic() - started

            assert [e["type"] for e in events] == ["error"], events
            err = events[0]["error"]
            assert err["code"] == "queue_timeout", err
            assert "request_timeout" not in err["message"], err["message"]
            assert waited < 1.5, f"the turn's ceiling answered a wait the queue owned: {waited:.2f}s"

            settings.queue_wait_timeout_s = queue_s
            assert await held
        # Outside the sockets, and like every other turn test here the accounting ends at zero: the
        # refused turn never joined the line it was refused at, and the holding turn gave its slot back
        # when its stream ended (§6.2).
        sched = scheduler_registry.peek(server_id)
        assert sched is not None and sched.active == 0 and sched.queued == 0
    finally:
        settings.request_timeout_s = patience_s
        settings.queue_wait_timeout_s = queue_s
        await _shutdown(engine, router)


async def test_the_realtime_door_shares_the_pool_and_holds_nothing_when_a_turn_ends(monkeypatch):
    """#529's second commit, measured at the door where the turns are real: one client, zero holders.

    This door used to build a client per candidate attempt and `aclose()` it at eleven exits. It now borrows
    the per-server entry from `proxy/upstream_clients.py`, which changes what a mistake here looks like: not
    a leaked socket, which is loud, but a holder that never came back — nothing closes, nothing retires, and
    that server's pool sits one connection short for the life of the process. The scheduler assertions the
    other tests make cover the slot half of that bookkeeping; a scheduler has no idea a client exists.

    So both halves are measured. **Reuse**: constructions are counted at the cache's own seam across four
    turns on one machine, where the old code would have built four. **Release**: the holder count is read
    after each turn, and each turn leaves the attempt block by a different door — the streamed success, a
    stream that died after one delta, an engine that answered 500, an engine that answered 503 with the
    drain hint. The block has seven other places that give the handle back; the tests that already produce
    those shapes each carry the same one-line assertion now, and the one exit that reaches *no* arm — a
    client that vanishes mid-turn — is what the attempt's `finally` is for, covered by
    `test_a_session_dying_mid_turn_returns_its_slot`.
    """
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(router_app, router_port)
    built: list[tuple[int, str]] = []
    real_build = upstream_clients.build_client

    def counting(server, protocol=OPENAI):  # type: ignore[no-untyped-def]
        built.append((int(server.id), protocol))
        return real_build(server, protocol)

    monkeypatch.setattr(upstream_clients, "build_client", counting)
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, "rt")
        # Whatever the create's health check and model read cost is discovery's traffic, and the source
        # guard in `tests/test_upstream_clients.py` is what keeps that path on the cache. From here, the
        # only thing asking for a client is a turn.
        built.clear()

        # Four turns, four sockets. One socket would work, but the arm that dies mid-stream leaves its own
        # terminal frame behind for the next `_turn` to read, and this test's whole point is that a given
        # turn has finished with the pool by the time its answer arrives. What each answer looks like is
        # other tests' business; here it is only the boundary that has to be real.
        for kind, expected in (("rt", ("response.completed",)),
                               ("rt-boom", ("response.failed", "error")),
                               ("rt-500", ("error",)),
                               ("rt-cold", ("error",))):
            async with await _connect(router_port, f"rt-{engine_port}", key) as ws:
                await _recv(ws)
                events = await _turn(ws, input="hi", model=f"{kind}-{engine_port}")
                assert events[-1]["type"] in expected, (kind, events)
                await _pool_handed_back(f"a turn on {kind}")

        assert built == [], f"the realtime door is building a client per attempt again: {built}"
        assert upstream_clients.stats()["entries"] >= 1, "the turn never used the cache at all"
    finally:
        await _shutdown(engine, router)


async def _pool_handed_back(exit_name: str) -> None:
    """Every acquisition this process made has given its hold back.

    Bounded rather than immediate: a background cycle may be mid-request, and a cycle holding a client is
    not what is being asserted. A holder that leaked never resolves, so a few hundred milliseconds is all
    the patience this needs and a real leak still fails.
    """
    for _ in range(60):
        if upstream_clients.stats()["holders"] == 0:
            return
        await asyncio.sleep(0.05)
    pytest.fail(f"{exit_name} left {upstream_clients.stats()} — its handle was never released")
