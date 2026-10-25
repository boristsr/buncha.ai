"""Anthropic pass-through acceptance (#192 Seam B): the protocol-pluggable hot path.

The client-facing `/v1/messages` route is #163's front door; this exercises the machinery
underneath it by driving ``_handle`` directly with a synthetic request, exactly as the route
would dispatch it: protocol-filtered candidate eligibility, forwarding on the wire adapter's
engine-side path, queue/slot admission, failover, and usage accounting read from Anthropic's
own spellings (``input_tokens`` / ``output_tokens`` / ``cache_read_input_tokens``, and the
``message_start`` / ``message_delta`` events of a Messages stream). The mock engines speak
Anthropic on ``/v1/messages``; only the OpenAI-pinned one also carries a chat route, so zero
hits on the chat side of the anthropic-pinned engine proves nothing crossed protocols.

OpenAI traffic through the new filter is covered on the same pair: the OpenAI-pinned server
still answers chat requests byte-verified, and a cross-protocol model request 404s exactly
like a genuinely unknown model (no route, not "temporarily unavailable").
"""
from __future__ import annotations

import asyncio
import json
import os
import socket

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from sqlmodel import select

from llm_router.auth.keys import KeyPrincipal
from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.db import get_session_factory
from llm_router.models import ClientKey, ConnectMode, KeyPriority, RequestLog, Server, ServerModel, User
from llm_router.proxy.errors import OpenAIAPIError
from llm_router.proxy.protocols import ANTHROPIC, KNOWN_PROTOCOLS, OPENAI
from llm_router.proxy.router import (
    _ENDPOINTS,
    _PATH_FAMILIES,
    _WARM_GATE_PATHS,
    _extract_cached_tokens,
    _handle,
    _scan_sse_usage,
    _usage_pair,
)
from llm_router.proxy.wire import (
    WIRES,
    AnthropicWireAdapter,
    OpenAIWireAdapter,
    _scan_anthropic_sse_usage,
    wire_for,
)
from llm_router.routing.log_writer import flush_logs

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]

# --------------------------------------------------------------------------- mock Anthropic engine

_USAGE_START = {"input_tokens": 11, "cache_read_input_tokens": 3, "output_tokens": 1}
_USAGE_DELTA = {"output_tokens": 7}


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

    Counts route hits and peak in-flight messages, and records the exact JSON bodies the
    router forwarded, so pass-through (no injection, no rewrite surprises) is assertable."""

    def __init__(self, *, chat: bool = False, fail_messages: bool = False,
                 sleep_s: float = 0.0) -> None:
        self.chat = chat
        self.fail_messages = fail_messages
        self.sleep_s = sleep_s
        self.bodies: list[dict] = []
        self.hits: dict[str, int] = {}
        self.inflight = 0
        self.peak_inflight = 0
        self.app = self._build()

    def hit(self, method: str, path: str) -> int:
        return self.hits.get(f"{method} {path}", 0)

    def _build(self) -> FastAPI:
        app = FastAPI(openapi_version=None)

        @app.middleware("http")
        async def _count(request: Request, call_next):  # type: ignore[no-untyped-def]
            key = f"{request.method} {request.url.path}"
            self.hits[key] = self.hits.get(key, 0) + 1
            return await call_next(request)

        @app.post("/v1/messages")
        async def _messages(request: Request) -> Response:
            body = await request.json()
            self.bodies.append(body)
            self.inflight += 1
            self.peak_inflight = max(self.peak_inflight, self.inflight)
            try:
                if self.sleep_s:
                    await asyncio.sleep(self.sleep_s)
                if self.fail_messages:
                    return JSONResponse(status_code=500, content={
                        "type": "error", "error": {"type": "api_error", "message": "mock failure"}})
                if body.get("stream"):
                    return StreamingResponse(_message_events(body["model"]),
                                             media_type="text/event-stream")
                return JSONResponse(_message_json(body["model"]))
            finally:
                self.inflight -= 1

        if self.chat:
            @app.post("/v1/chat/completions")
            async def _chat(request: Request) -> Response:
                body = await request.json()
                self.bodies.append(body)
                return JSONResponse(_chat_json(body["model"]))

        return app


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
                       models: list[str], max_concurrent: int = 4) -> int:
    """Direct-mode server pinned to ``protocols`` with seeded ready model rows — no discovery,
    so the pin is exactly what the admin override would write."""
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{port}", max_concurrent=max_concurrent,
            protocols_json=json.dumps(protocols),
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        sid = server.id
        for mid in models:
            session.add(ServerModel(server_id=sid, model_id=mid))
        await session.commit()
    return sid


async def _seed_principal(owner_id: int, name: str) -> KeyPrincipal:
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
                            privacy_mode=False, is_admin=False, client_ip="127.0.0.1")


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
        principal = await _seed_principal(admin, "apx-key-direct")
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
        principal = await _seed_principal(admin, "apx-key-stream")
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
        principal = await _seed_principal(admin, "apx-key-filter")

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
        principal = await _seed_principal(admin, "apx-key-fail")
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
        principal = await _seed_principal(admin, "apx-key-queue")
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


def test_openai_wire_scanner_is_the_shipped_helper():
    chunk = (b'data: {"usage": {"prompt_tokens": 3, "completion_tokens": 2,'
             b' "prompt_tokens_details": {"cached_tokens": 1}}}\n\ndata: [DONE]\n\n')
    assert wire_for(OPENAI).scan_stream_usage(chunk) == (3, 2, 1)
    # router still re-exports the primitives for existing consumers (tests, realtime):
    assert _scan_sse_usage(chunk) == wire_for(OPENAI).scan_stream_usage(chunk)
    assert _usage_pair({"input_tokens": 4, "output_tokens": 2}) == (4, 2)
    assert _extract_cached_tokens({"cache_read_input_tokens": 6}) == 6


def test_messages_endpoint_declares_the_anthropic_protocol():
    ep = _ENDPOINTS["/v1/messages"]
    assert ep.protocol == ANTHROPIC
    assert ep.requires_model and ep.retry_on_missing and not ep.fanout
    # #150 stored defaults are OpenAI-shaped: they must not leak into a Messages body.
    assert ep.gen_params is False
    # every route mounted today stays on the OpenAI wire, unchanged.
    assert [e.protocol for e in _ENDPOINTS.values() if e.path != "/v1/messages"] == \
        [OPENAI] * (len(_ENDPOINTS) - 1)
    # warm gate and drain affinity apply to the new path exactly like chat.
    assert "/v1/messages" in _WARM_GATE_PATHS
    assert _PATH_FAMILIES["/v1/messages"] == "chat"


def test_the_messages_route_is_still_dark_for_clients():
    """#192 lands the machinery only; mounting /v1/messages for clients is #163's front door."""
    from fastapi.testclient import TestClient

    from llm_router.main import app as router_app

    with TestClient(router_app) as client:
        resp = client.post("/v1/messages", json=_body("dark-model"))
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "endpoint_not_supported"
