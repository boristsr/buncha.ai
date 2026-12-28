"""Streaming usage capture (#159): the blank prompt/completion counts in the request log.

Three layers are covered:
- the usage-shape aliases `_usage_pair` / `_extract_cached_tokens` — chat-completion
  (``prompt_tokens``/``completion_tokens``) and Responses-API (``input_tokens``/``output_tokens``,
  ``input_tokens_details.cached_tokens``) spellings of engine usage, with "not reported" staying
  None rather than becoming a fabricated 0;
- the engine-gated ``stream_options.include_usage`` injection for live-verified engines
  (lmstudio, omlx) on streams the requester did not configure: the usage event is captured for
  the log and stripped from the client-visible stream (`_strip_usage_event`), so passthrough is
  what an engine without usage reporting would have sent;
- engines outside the verified set stay untouched: no injected field upstream, and strata's own
  unasked usage chunks still reach the client (strata needs no injection and must not get the
  stripping).

The engines are mock FastAPI apps with real discovery fingerprints (see test_engine_fingerprint
for the #87 signatures): the gate is exercised through actual engine detection, not seeded
``engine_type`` rows.
"""
from __future__ import annotations

import asyncio
import json
import os

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from sqlmodel import select

import live_uvicorn
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_session_factory
from buncha_ai.main import app as router_app
from buncha_ai.models import ClientKey, ConnectMode, KeyPriority, RequestLog, Server, ShareScope, User
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.proxy.router import (
    _extract_cached_tokens,
    _sse_relayed_boundary,
    _strip_usage_event,
    _usage_pair,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]

# test_id -> the body the engine actually received (router rewrites included).
ENGINE_BODIES: dict[str, dict] = {}


# --------------------------------------------------------------------------- mock engines
def _usage_obj(shape: str) -> dict:
    if shape == "responses":
        # Responses-API spelling of the same counts (#159).
        return {"input_tokens": 5, "output_tokens": 2, "input_tokens_details": {"cached_tokens": 1}}
    # Chat-completion spelling with cached input under prompt_tokens_details (#66 shape).
    return {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7,
            "prompt_tokens_details": {"cached_tokens": 3}}


def _chat_routes(app: FastAPI, *, always_usage: bool = False) -> None:
    """Chat endpoint that records the body it received, streams content deltas, and adds a
    final usage-only event when usage was requested via stream_options — or unasked when
    ``always_usage`` (the strata behaviour). ``usage_shape`` in the body picks the spelling."""

    @app.post("/v1/chat/completions")
    async def _chat(request: Request):
        body = await request.json()
        tid = body.get("test_id", "x")
        ENGINE_BODIES[tid] = body
        shape = body.get("usage_shape", "chat")
        asked = always_usage or bool((body.get("stream_options") or {}).get("include_usage"))

        if not body.get("stream"):
            # Non-stream chat completions report usage in the JSON body on every real engine.
            return {"id": "c", "object": "chat.completion", "model": body.get("model"),
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"},
                                 "finish_reason": "stop"}],
                    "usage": _usage_obj(shape)}

        async def gen():
            yield b'data: {"choices":[{"delta":{"content":"Hello"}}]}\n\n'
            if asked:
                yield ("data: " + json.dumps({"choices": [], "usage": _usage_obj(shape)})
                       + "\n\n").encode()
            yield b"data: [DONE]\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")


uc_lm_app = FastAPI()


@uc_lm_app.get("/v1/models")
async def _lm_models(request: Request):
    return {"object": "list", "data": [{"id": f"chat-{request.url.port}", "object": "model",
                                        "owned_by": "lmstudio"}]}


@uc_lm_app.get("/api/v0/models")
async def _lm_native(request: Request):
    # The LM Studio native route: this fingerprint is what sets Server.engine_type (#87).
    return {"object": "list", "version": "0.3.9", "data": [
        {"id": f"chat-{request.url.port}", "type": "llm", "max_context": 8192,
         "capabilities": {"vision": False, "openai.compatible": True}, "state": "ready"},
    ]}


