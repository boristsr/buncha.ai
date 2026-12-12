"""#704: message contents never reach any durable surface — proved, not assumed.

The rule: the router never writes the text it proxies — neither a caller's prompt nor the engine's
answer — into any table, or into its structured logs, at any log level. What the ledger records is
*metadata*: ids, model names, statuses, timings, token counts (not text), and the router's own
admission and queue verdicts. The ask was to confirm the rule and record it; this file is the
confirmation, and `docs/security.md` §5 plus the comment beside `RequestLog` in `models.py` are the
record.

The method is a canary: put a unique string in every place a client can put text, let the engine
echo it back in the answer so **both halves** of a conversation have been inside the process, then
read the whole database back (every table, every column), grep the raw database file's bytes, and
grep every structured log line the request produced. A canary that came out of the answer has been
held by the streaming path, the usage scanner, the completion logger, and the error relay — if any
of them kept a copy, this is where it shows.

Each test boots a real engine and a real router (the `test_refusal_log` harness), because a rule
about what the request path writes is only proved on the request path.
"""
from __future__ import annotations

import uuid
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import text
from structlog.testing import capture_logs

import test_refusal_log as rl
from buncha_ai import models
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.logging_config import apply_log_level
from buncha_ai.main import app as router_app
from buncha_ai.models import ResponseState
from buncha_ai.routing.log_writer import flush_logs

pytestmark = pytest.mark.slow


def _canary() -> str:
    return f"CANARY-{uuid.uuid4().hex}"


def _make_echo_engine(model: str, *, fail_message: str | None = None) -> FastAPI:
    """A mock engine that reflects any text it is given back in its answer.

    The echo is the point: every surface that ever recorded *answers* would then also have
    recorded the prompt, and every surface that records only answers is caught by the same
    canary. Serves both `/v1/chat/completions` (JSON and SSE) and `/v1/responses`, so the
    Responses turn's sticky state row (#514) can be checked against a turn whose body carried
    the canary.
    """
    app = FastAPI(openapi_url=None)

    def _text(body: dict) -> str:
        if "messages" in body:
            return " ".join(str(m.get("content")) for m in body.get("messages", []))
        return str(body.get("input", ""))

    @app.get("/v1/models")
    async def _models():
        return {"object": "list", "data": [{"id": model, "object": "model", "owned_by": "mock"}]}

    @app.post("/v1/chat/completions")
    async def _chat(request: Request):
        body = await request.json()
        reflected = _text(body)
        if fail_message is not None:
            # A failing engine quoting the prompt in its error body: the router may relay that
            # answer to its caller — the caller already had the text — but must not keep it.
            return JSONResponse({"error": {"message": fail_message, "type": "server_error"}},
                                status_code=500)
        if body.get("stream"):
            async def _chunks():
                yield (b'data: {"id":"chatcmpl-echo","object":"chat.completion.chunk","model":"'
                       + model.encode() + b'","choices":[{"index":0,"delta":{"content":"'
                       + reflected.replace('"', '\\"').encode() + b'"}}]}\n\n')
                yield b"data: [DONE]\n\n"
            return StreamingResponse(_chunks(), media_type="text/event-stream")
        return {
            "id": "chatcmpl-echo", "object": "chat.completion", "model": body.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": reflected},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    @app.post("/v1/responses")
    async def _responses(request: Request):
        body = await request.json()
        return {
            # model is uid-suffixed, so the chain's response id is unique per test
            "id": f"resp-{model}", "object": "response", "model": body.get("model"),
            "output": [{"type": "message", "content": _text(body)}],
        }

    return app


async def _db_hits(canary: str) -> list[str]:
    """Every `table.column` of the whole database whose value contains the canary."""
    hits: list[str] = []
    factory = get_session_factory()
    async with factory() as session:
        for table in models.SQLModel.metadata.sorted_tables:
            result = await session.execute(text(f'SELECT * FROM "{table.name}"'))
            columns = list(result.keys())
            for row in result.all():
                for col, value in zip(columns, row, strict=True):
                    if value is not None and canary in str(value):
                        hits.append(f"{table.name}.{col}")
    return hits


def _file_hits(canary: str) -> bool:
    """Whether the raw SQLite file contains the canary — the belt to `_db_hits`' braces.

    Reading bytes catches anything a row-level scan could miss (a value the schema no longer
    declares, a page a DELETE only unlinked). The test database is a temp instance, so the
    whole file is small enough to grep.
    """
    raw = str(get_engine().url.database or "")
    path = Path(raw)
    return path.exists() and canary.encode() in path.read_bytes()


def _log_hits(canary: str, logs: list[dict]) -> list[dict]:
    """Captured log lines whose event name or any field contains the canary."""
    return [e for e in logs if canary in str(e)]


async def _response_state(rid: str) -> ResponseState | None:
    factory = get_session_factory()
    async with factory() as session:
        return await session.get(ResponseState, rid)


async def _chat_once(router_port: int, key: str, model: str, canary: str,
                     *, stream: bool = False) -> str:
    """One chat completion with the canary as the user turn; returns the client-visible body."""
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=30) as client:
        body = {"model": model, "messages": [{"role": "user", "content": canary}]}
        if stream:
            seen = ""
            async with client.stream(
                "POST", "/v1/chat/completions",
                headers={"Authorization": f"Bearer {key}"}, json={**body, "stream": True},
            ) as resp:
                assert resp.status_code == 200, resp
                async for chunk in resp.aiter_text():
                    seen += chunk
            return seen
        r = await client.post("/v1/chat/completions",
                              headers={"Authorization": f"Bearer {key}"}, json=body)
        assert r.status_code == 200, r.text
        assert canary in r.text  # the engine echoed it: the text really passed through the router
        return r.text


