"""#434: a non-streamed caller served from a streamed engine answer, end to end.

Ruling 23210's promise is that the caller cannot tell which happened: `stream: false` goes upstream as
`stream: true`, and the answer comes back as one JSON body. The reassembler's own rules are pinned in
`tests/test_stream_reassembly.py`; this file drives the real door against an engine in a thread and asks
the questions only the door can answer:

* what went upstream — the caller's payload with `stream` turned to `true`, and #159's usage ask on the
  families that accept it, which since this change applies to a caller who never asked to stream;
* what came back — one body, `application/json`, with the engine's text and the engine's `usage`, and the
  model re-rendered to the resolved engine id like every other answer on this door (§5);
* what the ledger says — `streamed=False`, because the caller asked for one body and got one (#159's
  reading), with the token counts the reassembled body carries rather than NULLs;
* what a failure looks like — a stream that stops mid-choice is refused as `stream_not_reassemblable`
  rather than answered with a short body and a 200, the refusal is terminal (the generation is already
  paid for), the slot goes back, and the reason is in the log and not on the caller's error (#206);
* what stays untouched — a caller who did ask to stream, an engine that ignored the ask and answered a
  body, and an engine's rejection, which §7 relays verbatim whatever its content type.

Every family default ships off (`tests/test_stream_to_upstream_flag.py` guards that), so these tests turn
the lever on the way an operator can today: the per-server override.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
import time
import uuid

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select

from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.logging_config import apply_log_level
from buncha_ai.main import app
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
from buncha_ai.proxy.reassemble import NOT_REASSEMBLABLE
from buncha_ai.routing.log_writer import flush_logs
from buncha_ai.routing.scheduler import scheduler_registry
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

# What the mock engine reports as its token counts: distinctive numbers, so a row that reads them is the
# proof the usage travelled through the reassembled body rather than being recomputed or lost.
PROMPT_TOKENS = 7
COMPLETION_TOKENS = 2
USAGE = {"prompt_tokens": PROMPT_TOKENS, "completion_tokens": COMPLETION_TOKENS,
         "total_tokens": PROMPT_TOKENS + COMPLETION_TOKENS}


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _uniq(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _frame(payload: dict | str) -> str:
    return "data: " + (payload if isinstance(payload, str) else json.dumps(payload)) + "\n\n"


def _chunk(model: str, content: str | None = None, *, finish: str | None = None,
           usage: dict | None = None, role: bool = False) -> dict:
    """One `chat.completion.chunk`, in the shape vLLM and llama.cpp send.

    A frame with `usage` and no choices is #159's usage-only event: the engine's way of paying for
    `stream_options.include_usage` after the answer is done.
    """
    choices: list[dict] = []
    if usage is None:
        delta: dict = {}
        if role:
            delta["role"] = "assistant"
        if content is not None:
            delta["content"] = content
        choices = [{"index": 0, "delta": delta, "finish_reason": finish}]
    return {
        "id": "chatcmpl-mock", "object": "chat.completion.chunk", "created": 1700000000,
        "model": model, "choices": choices,
        **({"usage": usage} if usage is not None else {}),
    }


def _completion(model: str) -> dict:
    return {
        "id": "chatcmpl-plain", "object": "chat.completion", "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "plain body"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14},
    }


def _log_lines(out: str, event: str) -> list[dict]:
    """The router's own log lines, read out of the console output.

    `structlog.testing.capture_logs()` cannot be used against the door: `get_logger` caches a bound
    logger per name and the app's lifespan re-runs `configure_logging()` on every start, so a logger
    bound before the capture still writes through the real pipeline. The console renderer's JSON lines on
    stdout are what an operator actually reads, so that is what these assertions read — `capfd` at the
    file-descriptor level, because the renderer holds the stream it was configured with.
    """
    return [json.loads(line) for line in out.splitlines() if f'"event": "{event}"' in line]


class _Engine:
    """One model, one shape of answer, and the record of what the router actually asked for.

    `bodies` is the half of this file that checks the promise rather than the plumbing: the caller sent
    `stream: false`, so the only way to see the lever work is to read what arrived.
    """

    def __init__(self, model: str, behaviour: str) -> None:
        self.model = model
        self.behaviour = behaviour
        self.hits = 0
        self.bodies: list[dict] = []
        self.app = FastAPI()

        @self.app.get("/v1/models")
        async def _models():  # pragma: no cover - trivial fixture route
            return {"object": "list", "data": [{"id": model, "object": "model", "owned_by": "mock"}]}

        @self.app.post("/v1/chat/completions")
        async def _chat(request: Request):
            self.hits += 1
            self.bodies.append(await request.json())
            if behaviour == "sse-rejection":
                # An engine that answers its own rejection as a stream: §7 relays it verbatim, and the
                # lever must not translate it into a body the caller never asked the engine to compose.
                return StreamingResponse(
                    iter([_frame({"error": {"message": "too long",
                                            "type": "invalid_request_error"}})]),
                    status_code=400, media_type="text/event-stream")
            if behaviour.startswith("sse-"):
                return StreamingResponse(self._sse(behaviour), media_type="text/event-stream")
            return _completion(model)

        @self.app.post("/v1/completions")
        async def _completions(request: Request):
            self.hits += 1
            self.bodies.append(await request.json())
            if behaviour == "sse-completions":
                return StreamingResponse(self._sse_completions(), media_type="text/event-stream")
            return {"id": "cmpl-mock", "object": "text_completion", "model": self.model,
                    "choices": [{"index": 0, "text": "hello world", "finish_reason": "stop"}],
                    "usage": USAGE}

    async def _sse(self, behaviour: str):
        yield _frame(_chunk(self.model, role=True))
        yield _frame(_chunk(self.model, "hello"))
        if behaviour == "sse-truncated":
            return  # no finish_reason, no [DONE]: the socket ended mid-choice
        yield _frame(_chunk(self.model, " world", finish="stop"))
        if behaviour == "sse-no-done":
            return  # every choice finished; the socket simply stopped, which is a complete answer
        if behaviour == "sse-garbage":
            yield "data: <<<not json>>>\n\n"
            return
        if behaviour == "sse-usage":
            yield _frame(_chunk(self.model, usage=USAGE))
        yield "data: [DONE]\n\n"

    async def _sse_completions(self):
        """The `/v1/completions` door: `text` on the choice, not `delta.content`.

        vLLM spells its streamed completions `text_completion` and llama.cpp spells them
        `text_completion.chunk`; both are the mapping this module claims for that route.
        """
        yield _frame({"id": "cmpl-mock", "object": "text_completion.chunk", "created": 1700000000,
                      "model": self.model,
                      "choices": [{"index": 0, "text": "hello", "finish_reason": ""}]})
        yield _frame({"id": "cmpl-mock", "object": "text_completion.chunk", "created": 1700000000,
                      "model": self.model,
                      "choices": [{"index": 0, "text": " world", "finish_reason": "stop"}]})
        yield _frame({"id": "cmpl-mock", "object": "text_completion", "created": 1700000000,
                      "model": self.model, "choices": [], "usage": USAGE})
        yield "data: [DONE]\n\n"


def _start_engine(engine: _Engine, port: int) -> tuple[uvicorn.Server, threading.Thread]:
    """The engine on its own daemon-thread loop, so synchronous TestClient calls reach it — the
    arrangement `tests/test_response_cap.py` uses for the same reason."""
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
        session.add(ClientKey(user_id=user.id, name=_uniq("leverkey"), key_hash=hash_token(raw),
                              key_prefix="sk-lr-test", priority=KeyPriority.medium))
        await session.commit()
        return user.id, raw


async def _seed_server(owner_id: int, port: int, *, flag: bool | None,
                       engine_type: str | None = None) -> int:
    async with get_session_factory()() as session:
        srv = Server(owner_id=owner_id, name=_uniq("lever"), connect_mode=ConnectMode.direct,
                     engine_url=f"http://127.0.0.1:{port}", share_scope=ShareScope.all,
                     stream_to_upstream=flag)
        session.add(srv)
        await session.commit()
        await session.refresh(srv)
        server_id = srv.id
    await discover_server(server_id)  # the first health check doubles as discovery (§6.6)
    if engine_type is not None:
        # Discovery classifies this mock as an unknown family; a test that asks about a named family's
        # usage-injection rule (#159) states the family here rather than pretending the probe found it.
        async with get_session_factory()() as session:
            srv = await session.get(Server, server_id)
            srv.engine_type = engine_type  # type: ignore[union-attr]
            session.add(srv)
            await session.commit()
    return server_id


async def _rows(model: str) -> list[RequestLog]:
    await flush_logs()
    async with get_session_factory()() as session:
        return list((await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model).order_by(RequestLog.id)
        )).all())


class _Harness:
    """One engine, one server on it (or two), one key, and the lever in a stated position."""

    def __init__(self, behaviour: str, *, flag: bool | None = True, servers: int = 1,
                 engine_type: str | None = None) -> None:
        self.model = _uniq("levermodel")
        self.behaviour = behaviour
        self.flag = flag
        self.servers = servers
        self.engine_type = engine_type
        self.engine = _Engine(self.model, behaviour)
        self._engine_pair: tuple[uvicorn.Server, threading.Thread] | None = None
        self.server_ids: list[int] = []
        self.key: str | None = None
        self._seed_hits = 0

    def __enter__(self) -> _Harness:
        port = _free_port()
        self._engine_pair = _start_engine(self.engine, port)
        admin_id, raw = asyncio.run(_seed_admin_with_key())
        self.key = raw
        self.server_ids = [
            asyncio.run(_seed_server(admin_id, port, flag=self.flag, engine_type=self.engine_type))
            for _ in range(self.servers)
        ]
        self._seed_hits = self.engine.hits
        return self

    def __exit__(self, *exc_info) -> None:
        assert self._engine_pair is not None
        _stop(*self._engine_pair)

    def post(self, path: str = "/v1/chat/completions", **body) -> httpx.Response:
        assert self.key is not None
        payload: dict = ({"model": self.model, "prompt": "hi"} if path == "/v1/completions"
                         else {"model": self.model, "messages": [{"role": "user", "content": "hi"}]})
        payload.update(body)
        with TestClient(app, headers={"Authorization": f"Bearer {self.key}"}) as c:
            if body.get("stream"):
                with c.stream("POST", path, json=payload) as r:
                    return httpx.Response(r.status_code, headers=dict(r.headers),
                                          content=b"".join(r.iter_bytes()))
            return c.post(path, json=payload)

    @property
    def asked(self) -> dict:
        """What the engine was sent — the lever's own footprint."""
        assert self.engine.bodies, "the engine was never asked"
        return self.engine.bodies[-1]

    @property
    def served(self) -> int:
        """Engine hits this request caused. Discovery probes the engine's routes when the server row is
        created (#234's matrix), so raw `hits` counts seeding too — a failover assertion wants the
        request's own number."""
        return self.engine.hits - self._seed_hits

    @property
    def rows(self) -> list[RequestLog]:
        return asyncio.run(_rows(self.model))

    @property
    def slots_held(self) -> int:
        """Slots these servers are still charged for: 0 once the request is over, whatever its answer
        was (#264's capacity-first rule is what a refusal path has to keep)."""
        held = 0
        for server_id in self.server_ids:
            sched = scheduler_registry.peek(server_id)
            if sched is not None:
                held += sched.active
        return held


