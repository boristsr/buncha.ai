"""Anthropic pass-through acceptance (#192 Seam B + #163 Phase 2): the door is mounted.

``POST /v1/messages`` is now live for clients, and the suite covers both layers. Unit level
drives ``_handle`` directly, as the #192 commit did: protocol-filtered candidate eligibility,
forwarding on the wire adapter's engine-side path, queue/slot admission, failover, and usage
accounting read from Anthropic's own spellings (``input_tokens`` / ``output_tokens`` /
``cache_read_input_tokens``, and the ``message_start`` / ``message_delta`` events of a
Messages stream). End-to-end traffic runs through the *mounted* routes of the real app under
uvicorn: Bearer router keys, both listing shapes of ``GET /v1/models`` (the
``anthropic-version`` header switches them), client credentials that never reach an engine
host, the stored engine key arriving in the shape the Anthropic wire says the engine expects
(under the warm gate too), and the profile-alias round-trip that echoes the requested name.

OpenAI traffic through the new filter is covered on the same pair: the OpenAI-pinned server
still answers chat requests byte-verified, the OpenAI listing shape is untouched (profiles
and all), and a cross-protocol model request 404s exactly like a genuinely unknown model
(no route, not "temporarily unavailable") — on the mounted route too.

#163 Phase 3 deepens the streaming acceptance: ``ping`` events, bare SSE comment heartbeats,
tool-use ``input_json_delta`` fragments, and engine-emitted ``error`` events relay
byte-for-byte; keep-alive comments inject ahead of the first event without corrupting the
relay; a dying engine stream ends with **no synthesized frame** on this wire (the OpenAI
wire's terminal event is asserted intact at the adapter level); and a client disconnect
cancels the in-flight engine request through the mounted route.

#163 Phase 4 lands the §2 thin validation (``required_fields`` on the endpoint descriptor:
``model``/``messages``/``max_tokens`` presence, nothing else) and accepts the rest of the
Anthropic envelope as forward-unparsed: an echo engine hands a full body — cache_control
system blocks, tool schemas, tool_choice, tool_use/tool_result history, a signed thinking
block, metadata, stop sequences, sampling params — straight back, byte-identically on the
wire, and a body missing a required field 400s before routing without the engine noticing.

#163 Phase 5 mounts ``POST /v1/messages/count_tokens`` (§9) on the routed surface: same
protocol filter, same warm gate — probing via the Messages generation route, since a count
never loads a model — same queue and failover. Engines that serve it natively relay their
answer verbatim; when every candidate answers endpoint-missing the router answers its
documented heuristic estimate (``estimated: true``), logged next to the engines' attempt rows
as a 200 row with every token column NULL (#66) and ``error_class`` ``router_estimate`` (#617),
which is what keeps it out of *served*. §8 usage mapping now runs through
``WireAdapter.usage``: cache-write tokens fold into prompt_tokens on both the stream scanner
and the non-stream row.

#231 adds one shape rule to that route, and only to it: an engine that mounts
``/v1/messages/count_tokens`` yet answers it with **200 and a top-level ``error`` body** — LM
Studio's shim, recorded live against server 12 — is saying it has no count route. The router
fails over, remembers the gap (#233) so the next count is not sent there again, and answers §9's
estimate when nothing can count, while the attempt row keeps the engine's real 200 under
``unsupported_error_body``. Pass-through stays byte-for-byte everywhere else, that same error body
on ``/v1/messages`` included.

#163 Phase 6 pins the §10 alias recipe with acceptance tests and no new machinery: a virtual
profile named as a Claude-style alias resolves bare and qualified on the Anthropic door, the
engine only ever sees the concrete pool id, the alias round-trips to the client on that wire
while the OpenAI wire keeps reporting the resolved id (count responses carry no model field
at all), pool members on protocol-ineligible servers stay invisible *inside* the pool, and the
RequestLog records the as-typed name in ``virtual_profile`` next to the concrete
``model_resolved`` (#33).

#163 Phase 7 completes §7: router-generated errors render in the envelope of the door they
happened at — the exception handler asks the endpoint table which wire a path speaks, so
raise sites stay protocol-agnostic — the Anthropic door answers the canonical
``{"type":"error","error":{type,message}}`` shape (no code/param slots), 503s read as 529
overloaded_error with Retry-After preserved, engine-served failures relay untouched, and
clients may authenticate Anthropic-style with ``x-api-key`` carrying the router key while
anthropic-version/anthropic-beta ride through to the engine verbatim. The OpenAI door
renders byte-identically to shipped behavior.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from sqlmodel import select

from buncha_ai.auth.keys import KeyPrincipal
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_session_factory
from buncha_ai.engine_keys import encrypt_engine_key
from buncha_ai.main import app as router_app
from buncha_ai.models import (
    ROUTER_ESTIMATE,
    ClientKey,
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    ServerModel,
    User,
    VirtualProfile,
)
from buncha_ai.proxy.errors import OpenAIAPIError
from buncha_ai.proxy.protocols import ANTHROPIC, KNOWN_PROTOCOLS, OPENAI
from buncha_ai.proxy.route_gaps import route_gaps
from buncha_ai.proxy.router import (
    _COUNT_TOKENS,
    _DROP_REQUEST_HEADERS,
    _ENDPOINTS,
    _PATH_FAMILIES,
    _WARM_GATE_PATHS,
    _extract_cached_tokens,
    _handle,
    _scan_sse_usage,
    _usage_pair,
    protocol_for_path,
)
from buncha_ai.proxy.transport import build_client
from buncha_ai.proxy.wire import (
    WIRES,
    AnthropicWireAdapter,
    OpenAIWireAdapter,
    _anthropic_from_counters,
    _merge_anthropic_usage,
    _scan_anthropic_sse_usage,
    wire_for,
)
from buncha_ai.routing.log_writer import flush_logs

# Long set (#354): 10.2 s measured — the tests wait on real router timers and stub-engine latency.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]

# --------------------------------------------------------------------------- mock Anthropic engine

_USAGE_START = {"input_tokens": 11, "cache_read_input_tokens": 3, "output_tokens": 1}
_USAGE_DELTA = {"output_tokens": 7}

# #231: what LM Studio's Anthropic shim actually answers a count request with — HTTP 200 whose body
# is a top-level ``error`` object (recorded live against server 12, ``box-anon``). The router
# matches the *shape*, not this wording; the mock reproduces the real body so the acceptance shows
# the engine's own lie rather than a stand-in.
def _error_body_json(path: str) -> JSONResponse:
    return JSONResponse({"error": f"Unexpected endpoint or method. (POST {path})"})


def _message_events(model: str) -> list[bytes]:
    """The canonical Messages stream, one SSE frame per element. The engine relays these and
    the test compares the collected relay against the same builder, byte for byte."""
    events = [
        ("message_start", {"type": "message_start", "message": {
            "id": "msg_apx", "type": "message", "role": "assistant", "model": model,
            "content": [], "usage": dict(_USAGE_START)}}),
        ("content_block_start", {"type": "content_block_start", "index": 0,
                                 "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "text_delta", "text": "hello"}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta",
                           "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                           "usage": dict(_USAGE_DELTA)}),
        ("message_stop", {"type": "message_stop"}),
    ]
    return [f"event: {name}\ndata: {json.dumps(obj, separators=(',', ':'))}\n\n".encode()
            for name, obj in events]


def _split_usage_events(model: str) -> list[bytes]:
    """A Messages stream whose cache counters appear in ``message_start`` only (#198).

    Spec shape, verified against the live oMLX capture: the delta repeats ``input_tokens``
    without the cache fields, so last-frame-wins loses both the cached count and the
    cache-write fold. Frames are relayed separately, as TCP delivers them.
    """
    return [
        _frame("message_start", _SPEC_START, model=model),
        _sse("content_block_start", {"type": "content_block_start", "index": 0,
                                     "content_block": {"type": "text", "text": ""}}),
        _sse("content_block_delta", {"type": "content_block_delta", "index": 0,
                                     "delta": {"type": "text_delta", "text": "hello"}}),
        _sse("content_block_stop", {"type": "content_block_stop", "index": 0}),
        _frame("message_delta", _SPEC_DELTA),
        _sse("message_stop", {"type": "message_stop"}),
    ]


def _sse(event: str, obj: dict) -> bytes:
    return f"event: {event}\ndata: {json.dumps(obj, separators=(',', ':'))}\n\n".encode()


def _ping_events(model: str) -> list[bytes]:
    """The canonical stream decorated the way real Messages engines decorate it: a leading
    ``ping`` event, a mid-stream ``ping``, and a bare SSE comment heartbeat (§6: all relay
    unchanged — comments are no-ops to Anthropic SDKs, not events)."""
    ev = _message_events(model)
    ping = _sse("ping", {"type": "ping"})
    return [ping, *ev[:3], b": heartbeat\n\n", *ev[3:5], ping, *ev[5:]]


def _tool_use_events(model: str) -> list[bytes]:
    """A tool_use block whose ``input_json_delta`` fragments relay exactly as sent — the
    router never parses or merges partial JSON (pass-through, §2)."""
    return [
        _sse("message_start", {"type": "message_start", "message": {
            "id": "msg_apx", "type": "message", "role": "assistant", "model": model,
            "content": [], "usage": dict(_USAGE_START)}}),
        _sse("content_block_start", {"type": "content_block_start", "index": 0,
                                     "content_block": {"type": "tool_use", "id": "toolu_apx",
                                                       "name": "web_search", "input": {}}}),
        _sse("content_block_delta", {"type": "content_block_delta", "index": 0,
                                     "delta": {"type": "input_json_delta",
                                               "partial_json": "{\"query\":"}}),
        _sse("content_block_delta", {"type": "content_block_delta", "index": 0,
                                     "delta": {"type": "input_json_delta",
                                               "partial_json": "\"hi\"}"}}),
        _sse("content_block_stop", {"type": "content_block_stop", "index": 0}),
        _sse("message_delta", {"type": "message_delta",
                               "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                               "usage": dict(_USAGE_DELTA)}),
        _sse("message_stop", {"type": "message_stop"}),
    ]


def _error_event_events(model: str) -> list[bytes]:
    """The engine reports failure *inside* the stream with its own ``error`` event and
    closes: relay verbatim, synthesize nothing (§6)."""
    return [*_message_events(model)[:3], _sse("error", {"type": "error", "error": {
        "type": "overloaded_error", "message": "engine melted mid-generation"}})]


async def _die_mid_events(model: str):
    """Send one frame, then blow up mid-generator: uvicorn abandons the response and the
    relay's httpx read raises. The Anthropic wire ends the stream with no synthetic frame."""
    yield _message_events(model)[0]
    raise RuntimeError("engine died mid-stream")


async def _gapped_events(model: str, gap_s: float):
    await asyncio.sleep(gap_s)  # upstream silence past the keepalive interval
    for frame in _message_events(model):
        yield frame


def _message_json(model: str) -> dict:
    return {"id": "msg_apx", "type": "message", "role": "assistant", "model": model,
            "content": [{"type": "text", "text": "hello"}],
            "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 11, "cache_read_input_tokens": 3, "output_tokens": 7}}


def _chat_json(model: str) -> dict:
    return {"id": "chatcmpl_apx", "object": "chat.completion", "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2,
                      "prompt_tokens_details": {"cached_tokens": 1}}}


class _Engine:
    """Mock engine serving Anthropic on /v1/messages; optionally OpenAI chat too.

    Counts route hits and peak in-flight messages, records the exact JSON bodies and request
    headers the router forwarded (credential drops and injections are assertable), can demand
    a specific ``x-api-key`` — standing in for LM Studio-style keyed engines — and in ``echo``
    mode answers by handing the received body straight back, proving the envelope arrived
    field-for-field (#163 Phase 4, docs/anthropic.md §2). ``count`` serves a native
    ``/v1/messages/count_tokens`` route (llama.cpp/vLLM shape, Phase 5); without it the mock
    answers FastAPI's own 404, standing in for Ollama 0.14. ``usage_extra`` merges extra
    fields into the non-stream usage object — the §8 mapping test vehicle. ``count_error_body``
    mounts the count path and answers it as LM Studio's shim does — 200 with a top-level ``error``
    object (#231); ``messages_error_body`` puts the same shape on the generation route, where
    pass-through (§7) must relay it untouched and the router must not read it as a gap."""

    def __init__(self, *, chat: bool = False, fail_messages: bool = False,
                 sleep_s: float = 0.0, require_x_api_key: str | None = None,
                 echo: bool = False, count: bool = False, count_reported: int = 123,
                 count_error_body: bool = False, messages_error_body: bool = False,
                 usage_extra: dict | None = None) -> None:
        self.chat = chat
        self.fail_messages = fail_messages
        self.sleep_s = sleep_s
        self.require_x_api_key = require_x_api_key
        self.echo = echo
        self.count = count
        self.count_reported = count_reported
        # #231: LM Studio's Anthropic shim mounts the count path but answers it with HTTP 200 and an
        # error object — a route the engine does not have, wearing a success status. The two flags
        # carry that shape on each route: on the count route the router treats it as a missing route,
        # on the generation route it must ride through byte-for-byte (§7).
        self.count_error_body = count_error_body
        self.messages_error_body = messages_error_body
        self.usage_extra = usage_extra
        self.bodies: list[dict] = []
        self.count_bodies: list[dict] = []  # what the count route received, kept apart
        self.raw_bodies: list[bytes] = []  # exact bytes the router put on the wire
        self.headers_seen: list[dict[str, str]] = []
        self.stream_states: dict[str, str] = {}  # test_id -> completed/cancelled (disconnect acceptance)
        self.hits: dict[str, int] = {}
        self.inflight = 0
        self.peak_inflight = 0
        self.app = self._build()

    def hit(self, method: str, path: str) -> int:
        return self.hits.get(f"{method} {path}", 0)

    def _build(self) -> FastAPI:
        app = FastAPI(openapi_url=None)

        @app.middleware("http")
        async def _count(request: Request, call_next):  # type: ignore[no-untyped-def]
            key = f"{request.method} {request.url.path}"
            self.hits[key] = self.hits.get(key, 0) + 1
            return await call_next(request)

        @app.post("/v1/messages")
        async def _messages(request: Request) -> Response:
            raw = await request.body()
            self.raw_bodies.append(raw)
            body = json.loads(raw)
            self.bodies.append(body)
            self.headers_seen.append(dict(request.headers))
            if self.require_x_api_key and request.headers.get("x-api-key") != self.require_x_api_key:
                return JSONResponse(status_code=401, content={
                    "type": "error",
                    "error": {"type": "authentication_error", "message": "bad or missing x-api-key"}})
            self.inflight += 1
            self.peak_inflight = max(self.peak_inflight, self.inflight)
            try:
                if self.sleep_s:
                    await asyncio.sleep(self.sleep_s)
                if self.fail_messages:
                    return JSONResponse(status_code=500, content={
                        "type": "error", "error": {"type": "api_error", "message": "mock failure"}})
                if self.messages_error_body:  # #231: a lied-200 on the *generation* route — §7 relay
                    return _error_body_json("/v1/messages")
                if body.get("stream"):
                    return StreamingResponse(self._stream_for(body),
                                             media_type="text/event-stream")
                if self.echo:
                    return JSONResponse({"type": "message", "id": "msg_apx_echo",
                                         "role": "assistant", "model": body["model"],
                                         "content": [{"type": "text", "text": "echoed"}],
                                         "stop_reason": "end_turn", "echo": body})
                content = _message_json(body["model"])
                if self.usage_extra:
                    content["usage"] = {**content["usage"], **self.usage_extra}
                return JSONResponse(content)
            finally:
                self.inflight -= 1

        if self.count or self.count_error_body:  # llama.cpp / vLLM-style native token counting route
            @app.post("/v1/messages/count_tokens")
            async def _count_tokens(request: Request) -> Response:
                body = json.loads(await request.body())
                self.count_bodies.append(body)
                if self.count_error_body:  # #231: LM Studio's shim — the path exists, the route does not
                    return _error_body_json(_COUNT_TOKENS)
                return JSONResponse({"input_tokens": self.count_reported})

        if self.chat:
            @app.post("/v1/chat/completions")
            async def _chat(request: Request) -> Response:
                body = await request.json()
                self.bodies.append(body)
                return JSONResponse(_chat_json(body["model"]))

        return app

    def _stream_for(self, body: dict):
        """Per-request stream flavor via forwarded ``mock_kind`` — the fields ride through
        the proxy untouched (a live demonstration of §2 forward-unparsed), and the engine
        picks the flavor. ``canonical`` is the #192-era default."""
        kind = body.get("mock_kind", "canonical")
        model = body["model"]
        if kind == "canonical":
            return _message_events(model)
        if kind == "ping":
            return _ping_events(model)
        if kind == "tool_use":
            return _tool_use_events(model)
        if kind == "error_event":
            return _error_event_events(model)
        if kind == "die_mid":
            return _die_mid_events(model)
        if kind == "gap":
            return _gapped_events(model, float(body.get("mock_gap", 2.5)))
        if kind == "split_usage":  # #198: cache counters only in message_start
            return _split_usage_events(model)
        if kind == "slow":
            return self._slow_events(model, body.get("test_id"))
        raise ValueError(f"unknown mock_kind {kind!r}")

    async def _slow_events(self, model: str, tid: str | None):
        """Slow stream for disconnect acceptance: records whether it ran to completion or
        was cancelled when the router aborted the request."""
        frames = _message_events(model)
        yield frames[0]
        try:
            for frame in frames[1:]:
                await asyncio.sleep(0.5)
                yield frame
            if tid is not None:
                self.stream_states[tid] = "completed"
        except asyncio.CancelledError:
            if tid is not None:
                self.stream_states[tid] = "cancelled"
            raise


# --------------------------------------------------------------------------- harness plumbing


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


async def _shutdown(*pairs) -> None:  # type: ignore[no-untyped-def]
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


async def _seed_server(owner_id: int, port: int, *, name: str, protocols: list[str],
                       models: list[str], max_concurrent: int = 4,
                       single_model: bool = False,
                       engine_key: str | None = None) -> int:
    """Direct-mode server whose ``protocols_json`` says which wires it speaks, with seeded ready
    model rows and no discovery run. The column is written directly because that is now the only
    way a value gets there: discovery's probe battery is the sole writer (#239), and a test engine
    that really mounts /v1/messages would be claimed by the battery exactly as this seeds it.
    ``engine_key`` stores an encrypted engine credential exactly as the admin form does (#163
    Phase 2); ``single_model`` arms the warm gate for the server."""
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{port}", max_concurrent=max_concurrent,
            protocols_json=json.dumps(protocols),
            single_model_mode=single_model,
            engine_api_key_enc=(encrypt_engine_key(engine_key)
                                if engine_key else None),
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        sid = server.id
        for mid in models:
            session.add(ServerModel(server_id=sid, model_id=mid))
        await session.commit()
    return sid


async def _seed_principal(owner_id: int, name: str) -> tuple[KeyPrincipal, str]:
    """Returns ``(principal, raw)`` — the raw key drives the mounted routes end-to-end (#163)."""
    factory = get_session_factory()
    async with factory() as session:
        raw = generate_client_key()
        key = ClientKey(user_id=owner_id, name=name, key_hash=hash_token(raw),
                        key_prefix="sk-lr-apx", priority=KeyPriority.medium)
        session.add(key)
        await session.commit()
        await session.refresh(key)
        assert key.id is not None
        return KeyPrincipal(key_id=key.id, user_id=owner_id, priority=KeyPriority.medium,
                            privacy_mode=False, is_admin=False, client_ip="127.0.0.1"), raw


def _http_request(path: str, body: dict) -> Request:
    """Synthetic POST request shaped exactly as the Starlette route would deliver it."""
    payload = json.dumps(body).encode()
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": path, "raw_path": path.encode(), "root_path": "",
        "headers": [(b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode()),
                    (b"host", b"127.0.0.1:8000")],
        "query_string": b"", "server": ("127.0.0.1", 8000), "client": ("127.0.0.1", 43210),
    }

    delivered = False

    async def receive() -> dict:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": payload, "more_body": False}
        # This synthetic client never disconnects — cancel_queued_on_disconnect (#169) would
        # otherwise 499 the queued request the moment the admission loop polls for one.
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


