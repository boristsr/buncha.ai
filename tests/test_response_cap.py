"""The response-side body cap (#266): an engine may not size the router's memory.

The request side has had a ceiling since §7 — `max_request_body_bytes`, plus #208's tighter one for
keyless traffic — and nothing bounded an answer. #106's pass measured what that costs: an engine
answering 48 MB cost the router +50 MB RSS, and an agent that keeps sending `res_data` frames to a
client that has stopped reading put 120 MB in the router's memory with no refusal on either side.

The cap is `max_response_body_bytes`, boot-only, the same size as the request cap so an operator who
configures nothing has one ceiling in both directions. It applies to the answers the router **buffers**
— a non-streaming request, an upstream 5xx body kept for failover, an upstream rejection, a cold-model
answer, and realtime's one buffered read — and a refusal is the router's own `502 response_too_large`
with a request-log row, never a truncated body.

The tests below are in two groups. The first pins `read_answer`, which is where the memory claim
actually lives: an engine that announces its size is refused **before a byte of its body is consumed**,
and an engine that understates it is refused once the running total passes the cap, so the router holds
at most the cap plus one chunk of an answer it has already refused. Both are asserted by counting what
the response's stream was asked for — RSS would be a flaky stand-in for the same claim.

The second group drives the real door against engines in a thread, because what an operator and a client
see is the answer, the row, and the capacity: the envelope, the `response_too_large` row attributed to
the server that produced it, the slot given back, the walk *not* asking a second server for an answer
already paid for, and the streamed answer staying untouched — the streaming doors hand chunks onward and
accumulate nothing, so a long generation is not this cap's business and must keep working.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import threading
import time
import uuid

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select

from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.config import Settings, get_settings
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    ShareScope,
    User,
)
from llm_router.proxy.body_limit import ANSWER_TOO_LARGE, answer_too_large, read_answer
from llm_router.proxy.discovery import discover_server
from llm_router.proxy.errors import OpenAIAPIError
from llm_router.routing.log_writer import flush_logs
from llm_router.routing.scheduler import scheduler_registry
from llm_router.security import hash_password
from llm_router.settings_runtime import RUNTIME_SETTINGS

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]

# The default is 64 MiB; a test that lowered nothing would have to allocate that to prove anything, so
# every integration test sets a cap in KiB. The cap is boot-only (not runtime-editable) and tests set
# the attribute directly, the same way the suite drives other boot-only values.
CAP = 4096
CHUNK = 1024 * 1024  # one engine chunk, far above the test cap
TOTAL = 32 * 1024 * 1024  # the answer an engine would like the router to hold


@contextlib.contextmanager
def _cap(limit: int):
    settings = get_settings()
    prev = settings.max_response_body_bytes
    settings.max_response_body_bytes = limit
    try:
        yield
    finally:
        settings.max_response_body_bytes = prev


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _uniq(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


# --------------------------------------------------------------------------- read_answer, unit level
async def _declared_refusal() -> tuple[bool, bool]:
    """Whether a response that announces its size is refused without its body being read.

    Returns (refused, consumed): the stream records being iterated, so a refusal that consumed nothing
    proves the `Content-Length` check rather than the running total.
    """
    consumed = False

    async def body():
        nonlocal consumed
        consumed = True
        yield b"x" * 4096

    resp = httpx.Response(200, headers={"content-length": "100000"}, content=body())
    try:
        await read_answer(resp, CAP)
        return False, consumed
    except OpenAIAPIError as exc:
        return exc.code == ANSWER_TOO_LARGE, consumed


async def _bytes_pulled_before_refusal(chunk_size: int, limit: int) -> tuple[bool, int]:
    """How much the router pulled from an engine that sends no `Content-Length` (#266).

    The engine answers a chunked body far larger than the cap. A refusal that pulled more than the cap
    plus one chunk would mean the router kept reading after it knew the answer was too big — which is
    exactly the memory this ticket is about.
    """
    pulled = 0

    async def body():
        nonlocal pulled
        for _ in range(TOTAL // chunk_size):
            pulled += chunk_size
            yield b"x" * chunk_size

    resp = httpx.Response(200, content=body())
    try:
        await read_answer(resp, limit)
        return False, pulled
    except OpenAIAPIError as exc:
        return exc.code == ANSWER_TOO_LARGE, pulled


# --------------------------------------------------------------------------- the mock engine
class _Engine:
    """One model, one behaviour, plus the counters the assertions need.

    An oversized body streams **one chunk and then waits forever**. That shape is what makes the
    router's read observable: uvicorn pulls a response generator as fast as its own transport accepts
    writes, so a generator that runs to 32 MB proves nothing about what the client read — but a
    generator that stops after one chunk only ever produces that chunk, and any answer the router gives
    must therefore come from something other than reading the body to the end. A prompt refusal is the
    proof the cap fired mid-body rather than at the end of it, and `client_closed` — the generator's
    `finally` running when uvicorn cancels it — is the proof the upstream was cut off, which over a
    tunnel is what stops an engine generating an answer nobody will read.
    """

    def __init__(self, model: str, behaviour: str) -> None:
        self.model = model
        self.behaviour = behaviour
        self.hits = 0
        self.client_closed = False
        self._never = asyncio.Event()  # never set: the body deliberately stops arriving
        self.app = FastAPI()

        @self.app.get("/v1/models")
        async def _models():  # pragma: no cover - trivial fixture route
            return {"object": "list", "data": [{"id": model, "object": "model", "owned_by": "mock"}]}

        @self.app.post("/v1/chat/completions")
        async def _chat(request: Request):
            self.hits += 1
            if behaviour == "small":
                return _completion(model)
            if behaviour == "declared":
                # A plain body: uvicorn sends `Content-Length`, so the head already says too big.
                return JSONResponse(_padded_completion(model, CAP * 4))
            if behaviour == "long-sse":
                return StreamingResponse(self._sse(model), media_type="text/event-stream")
            status = {"5xx": 500, "4xx": 400, "404": 404}[behaviour]
            return StreamingResponse(self._oversize(), status_code=status,
                                     media_type="application/json")

    async def _sse(self, model: str):
        """A generation longer than any test cap, in SSE frames, ending with [DONE]."""
        for i in range(TOTAL // CHUNK):
            yield "data: " + json.dumps({
                "id": "chunk-1", "object": "chat.completion.chunk", "model": model,
                "choices": [{"index": 0, "delta": {"content": f"{i}."}, "finish_reason": None}],
            }) + "\n\n"
        yield "data: [DONE]\n\n"

    async def _oversize(self):
        """One chunk above any cap, then a wait for a client that never reads more."""
        try:
            yield b"x" * CHUNK
            await self._never.wait()
        finally:
            self.client_closed = True

    def wait_closed(self, timeout_s: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self.client_closed:
                return True
            time.sleep(0.05)
        return False


def _completion(model: str) -> dict:
    return {
        "id": "chatcmpl-1", "object": "chat.completion", "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def _padded_completion(model: str, size: int) -> dict:
    """The same completion with a filler field big enough to cross any test cap."""
    return {**_completion(model), "filler": "y" * size}


def _start_engine(engine: _Engine, port: int) -> tuple[uvicorn.Server, threading.Thread]:
    """The engine on its own daemon-thread loop, so synchronous TestClient calls reach it: TestClient
    runs the router on its own thread, and a uvicorn mock on the test's loop would never be scheduled
    (the arrangement `tests/test_model_availability.py` uses)."""
    config = uvicorn.Config(engine.app, host="127.0.0.1", port=port, log_level="warning",
                            lifespan="on")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            return server, thread
        time.sleep(0.05)
    raise RuntimeError(f"engine on port {port} failed to start")


def _stop(server: uvicorn.Server, thread: threading.Thread) -> None:
    server.should_exit = True
    thread.join(timeout=5)


# --------------------------------------------------------------------------- seeding
async def _seed_admin_with_key() -> tuple[int, str]:
    async with get_engine().begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    async with get_session_factory()() as session:
        user = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        if user is None:
            user = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                        is_admin=True, is_active=True)
            session.add(user)
            await session.commit()
            await session.refresh(user)
        raw = generate_client_key()
        session.add(ClientKey(user_id=user.id, name=_uniq("capkey"), key_hash=hash_token(raw),
                              key_prefix="sk-lr-test", priority=KeyPriority.medium))
        await session.commit()
        return user.id, raw


async def _seed_server(owner_id: int, port: int) -> int:
    async with get_session_factory()() as session:
        srv = Server(owner_id=owner_id, name=_uniq("cap"), connect_mode=ConnectMode.direct,
                     engine_url=f"http://127.0.0.1:{port}", share_scope=ShareScope.all)
        session.add(srv)
        await session.commit()
        await session.refresh(srv)
        server_id = srv.id
    await discover_server(server_id)  # the first health check doubles as discovery (§6.6)
    return server_id


async def _rows(model: str) -> list[RequestLog]:
    await flush_logs()
    async with get_session_factory()() as session:
        return list((await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model).order_by(RequestLog.id)
        )).all())


class _Harness:
    """One engine, one or more servers advertising that engine's model, one key: the door reached for
    real. Two servers on one engine is how the failover question gets asked: an answer that reaches the
    engine twice means the walk went on, and the refusal must not."""

    def __init__(self, behaviour: str, servers: int = 1) -> None:
        self.model = _uniq("capmodel")
        self.behaviour = behaviour
        self.servers = servers
        self.engine = _Engine(self.model, behaviour)
        self._engine_pair: tuple[uvicorn.Server, threading.Thread] | None = None
        self.server_ids: list[int] = []
        self.key: str | None = None

    def __enter__(self) -> _Harness:
        port = _free_port()
        self._engine_pair = _start_engine(self.engine, port)
        admin_id, raw = asyncio.run(_seed_admin_with_key())
        self.key = raw
        self.server_ids = [asyncio.run(_seed_server(admin_id, port)) for _ in range(self.servers)]
        return self

    def __exit__(self, *exc_info) -> None:
        assert self._engine_pair is not None
        _stop(*self._engine_pair)

    def post(self, **body):
        assert self.key is not None
        payload = {"model": self.model, "messages": [{"role": "user", "content": "hi"}], **body}
        with TestClient(app, headers={"Authorization": f"Bearer {self.key}"}) as c:
            if body.get("stream"):
                with c.stream("POST", "/v1/chat/completions", json=payload) as r:
                    return httpx.Response(r.status_code, headers=dict(r.headers),
                                          content=b"".join(r.iter_bytes()))
            return c.post("/v1/chat/completions", json=payload)

    @property
    def rows(self) -> list[RequestLog]:
        return asyncio.run(_rows(self.model))

    @property
    def slots_held(self) -> int:
        """Slots these servers are still charged for: 0 once the request is over, whatever its answer
        was (#264's capacity-first rule is exactly what a refusal path has to keep)."""
        held = 0
        for server_id in self.server_ids:
            sched = scheduler_registry.peek(server_id)
            if sched is not None:
                held += sched.active
        return held


# --------------------------------------------------------------------------- the setting itself
def test_the_cap_ships_at_the_request_caps_size_and_is_boot_only():
    """The default mirrors `max_request_body_bytes` — the maintainer's decision on #266 — read from the
    field rather than from this process's settings, and it stays out of the runtime whitelist: the
    request-side cap's ceiling is a deployment decision, not a knob to turn under load."""
    fields = Settings.model_fields
    assert fields["max_response_body_bytes"].default == 64 * 1024 * 1024
    assert fields["max_response_body_bytes"].default == fields["max_request_body_bytes"].default
    assert "max_response_body_bytes" not in RUNTIME_SETTINGS


def test_the_refusal_is_a_502_naming_the_cap_and_sharing_the_error_class():
    """One name for one condition in both places it is reported: the client's `code` and the row's
    `error_class` agree, so a filter on the Requests page finds exactly the requests a client says were
    too large. 502 because the fault is the upstream's, and the message states the ceiling in the unit a
    reader reads it in (#271's formatter)."""
    exc = answer_too_large(64 * 1024 * 1024)
    assert (exc.status, exc.err_type, exc.code) == (502, "upstream_error", ANSWER_TOO_LARGE)
    assert exc.message == "Upstream answer exceeds the 64 MB limit"
    assert answer_too_large(CAP).message == f"Upstream answer exceeds the {CAP // 1024} KB limit"


# --------------------------------------------------------------------------- read_answer: the memory claim
def test_a_body_that_announces_its_size_is_refused_without_reading_it():
    refused, consumed = asyncio.run(_declared_refusal())
    assert refused and not consumed, "an engine that states Content-Length must be refused at the head"


def test_a_body_that_understates_its_size_stops_at_the_cap_plus_one_chunk():
    """The running-total half of the check — what catches a chunked answer, a header that understates,
    or an agent that sends more frames than its head announced. Stopping on the first chunk that crosses
    the cap is the whole bound: the router never holds more than the cap plus one chunk."""
    chunk = 1024
    refused, pulled = asyncio.run(_bytes_pulled_before_refusal(chunk, CAP))
    assert refused, "a chunked body over the cap must be refused"
    assert pulled <= CAP + chunk, f"read {pulled} bytes against a {CAP} byte cap"


def test_an_answer_within_the_cap_is_returned_whole():
    """The control: an ordinary answer, announced or chunked, is handed on byte-for-byte, so the cap
    cannot quietly corrupt a response it is meant to pass. Both shapes are async streams, which is what
    an `httpx.AsyncClient` hands the router."""
    async def _go() -> tuple[bytes, bytes]:
        async def one():
            yield b"12345678"

        async def two():
            yield b"1234"
            yield b"5678"

        announced = httpx.Response(200, headers={"content-length": "8"}, content=one())
        chunked = httpx.Response(200, content=two())
        return await read_answer(announced, CAP), await read_answer(chunked, CAP)

    assert asyncio.run(_go()) == (b"12345678", b"12345678")


def test_the_read_marks_the_response_as_read_for_the_callers_below_it():
    """The non-streaming branch hands the response on to `_passthrough_json`, `resp.json()` and
    `_complete_success` after reading it, all of which need the buffered body — the behaviour a plain
    `client.post()` used to leave behind. A capped read that did not do this would break every
    successful non-streaming request, so it is pinned rather than assumed."""
    async def _go() -> tuple[bytes, dict]:
        async def body():
            yield b'{"a": 1}'

        resp = httpx.Response(200, headers={"content-type": "application/json"}, content=body())
        content = await read_answer(resp, CAP)
        assert resp.content == content, "the read left the response holding the body it returned"
        return resp.content, resp.json()

    assert asyncio.run(_go()) == (b'{"a": 1}', {"a": 1})


# --------------------------------------------------------------------------- the door: buffered answers
def test_a_non_streaming_answer_over_the_cap_is_refused_and_recorded():
    """#266's headline case: a non-streaming request used to buffer whatever the engine answered. The
    client gets the router's own envelope, the row names the server and the reason, and no slot is left
    held."""
    with _cap(CAP), _Harness("declared") as h:
        r = h.post()
        assert r.status_code == 502
        err = r.json()["error"]
        assert err["code"] == ANSWER_TOO_LARGE and err["type"] == "upstream_error", err
        assert f"{CAP // 1024} KB" in err["message"], err
        assert h.engine.hits == 1
        assert [(row.status, row.error_class, row.streamed) for row in h.rows] == [
            (502, ANSWER_TOO_LARGE, False)]
        assert h.rows[0].server_id == h.server_ids[0]
        assert h.slots_held == 0, "the refusal must give the slot back"


def test_a_streamed_answer_longer_than_the_cap_is_still_served():
    """The streaming doors relay chunks as they arrive and accumulate nothing, so refusing them would
    break legitimate long generations for no memory saving. 32 MB of SSE against a 4 KiB cap still
    arrives in full."""
    with _cap(CAP), _Harness("long-sse") as h:
        r = h.post(stream=True)
        assert r.status_code == 200
        assert r.content.count(b"data: ") >= TOTAL // CHUNK, "the stream was cut short"
        assert r.content.rstrip().endswith(b"data: [DONE]")
        assert h.rows[0].error_class is None
        assert h.slots_held == 0, "the stream generator released its slot"


def test_an_oversized_upstream_rejection_is_refused_rather_than_relayed():
    """§7 relays an engine's 4xx verbatim, and a verbatim relay still has to fit in the router before it
    can be relayed. Refusing is the only honest option: the alternative is handing a caller a body the
    cap says the router may not hold, or truncating an error object the caller cannot verify."""
    with _cap(CAP), _Harness("4xx") as h:
        r = h.post()
        assert r.status_code == 502
        assert r.json()["error"]["code"] == ANSWER_TOO_LARGE
        assert h.rows[0].error_class == ANSWER_TOO_LARGE
        assert h.engine.wait_closed(), "the upstream was closed: an answer nobody reads stops being sent"
        assert h.slots_held == 0


def test_an_oversized_upstream_5xx_ends_the_walk_rather_than_failing_over():
    """Failover rescues a request from a server that could not answer it. Here the answer was already
    produced — walking on pays a second full generation for an outcome nobody can predict, and there is
    no body left to hand to `last_failure`. With two routable servers on the same engine, a walk that
    failed over would hit the engine twice; the refusal is one attempt, the router's own 502, and the
    fault attributed to the server that produced it."""
    with _cap(CAP), _Harness("5xx", servers=2) as h:
        r = h.post()
        assert r.status_code == 502
        assert r.json()["error"]["code"] == ANSWER_TOO_LARGE
        assert h.engine.hits == 1, "the walk stopped instead of asking the second server"
        assert len(h.rows) == 1 and h.rows[0].error_class == ANSWER_TOO_LARGE
        assert h.engine.wait_closed(), "the upstream was closed rather than drained"
        assert h.slots_held == 0


def test_a_no_such_route_answer_is_not_read_at_all():
    """The one branch of the walk that used to read a body it never uses (#266): an engine with no such
    route is recorded and skipped, and its answer was pulled into memory for that. The engine hangs
    after its first chunk, so an answer that arrives promptly is the proof that nothing was read — and
    the client still gets the router's capability answer rather than a refusal."""
    started = time.monotonic()
    with _cap(CAP), _Harness("404") as h:
        r = h.post()
        elapsed = time.monotonic() - started
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "endpoint_not_supported", r.text
        assert elapsed < 3, f"the gap branch waited {elapsed:.1f}s on a body it does not use"
        assert h.rows[0].error_class == "unsupported_endpoint"
        assert h.engine.wait_closed(), "the response was closed rather than drained"
        assert h.slots_held == 0


def test_an_ordinary_answer_still_passes_byte_for_byte():
    """Second control, through the door: with the cap in place the normal path is untouched — the
    engine's JSON is relayed, the row is a success, and the model is echoed as resolved."""
    with _cap(CAP), _Harness("small") as h:
        r = h.post()
        assert r.status_code == 200
        assert r.json()["choices"][0]["message"]["content"] == "hello"
        assert r.json()["model"] == h.model
        row = h.rows[0]
        assert (row.status, row.error_class, row.streamed) == (200, None, False)
        assert h.slots_held == 0