# --------------------------------------------------------------------------- the lever on
def test_a_non_streamed_caller_is_answered_one_body_from_a_streamed_engine_answer():
    """#434's headline: what went upstream is a stream, what came back is a body, and nothing says otherwise."""
    with _Harness("sse-usage", flag=True) as h:
        r = h.post()
        assert r.status_code == 200, r.text
        assert h.asked["stream"] is True, "the lever did not reach the engine"
        assert "stream_options" not in h.asked  # an unknown family is not one #159 injects on
        body = r.json()
        assert body["object"] == "chat.completion"
        assert body["choices"][0]["message"]["content"] == "hello world"
        assert body["choices"][0]["finish_reason"] == "stop"
        assert body["usage"] == USAGE
        assert body["model"] == h.model, "the model is echoed like any other answer on this door"
        assert "data: " not in r.text, "SSE framing leaked into the caller's body"
        assert r.headers["content-type"].startswith("application/json")
        row = h.rows[0]
        assert (row.status, row.error_class, row.streamed) == (200, None, False)
        assert (row.prompt_tokens, row.completion_tokens) == (PROMPT_TOKENS, COMPLETION_TOKENS)
        assert h.slots_held == 0


def test_the_ledger_prices_the_reassembled_answer_and_says_the_caller_did_not_stream():
    """The ruling's verification gate: usage across reassembly, or the cost column lies.

    `streamed=False` is the caller's fact — one body in, one body out — even though the engine streamed,
    and the token counts are the engine's own, read out of the body the reassembler built.
    """
    with _Harness("sse-usage", flag=True) as h:
        h.post()
        row = h.rows[0]
        assert row.streamed is False
        assert (row.prompt_tokens, row.completion_tokens) == (PROMPT_TOKENS, COMPLETION_TOKENS), \
            "the ledger prices the reassembled body, so it has to read the body's own numbers"
        assert row.server_id == h.server_ids[0]
        assert row.model_resolved == h.model
        assert row.latency_ms is not None and row.latency_ms >= 0