async def _dispatch(principal: KeyPrincipal, path: str, body: dict) -> Response:
    factory = get_session_factory()
    async with factory() as session:
        return await _handle(_http_request(path, body), principal, session, path)


async def _collect(resp: StreamingResponse) -> bytes:
    return b"".join([chunk async for chunk in resp.body_iterator])


async def _rows(model: str) -> list[RequestLog]:
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        return list((await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model).order_by(RequestLog.id)
        )).all())


_MESSAGES_BODY = {"model": None, "max_tokens": 32, "messages": [{"role": "user", "content": "hi"}]}


def _body(model: str, **extra) -> dict:  # type: ignore[no-untyped-def]
    return {**_MESSAGES_BODY, "model": model, **extra}


# --------------------------------------------------------------------------- scenarios


async def _run_passthrough() -> None:
    port = _free_port()
    engine = _Engine()
    server, task = await _start(engine.app, port)
    try:
        admin = await _admin_id()
        sid = await _seed_server(admin, port, name="apx-direct", protocols=[ANTHROPIC],
                                 models=["apx-passthrough"])
        principal, _raw = await _seed_principal(admin, "apx-key-direct")
        body = _body("apx-passthrough")
        resp = await _dispatch(principal, "/v1/messages", body)
        assert resp.status_code == 200
        assert json.loads(resp.body) == _message_json("apx-passthrough")
        # Body pass-through: the engine received the client's JSON exactly as sent.
        assert engine.hit("POST", "/v1/messages") == 1
        assert engine.bodies[0] == body
        rows = await _rows("apx-passthrough")
        assert len(rows) == 1
        row = rows[0]
        assert row.status == 200 and row.server_id == sid and row.error_class is None
        assert row.model_requested == "apx-passthrough" == row.model_resolved
        assert row.streamed is False
        # Anthropic usage spellings land in the router's canonical columns (#159 plumbing,
        # which already understood input/output/cache_read before any Messages route existed).
        assert (row.prompt_tokens, row.completion_tokens, row.cached_tokens) == (11, 7, 3)
    finally:
        await _shutdown((server, task))


