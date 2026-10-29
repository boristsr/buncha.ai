"""#224: streamed `/v1/responses` rows get the token counts that are already on the wire.

The Responses door relays on the OpenAI wire (#163) and the OpenAI stream scanner looks for a
top-level `usage` object — which the Responses API never sends. Its counts arrive once, at the end,
nested inside `event["response"]["usage"]` on `response.completed`. So every streamed Responses
request recorded NULL prompt, completion and cached while the same request as JSON recorded them all,
and the client received the numbers untouched: a reading gap, not an engine gap. Measured on
2026-10-28 with the same 606-token prompt: JSON 606/602, stream NULL/NULL.

The fix is a family-scoped reader on the wire seam, sharing `_usage_pair` / `_extract_cached_tokens`
so the nested and flat spellings cannot drift apart again. Tests here cover the reader's contract
(nested read, split frame, no invented values), which scanner the seam picks for which path, and the
relay through the proxy — including that the client's bytes are unchanged.
"""
from __future__ import annotations

import asyncio
import os
import socket
import uuid

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from sqlmodel import select

from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.db import get_session_factory
from llm_router.main import app as router_app
from llm_router.models import ClientKey, ConnectMode, KeyPriority, RequestLog, Server, ShareScope, User
from llm_router.proxy.discovery import discover_server
from llm_router.proxy.protocols import ANTHROPIC, OPENAI
from llm_router.proxy.wire import RESPONSES_FAMILY, ResponsesStreamScanner, wire_for
from llm_router.routing.log_writer import flush_logs

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]

# One completed event, as LM Studio writes it: the whole response object, usage nested inside it.
_USAGE_EVENT = (
    b"event: response.completed\n"
    b'data: {"type":"response.completed","response":{"id":"resp_1","status":"completed",'
    b'"model":"mock","output":[],"usage":{"input_tokens":606,"output_tokens":1,"total_tokens":607,'
    b'"input_tokens_details":{"cached_tokens":602},"output_tokens_details":{"reasoning_tokens":0}}}}\n\n'
)
_DELTA_EVENT = b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","text":"hi"}\n\n'


# --------------------------------------------------------------------------- the reader
def test_the_nested_usage_on_the_completed_event_is_read():
    """The bug in one assertion: the counts are on the wire, and the reader now finds them there."""
    assert ResponsesStreamScanner()(_DELTA_EVENT + _USAGE_EVENT) == (606, 1, 602)


def test_a_completed_frame_split_across_chunks_is_still_read():
    """That frame carries the whole response object, so on a real engine its single line spans
    several TCP chunks. Reading it chunk-by-chunk would miss the counts in exactly the case the
    ticket measured, so the reader holds an unfinished line and finishes it on the next chunk."""
    scanner = ResponsesStreamScanner()
    first, second = _USAGE_EVENT[:80], _USAGE_EVENT[80:]
    assert scanner(_DELTA_EVENT + first) == (None, None, None)
    assert scanner(second) == (606, 1, 602)


def test_a_stream_that_never_completes_records_nothing():
    """No `response.completed`, or a failed or incomplete one, means no final counts. NULL means the
    engine did not say, and stays distinct from a fabricated 0 (#66)."""
    assert ResponsesStreamScanner()(_DELTA_EVENT) == (None, None, None)
    failed = (b'event: response.failed\ndata: {"type":"response.failed","response":{"id":"r",'
              b'"status":"failed","usage":{"input_tokens":10}}}\n\n')
    incomplete = (b'event: response.incomplete\ndata: {"type":"response.incomplete","response":'
                  b'{"id":"r","status":"incomplete","usage":{"input_tokens":10,"output_tokens":2}}}\n\n')
    assert ResponsesStreamScanner()(failed) == (None, None, None)
    assert ResponsesStreamScanner()(incomplete) == (None, None, None)


def test_a_reported_zero_is_kept_and_a_missing_field_is_not_invented():
    """`cached_tokens: 0` means "nothing was cached", which is a fact; a field the engine left out is
    not a zero. And an event that reports only some fields cannot erase what an earlier one said."""
    zero = (b'data: {"type":"response.completed","response":{"usage":{"input_tokens":5,'
            b'"output_tokens":2,"input_tokens_details":{"cached_tokens":0}}}}\n\n')
    assert ResponsesStreamScanner()(zero) == (5, 2, 0)
    partial = (b'data: {"type":"response.completed","response":{"usage":{"input_tokens":5}}}\n\n'
               b'data: {"type":"response.completed","response":{"usage":{"output_tokens":3}}}\n\n')
    assert ResponsesStreamScanner()(partial) == (5, 3, None)


def test_the_seam_picks_the_reader_by_door_and_leaves_the_other_doors_alone():
    """Regression guard for #198/#159: the Responses door gets the nested reader, the chat door keeps
    the shipped top-level scanner, and the Messages door keeps its own event-pair merge."""
    openai = wire_for(OPENAI)
    assert isinstance(openai.stream_usage_scanner("/v1/responses"), ResponsesStreamScanner)
    assert isinstance(openai.stream_usage_scanner("/v1/responses/compact"), ResponsesStreamScanner)
    assert openai.stream_usage_scanner("/v1/chat/completions") == openai.scan_stream_usage
    chat = b'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":2,' \
           b'"prompt_tokens_details":{"cached_tokens":3}}}\n\n'
    assert openai.stream_usage_scanner("/v1/chat/completions")(chat) == (5, 2, 3)
    # The Responses door's own scanner is the only thing that knows the nested shape.
    assert openai.scan_stream_usage(_USAGE_EVENT) == (None, None, None)
    assert wire_for(ANTHROPIC).stream_usage_scanner("/v1/messages")(
        b'event: message_start\ndata: {"type":"message_start","message":{"usage":'
        b'{"input_tokens":5,"cache_read_input_tokens":3,"output_tokens":0}}}\n\n'
    ) == (5, 0, 3)
    assert frozenset({"/v1/responses", "/v1/responses/compact"}) == RESPONSES_FAMILY