async def _assert_clean(canary: str, logs: list[dict]) -> None:
    await flush_logs()  # the ledger writes in batches; scan only after the writer has emptied
    assert _log_hits(canary, logs) == []
    assert await _db_hits(canary) == []
    assert not _file_hits(canary)


async def _run_with_engine(model: str, body, *, fail_message_fn=None) -> None:
    """Boot engine+router around `body(key, router_port, canary)`, then run the clean checks.

    The canary is drawn *before* the engine boots because a failing engine's error body carries
    it too (`fail_message_fn`), and the same string has to be the one every scan looks for: a
    failure path that stores the prompt quotes the very text the caller sent.
    """
    engine_port = rl._free_port()
    router_port = rl._free_port()
    canary = _canary()
    fail = fail_message_fn(canary) if fail_message_fn else None
    engine = await rl._start(_make_echo_engine(model, fail_message=fail), engine_port)
    router = await rl._start(router_app, router_port)
    try:
        admin_id = await rl._admin_id()
        key = await rl._create_key(admin_id)
        await rl._create_server(admin_id, engine_port, name=f"noprompt-{model}")
        with capture_logs() as logs:
            await body(key, router_port, canary)
            await _assert_clean(canary, logs)
    finally:
        await rl._shutdown(engine, router)


# --------------------------------------------------------------------------- the four paths
async def test_chat_prompt_and_answer_reach_no_durable_surface() -> None:
    """A completion: the prompt went in, the echo came out, nothing kept the text."""
    model = f"noprompt-chat-{uuid.uuid4().hex[:8]}"

    async def _body(key: str, router_port: int, canary: str) -> None:
        await _chat_once(router_port, key, model, canary)

    await _run_with_engine(model, _body)


async def test_streamed_content_reaches_no_durable_surface() -> None:
    """SSE: the canary arrives in chunks and the stream is read to its end before scanning."""
    model = f"noprompt-stream-{uuid.uuid4().hex[:8]}"

    async def _body(key: str, router_port: int, canary: str) -> None:
        seen = await _chat_once(router_port, key, model, canary, stream=True)
        assert canary in seen  # the chunks really carried it

    await _run_with_engine(model, _body)


async def test_a_responses_turn_records_state_without_recording_text() -> None:
    """The Responses sticky row (#514) records ids and a turn count; the input stays text-free."""
    model = f"noprompt-resp-{uuid.uuid4().hex[:8]}"

    async def _body(key: str, router_port: int, canary: str) -> None:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=30) as c:
            r = await c.post("/v1/responses", headers={"Authorization": f"Bearer {key}"},
                             json={"model": model, "input": canary})
        assert r.status_code == 200, r.text
        rid = r.json()["id"]
        state = await _response_state(rid)
        assert state is not None  # the chain recorded: sticky routing still works text-free
        assert state.model == model
        # `conversation_id` is a hash of a fingerprint, not the fingerprint — and never the text.
        assert state.conversation_id is None or canary not in state.conversation_id

    await _run_with_engine(model, _body)


async def test_an_engine_failure_quoting_the_prompt_is_still_not_recorded() -> None:
    """The error relay may return the engine's text to its caller; it may not store it.

    A real engine's 5xx body often quotes what it choked on, so this is the shape an actual
    outage takes. #432's rule already says the router files upstream failures under their own
    classification — this checks the recording half: the canary never reaches a row, the raw
    file, or a log line.
    """
    model = f"noprompt-fail-{uuid.uuid4().hex[:8]}"

    async def _body(key: str, router_port: int, canary: str) -> None:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=30) as c:
            r = await c.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                             json={"model": model,
                                   "messages": [{"role": "user", "content": canary}]})
        assert r.status_code >= 500  # the caller sees a failure; whether it quotes is the relay's
        await flush_logs()  # the ledger bulk-inserts on a loop; read only after a flush
        async with get_session_factory()() as session:
            rows = (await session.execute(
                text("SELECT error_class, status FROM requestlog WHERE model_requested = :m"),
                {"m": model},
            )).all()
        assert rows, "the failed attempt should still have its ledger row"
        assert all(row.error_class for row in rows)  # classified, not a free-text echo

    await _run_with_engine(model, _body, fail_message_fn=lambda c: f"engine choked on: {c}")


async def test_debug_level_keeps_the_rule() -> None:
    """"Nothing logs contents" has to hold at the level nobody runs in production.

    Debug is where "temporary" content logging goes to survive, so the rule is tested where it
    is most likely to break. `logging_config` holds `httpx` at WARNING whatever `log_level`
    says (#274), which is part of why this passes rather than luck.
    """
    model = f"noprompt-dbg-{uuid.uuid4().hex[:8]}"

    async def _body(key: str, router_port: int, canary: str) -> None:
        apply_log_level("DEBUG")
        try:
            await _chat_once(router_port, key, model, canary)
        finally:
            apply_log_level(get_settings().log_level)

    await _run_with_engine(model, _body)