def test_a_stream_that_omits_usage_is_still_answered_and_the_row_stays_empty(capfd):
    """An engine whose stream carries no usage is not a fault and not a lie: the body is served, and the
    cost columns read NULL — the absence `streamprobe` exists to make visible before a family is ever
    switched on by default."""
    with _Harness("sse-no-usage", flag=True) as h:
        r = h.post()
        assert r.status_code == 200, r.text
        assert r.json()["choices"][0]["message"]["content"] == "hello world"
        assert r.json()["usage"] == {}
        row = h.rows[0]
        assert (row.prompt_tokens, row.completion_tokens, row.cached_tokens) == (None, None, None)
        lines = _log_lines(capfd.readouterr().out, "stream_reassembled_without_usage")
        assert len(lines) == 1 and lines[0]["server_id"] == h.server_ids[0], lines
        assert h.slots_held == 0


def test_a_stream_that_never_says_its_choice_finished_is_refused_not_shortened(capfd):
    """The failure mode the whole feature is written against: half an answer with a 200 on it.

    The refusal names one condition in both places it is reported (#271's vocabulary), the reason lives
    in the log rather than on the caller's error (#206), and nothing is charged to a healthy engine that
    merely lost its socket.
    """
    with _Harness("sse-truncated", flag=True) as h:
        r = h.post()
        assert r.status_code == 502, r.text
        err = r.json()["error"]
        assert err["code"] == NOT_REASSEMBLABLE and err["type"] == "upstream_error", err
        assert "stream-to-upstream" in err["message"], err
        assert "finish_reason" not in err["message"], "which check fired is an operator fact, not the caller's"
        row = h.rows[0]
        assert (row.status, row.error_class, row.streamed) == (502, NOT_REASSEMBLABLE, False)
        assert row.server_id == h.server_ids[0]
        lines = _log_lines(capfd.readouterr().out, "stream_reassembly_failed")
        assert len(lines) == 1 and "finish_reason" in lines[0]["reason"], lines
        assert lines[0]["model"] == h.model, lines
        assert h.slots_held == 0