# --------------------------------------------------------------------------- engines
responses_app = FastAPI()
SPLIT_FRAMES = False  # set by the split-relay test: send the completed frame in two writes


@responses_app.get("/v1/models")
async def _models():
    return {"object": "list", "data": [{"id": ENGINE_MODEL[0], "object": "model", "owned_by": "mock"}]}


ENGINE_MODEL: list[str] = ["responses-mock"]


@responses_app.post("/v1/responses")
async def _responses(request: Request):
    async def frames():
        yield _DELTA_EVENT
        if SPLIT_FRAMES:
            # One SSE event written in two TCP chunks, which is what a real engine does with a
            # response object this big.
            yield _USAGE_EVENT[:80]
            yield _USAGE_EVENT[80:]
        else:
            yield _USAGE_EVENT
    return StreamingResponse(frames(), media_type="text/event-stream")


# The door that never completes: it streams deltas and ends, as a cancelled or failed response does.
no_complete_app = FastAPI()


@no_complete_app.get("/v1/models")
async def _no_complete_models():
    return {"object": "list", "data": [{"id": ENGINE_MODEL[0], "object": "model", "owned_by": "mock"}]}


@no_complete_app.post("/v1/responses")
async def _no_complete():
    async def frames():
        yield _DELTA_EVENT
        yield _DELTA_EVENT
    return StreamingResponse(frames(), media_type="text/event-stream")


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
    async with get_session_factory()() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return admin.id


async def _create_key(user_id: int) -> str:
    raw = generate_client_key()
    async with get_session_factory()() as session:
        session.add(ClientKey(
            user_id=user_id, name=f"resp-key-{uuid.uuid4().hex[:6]}", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium,
        ))
        await session.commit()
    return raw


async def _create_server(owner_id: int, engine_port: int, name: str) -> int:
    async with get_session_factory()() as session:
        server = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", share_scope=ShareScope.all,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    await discover_server(server_id)
    return server_id


async def _ask(router_port: int, key: str, model: str) -> bytes:
    """One streamed Responses request; returns the bytes the client received."""
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                 headers={"Authorization": f"Bearer {key}"}, timeout=30.0) as c:
        r = await c.post("/v1/responses", json={"model": model, "input": "hi", "stream": True})
        assert r.status_code == 200, r.text
        return r.content


async def _row(model: str) -> RequestLog:
    await flush_logs()
    async with get_session_factory()() as session:
        rows = list((await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model)
        )).all())
    assert len(rows) == 1, [(r.status, r.error_class) for r in rows]
    return rows[0]


async def _one_request(engine_app: FastAPI, tag: str):
    """Runs one streamed Responses request against `engine_app`; returns (client bytes, ledger row)."""
    port, router_port = _free_port(), _free_port()
    ENGINE_MODEL[0] = f"resp-{tag}-{uuid.uuid4().hex[:6]}"
    engine = await _start(engine_app, port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        await _create_server(admin_id, port, f"resp-{tag}-{router_port}")
        content = await _ask(router_port, key, ENGINE_MODEL[0])
        return content, await _row(ENGINE_MODEL[0])
    finally:
        await _shutdown(engine, router)


async def test_a_streamed_responses_row_gets_the_counts():
    """The measured bug: 606 prompt / 602 cached recorded as JSON, NULL as a stream, same prompt
    seconds apart. The stream now lands on the same numbers the JSON door already had."""
    content, row = await _one_request(responses_app, "counts")
    assert row.prompt_tokens == 606
    assert row.completion_tokens == 1
    assert row.cached_tokens == 602
    assert row.streamed is True
    # Passthrough stays byte-for-byte: the completed event reaches the client with its usage inside,
    # and nothing is stripped — no usage was injected on this door (#159's stripping is chat-only).
    assert content == _DELTA_EVENT + _USAGE_EVENT


async def test_a_completed_frame_split_over_the_wire_is_still_counted():
    """The chunk-splitting case end to end: the client still gets one byte-identical stream, and the
    ledger still sees the counts that arrived across two chunks."""
    global SPLIT_FRAMES
    SPLIT_FRAMES = True
    try:
        content, row = await _one_request(responses_app, "split")
    finally:
        SPLIT_FRAMES = False
    assert content == _DELTA_EVENT + _USAGE_EVENT
    assert (row.prompt_tokens, row.completion_tokens, row.cached_tokens) == (606, 1, 602)


async def test_a_stream_that_never_completes_leaves_the_columns_null():
    """Deltas with no final event mean no final counts: prompt, completion and cached stay NULL,
    exactly as before the fix, and the row is still a served stream row."""
    content, row = await _one_request(no_complete_app, "incomplete")
    assert content == _DELTA_EVENT + _DELTA_EVENT
    assert row.prompt_tokens is None
    assert row.completion_tokens is None
    assert row.cached_tokens is None