async def _run_stream() -> None:
    port = _free_port()
    engine = _Engine()
    server, task = await _start(engine.app, port)
    try:
        admin = await _admin_id()
        sid = await _seed_server(admin, port, name="apx-stream", protocols=[ANTHROPIC],
                                 models=["apx-stream"])
        principal, _raw = await _seed_principal(admin, "apx-key-stream")
        resp = await _dispatch(principal, "/v1/messages", _body("apx-stream", stream=True))
        assert isinstance(resp, StreamingResponse)
        assert resp.status_code == 200
        # Byte-identical relay: #159 injection never touches this wire (Anthropic streams
        # carry usage in their own events) and nothing is stripped from it.
        assert await _collect(resp) == b"".join(_message_events("apx-stream"))
        rows = await _rows("apx-stream")
        assert len(rows) == 1
        row = rows[0]
        assert row.status == 200 and row.server_id == sid and row.streamed is True
        # message_start's nested usage (prompt + cached) and message_delta's final
        # output_tokens total — the gap commit 3's anthropic scanner closes.
        assert (row.prompt_tokens, row.completion_tokens, row.cached_tokens) == (11, 7, 3)
    finally:
        await _shutdown((server, task))


async def _run_protocol_filter() -> None:
    port_a, port_b = _free_port(), _free_port()
    engine_a = _Engine()               # anthropic-pinned: no OpenAI chat route at all
    engine_b = _Engine(chat=True)     # default protocols (openai floor), messages route too
    a_server, a_task = await _start(engine_a.app, port_a)
    b_server, b_task = await _start(engine_b.app, port_b)
    try:
        admin = await _admin_id()
        sid_a = await _seed_server(admin, port_a, name="apx-filter-a", protocols=[ANTHROPIC],
                                   models=["apx-pair", "apx-solo-anth"])
        sid_b = await _seed_server(admin, port_b, name="apx-filter-b", protocols=[OPENAI],
                                   models=["apx-pair", "apx-solo-open"])
        principal, _raw = await _seed_principal(admin, "apx-key-filter")

        # (a) Messages request → only the anthropic-pinned server is even a candidate.
        resp = await _dispatch(principal, "/v1/messages", _body("apx-pair"))
        assert resp.status_code == 200

        # (b) Chat request for the same model → the OpenAI-pinned server answers, with the
        # shipped OpenAI semantics (usage object incl. prompt_tokens_details.cached_tokens).
        resp = await _dispatch(principal, "/v1/chat/completions", _body("apx-pair"))
        assert resp.status_code == 200
        assert json.loads(resp.body) == _chat_json("apx-pair")

        pair_rows = await _rows("apx-pair")
        assert len(pair_rows) == 2 and all(r.status == 200 for r in pair_rows)
        assert {r.server_id for r in pair_rows} == {sid_a, sid_b}

        # (c) Cross-protocol models have no route: 404 like a genuinely unknown model,
        # and no engine is ever called.
        for path, model in (("/v1/messages", "apx-solo-open"),
                            ("/v1/chat/completions", "apx-solo-anth"),
                            # a server-qualified pin cannot smuggle across protocols either
                            ("/v1/messages", "apx-filter-b/apx-solo-open"),
                            ("/v1/chat/completions", "apx-filter-a/apx-pair")):
            try:
                await _dispatch(principal, path, _body(model))
                raise AssertionError(f"expected 404 for {path} model={model}")
            except OpenAIAPIError as exc:
                assert exc.status == 404 and exc.code == "model_not_found", (path, exc.status)

        assert engine_a.hit("POST", "/v1/messages") == 1
        assert engine_b.hit("POST", "/v1/messages") == 0      # never crossed protocols
        assert engine_b.hit("POST", "/v1/chat/completions") == 1
        assert engine_a.hit("POST", "/v1/chat/completions") == 0
    finally:
        await _shutdown((a_server, a_task), (b_server, b_task))


async def _run_failover() -> None:
    port1, port2 = _free_port(), _free_port()
    engine1 = _Engine(fail_messages=True)  # seeded first → first candidate → fails → failover
    engine2 = _Engine()
    s1, t1 = await _start(engine1.app, port1)
    s2, t2 = await _start(engine2.app, port2)
    try:
        admin = await _admin_id()
        sid1 = await _seed_server(admin, port1, name="apx-fail-1", protocols=[ANTHROPIC],
                                  models=["apx-fail"])
        sid2 = await _seed_server(admin, port2, name="apx-fail-2", protocols=[ANTHROPIC],
                                  models=["apx-fail"])
        principal, _raw = await _seed_principal(admin, "apx-key-fail")
        resp = await _dispatch(principal, "/v1/messages", _body("apx-fail"))
        assert resp.status_code == 200
        assert json.loads(resp.body) == _message_json("apx-fail")
        assert engine1.hit("POST", "/v1/messages") == 1
        assert engine2.hit("POST", "/v1/messages") == 1
        rows = await _rows("apx-fail")
        assert len(rows) == 2
        assert (rows[0].status, rows[0].error_class, rows[0].server_id) == (500, "upstream_5xx", sid1)
        assert (rows[1].status, rows[1].error_class, rows[1].server_id) == (200, None, sid2)
        assert (rows[1].prompt_tokens, rows[1].completion_tokens) == (11, 7)
    finally:
        await _shutdown((s1, t1), (s2, t2))


async def _run_queue_slots() -> None:
    """max_concurrent=1: two concurrent Messages requests serialize on the engine — the
    slot admits one while the priority queue holds the other, and the hold is logged."""
    port = _free_port()
    engine = _Engine(sleep_s=0.35)
    server, task = await _start(engine.app, port)
    try:
        admin = await _admin_id()
        sid = await _seed_server(admin, port, name="apx-queue", protocols=[ANTHROPIC],
                                 models=["apx-queue"], max_concurrent=1)
        principal, _raw = await _seed_principal(admin, "apx-key-queue")
        r1, r2 = await asyncio.gather(
            _dispatch(principal, "/v1/messages", _body("apx-queue")),
            _dispatch(principal, "/v1/messages", _body("apx-queue")),
        )
        assert (r1.status_code, r2.status_code) == (200, 200)
        assert engine.hit("POST", "/v1/messages") == 2
        assert engine.peak_inflight == 1  # never two engine calls at once
        rows = await _rows("apx-queue")
        assert len(rows) == 2 and all(r.status == 200 and r.server_id == sid for r in rows)
        # Rows are logged at completion: the first grabbed its slot, the second waited.
        assert rows[0].queue_wait_ms is not None and rows[0].queue_wait_ms <= 50
        assert rows[1].queue_wait_ms is not None and rows[1].queue_wait_ms >= 150
    finally:
        await _shutdown((server, task))


async def _run_live_routes() -> None:
    """#163 Phase 2 end-to-end through the mounted door: both listing shapes, the credential
    drop, cross-protocol invisibility, the alias echo, and accounting on the live route;
    Phase 5 adds the live count_tokens → estimate chain (§9)."""
    engine_port, router_port = _free_port(), _free_port()
    engine = _Engine(chat=True)  # both wires physically present on one mock engine
    e_server, e_task = await _start(engine.app, engine_port)
    try:
        admin = await _admin_id()
        await _seed_server(admin, engine_port, name="apx-live-a", protocols=[ANTHROPIC],
                           models=["apx-live-anth"])
        await _seed_server(admin, engine_port, name="apx-live-b", protocols=[OPENAI],
                           models=["apx-live-open"])
        _principal, raw = await _seed_principal(admin, "apx-key-live")  # raw key drives the live routes
        factory = get_session_factory()
        async with factory() as session:  # profile alias: OpenAI-side listing only (§11 decision)
            session.add(VirtualProfile(owner_id=admin, name="apx-alias-claude",
                                       entries_json=json.dumps([{"model": "apx-live-anth"}])))
            await session.commit()
        r_server, r_task = await _start(router_app, router_port)
        try:
            base = f"http://127.0.0.1:{router_port}"
            auth = {"authorization": f"Bearer {raw}"}
            anth = {**auth, "anthropic-version": "2023-06-01", "x-api-key": "sk-lr-visible"}
            async with httpx.AsyncClient(base_url=base, timeout=20.0) as client:
                # (1) non-streaming pass-through on the mounted route
                resp = await client.post("/v1/messages", json=_body("apx-live-anth"), headers=anth)
                assert resp.status_code == 200
                assert resp.json() == _message_json("apx-live-anth")
                # Client credentials (Bearer and x-api-key alike) never reach the engine host;
                # anthropic-version rides along untouched (§3 pass-through).
                fwd = engine.headers_seen[-1]
                assert "authorization" not in fwd and "x-api-key" not in fwd
                assert fwd.get("anthropic-version") == "2023-06-01"
                # (2) streaming on the live route: byte-identical relay to a real HTTP client
                async with client.stream("POST", "/v1/messages",
                                         json=_body("apx-live-anth", stream=True),
                                         headers=anth) as sresp:
                    assert sresp.status_code == 200
                    collected = b""
                    async for chunk in sresp.aiter_bytes():
                        collected += chunk
                assert collected == b"".join(_message_events("apx-live-anth"))
                # (3) cross-protocol model: invisible candidacy → 404 through the live route;
                # from Phase 7 the 404 answers in the door's own envelope (§7).
                resp = await client.post("/v1/messages", json=_body("apx-live-open"), headers=anth)
                assert resp.status_code == 404
                body = resp.json()
                assert body["type"] == "error" and body["error"]["type"] == "not_found_error"
                # (4a) GET /v1/models in Anthropic shape — the anthropic-version header is the
                # switch; only anthropic-eligible servers contribute; no profiles.
                listing = (await client.get("/v1/models", headers=anth)).json()
                assert set(listing) == {"data", "has_more", "first_id", "last_id"}
                assert listing["has_more"] is False
                ids = {e["id"] for e in listing["data"]}
                assert ids == {"apx-live-a/apx-live-anth"}
                entry = listing["data"][0]
                assert entry["type"] == "model" and entry["display_name"] == "apx-live-anth"
                assert "created_at" in entry and "object" not in entry
                assert listing["first_id"] == listing["last_id"] == "apx-live-a/apx-live-anth"
                # (4b) the OpenAI shape is untouched — profiles included, and the same
                # eligibility rule keeps the anthropic-only server out of it.
                olisting = (await client.get("/v1/models", headers=auth)).json()
                assert olisting["object"] == "list"
                oids = {e["id"] for e in olisting["data"]}
                assert "apx-live-b/apx-live-open" in oids
                assert "apx-live-a/apx-live-anth" not in oids
                assert "admin/apx-alias-claude" in oids
                # (5) profile-alias round-trip: qualified alias → concrete copy engine-side,
                # response echoes the requested name (§5), RequestLog keeps the concrete (§10).
                resp = await client.post("/v1/messages", json=_body("admin/apx-alias-claude"),
                                         headers=anth)
                assert resp.status_code == 200
                assert resp.json()["model"] == "admin/apx-alias-claude"
                # (6) POST /v1/messages/count_tokens through the mounted door: the mock engine
                # has no count route (the §9 Ollama case) — the estimate answers on the live route.
                resp = await client.post("/v1/messages/count_tokens",
                                         json={"model": "apx-live-anth",
                                               "messages": [{"role": "user",
                                                            "content": "count this sentence"}]},
                                         headers=anth)
                assert resp.status_code == 200
                data = resp.json()
                assert data["estimated"] is True
                msgs = [{"role": "user", "content": "count this sentence"}]
                assert data["input_tokens"] == (
                    len(json.dumps(msgs, separators=(",", ":"))) + 3) // 4
        finally:
            await _shutdown((r_server, r_task))
        rows = await _rows("apx-live-anth")
        # The §9 chain on the live door: relay, stream, endpoint-missing attempt, estimate row.
        assert [r.status for r in rows] == [200, 200, 404, 200]
        assert all((r.prompt_tokens, r.completion_tokens, r.cached_tokens) == (11, 7, 3)
                   for r in rows[:2])
        est = rows[-1]
        # Router-answered: no server credited, and #617's class so no reader calls it served.
        assert est.server_id is None and est.error_class == ROUTER_ESTIMATE
        assert all(t is None for t in (est.prompt_tokens, est.completion_tokens, est.cached_tokens))
        alias_rows = await _rows("admin/apx-alias-claude")
        assert len(alias_rows) == 1 and alias_rows[0].status == 200
        assert alias_rows[0].model_resolved == "apx-live-anth"
        assert engine.hit("POST", "/v1/messages") == 3  # 1+2+alias; the 404 never touched it
        assert engine.hit("POST", "/v1/chat/completions") == 0  # nothing crossed protocols
    finally:
        await _shutdown((e_server, e_task))