def test_a_refusal_to_reassemble_ends_the_walk_rather_than_asking_a_second_server():
    """The generation is already paid for: walking on buys a second full answer for an outcome nobody
    can predict, exactly as the response cap's refusal does (#266)."""
    with _Harness("sse-truncated", flag=True, servers=2) as h:
        r = h.post()
        assert r.status_code == 502
        assert r.json()["error"]["code"] == NOT_REASSEMBLABLE
        assert h.served == 1, "the walk went on to a second server"
        assert len(h.rows) == 1
        assert h.slots_held == 0


def test_a_data_line_that_is_not_json_is_refused_under_the_same_name():
    """A malformed frame is the same class of failure as a truncated one: the router's translation could
    not build a body, so the caller is told that and not handed a partial answer."""
    with _Harness("sse-garbage", flag=True) as h:
        r = h.post()
        assert r.status_code == 502
        assert r.json()["error"]["code"] == NOT_REASSEMBLABLE
        assert h.rows[0].error_class == NOT_REASSEMBLABLE
        assert h.slots_held == 0


def test_a_stream_whose_choices_finished_without_a_done_sentinel_is_a_complete_answer():
    """`[DONE]` is how OpenAI ends a stream, not how every engine does: an engine that says each choice
    is finished and then closes the socket has answered, and refusing it would fail a healthy machine."""
    with _Harness("sse-no-done", flag=True) as h:
        r = h.post()
        assert r.status_code == 200, r.text
        assert r.json()["choices"][0]["message"]["content"] == "hello world"
        assert h.rows[0].error_class is None
        assert h.slots_held == 0