_chat_routes(uc_lm_app)

# An OpenAI-shaped engine with no native signature: not in the live-verified set.
uc_plain_app = FastAPI()


@uc_plain_app.get("/v1/models")
async def _plain_models(request: Request):
    return {"object": "list", "data": [{"id": f"chat-{request.url.port}", "object": "model",
                                        "owned_by": "mock"}]}


_chat_routes(uc_plain_app)

uc_strata_app = FastAPI()


@uc_strata_app.get("/v1/models")
async def _strata_models(request: Request):
    return {"object": "list", "data": [{"id": f"chat-{request.url.port}", "object": "model",
                                        "meta": {"n_ctx": 8192}, "status": {"value": "loaded"}}]}


@uc_strata_app.get("/health")
async def _strata_health(request: Request):
    # /health naming "strata" is the primary discriminator (#87).
    return {"status": "ok", "service": "strata", "max_context": 8192,
            "model": f"chat-{request.url.port}"}


@uc_strata_app.get("/props")
async def _strata_props(request: Request):
    # Keys differently from llama.cpp: no top-level general/model, so only /health claims it.
    return {"build_info": "Strata 0.1.45", "model_alias": f"chat-{request.url.port}",
            "total_slots": 1}


_chat_routes(uc_strata_app, always_usage=True)


# --------------------------------------------------------------------------- harness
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
        session.add(ClientKey(
            user_id=user_id, name=name, key_hash=hash_token(raw),
            key_prefix="sk-lr-uc", priority=KeyPriority.medium,
        ))
        await session.commit()
    return raw


async def _create_direct_server(owner_id: int, engine_port: int, name: str) -> int:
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


async def _probe(engine_app: FastAPI, name: str, payload: dict) -> dict:
    """One engine + router instance, one chat request (streamed unless payload says otherwise).

    Returns the client-visible stream bytes, the body the engine actually received, the logged
    RequestLog fields, and the engine_type discovery left on the server. Row fields are read
    after the router's lifespan shutdown flushes the log writer.
    """
    tid = f"uc-{name}"
    eng = rtr = None
    try:
        eng = await _start(engine_app)
        engine_port = eng.port
        model = f"chat-{engine_port}"
        rtr = await _start(router_app)
        router_port = rtr.port
        admin_id = await _admin_id()
        server_id = await _create_direct_server(admin_id, engine_port, f"uc-{name}")
        key = await _create_key(admin_id, f"uc-key-{name}")
        request = {"model": model, "messages": [{"role": "user", "content": "hi"}],
                   "stream": True, "test_id": tid, **payload}
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {key}"}, timeout=15.0,
        ) as client:
            collected = b""
            async with client.stream("POST", "/v1/chat/completions", json=request) as resp:
                assert resp.status_code == 200
                async for chunk in resp.aiter_bytes():
                    collected += chunk
        await _shutdown(rtr)
        rtr = None
        factory = get_session_factory()
        async with factory() as session:
            row = (await session.exec(
                select(RequestLog).where(RequestLog.model_requested == model)
            )).first()
            srv = (await session.exec(select(Server).where(Server.id == server_id))).first()
            assert row is not None and srv is not None
            log = {"status": row.status, "prompt": row.prompt_tokens,
                   "completion": row.completion_tokens, "cached": row.cached_tokens}
            engine_type = srv.engine_type
        return {"stream": collected, "body": ENGINE_BODIES[tid], "log": log,
                "engine_type": engine_type}
    finally:
        await _shutdown(*(p for p in (eng, rtr) if p is not None))


# --------------------------------------------------------------------------- usage-shape aliases
def test_usage_pair_covers_both_spellings():
    assert _usage_pair({"prompt_tokens": 5, "completion_tokens": 2}) == (5, 2)
    assert _usage_pair({"input_tokens": 5, "output_tokens": 2}) == (5, 2)