async def _run_engine_credential() -> None:
    """Stored engine key + an Anthropic engine that only accepts ``x-api-key``: the wire
    adapter's credential shape is what authenticates. single_model_mode arms the warm gate, so
    the internal probe rides the same headers — broken protocol threading would surface as
    503 model_warming (the 401'd probe fails the gate), not as this 200."""
    port = _free_port()
    engine = _Engine(require_x_api_key="apx-engine-key")
    server, task = await _start(engine.app, port)
    try:
        admin = await _admin_id()
        await _seed_server(admin, port, name="apx-keyed", protocols=[ANTHROPIC],
                           models=["apx-keyed"], single_model=True, engine_key="apx-engine-key")
        principal, raw = await _seed_principal(admin, "apx-key-keyed")
        resp = await _dispatch(principal, "/v1/messages", _body("apx-keyed"))
        assert resp.status_code == 200
        assert json.loads(resp.body) == _message_json("apx-keyed")
        # warm probe + client traffic: two engine calls, both authenticated in the
        # Anthropic wire's shape (x-api-key and Bearer — one stored key, either convention).
        assert engine.hit("POST", "/v1/messages") == 2
        assert engine.headers_seen and all(
            h.get("x-api-key") == "apx-engine-key"
            and h.get("authorization") == "Bearer apx-engine-key"
            for h in engine.headers_seen)
        joined = " ".join(v for h in engine.headers_seen for v in h.values())
        assert raw not in joined  # the client's router key never traveled to the engine host
    finally:
        await _shutdown((server, task))


async def _run_stream_kinds() -> None:
    """§6 relay acceptance: ``ping`` events, a bare SSE comment heartbeat, tool-use
    ``input_json_delta`` fragments, and an engine-emitted ``error`` event all reach the
    client byte-for-byte. Usage accounting keeps reading whichever events carry it."""
    port = _free_port()
    engine = _Engine()
    server, task = await _start(engine.app, port)
    try:
        admin = await _admin_id()
        await _seed_server(admin, port, name="apx-kinds", protocols=[ANTHROPIC],
                           models=["apx-kinds"])
        principal, _raw = await _seed_principal(admin, "apx-key-kinds")
        expected = {"ping": _ping_events("apx-kinds"),
                    "tool_use": _tool_use_events("apx-kinds"),
                    "error_event": _error_event_events("apx-kinds")}
        for kind, frames in expected.items():
            resp = await _dispatch(principal, "/v1/messages",
                                   _body("apx-kinds", stream=True, mock_kind=kind))
            assert isinstance(resp, StreamingResponse)
            assert await _collect(resp) == b"".join(frames)
        rows = await _rows("apx-kinds")
        assert len(rows) == 3 and all(r.status == 200 for r in rows)
        assert all((r.prompt_tokens, r.cached_tokens) == (11, 3) for r in rows)
        # ping/tool_use streams carry message_delta (output 7); the error_event stream
        # dies after message_start — its accounting stops at that event's output_tokens.
        assert sorted(r.completion_tokens for r in rows) == [1, 7, 7]
    finally:
        await _shutdown((server, task))


async def _run_keepalive_on_messages() -> None:
    """Upstream silence past the keepalive interval injects ``: keep-alive`` comment frames
    ahead of the first engine event; strip the exact injected frames and the relay is still
    byte-identical (§6: comments, never event synthesis)."""
    port = _free_port()
    engine = _Engine()
    server, task = await _start(engine.app, port)
    try:
        admin = await _admin_id()
        await _seed_server(admin, port, name="apx-ka", protocols=[ANTHROPIC],
                           models=["apx-ka"])
        principal, _raw = await _seed_principal(admin, "apx-key-ka")
        resp = await _dispatch(principal, "/v1/messages",
                               _body("apx-ka", stream=True, mock_kind="gap", mock_gap=2.5))
        collected = await _collect(resp)
        assert collected.startswith(b": keep-alive\n\n")  # injected during the 2.5 s gap (1 s interval)
        assert collected.replace(b": keep-alive\n\n", b"") == b"".join(_message_events("apx-ka"))
        rows = await _rows("apx-ka")
        assert len(rows) == 1 and rows[0].status == 200
    finally:
        await _shutdown((server, task))


async def _run_dying_stream() -> None:
    """Engine dies mid-stream: the relayed stream ends exactly where the engine stopped,
    and the Anthropic wire synthesizes nothing (§6; §13 non-goal). The OpenAI wire's
    shipped terminal event stays intact — asserted at the adapter level."""
    port = _free_port()
    engine = _Engine()
    server, task = await _start(engine.app, port)
    try:
        admin = await _admin_id()
        await _seed_server(admin, port, name="apx-die", protocols=[ANTHROPIC],
                           models=["apx-die"])
        principal, _raw = await _seed_principal(admin, "apx-key-die")
        resp = await _dispatch(principal, "/v1/messages",
                               _body("apx-die", stream=True, mock_kind="die_mid"))
        collected = await _collect(resp)
        assert collected == _message_events("apx-die")[0]  # only what the engine managed to send
        assert b"stream_error" not in collected  # …and no OpenAI-shaped frame bolted on
    finally:
        await _shutdown((server, task))


async def _run_disconnect() -> None:
    """Client disconnect on a mounted Messages stream aborts the in-flight engine request
    — #169 cancel semantics carry over to this wire unchanged."""
    engine_port, router_port = _free_port(), _free_port()
    engine = _Engine()
    e_server, e_task = await _start(engine.app, engine_port)
    try:
        admin = await _admin_id()
        await _seed_server(admin, engine_port, name="apx-disc", protocols=[ANTHROPIC],
                           models=["apx-disc"])
        _principal, raw = await _seed_principal(admin, "apx-key-disc")
        r_server, r_task = await _start(router_app, router_port)
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                         timeout=20.0) as client:
                anth = {"authorization": f"Bearer {raw}", "anthropic-version": "2023-06-01"}
                async with client.stream("POST", "/v1/messages",
                                         json=_body("apx-disc", stream=True, mock_kind="slow",
                                                    test_id="disc-1"),
                                         headers=anth) as resp:
                    assert resp.status_code == 200
                    async for _ in resp.aiter_bytes():
                        break  # read the first frame, then hang up mid-stream
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 5.0
            while loop.time() < deadline:
                if engine.stream_states.get("disc-1") == "cancelled":
                    return
                await asyncio.sleep(0.05)
            raise AssertionError(f"engine stream not cancelled: {engine.stream_states}")
        finally:
            await _shutdown((r_server, r_task))
    finally:
        await _shutdown((e_server, e_task))


async def _run_field_passthrough() -> None:
    """§2 thin validation + forward-unparsed (#163 Phase 4): a full Anthropic envelope —
    cache_control system blocks, tool schemas + tool_choice, tool_use/tool_result history,
    a signed thinking block, metadata, stop_sequences, sampling params — reaches the engine
    field-for-field (the echo engine hands the body straight back, and the engine's recorded
    raw bytes prove byte-identical forwarding in the no-alias case), while a body missing a
    *required* field is rejected before routing: the engine never hears of it."""
    port = _free_port()
    engine = _Engine(echo=True)
    server, task = await _start(engine.app, port)
    try:
        admin = await _admin_id()
        await _seed_server(admin, port, name="apx-fields", protocols=[ANTHROPIC],
                           models=["apx-fields"])
        principal, _raw = await _seed_principal(admin, "apx-key-fields")
        envelope = {
            "model": "apx-fields",
            "max_tokens": 256,
            "system": [
                {"type": "text", "text": "be brief", "cache_control": {"type": "ephemeral"}},
                {"type": "text", "text": "plain tail"},
            ],
            "messages": [
                {"role": "user", "content": "what happened?"},
                {"role": "assistant", "content": [
                    {"type": "thinking", "thinking": "hmm...", "signature": "sig_xyz"},
                    {"type": "text", "text": "thinking out loud"},
                    {"type": "tool_use", "id": "toolu_1", "name": "web_search",
                     "input": {"query": "what happened"}}]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1",
                     "content": "it happened", "is_error": False}]},
            ],
            "tools": [{"name": "web_search", "description": "search the web",
                       "input_schema": {"type": "object",
                                        "properties": {"query": {"type": "string"}},
                                        "required": ["query"]}}],
            "tool_choice": {"type": "tool", "name": "web_search"},
            "stop_sequences": ["END", "\n\n"],
            "temperature": 0.7,
            "top_p": 0.9,
            "top_k": 5,
            "metadata": {"user_id": "u_42"},
        }
        resp = await _dispatch(principal, "/v1/messages", envelope)
        assert resp.status_code == 200
        assert json.loads(resp.body)["echo"] == envelope  # field-for-field, value-for-value
        assert engine.raw_bodies == [json.dumps(envelope).encode()]  # byte-identical, no alias
        assert engine.bodies == [envelope]

        for field in ("model", "messages", "max_tokens"):
            broken = {k: v for k, v in envelope.items() if k != field}
            try:
                await _dispatch(principal, "/v1/messages", broken)
                raise AssertionError(f"missing {field} must not reach routing")
            except OpenAIAPIError as exc:
                assert exc.status == 400 and exc.err_type == "invalid_request_error"
                assert exc.param == field, (field, exc.param)
        assert len(engine.raw_bodies) == 1  # all three broken bodies stopped at the router's door
    finally:
        await _shutdown((server, task))