def test_the_completions_door_reassembles_its_own_chunk_shape():
    """`/v1/completions` is the second reassemblable door, and its chunks say `text`, not `delta.content`.

    A body built from that shape has to read like the body the engine would have sent: one choice, the
    joined text, the finish reason, and the usage.
    """
    with _Harness("sse-completions", flag=True) as h:
        r = h.post(path="/v1/completions")
        assert r.status_code == 200, r.text
        assert h.asked["stream"] is True
        body = r.json()
        assert body["object"] == "text_completion"
        assert body["choices"][0]["text"] == "hello world"
        assert body["choices"][0]["finish_reason"] == "stop"
        assert body["usage"]["completion_tokens"] == COMPLETION_TOKENS
        row = h.rows[0]
        assert (row.status, row.error_class, row.streamed) == (200, None, False)
        assert (row.prompt_tokens, row.completion_tokens) == (PROMPT_TOKENS, COMPLETION_TOKENS)
        assert h.slots_held == 0


def test_the_usage_ask_reaches_a_family_that_accepts_it_for_a_caller_who_never_asked_to_stream():
    """#159's injection rule widened: it keys off the router asking the engine to stream, not the caller.

    A reassembled body has to carry `usage` or the ledger prices an answer it cannot see, so on the two
    families known to accept `stream_options` the router asks on the engine's behalf — and the usage-only
    events are still stripped from anything the caller reads, because the caller never asked (#159's
    invisibility).
    """
    with _Harness("sse-usage", flag=True, engine_type="lmstudio") as h:
        r = h.post()
        assert h.asked["stream"] is True
        assert h.asked.get("stream_options") == {"include_usage": True}, h.asked
        body = r.json()
        assert body["usage"] == USAGE
        assert body["choices"][0]["message"]["content"] == "hello world"
        assert h.rows[0].completion_tokens == COMPLETION_TOKENS


# --------------------------------------------------------------------------- what must not change
def test_a_caller_that_asked_to_stream_is_still_relayed_chunk_for_chunk():
    """The lever is only about a caller who asked for a body. A streamed request is byte-for-byte the
    engine's stream, its row says `streamed=True`, and no reassembly runs."""
    with _Harness("sse-usage", flag=True) as h:
        r = h.post(stream=True)
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        assert r.content.rstrip().endswith(b"data: [DONE]")
        assert r.content.count(b"data: ") == 5  # role, two content chunks, usage, sentinel
        row = h.rows[0]
        assert (row.status, row.error_class, row.streamed) == (200, None, True)
        assert h.slots_held == 0


def test_an_engine_that_ignores_the_stream_ask_is_answered_from_its_body():
    """A 200 that is not `text/event-stream` falls through to the buffered path: the router relays what
    the engine sent rather than insisting on a translation it cannot perform."""
    with _Harness("json-anyway", flag=True) as h:
        r = h.post()
        assert r.status_code == 200
        assert h.asked["stream"] is True  # the ask was made
        body = r.json()
        assert body["choices"][0]["message"]["content"] == "plain body"
        assert body["usage"]["prompt_tokens"] == 11
        assert h.rows[0].error_class is None
        assert h.slots_held == 0