def test_usage_pair_chat_spellings_win_when_both_are_present():
    # omlx reports both spellings in one usage object; preferring the chat spellings keeps
    # recorded rows uniform across engines.
    both = {"prompt_tokens": 57, "completion_tokens": 16, "input_tokens": 57, "output_tokens": 16}
    assert _usage_pair(both) == (57, 16)


def test_usage_pair_unreported_stays_none_not_zero():
    assert _usage_pair({}) == (None, None)
    assert _usage_pair({"prompt_tokens": None, "completion_tokens": "12"}) == (None, None)


def test_extract_cached_tokens_reads_the_responses_api_nesting():
    assert _extract_cached_tokens({"input_tokens_details": {"cached_tokens": 4}}) == 4
    # The chat nesting still wins when both are present: unchanged #66 shape priority.
    assert _extract_cached_tokens({"prompt_tokens_details": {"cached_tokens": 6},
                                   "input_tokens_details": {"cached_tokens": 4}}) == 6


# --------------------------------------------------------------------------- frame stripping
def test_strip_usage_event_drops_a_usage_only_frame():
    assert _strip_usage_event(b'data: {"choices":[],"usage":{"total_tokens":7}}\n\n') is None


def test_strip_usage_event_keeps_content_and_done():
    chunk = (b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\n'
             b'data: {"choices":[],"usage":{"total_tokens":7}}\n\n'
             b"data: [DONE]\n\n")
    assert _strip_usage_event(chunk) == (b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\n'
                                         b"data: [DONE]\n\n")


def test_strip_usage_event_is_byte_identical_when_there_is_nothing_to_drop():
    chunk = b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\ndata: [DONE]\n\n'
    assert _strip_usage_event(chunk) == chunk
    assert _strip_usage_event(b": keep-alive\n\n") == b": keep-alive\n\n"


def test_strip_usage_event_leaves_partial_frames_alone():
    # A frame cut at a TCP boundary is relayed verbatim: never reframed, never half-dropped.
    partial = b'data: {"choices":[],"usage":{"total_to'
    assert _strip_usage_event(partial) == partial
    # Completed, the very same bytes are a droppable metadata event: the framing decides.
    assert _strip_usage_event(partial + b'ken":7}}\n\n') is None


def test_strip_usage_event_keeps_content_bearing_usage():
    # Only metadata-only events are stripped: usage riding on a chunk with choices is the
    # client's own reporting (its own stream_options) and passes through untouched.
    chunk = b'data: {"choices":[{"delta":{"content":"x"}}],"usage":{"total_tokens":1}}\n\n'
    assert _strip_usage_event(chunk) == chunk