async def _run_count_served() -> None:
    """§9 happy path (#163 Phase 5): an engine that natively serves count_tokens (llama.cpp /
    vLLM shape) receives the body as sent — thin validation accepts it without ``max_tokens`` —
    and its numeric answer relays verbatim. The count response carries no usage object, so the
    row stays token-NULL: a count is context-budget UX, never billed data."""
    port = _free_port()
    engine = _Engine(count=True)
    server, task = await _start(engine.app, port)
    try:
        admin = await _admin_id()
        sid = await _seed_server(admin, port, name="apx-count", protocols=[ANTHROPIC],
                                 models=["apx-count-served"])
        principal, _raw = await _seed_principal(admin, "apx-key-count")
        body = {"model": "apx-count-served",
                "messages": [{"role": "user", "content": "count this sentence, please"}],
                "system": "context budget",
                "tools": [{"name": "noop", "input_schema": {"type": "object"}}]}
        resp = await _dispatch(principal, _COUNT_TOKENS, body)
        assert resp.status_code == 200
        assert json.loads(resp.body) == {"input_tokens": 123}  # the engine's answer, verbatim
        assert engine.hit("POST", "/v1/messages/count_tokens") == 1
        assert engine.count_bodies == [body]
        rows = await _rows("apx-count-served")
        assert len(rows) == 1 and rows[0].status == 200 and rows[0].server_id == sid
        assert all(t is None for t in (rows[0].prompt_tokens, rows[0].completion_tokens,
                                       rows[0].cached_tokens))
    finally:
        await _shutdown((server, task))