def test_an_upstream_rejection_is_relayed_verbatim_even_when_the_engine_streams_it():
    """§7: an engine's 4xx is the caller's answer, whatever its content type. The lever must not turn a
    rejection it cannot reassemble into the router's own 502."""
    with _Harness("sse-rejection", flag=True) as h:
        r = h.post()
        assert r.status_code == 400, r.text
        assert "too long" in r.text
        assert h.rows[0].status == 400
        assert h.rows[0].error_class != NOT_REASSEMBLABLE
        assert h.slots_held == 0


def test_a_lever_that_is_off_sends_the_callers_request_unchanged():
    """The control the honest build ships on: no ask upstream, no reassembly, the engine's own body.

    `flag=False` is the operator's override off; `flag=None` is the family's statement, which is off for
    every family until a probe earns one (`tests/test_stream_to_upstream_flag.py`), so both rows here
    must behave exactly as they did before this column existed.
    """
    for flag in (False, None):
        with _Harness("small", flag=flag) as h:
            r = h.post()
            assert r.status_code == 200, (flag, r.text)
            assert "stream" not in h.asked, (flag, h.asked)
            assert r.json()["choices"][0]["message"]["content"] == "plain body"
            assert h.rows[0].error_class is None
            assert h.slots_held == 0


# --------------------------------------------------------------------------- the engagement line
def _post_at_level(h: _Harness, level: str) -> httpx.Response:
    """One request with the router's log level moved, applied *inside* the client's lifespan.

    The app's startup runs `configure_logging()`, so a level set before `TestClient` enters is overwritten
    by it; the proxy takes its logger per call, which is what makes a level applied after startup take
    effect rather than reaching only loggers created afterwards (#781). INFO is restored on the way out so
    a DEBUG run cannot leak into the next test in this file.
    """
    try:
        with TestClient(app, headers={"Authorization": f"Bearer {h.key}"}) as c:
            apply_log_level(level)
            return c.post("/v1/chat/completions",
                          json={"model": h.model, "messages": [{"role": "user", "content": "hi"}]})
    finally:
        apply_log_level("INFO")


def test_the_log_says_the_answer_came_from_a_stream_when_somebody_asks_for_debug(capfd):
    """The exchange is invisible on the wire by ruling (#159), so the log is the only place it says it happened.

    `scripts/loadtest/streamprobe.py` reads this line as the engagement half of a family's verdict, and
    that half is what stops a family earning its default on a false positive: an engine that ignored the
    stream ask and answered a body would compare identical and still have streamed nothing.
    """
    with _Harness("sse-usage", flag=True) as h:
        capfd.readouterr()
        r = _post_at_level(h, "DEBUG")
        assert r.status_code == 200, r.text
        lines = _log_lines(capfd.readouterr().out, "stream_answer_reassembled")
        assert len(lines) == 1, lines
        assert lines[0]["path"] == "/v1/chat/completions", lines
        assert lines[0]["server_id"] == h.server_ids[0] and lines[0]["model"] == h.model, lines
        assert lines[0]["bytes_read"] > 0 and lines[0]["usage_present"] is True, lines


def test_the_engagement_line_is_quiet_at_the_default_level_and_the_gap_is_not(capfd):
    """DEBUG for the per-answer fact, INFO for the one an operator must never miss.

    A fleet with the lever on answers every non-streamed caller this way, so an INFO line here would make
    #269's operational log a per-request trace. The no-usage line stays at INFO because an engine that
    reports nothing is exactly what a deployment has to notice without turning debugging on.
    """
    with _Harness("sse-usage", flag=True) as h:
        capfd.readouterr()
        r = h.post()
        assert r.status_code == 200, r.text
        out = capfd.readouterr().out
        assert _log_lines(out, "stream_answer_reassembled") == []
        assert _log_lines(out, "stream_reassembled_without_usage") == []