# --------------------------------------------------------------------------- event boundary (#1154)
# The keep-alive comment may only be written where an SSE event has ended. Written inside a
# half-written `data:` line, its newline closes that line and its blank line dispatches the
# incomplete event, so the client gets invalid JSON where it expected a chunk.
def test_relayed_boundary_is_a_blank_line():
    tail, at_boundary = _sse_relayed_boundary(b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\n', b"")
    assert at_boundary is True
    assert tail == b"\n\n"


def test_relayed_boundary_is_false_mid_line():
    _, at_boundary = _sse_relayed_boundary(b'data: {"choices":[{"delta":{"tool_ca', b"")
    assert at_boundary is False


def test_relayed_boundary_spans_two_chunks():
    # The blank line can arrive as a chunk of its own: neither half is a boundary alone.
    tail, at_boundary = _sse_relayed_boundary(b"data: x\n", b"")
    assert at_boundary is False
    _, at_boundary = _sse_relayed_boundary(b"\n", tail)
    assert at_boundary is True


def test_relayed_boundary_reads_crlf():
    # llama.cpp and several proxies write CRLF, and its blank line is a boundary too.
    tail, at_boundary = _sse_relayed_boundary(b"data: x\r\n\r\n", b"")
    assert at_boundary is True
    tail, at_boundary = _sse_relayed_boundary(b"data: x\r\n", b"")
    assert at_boundary is False
    _, at_boundary = _sse_relayed_boundary(b"\r\n", tail)
    assert at_boundary is True


# --------------------------------------------------------------------------- injection end to end
def test_lmstudio_stream_usage_injected_captured_and_stripped():
    """Gate ON through a real lmstudio fingerprint; the requester asked for no usage: the
    engine receives stream_options, the usage event is captured for the log, and the client
    never sees it — the stream matches the no-injection baseline."""
    out = asyncio.run(_probe(uc_lm_app, "inj", {}))
    assert out["engine_type"] == "lmstudio"
    assert out["body"].get("stream_options") == {"include_usage": True}  # engine saw the injection
    assert b"Hello" in out["stream"] and b"[DONE]" in out["stream"]
    assert b"usage" not in out["stream"]  # the injected usage event was stripped
    assert out["log"]["status"] == 200
    assert (out["log"]["prompt"], out["log"]["completion"], out["log"]["cached"]) == (5, 2, 3)


def test_explicit_stream_options_pass_through_untouched_and_relayed():
    """A requester who configured stream_options keeps their exact dict (the router invents no
    key inside it) and still receives the usage event: suppression only follows injection."""
    sent = {"include_usage": True, "continuous": False}  # a key the router would never invent
    out = asyncio.run(_probe(uc_lm_app, "explicit", {"stream_options": sent}))
    assert out["body"]["stream_options"] == sent
    assert b"usage" in out["stream"]  # relayed to the client who asked for it
    assert (out["log"]["prompt"], out["log"]["completion"], out["log"]["cached"]) == (5, 2, 3)


def test_unverified_engine_is_untouched_and_stays_blank():
    """An OpenAI-shaped engine outside the live-verified set: no injected field it might reject,
    and its unreported counts stay honest NULLs."""
    out = asyncio.run(_probe(uc_plain_app, "plain", {}))
    assert out["engine_type"] not in ("lmstudio", "omlx")
    assert "stream_options" not in out["body"]
    assert b"usage" not in out["stream"]
    assert out["log"]["status"] == 200
    assert out["log"]["prompt"] is None and out["log"]["completion"] is None


def test_strata_keeps_its_own_unasked_usage_visible():
    """strata sits outside the gate on purpose: it emits usage unasked, so it needs no
    injection — and its usage event must NOT be stripped, it is part of the client's stream
    today. The log still captures the counts."""
    out = asyncio.run(_probe(uc_strata_app, "strata", {}))
    assert out["engine_type"] == "strata"
    assert "stream_options" not in out["body"]  # strata never gets the field
    assert b"usage" in out["stream"]  # its own usage chunk reaches the client
    assert (out["log"]["prompt"], out["log"]["completion"], out["log"]["cached"]) == (5, 2, 3)


def test_responses_shape_stream_usage_is_aliased_into_the_log():
    out = asyncio.run(_probe(uc_lm_app, "shape-stream", {"usage_shape": "responses"}))
    assert out["body"].get("stream_options") == {"include_usage": True}
    assert b"usage" not in out["stream"]  # metadata-only event stripped in either spelling
    assert (out["log"]["prompt"], out["log"]["completion"], out["log"]["cached"]) == (5, 2, 1)


def test_responses_shape_nonstream_usage_is_aliased_into_the_log():
    """Injection is stream-scoped only; the alias extraction applies to non-stream bodies too."""
    out = asyncio.run(_probe(uc_lm_app, "shape-json", {"stream": False, "usage_shape": "responses"}))
    assert "stream_options" not in out["body"]
    assert (out["log"]["prompt"], out["log"]["completion"], out["log"]["cached"]) == (5, 2, 1)