async def _run_count_estimate() -> None:
    """§9 fallback: the engine lacks the count route (the Ollama 0.14 case). Failover still
    tried it — then the router answers its documented heuristic, ``max(1, ceil(chars/4))`` over
    the compact JSON of system + messages + tools, marked ``estimated: true``. The RequestLog
    shows the §9 discipline end-to-end: the engine's own endpoint-missing attempt row, then a
    plain 200 estimate row crediting no server and leaving every token column NULL (#66)."""
    port = _free_port()
    engine = _Engine()  # no count route → FastAPI's own 404, a _UNSUPPORTED failover
    server, task = await _start(engine.app, port)
    try:
        admin = await _admin_id()
        await _seed_server(admin, port, name="apx-est", protocols=[ANTHROPIC],
                           models=["apx-est-count"])
        principal, _raw = await _seed_principal(admin, "apx-key-est")
        system = "answer briefly"
        messages = [{"role": "user", "content": "how long is this prompt?"}]
        tools = [{"name": "web_search", "input_schema": {"type": "object",
                                                         "properties": {"q": {"type": "string"}}}}]
        body = {"model": "apx-est-count", "messages": messages, "system": system, "tools": tools}
        resp = await _dispatch(principal, _COUNT_TOKENS, body)
        assert resp.status_code == 200
        data = json.loads(resp.body)
        assert data["estimated"] is True
        chars = sum(len(json.dumps(v, separators=(",", ":"))) for v in (system, messages, tools))
        assert data["input_tokens"] == max(1, (chars + 3) // 4)  # the documented formula, exactly
        assert engine.hit("POST", "/v1/messages/count_tokens") == 1  # tried, not skipped
        rows = await _rows("apx-est-count")
        assert [r.status for r in rows] == [404, 200]  # attempt row, then the estimate row
        assert rows[0].error_class == "unsupported_endpoint"
        est = rows[1]
        assert est.error_class == ROUTER_ESTIMATE and est.server_id is None  # #617: router-answered
        assert est.model_resolved == "apx-est-count"
        assert all(t is None for t in (est.prompt_tokens, est.completion_tokens, est.cached_tokens))
    finally:
        await _shutdown((server, task))


async def _run_count_all_candidates_known_gaps() -> None:
    """Reproduction (#252): a count request where every candidate is *already known* to lack the route.
    The first request's 404 is remembered (#233), so the second skips every candidate before dispatching
    anything and falls through to §9's estimate — which needs `resolved` and the attempt clock, and
    nothing was ever dispatched. Before the fix this raised `UnboundLocalError` and answered 500."""
    port = _free_port()
    engine = _Engine()  # no count route at all: FastAPI's own 404, so the gap is noted
    server, task = await _start(engine.app, port)
    route_gaps.clear()
    try:
        admin = await _admin_id()
        await _seed_server(admin, port, name="apx-allgap", protocols=[ANTHROPIC],
                           models=["apx-allgap-count"])
        principal, _raw = await _seed_principal(admin, "apx-key-allgap")
        body = {"model": "apx-allgap-count",
                "messages": [{"role": "user", "content": "how long is this?"}]}
        first = await _dispatch(principal, _COUNT_TOKENS, body)
        assert first.status_code == 200 and json.loads(bytes(first.body))["estimated"] is True
        second = await _dispatch(principal, _COUNT_TOKENS, body)  # every candidate skipped
        assert second.status_code == 200
        assert json.loads(bytes(second.body))["estimated"] is True
        assert engine.hit("POST", "/v1/messages/count_tokens") == 1  # the second one never went out
        rows = await _rows("apx-allgap-count")
        assert [r.status for r in rows] == [404, 200, 200]  # attempt, estimate, estimate
        assert [r.server_id for r in rows] == [rows[0].server_id, None, None]
        assert rows[1].model_requested == rows[2].model_requested == "apx-allgap-count"
        # Nothing was dispatched, so nothing resolved: the estimate credits no server and invents no id.
        assert rows[2].model_resolved is None
    finally:
        route_gaps.clear()
        await _shutdown((server, task))


async def _run_count_error_body_estimates() -> None:
    """#231: LM Studio's shim mounts ``/v1/messages/count_tokens`` and answers it with **200 and an
    error body** — the engine's way of saying it has no count route, in a shape ``_UNSUPPORTED``
    cannot see. On this route only the router stops relaying that body and answers §9's estimate:
    a client reading ``input_tokens`` for its context budget gets a number marked ``estimated``
    instead of an object with no such key. The attempt row keeps the engine's real 200 under
    ``unsupported_error_body`` (the engine lied, the router did not fail), and #233's gap memory
    means the next count is not sent there again."""
    port = _free_port()
    engine = _Engine(count_error_body=True)
    server, task = await _start(engine.app, port)
    route_gaps.clear()
    try:
        admin = await _admin_id()
        sid = await _seed_server(admin, port, name="apx-lms", protocols=[ANTHROPIC],
                                 models=["apx-lms-count"])
        principal, _raw = await _seed_principal(admin, "apx-key-lms")
        body = {"model": "apx-lms-count",
                "messages": [{"role": "user", "content": "how long is this prompt?"}]}
        resp = await _dispatch(principal, _COUNT_TOKENS, body)
        assert resp.status_code == 200
        data = json.loads(bytes(resp.body))
        assert data["estimated"] is True and data["input_tokens"] >= 1
        assert "error" not in data  # the shim's body is not relayed on this route
        assert engine.hit("POST", "/v1/messages/count_tokens") == 1  # tried, then classified as a gap
        rows = await _rows("apx-lms-count")
        assert [r.status for r in rows] == [200, 200]  # the lied-200 attempt, then the estimate
        assert rows[0].error_class == "unsupported_error_body" and rows[0].server_id == sid
        assert rows[0].status == 200  # the engine's own status is recorded, not a rewritten 404
        assert rows[0].prompt_tokens is None  # no tokens were consumed, either way
        est = rows[1]
        assert est.error_class == ROUTER_ESTIMATE and est.server_id is None
        assert est.prompt_tokens is None
        # The gap is remembered, so the second count never re-pays the lied-200 round trip.
        resp2 = await _dispatch(principal, _COUNT_TOKENS, body)
        assert resp2.status_code == 200 and json.loads(bytes(resp2.body))["estimated"] is True
        assert engine.hit("POST", "/v1/messages/count_tokens") == 1  # skipped: #233's memory
        assert len(await _rows("apx-lms-count")) == 3  # attempt, estimate, estimate
    finally:
        route_gaps.clear()
        await _shutdown((server, task))


async def _run_count_error_body_fails_over_to_a_counter() -> None:
    """#231's routing half on a two-server fleet: the lied-200 does not end the request, it walks on.
    A fleet with one Anthropic server that really counts gets an exact engine count and no estimate;
    the incapable host's attempt row is still recorded against it, at its real 200."""
    liar_port, real_port = _free_port(), _free_port()
    liar, real = _Engine(count_error_body=True), _Engine(count=True, count_reported=42)
    s1, t1 = await _start(liar.app, liar_port)
    s2, t2 = await _start(real.app, real_port)
    route_gaps.clear()
    try:
        admin = await _admin_id()
        # Created in this order: the lower id is the first candidate when nothing else ranks them,
        # so the walk really starts at the server that lies (#233's walk test uses the same rule).
        liar_id = await _seed_server(admin, liar_port, name="apx-liar", protocols=[ANTHROPIC],
                                     models=["apx-two-count"])
        real_id = await _seed_server(admin, real_port, name="apx-real", protocols=[ANTHROPIC],
                                     models=["apx-two-count"])
        principal, _raw = await _seed_principal(admin, "apx-key-two")
        body = {"model": "apx-two-count", "messages": [{"role": "user", "content": "count this"}]}
        resp = await _dispatch(principal, _COUNT_TOKENS, body)
        assert resp.status_code == 200
        assert json.loads(bytes(resp.body)) == {"input_tokens": 42}  # exact, from the server that has it
        assert "estimated" not in json.loads(bytes(resp.body))
        assert liar.hit("POST", "/v1/messages/count_tokens") == 1
        assert real.hit("POST", "/v1/messages/count_tokens") == 1
        rows = await _rows("apx-two-count")
        assert [(r.status, r.error_class, r.server_id) for r in rows] == [
            (200, "unsupported_error_body", liar_id),
            (200, None, real_id),
        ]
        # A gap costs no fault attempt, so the second count goes straight to the capable host.
        resp2 = await _dispatch(principal, _COUNT_TOKENS, body)
        assert json.loads(bytes(resp2.body)) == {"input_tokens": 42}
        assert liar.hit("POST", "/v1/messages/count_tokens") == 1
    finally:
        route_gaps.clear()
        await _shutdown((s1, t1), (s2, t2))


async def _run_error_body_relayed_on_generation_route() -> None:
    """Pass-through purity is kept everywhere else (#231's bound): the same 200-with-error-body shape
    on ``/v1/messages`` is an engine answer like any other — it rides to the client byte-for-byte, and
    the router records a plain 200 success row. Only the count route reads the shape."""
    port = _free_port()
    engine = _Engine(messages_error_body=True)
    server, task = await _start(engine.app, port)
    try:
        admin = await _admin_id()
        sid = await _seed_server(admin, port, name="apx-pure", protocols=[ANTHROPIC],
                                 models=["apx-pure-msg"])
        principal, _raw = await _seed_principal(admin, "apx-key-pure")
        resp = await _dispatch(principal, "/v1/messages", _body("apx-pure-msg"))
        assert resp.status_code == 200
        # Byte-for-byte, with the one edit routing always makes on this door: `model` re-rendered to
        # the name the client asked (§5). No estimate, no gap class, no rewrite of the error text.
        assert json.loads(bytes(resp.body)) == {
            "error": "Unexpected endpoint or method. (POST /v1/messages)",
            "model": "apx-pure-msg"}
        rows = await _rows("apx-pure-msg")
        assert len(rows) == 1 and rows[0].status == 200 and rows[0].error_class is None
        assert rows[0].server_id == sid
    finally:
        await _shutdown((server, task))


async def _run_count_warms_via_messages() -> None:
    """§9 warm-gate detail: a count does no inference and never loads a JIT model, so on a
    single-model server the gate's 1-token probe rides the Messages generation route and the
    counted request follows. The generation route sees only the probe; the count route only
    ever sees the real request."""
    port = _free_port()
    engine = _Engine(count=True)
    server, task = await _start(engine.app, port)
    try:
        admin = await _admin_id()
        await _seed_server(admin, port, name="apx-warm", protocols=[ANTHROPIC],
                           models=["apx-warm-count"], single_model=True)
        principal, _raw = await _seed_principal(admin, "apx-key-warm")
        body = {"model": "apx-warm-count", "messages": [{"role": "user", "content": "count"}]}
        resp = await _dispatch(principal, _COUNT_TOKENS, body)
        assert resp.status_code == 200 and json.loads(resp.body) == {"input_tokens": 123}
        assert engine.bodies == [{"model": "apx-warm-count",
                                  "messages": [{"role": "user", "content": "warmup"}],
                                  "max_tokens": 1}]  # the probe, on the generation route
        assert engine.count_bodies == [body]
        assert engine.hit("POST", "/v1/messages") == 1  # probe only — the count never touched it
    finally:
        await _shutdown((server, task))


async def _run_usage_mapping() -> None:
    """§8 end-to-end: a reported ``cache_creation_input_tokens`` folds into prompt_tokens (the
    1.25x write premium bills as ordinary input — the documented approximation), cache_read →
    cached, output → completion: 11 + 4 = 15 prompt, 7 completion, 3 cached."""
    port = _free_port()
    engine = _Engine(usage_extra={"cache_creation_input_tokens": 4})
    server, task = await _start(engine.app, port)
    try:
        admin = await _admin_id()
        await _seed_server(admin, port, name="apx-cache", protocols=[ANTHROPIC],
                           models=["apx-cache-map"])
        principal, _raw = await _seed_principal(admin, "apx-key-cache")
        resp = await _dispatch(principal, "/v1/messages", _body("apx-cache-map"))
        assert resp.status_code == 200
        row = (await _rows("apx-cache-map"))[0]
        assert (row.prompt_tokens, row.completion_tokens, row.cached_tokens) == (15, 7, 3)
    finally:
        await _shutdown((server, task))


async def _run_alias_recipe() -> None:
    """§10 acceptance (#163 Phase 6): the profile-as-alias recipe end-to-end, zero new
    machinery. A profile named as a Claude-style alias resolves bare *and* qualified on the
    Messages door; the engine only ever sees the concrete pool id, the client only ever sees
    the name it asked for (§5 echo), and the RequestLog records both (#33). Protocol filtering
    reaches *inside* the pool: a member on an OpenAI-only server is invisible to Anthropic
    requests — and routes fine on OpenAI ones, where the shipped echo reports the concrete id
    instead of the alias."""
    port = _free_port()
    engine = _Engine(chat=True, count=True)  # both doors physically open on one mock engine
    server, task = await _start(engine.app, port)
    try:
        admin = await _admin_id()
        await _seed_server(admin, port, name="apx-alias-host", protocols=[ANTHROPIC],
                           models=["apx-alias-real"])
        await _seed_server(admin, port, name="apx-alias-openhost", protocols=[OPENAI],
                           models=["apx-alias-open"])
        principal, _raw = await _seed_principal(admin, "apx-key-alias")
        alias = "claude-sonnet-4-5-20250929"  # a valid profile slug: the name *is* the alias
        factory = get_session_factory()
        async with factory() as session:
            session.add(VirtualProfile(owner_id=admin, name=alias,
                                       entries_json=json.dumps([{"model": "apx-alias-real"}])))
            session.add(VirtualProfile(owner_id=admin, name="claude-haiku-split",
                                       entries_json=json.dumps([{"model": "apx-alias-open"}])))
            await session.commit()
        # (1) bare alias on the Messages door — the client-side name Claude Code would type.
        resp = await _dispatch(principal, "/v1/messages", _body(alias))
        assert resp.status_code == 200
        assert json.loads(resp.body)["model"] == alias  # §5: the wire answers the asked name
        assert engine.bodies[-1]["model"] == "apx-alias-real"  # the engine sees the concrete id
        # (2) the qualified form pins this owner's alias; the echo keeps the as-typed name.
        resp = await _dispatch(principal, "/v1/messages", _body(f"admin/{alias}"))
        assert resp.status_code == 200
        assert json.loads(resp.body)["model"] == f"admin/{alias}"
        assert engine.bodies[-1]["model"] == "apx-alias-real"
        # (3) count_tokens honors the same resolution — Claude Code budgets before generating.
        resp = await _dispatch(principal, _COUNT_TOKENS,
                               {"model": alias, "messages": [{"role": "user", "content": "budget"}]})
        assert json.loads(resp.body) == {"input_tokens": 123}  # verbatim relay, no model key
        assert engine.count_bodies[-1]["model"] == "apx-alias-real"
        # (4) protocol filtering reaches inside the pool: an alias whose only member lives on
        # an OpenAI-only server has no Anthropic-eligible candidate.
        try:
            await _dispatch(principal, "/v1/messages", _body("claude-haiku-split"))
            raise AssertionError("anthropic-ineligible pool member must not route")
        except OpenAIAPIError as exc:
            assert exc.status == 404 and exc.code == "model_not_found"
        # (5) the same alias routes fine on the OpenAI door — and there the shipped echo
        # reports the concrete id, not the alias (§5 asymmetry, §11 listing shape's twin).
        resp = await _dispatch(principal, "/v1/chat/completions",
                               {"model": "claude-haiku-split",
                                "messages": [{"role": "user", "content": "hi"}]})
        assert resp.status_code == 200
        assert json.loads(resp.body)["model"] == "apx-alias-open"
        # (6) analytics discipline (#33): the as-typed name rides `virtual_profile`, the
        # concrete pool id rides `model_resolved`, on every request shape including the count.
        rows = await _rows(alias)
        assert [r.status for r in rows] == [200, 200]  # generation + count, both as the alias
        assert all(r.virtual_profile == alias and r.model_resolved == "apx-alias-real"
                   for r in rows)
        qual = await _rows(f"admin/{alias}")
        assert len(qual) == 1 and qual[0].virtual_profile == f"admin/{alias}"
        assert qual[0].model_resolved == "apx-alias-real"
    finally:
        await _shutdown((server, task))


async def _run_error_envelopes() -> None:
    """§7 acceptance (#163 Phase 7) over real HTTP on the mounted doors: router-generated
    errors render in the envelope of the door they happened at, engine-served failures stay
    byte-verbatim pass-through, the client may authenticate Anthropic-style with `x-api-key`
    alone (the credential still never reaches the engine), and anthropic-beta rides through
    untouched beside anthropic-version. The OpenAI door beside it renders exactly as shipped."""
    port, bad_port, router_port = _free_port(), _free_port(), _free_port()
    engine = _Engine(chat=True)                   # healthy host: both doors physically open
    broken = _Engine(fail_messages=True)          # engine-served failure stand-in
    server, task = await _start(engine.app, port)
    b_server, b_task = await _start(broken.app, bad_port)
    try:
        admin = await _admin_id()
        await _seed_server(admin, port, name="apx-env-host", protocols=[ANTHROPIC],
                           models=["apx-env-model"])
        await _seed_server(admin, port, name="apx-env-open", protocols=[OPENAI],
                           models=["apx-env-open-model"])
        await _seed_server(admin, bad_port, name="apx-env-broken", protocols=[ANTHROPIC],
                           models=["apx-env-broken"])
        _principal, raw = await _seed_principal(admin, "apx-key-env")
        bearer = {"authorization": f"Bearer {raw}"}
        r_server, r_task = await _start(router_app, router_port)
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                         timeout=20.0) as client:
                # (1) unauthenticated on the Messages door: 401 in the Anthropic envelope —
                # the canonical shape has no code/param slot, the message carries the detail.
                resp = await client.post("/v1/messages", json=_body("apx-env-model"))
                assert resp.status_code == 401
                assert resp.json() == {"type": "error",
                                       "error": {"type": "authentication_error",
                                                 "message": "Missing API key"}}
                # (2) x-api-key alone authenticates a router key on this door (Claude Code
                # needs zero client-side reconfiguration); version + beta headers pass through
                # to the engine verbatim while both client credentials stay behind the drop.
                anth_style = {"x-api-key": raw, "anthropic-version": "2023-06-01",
                              "anthropic-beta": "prompt-caching-2024-07-31"}
                resp = await client.post("/v1/messages", json=_body("apx-env-model"),
                                         headers=anth_style)
                assert resp.status_code == 200
                assert resp.json() == _message_json("apx-env-model")
                fwd = engine.headers_seen[-1]
                assert "authorization" not in fwd and "x-api-key" not in fwd
                assert fwd.get("anthropic-version") == "2023-06-01"
                assert fwd.get("anthropic-beta") == "prompt-caching-2024-07-31"
                # (3) thin-validation 400 (§2) renders in the door's envelope too.
                resp = await client.post("/v1/messages", headers=bearer,
                                         json={"model": "apx-env-model",
                                               "messages": [{"role": "user", "content": "hi"}]})
                assert resp.status_code == 400
                body = resp.json()
                assert body["type"] == "error" and body["error"]["type"] == "invalid_request_error"
                # (4) the same router condition at two doors → two envelopes: unknown model
                # answers not_found_error here…
                resp = await client.post("/v1/messages", json=_body("apx-nope"), headers=bearer)
                assert resp.status_code == 404
                body = resp.json()
                assert list(body) == ["type", "error"]  # the canonical Anthropic shape…
                assert list(body["error"]) == ["type", "message"]  # …has no code/param slot
                assert body["error"]["type"] == "not_found_error"
                # …and byte-identically shipped OpenAI rendering at the OpenAI door.
                resp = await client.post("/v1/chat/completions",
                                         json={"model": "apx-nope", "messages": []}, headers=bearer)
                assert resp.status_code == 404
                body = resp.json()
                assert list(body) == ["error"] and body["error"]["code"] == "model_not_found"
                # (5) an engine-served failure bypasses the §7 table entirely: the engine's
                # own body and status relay untouched (here 500, not remapped to 529).
                resp = await client.post("/v1/messages", json=_body("apx-env-broken"), headers=bearer)
                assert resp.status_code == 500
                assert resp.json() == {"type": "error",
                                       "error": {"type": "api_error", "message": "mock failure"}}
        finally:
            await _shutdown((r_server, r_task))
    finally:
        await _shutdown((server, task), (b_server, b_task))


# --------------------------------------------------------------------------- tests


def test_anthropic_passthrough_records_usage():
    asyncio.run(_run_passthrough())


def test_anthropic_stream_relays_bytes_and_records_usage():
    asyncio.run(_run_stream())


def test_protocol_filter_routes_each_side_to_the_right_engine():
    asyncio.run(_run_protocol_filter())


def test_messages_failover_survives_an_engine_500():
    asyncio.run(_run_failover())


def test_messages_admit_through_queue_and_slots():
    asyncio.run(_run_queue_slots())


def test_wire_registry_covers_every_known_protocol():
    for p in KNOWN_PROTOCOLS:
        assert wire_for(p).protocol == p
    assert isinstance(wire_for(OPENAI), OpenAIWireAdapter)
    assert isinstance(wire_for(ANTHROPIC), AnthropicWireAdapter)
    assert set(WIRES) == set(KNOWN_PROTOCOLS)


def test_pass_through_adapters_keep_the_client_path():
    # v1 pass-through pairs forward on the client's own path — today identity for both wires.
    assert wire_for(OPENAI).upstream_path("/v1/chat/completions") == "/v1/chat/completions"
    assert wire_for(ANTHROPIC).upstream_path("/v1/messages") == "/v1/messages"


def test_anthropic_scanner_reads_both_usage_events():
    events = _message_events("m")
    assert _scan_anthropic_sse_usage(b"".join(events)) == (11, 7, 3)
    assert _scan_anthropic_sse_usage(events[0]) == (11, 1, 3)        # message_start: input side
    assert _scan_anthropic_sse_usage(events[4]) == (None, 7, None)   # message_delta: final output
    content = events[1] + events[2] + events[3] + events[5]
    assert _scan_anthropic_sse_usage(content) == (None, None, None)  # no usage there
    assert _scan_anthropic_sse_usage(b"data: not-json\n\n") == (None, None, None)
    assert _scan_anthropic_sse_usage(b"") == (None, None, None)


# --- #198: a Messages stream reports its counters twice, in different shapes ------------

# Captured live from box-anon on 2026-10-27 (`/v1/messages`, stream=true, with a
# `cache_control` breakpoint): message_start carries only the input side, and the cache
# counters arrive in message_delta *beside* a repeat of input_tokens.
_OMLX_START = {"input_tokens": 0, "output_tokens": 0}
_OMLX_DELTA = {"output_tokens": 12, "input_tokens": 0,
               "cache_creation_input_tokens": 5, "cache_read_input_tokens": 775}
# The spec-following shape the ticket is about: message_start is the ONLY copy of the cache
# counters, and message_delta repeats input_tokens without them.
_SPEC_START = {"input_tokens": 60, "cache_creation_input_tokens": 40,
               "cache_read_input_tokens": 500, "output_tokens": 1}
_SPEC_DELTA = {"output_tokens": 43, "input_tokens": 60}


def _frame(event: str, usage: dict, **message_fields) -> bytes:
    """One Messages usage frame, as an engine puts it on the wire.

    ``message_start`` nests its counters under ``message.usage``; ``message_delta`` reports a
    top-level ``usage``. ``message_fields`` add siblings (e.g. ``model``)."""
    if event == "message_start":
        payload = {"type": "message_start",
                   "message": {"id": "m", "content": [], "usage": usage, **message_fields}}
    else:
        payload = {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": usage}
    return f"event: {event}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()


def test_stream_usage_merges_across_chunks_instead_of_last_frame_winning():
    """The capture this ticket exists for (#198): each event alone proves nothing.

    Both shapes measured live. Scanning the delta frame in isolation still reports only what
    that frame carries (that is honest per-frame reading), but the per-request scanner used by
    the hot path merges counters across chunks: the cached count survives a delta that omits
    it, and the cache-write fold survives a delta that repeats input_tokens without it.
    """
    scanner = wire_for(ANTHROPIC).stream_usage_scanner()
    assert scanner(_frame("message_start", _SPEC_START)) == (100, 1, 500)   # 60 + 40 cache write
    assert scanner(_frame("message_delta", _SPEC_DELTA)) == (100, 43, 500)  # delta alone: (60,43,None)
    assert _scan_anthropic_sse_usage(_frame("message_delta", _SPEC_DELTA)) == (60, 43, None)

    omlx = wire_for(ANTHROPIC).stream_usage_scanner()
    assert omlx(_frame("message_start", _OMLX_START)) == (0, 0, None)
    assert omlx(_frame("message_delta", _OMLX_DELTA)) == (5, 12, 775)


def test_stream_merge_never_adds_two_views_of_one_counter():
    """Re-reporting a counter is the same number, not extra tokens (#198)."""
    counters: dict[str, int | None] = {}
    _merge_anthropic_usage(counters, _SPEC_START)
    _merge_anthropic_usage(counters, _SPEC_DELTA)
    _merge_anthropic_usage(counters, {"output_tokens": 43, "input_tokens": 60,
                                      "cache_read_input_tokens": 500})
    assert counters == {"input_tokens": 60, "cache_creation_input_tokens": 40,
                        "cache_read_input_tokens": 500, "output_tokens": 43}
    assert _anthropic_from_counters(counters) == (100, 43, 500)


def test_stream_merge_keeps_the_final_deltas_output_total():
    """message_start's output_tokens is an initial count; the last delta is the total."""
    scanner = wire_for(ANTHROPIC).stream_usage_scanner()
    scanner(_frame("message_start", {"input_tokens": 10, "output_tokens": 0}))
    assert scanner(_frame("message_delta", {"output_tokens": 5})) == (10, 5, None)
    assert scanner(_frame("message_delta", {"output_tokens": 12})) == (10, 12, None)


def test_stream_without_cache_fields_stays_null_not_zero():
    """#66 discipline unchanged on the merged path: an engine that never mentions cache → NULL."""
    scanner = wire_for(ANTHROPIC).stream_usage_scanner()
    scanner(_frame("message_start", _OMLX_START))
    assert scanner(_frame("message_delta", {"output_tokens": 20, "input_tokens": 57})) == (57, 20, None)
    assert _anthropic_from_counters({}) == (None, None, None)


def test_stream_usage_state_is_per_request():
    """Two concurrent streams must not read each other's counters (#198)."""
    a, b = (wire_for(ANTHROPIC).stream_usage_scanner() for _ in range(2))
    a(_frame("message_start", _SPEC_START))
    assert b(_frame("message_start", {"input_tokens": 3, "output_tokens": 1})) == (3, 1, None)
    assert b(_frame("message_delta", {"output_tokens": 2})) == (3, 2, None)
    assert a(_frame("message_delta", _SPEC_DELTA)) == (100, 43, 500)


def test_anthropic_scanner_is_stateless_by_default():
    """Without the running view a chunk reports only its own events (unit-test path)."""
    assert _scan_anthropic_sse_usage(_frame("message_delta", _SPEC_DELTA)) == (60, 43, None)
    counters: dict[str, int | None] = {}
    assert _scan_anthropic_sse_usage(_frame("message_start", _SPEC_START), counters) == (100, 1, 500)
    assert _scan_anthropic_sse_usage(_frame("message_delta", _SPEC_DELTA), counters) == (100, 43, 500)


def test_openai_wire_scanner_is_the_shipped_helper():
    chunk = (b'data: {"usage": {"prompt_tokens": 3, "completion_tokens": 2,'
             b' "prompt_tokens_details": {"cached_tokens": 1}}}\n\ndata: [DONE]\n\n')
    assert wire_for(OPENAI).scan_stream_usage(chunk) == (3, 2, 1)
    # router still re-exports the primitives for existing consumers (tests, realtime):
    assert _scan_sse_usage(chunk) == wire_for(OPENAI).scan_stream_usage(chunk)
    # The OpenAI hot path shares that stateless read: its usage object arrives complete in one
    # chunk (#159), so there is nothing to merge across chunks (#198 left this wire untouched).
    assert wire_for(OPENAI).stream_usage_scanner()(chunk) == (3, 2, 1)
    assert _usage_pair({"input_tokens": 4, "output_tokens": 2}) == (4, 2)
    assert _extract_cached_tokens({"cache_read_input_tokens": 6}) == 6


def test_messages_endpoint_declares_the_anthropic_protocol():
    ep = _ENDPOINTS["/v1/messages"]
    assert ep.protocol == ANTHROPIC
    assert ep.requires_model and ep.retry_on_missing and not ep.fanout
    # #150 stored defaults are OpenAI-shaped: they must not leak into a Messages body.
    assert ep.gen_params is False
    # §2 thin validation (Phase 4): presence-checked fields, nothing else.
    assert ep.required_fields == ("messages", "max_tokens")
    # §9 count_tokens (Phase 5): same wire, same gate, no max_tokens requirement.
    count = _ENDPOINTS[_COUNT_TOKENS]
    assert count.protocol == ANTHROPIC and count.retry_on_missing and not count.fanout
    assert count.gen_params is False
    assert count.required_fields == ("messages",)
    # every endpoint other than the two Anthropic doors stays on the OpenAI wire, unchanged.
    assert [e.protocol for e in _ENDPOINTS.values()
            if e.path not in ("/v1/messages", _COUNT_TOKENS)] == [OPENAI] * (len(_ENDPOINTS) - 2)
    # warm gate and drain affinity apply to the new paths exactly like chat.
    assert "/v1/messages" in _WARM_GATE_PATHS and _COUNT_TOKENS in _WARM_GATE_PATHS
    assert _PATH_FAMILIES["/v1/messages"] == "chat" == _PATH_FAMILIES[_COUNT_TOKENS]


def test_the_messages_route_is_mounted_for_clients():
    """#163 Phase 2 opened the door: the catch-all no longer answers /v1/messages. Auth runs
    first, so an unauthenticated POST gets 401 — not endpoint_not_supported — and from Phase 7
    that 401 speaks the door's own envelope (§7)."""
    from fastapi.testclient import TestClient

    with TestClient(router_app) as client:
        resp = client.post("/v1/messages", json=_body("mounted-model"))
    assert resp.status_code == 401
    body = resp.json()
    assert body["type"] == "error" and body["error"]["type"] == "authentication_error"
    assert body["error"]["message"] == "Missing API key"


def test_live_routes_serve_the_messages_door():
    asyncio.run(_run_live_routes())


def test_engine_key_reaches_the_engine_in_the_wires_shape():
    asyncio.run(_run_engine_credential())


def test_wire_adapters_shape_the_engine_credential():
    assert wire_for(OPENAI).engine_auth_headers("kk") == {"Authorization": "Bearer kk"}
    assert wire_for(ANTHROPIC).engine_auth_headers("kk") == {
        "x-api-key": "kk", "Authorization": "Bearer kk"}


def test_echo_rule_resolved_for_openai_requested_for_anthropic():
    assert wire_for(OPENAI).echo_model("admin/apx-alias-claude", "srv/model") == "srv/model"
    assert wire_for(ANTHROPIC).echo_model("admin/apx-alias-claude", "srv/model") == "admin/apx-alias-claude"
    assert wire_for(ANTHROPIC).echo_model(None, "srv/model") == "srv/model"  # sticky safety net


def test_build_client_injects_the_stored_key_in_the_wires_shape():
    async def _go() -> None:
        server = Server(
            owner_id=1, name="apx-creds", connect_mode=ConnectMode.direct,
            engine_url="http://127.0.0.1:1",
            engine_api_key_enc=encrypt_engine_key("apx-creds-key"),
        )
        c_openai = build_client(server)  # the default: today's shape, untouched
        c_anth = build_client(server, ANTHROPIC)
        try:
            assert c_openai.headers.get("authorization") == "Bearer apx-creds-key"
            assert c_openai.headers.get("x-api-key") is None
            assert c_anth.headers.get("x-api-key") == "apx-creds-key"
            assert c_anth.headers.get("authorization") == "Bearer apx-creds-key"
        finally:
            await c_openai.aclose()
            await c_anth.aclose()

    asyncio.run(_go())


def test_client_credentials_are_dropped_before_the_engine():
    # Both spellings of the *client* credential are engine-side dropped (#163 Phase 2);
    # engine credentials come only from build_client's protocol-aware injection.
    assert "x-api-key" in _DROP_REQUEST_HEADERS
    assert "authorization" in _DROP_REQUEST_HEADERS


def test_stream_kinds_relay_byte_identical():
    asyncio.run(_run_stream_kinds())


def test_keepalive_comments_on_messages_streams():
    asyncio.run(_run_keepalive_on_messages())


def test_dying_engine_stream_synthesizes_nothing():
    asyncio.run(_run_dying_stream())


def test_client_disconnect_cancels_the_messages_stream():
    asyncio.run(_run_disconnect())


def test_dying_stream_terminal_frame_is_per_wire():
    # The shipped OpenAI terminal error event stays exactly where it was; the Anthropic
    # wire answers None — the relay just ends (§6, #163 Phase 3).
    # The message names the *kind* of failure and not the exception's text (#613): this used to
    # assert `b"boom"` in the frame, which pinned the leak — on a tunnel that text is
    # `tunnel body failed for server 12: …`, an internal id on a caller-facing surface (#206).
    exc = RuntimeError("boom")
    frame = wire_for(OPENAI).stream_error_event(exc)
    assert frame is not None and frame.startswith(b"data: ")
    assert b"stream_error" in frame, frame
    assert b"boom" not in frame, f"the terminal frame quoted the transport: {frame}"
    assert wire_for(ANTHROPIC).stream_error_event(exc) is None


def test_full_envelope_passes_through_unparsed():
    asyncio.run(_run_field_passthrough())


def test_count_tokens_served_by_the_engine():
    asyncio.run(_run_count_served())


def test_count_tokens_estimate_fallback():
    asyncio.run(_run_count_estimate())


def test_count_tokens_estimate_when_every_candidate_is_a_known_gap():
    """#252: the second count request skips every candidate (#233's memory) and reaches §9's estimate
    without ever dispatching — that must answer the estimate, not crash on an unset attempt clock."""
    asyncio.run(_run_count_all_candidates_known_gaps())


def test_count_tokens_warms_the_model_via_messages_route():
    asyncio.run(_run_count_warms_via_messages())


def test_count_tokens_error_body_falls_back_to_the_estimate():
    """#231: LM Studio's 200-with-error-body counts as "no such route" on this route only, and the
    gap is remembered so the next count does not re-pay the round trip."""
    asyncio.run(_run_count_error_body_estimates())


def test_count_tokens_error_body_fails_over_to_a_counting_server():
    # The lied-200 walks on: a fleet with one real counter answers exactly, with no estimate.
    asyncio.run(_run_count_error_body_fails_over_to_a_counter())


def test_error_body_relays_verbatim_on_the_generation_route():
    # The bound of #231: only the count route reads the shape; §7 pass-through elsewhere is intact.
    asyncio.run(_run_error_body_relayed_on_generation_route())


def test_cache_creation_folds_into_prompt_end_to_end():
    asyncio.run(_run_usage_mapping())


def test_wire_usage_hook_maps_per_wire():
    # §8 hook (Phase 5): each wire reads its own usage spelling; #66 None discipline on both.
    anth = wire_for(ANTHROPIC)
    assert anth.usage({"usage": {"input_tokens": 10, "cache_creation_input_tokens": 5,
                                 "cache_read_input_tokens": 7, "output_tokens": 3}}) == (15, 3, 7)
    assert anth.usage({}) == (None, None, None)
    oai = wire_for(OPENAI)
    assert oai.usage({"usage": {"prompt_tokens": 10, "completion_tokens": 3,
                                "prompt_tokens_details": {"cached_tokens": 2}}}) == (10, 3, 2)
    # The shipped OpenAI-side read does not fold Anthropic's cache-write spelling — wire
    # knowledge stays per-wire.
    assert oai.usage({"usage": {"input_tokens": 10, "cache_creation_input_tokens": 5,
                                "output_tokens": 3}}) == (10, 3, None)


def test_stream_scan_folds_cache_creation():
    # The §8 fold applies to the stream scanner too: a message_start cache write counts as
    # prompt tokens in the accounting.
    frame = (b"event: message_start\ndata: " + json.dumps(
        {"type": "message_start", "message": {"usage": {"input_tokens": 11,
         "cache_creation_input_tokens": 4, "cache_read_input_tokens": 3,
         "output_tokens": 1}}}).encode() + b"\n\n")
    assert _scan_anthropic_sse_usage(frame) == (15, 1, 3)


async def _run_stream_cache_only_in_message_start() -> None:
    """The row a Claude Code-style stream used to lose (#198), end to end.

    The mock engine sends the spec shape — cache counters only in message_start, the delta
    repeating input_tokens without them — split across separate chunks, as TCP delivers them.
    """
    port = _free_port()
    engine = _Engine()
    server, task = await _start(engine.app, port)
    try:
        admin = await _admin_id()
        sid = await _seed_server(admin, port, name="apx-cache", protocols=[ANTHROPIC],
                                 models=["apx-cache"])
        principal, _raw = await _seed_principal(admin, "apx-key-cache")
        resp = await _dispatch(principal, "/v1/messages",
                               _body("apx-cache", stream=True, mock_kind="split_usage"))
        assert isinstance(resp, StreamingResponse)
        # passthrough stays byte-for-byte: the merge is a read, never a rewrite
        assert await _collect(resp) == b"".join(_split_usage_events("apx-cache"))
        rows = await _rows("apx-cache")
        assert len(rows) == 1
        row = rows[0]
        assert row.streamed is True and row.server_id == sid
        # cached is message_start's alone, and prompt keeps the cache-write fold the delta
        # would otherwise have dropped.
        assert (row.prompt_tokens, row.completion_tokens, row.cached_tokens) == (100, 43, 500)
    finally:
        await _shutdown((server, task))


def test_streamed_messages_row_keeps_the_cache_counters_from_message_start():
    asyncio.run(_run_stream_cache_only_in_message_start())


def test_profiles_act_as_claude_aliases_end_to_end():
    asyncio.run(_run_alias_recipe())


def test_error_envelopes_render_per_door():
    asyncio.run(_run_error_envelopes())


def test_anthropic_error_envelope_follows_the_status_table():
    # §7 renderer unit: one condition, two doors, two envelopes; the OpenAI rendering is
    # the untouched shipped method. 503s read as the wire's overload answer 529 with
    # Retry-After preserved; everything unmapped collapses canonically.
    exc = OpenAIAPIError(503, "Model is warming up", "model_unavailable",
                         code="model_warming", headers={"retry-after": "7"})
    oai = exc.to_response()
    assert oai.status_code == 503 and json.loads(oai.body)["error"]["code"] == "model_warming"
    anth = exc.to_anthropic_response()
    assert anth.status_code == 529
    assert json.loads(anth.body) == {"type": "error",
                                     "error": {"type": "overloaded_error",
                                               "message": "Model is warming up"}}
    assert anth.headers["retry-after"] == "7"
    cases = {400: (400, "invalid_request_error"), 401: (401, "authentication_error"),
             403: (403, "permission_error"), 404: (404, "not_found_error"),
             413: (413, "request_too_large"), 429: (429, "rate_limit_error"),
             500: (500, "api_error"), 502: (500, "api_error"),
             503: (529, "overloaded_error"), 418: (400, "invalid_request_error")}
    for status, (out_status, etype) in cases.items():
        resp = OpenAIAPIError(status, "detail", "irrelevant", code="irrelevant") \
            .to_anthropic_response()
        assert resp.status_code == out_status, status
        assert json.loads(resp.body) == {"type": "error",
                                         "error": {"type": etype, "message": "detail"}}, status


def test_the_endpoint_table_answers_which_door_an_error_happened_at():
    # §7 mechanism: raise sites stay protocol-agnostic; the mounted path decides the
    # envelope — single source of truth is _ENDPOINTS. Unmounted subpaths keep the OpenAI
    # door (and its unchanged rendering); only real Anthropic doors speak Anthropic.
    assert protocol_for_path("/v1/messages") == ANTHROPIC
    assert protocol_for_path(_COUNT_TOKENS) == ANTHROPIC
    assert protocol_for_path("/v1/chat/completions") == OPENAI
    assert protocol_for_path("/v1/messages/bogus") == OPENAI
    assert protocol_for_path("/v1/nope") == OPENAI
