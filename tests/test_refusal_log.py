"""#133: out-of-queue refusals land in RequestLog as null-server rows.

Every 5xx the router answers *before* an engine attempt — `model_unavailable`,
`model_warming`, `queue_full`, `queue_timeout`, `server_offline`, `sticky_target_unavailable`
— writes exactly one row with `server_id = NULL`, the refusal class, the model/profile name the
client asked for, and (for the queue family) the queue wait the refusal ended. A 404
(`model_not_found`) is a routing miss, not a capacity refusal, and still logs nothing.

#670 extends the same rule to the Responses-API state door (§6.8), the only door that answers for a
chain that already exists: the refusals it makes about a chain it holds — `sticky_target_unavailable`,
`server_misconfigured`, `upstream_error` — write the same null-server row, keyed to the route template
rather than to a model, while its 404 about an id the caller does not have still logs nothing.

#751 rules the last corner of that boundary. The ledger's family rule is that a caller-side 4xx writes
nothing, because of what #338 measured; but `max_request_body_bytes` is not the caller being wrong about
the fleet, it is the router's own memory protection firing, and its answer-side twin has written a row
since it shipped. So the request cap now writes one null-server row per refusal, `413
request_too_large`, keyed to the route template the way #670's are. `model_not_found` and
`response_not_found` still log nothing, and the ruling keeps them that way on purpose: they are the
refusals a caller can produce without limit.

Each test asserts the client-visible answer and its row together, so a loadtest report's
`by_status` histogram reconciles row-for-row with the requestlog; the last two tests pin the
analytics split: refusals count in window aggregates, in `errors_by_class` (unscoped), and in
the new per-model refusal views — and never in a per-server breakdown. #215 adds the transport
half: a refusal row carries the request's own `streamed` flag, HTTP and realtime alike.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import uuid
from datetime import timedelta

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient
from sqlalchemy import func
from sqlmodel import select
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from buncha_ai import models
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app as router_app
from buncha_ai.models import (
    QUEUE_BOUND_FLEET,
    QUEUE_BOUND_PER_KEY,
    ClientKey,
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    ServerModel,
    ServerStatus,
    ShareScope,
    User,
    utcnow,
)
from buncha_ai.monitor import analytics
from buncha_ai.proxy import router as proxy_routes
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.routing.log_writer import flush_logs
from buncha_ai.routing.scheduler import scheduler_registry
from buncha_ai.security import hash_password

# Long set (#354): 10.9 s measured — each test pays real argon2 hashes and waits on real router timers.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
# Port 9 (discard): direct discovery probes it and fails fast.
DEAD_ENGINE = "http://127.0.0.1:9/"


# --------------------------------------------------------------------------- settings / harness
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


async def _create_key(user_id: int) -> str:
    raw, _ = await _create_key_row(user_id)
    return raw


async def _create_key_row(user_id: int) -> tuple[str, int]:
    """A client key, and its id. The id is what isolates a test's rows when the rows are not
    keyed by model name — the Responses state door writes the route template there (#670)."""
    raw = generate_client_key()
    factory = get_session_factory()
    async with factory() as session:
        key = ClientKey(
            user_id=user_id, name="refusal-key", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False,
        )
        session.add(key)
        await session.commit()
        await session.refresh(key)
        return raw, key.id


async def _create_server(owner_id: int, engine_port: int, *, name: str,
                         max_concurrent: int | None = None,
                         single_model_mode: bool = False) -> int:
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", share_scope=ShareScope.all,
            single_model_mode=single_model_mode,
            **({"max_concurrent": max_concurrent} if max_concurrent else {}),
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    await discover_server(server_id)
    return server_id


async def _create_unavailable_server(owner_id: int, name: str, model: str) -> int:
    """A degraded server advertising `model` over a dead engine (§8/#32 shape): requests
    naming it resolve to zero live candidates → 503 `model_unavailable` + Retry-After."""
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url=DEAD_ENGINE, share_scope=ShareScope.all, status=ServerStatus.degraded,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        session.add(ServerModel(server_id=server.id, model_id=model))
        await session.commit()
        return server.id


async def _set_status(server_id: int, status: ServerStatus) -> None:
    factory = get_session_factory()
    async with factory() as session:
        server = await session.get(Server, server_id)
        server.status = status
        session.add(server)
        await session.commit()


def _make_engine(model: str, *, slow_s: float = 0.0, always_500: bool = False,
                 responses: bool = False, stream_sse: bool = False) -> FastAPI:
    """Mock engine advertising one model: JSON chat completions, optionally slow,
    permanently 500 (a wedged warm probe), or with a /v1/responses route (chain tests).

    `stream_sse` makes a `stream: true` request answer as an SSE body whose first chunk arrives
    after `slow_s` — enough for a second request to find the server's slot still held (#215)."""
    app = FastAPI(openapi_url=None)

    @app.get("/v1/models")
    async def _models():
        return {"object": "list", "data": [{"id": model, "object": "model", "owned_by": "mock"}]}

    @app.post("/v1/chat/completions")
    async def _chat(request: Request):
        body = await request.json()
        if always_500:
            return JSONResponse(
                {"error": {"message": "engine wedged", "type": "server_error",
                           "code": "internal_error", "param": None}}, status_code=500)
        if body.get("stream") and stream_sse:
            async def _chunks():
                await asyncio.sleep(slow_s)
                yield (b'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","model":"'
                       + str(body.get("model")).encode() + b'","choices":[{"index":0,'
                       b'"delta":{"content":"ok"}}]}\n\n')
                yield b"data: [DONE]\n\n"
            return StreamingResponse(_chunks(), media_type="text/event-stream")
        if slow_s:
            await asyncio.sleep(slow_s)
        return {
            "id": "chatcmpl-1", "object": "chat.completion", "model": body.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    if responses:
        @app.post("/v1/responses")
        async def _responses(request: Request):
            body = await request.json()
            return {
                # model is uid-suffixed, so the chain's response id is unique per test
                "id": f"resp-{model}", "object": "response", "model": body.get("model"),
                "output": [{"type": "message", "content": "ok"}],
            }

    return app


async def _log_rows(model_requested: str) -> list[RequestLog]:
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        return list((await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model_requested)
        )).all())


def _shape(rows: list[RequestLog]) -> list[tuple]:
    """(status, error_class, server-attributed?) — the reconciliation tuple #133 promises."""
    return [(r.status, r.error_class, r.server_id is not None) for r in rows]


async def _relay_rows(key_id: int, route: str) -> list[RequestLog]:
    """This door's rows for one test's own key (#670).

    Every row `GET`/`DELETE /v1/responses/{id}` writes names the *route template* in
    `model_requested`, not a model — that is the point of it — so the template is the same string in
    every test in this file and cannot isolate one test's rows the way a uid-suffixed model does.
    The key can, and each test mints its own. #751's body-cap rows are keyed the same way for the same
    reason: an oversized body is refused unread, so the only name it has is the route it was sent to.
    """
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        return list((await session.exec(
            select(RequestLog).where(RequestLog.model_requested == route,
                                     RequestLog.key_id == key_id)
        )).all())


async def _last_log_id() -> int:
    """The highest ledger id written so far — the baseline for a test whose rows have no key to
    filter on, because a keyless request has no key id and the DB this file writes to outlives a test.
    """
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        return int((await session.exec(select(func.max(RequestLog.id)))).one() or 0)


async def _chat(client: httpx.AsyncClient, key: str, model: str) -> httpx.Response:
    return await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "messages": [{"role": "user", "content": "hello"}]},
    )


# --------------------------------------------------------------------------- HTTP refusals
async def test_model_unavailable_logs_one_null_server_row():
    """A model cached only on a degraded server: the 503 `model_unavailable` gets exactly
    one null-server row attributed to the requesting key and user; the 404 `model_not_found`
    case (a model the router never heard of) still logs nothing."""
    uid = uuid.uuid4().hex[:8]
    model, ghost = f"unavail-{uid}", f"noexist-{uid}"
    router_port = _free_port()
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        await _create_unavailable_server(admin_id, f"unavail-srv-{uid}", model)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
            r = await _chat(client, key, model)
            assert r.status_code == 503, r.text
            assert r.json()["error"]["code"] == "model_unavailable"
            assert "retry-after" in r.headers

            r404 = await _chat(client, key, ghost)
            assert r404.status_code == 404
            assert r404.json()["error"]["code"] == "model_not_found"
    finally:
        await _shutdown(router)

    rows = await _log_rows(model)
    assert _shape(rows) == [(503, "model_unavailable", False)], _shape(rows)
    row = rows[0]
    assert row.server_id is None and row.model_resolved is None  # nothing was selected or resolved
    assert row.user_id == await _admin_id() and row.key_id is not None
    assert row.queue_wait_ms is None and row.latency_ms is None  # refused before any queue or attempt
    assert await _log_rows(ghost) == []  # 404: a routing miss, not a capacity refusal


async def test_model_warming_refusal_row_beside_the_probe_attempt_row():
    """A single-model server whose engine wedges (always 500): the warm-up probe fails
    (502 `warm_probe_failed`, a server-attributed attempt row) and every candidate is gate-
    skipped, so the client's 503 `model_warming` refusal lands as its own null-server row —
    the row-for-row answer with no engine attempt behind it (#103 + #133)."""
    uid = uuid.uuid4().hex[:8]
    model = f"wedge133-{uid}"
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_engine(model, always_500=True), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        await _create_server(admin_id, engine_port, name=f"wedge133-srv-{uid}",
                             single_model_mode=True)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
            r = await _chat(client, key, model)
            assert r.status_code == 503, r.text
            assert r.json()["error"]["code"] == "model_warming"
            assert int(r.headers["retry-after"]) >= 1
    finally:
        await _shutdown(engine, router)

    rows = await _log_rows(model)
    assert _shape(rows) == [
        (502, "warm_probe_failed", True),   # the probe touched the engine: an attempt row
        (503, "model_warming", False),      # the refusal the client saw: null server (#133)
    ], _shape(rows)
    assert rows[1].model_resolved == model  # the warming model is known even if unattempted


async def test_queue_full_refusal_row_with_queue_wait():
    """With no queue room at all (`queue_global_depth=0` — SPEC-R1 retired the per-machine cap this
    test once used, so the fleet bound is the one that refuses), the request that finds the busy
    server is answered 503 `queue_full` — one null-server row carrying the refusal class and
    the (near-zero) wait that refusal ended; the served request keeps its normal row."""
    uid = uuid.uuid4().hex[:8]
    model = f"qfull133-{uid}"
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_engine(model, slow_s=0.8), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, engine_port, name=f"qfull133-srv-{uid}",
                                         max_concurrent=1)
        with _settings(queue_global_depth=0):
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
                async def _second():
                    await asyncio.sleep(0.15)  # arrive while the first request holds the slot
                    return await _chat(client, key, model)
                r1, r2 = await asyncio.gather(_chat(client, key, model), _second())
        assert (r1.status_code, r2.status_code) == (200, 503), (r1.text, r2.text)
        assert r2.json()["error"]["code"] == "queue_full"
        # #642: the fleet bound is the one the hint is honest about, and the row says which bound spoke.
        assert "retry-after" in {k.lower() for k in r2.headers}, (
            "#362's drain estimate belongs on a fleet-depth refusal")
        sched = scheduler_registry.peek(server_id)
        assert sched is not None and sched.queued == 0  # refused before enqueueing
    finally:
        await _shutdown(engine, router)

    rows = await _log_rows(model)
    # The refusal lands first: it is logged the moment it is answered, while the served
    # request is still in flight on the slow engine.
    assert _shape(rows) == [(503, "queue_full", False), (200, None, True)], _shape(rows)
    refusal = next(r for r in rows if r.server_id is None)
    assert refusal.model_resolved == model and refusal.user_id == await _admin_id()
    assert refusal.queue_wait_ms is not None and refusal.queue_wait_ms >= 0
    assert refusal.queue_bound == QUEUE_BOUND_FLEET, (
        "#642: this refusal came from `queue_global_depth`, and the row has to be able to say so — "
        "the class alone cannot tell a fleet at its depth from one credential holding its share")


async def test_a_per_key_refusal_answers_without_a_hint_and_names_its_bound():
    """#642 over the proxy: the hammering key is refused with no clock, and its row says why.

    One machine, one slot, `queue_per_key_depth=1`, three asks from the same key: the first holds the
    slot, the second joins the line, the third is refused at the door by its **own share** while the
    fleet's 256 places are nearly empty. That is #338's shape — one credential filling the router's
    patience — and the answer it receives keeps the shared `queue_full` code (#393 comment 13464) but
    carries **no `Retry-After`**: this caller is not behind a drain, so the number the fleet bound
    publishes would point the "sleep the hint you were given" discipline at a queue that is not the
    one blocking it. The remedy is that key's `waiting_bound`, and the row's `queue_bound` is what says
    so to the operator, which is the whole reason `routing_digest` can separate this storm from a fleet
    at its depth.

    The control is the second request: it was admitted **past** both bounds and waited, so its row
    names no bound. A column written on that row would claim a rule that never spoke (#66).
    """
    uid = uuid.uuid4().hex[:8]
    model = f"perkey642-{uid}"
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_engine(model, slow_s=0.8), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        await _create_server(admin_id, engine_port, name=f"perkey642-srv-{uid}", max_concurrent=1)
        with _settings(queue_per_key_depth=1):
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
                first = asyncio.create_task(_chat(client, key, model))
                await asyncio.sleep(0.15)
                second = asyncio.create_task(_chat(client, key, model))  # joins the line
                await asyncio.sleep(0.15)
                third = await _chat(client, key, model)                  # refused at the door
                served, waited = await first, await second
        assert (served.status_code, waited.status_code) == (200, 200), (served.text, waited.text)
        assert third.status_code == 503, third.text
        assert third.json()["error"]["code"] == "queue_full", (
            f"the per-key refusal must answer the caller's existing code: {third.text}")
        assert "retry-after" not in {k.lower() for k in third.headers}, (
            "#642: a refusal of this caller's own share publishes no wait — waiting does not free a "
            f"share it is not entitled to. Headers were {dict(third.headers)}")
    finally:
        await _shutdown(engine, router)

    rows = sorted(await _log_rows(model), key=lambda r: r.id or 0)
    assert _shape(rows) == [(503, "queue_full", False), (200, None, True), (200, None, True)], _shape(rows)
    refusal = next(r for r in rows if r.server_id is None)
    assert refusal.queue_bound == QUEUE_BOUND_PER_KEY, (
        "the row is the only place the two bounds are told apart, since the class is shared by ruling")
    assert refusal.queue_wait_ms is not None and refusal.queue_wait_ms < 50, (
        "refused at the door: this caller never joined the line, so its wait is the microseconds of "
        "asking, not a queue time")
    assert all(r.queue_bound is None for r in rows if r.server_id is not None), (
        "#66: a request admitted past both bounds was not refused by either, so naming one would be "
        "an invented answer")


async def test_refusal_rows_carry_the_requests_transport():
    """#215: a refusal row records the transport that hit it, not a constant. One wave on SSE and
    one on plain JSON, each with a second request refused by `queue_full`: the two refusal rows
    differ in `streamed`, so #126's per-transport scoring can be answered from the ledger — a
    stream-only fault must not hide inside a blended count."""
    uid = uuid.uuid4().hex[:8]
    model = f"transport215-{uid}"
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_engine(model, slow_s=0.8, stream_sse=True), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        headers = {"Authorization": f"Bearer {key}"}
        await _create_server(admin_id, engine_port, name=f"transport215-srv-{uid}", max_concurrent=1)
        with _settings(queue_global_depth=0):
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
                for stream in (True, False):
                    payload = {"model": model, "stream": stream,
                               "messages": [{"role": "user", "content": "hello"}]}
                    served_task = asyncio.create_task(
                        client.post("/v1/chat/completions", headers=headers, json=payload))
                    await asyncio.sleep(0.15)  # arrive while the first request holds the slot
                    refused = await client.post("/v1/chat/completions", headers=headers, json=payload)
                    served = await served_task
                    assert served.status_code == 200, served.text
                    assert refused.status_code == 503, refused.text
                    assert refused.json()["error"]["code"] == "queue_full"
    finally:
        await _shutdown(engine, router)

    rows = await _log_rows(model)
    refusals = [r for r in rows if r.server_id is None]
    served_rows = [r for r in rows if r.server_id is not None]
    assert len(refusals) == 2 and len(served_rows) == 2, _shape(rows)
    assert sorted(r.streamed for r in refusals) == [False, True]  # one refusal per transport
    assert sorted(r.streamed for r in served_rows) == [False, True]
    assert all(r.error_class == "queue_full" for r in refusals)


async def test_queue_timeout_refusal_row_and_queue_drains():
    """A short `queue_wait_timeout_s` turns the waiter into a 504 `queue_timeout`: the
    refusal row carries the wait it ended (so a report can show *how long* the router made
    a client wait before saying no) and the queue drains to zero after the cancellation."""
    uid = uuid.uuid4().hex[:8]
    model = f"qto133-{uid}"
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_engine(model, slow_s=1.2), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, engine_port, name=f"qto133-srv-{uid}",
                                         max_concurrent=1)
        with _settings(queue_wait_timeout_s=0.4):
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
                async def _second():
                    await asyncio.sleep(0.15)
                    return await _chat(client, key, model)
                r1_task = asyncio.create_task(_chat(client, key, model))
                r2 = await _second()
                assert r2.status_code == 504, r2.text
                assert r2.json()["error"]["code"] == "queue_timeout"
                sched = scheduler_registry.peek(server_id)
                assert sched is not None and sched.queued == 0  # the timed-out waiter left the queue
                r1 = await r1_task  # the served request finishes on the still-live engine
                assert r1.status_code == 200, r1.text
    finally:
        await _shutdown(engine, router)

    rows = await _log_rows(model)
    assert _shape(rows) == [(504, "queue_timeout", False), (200, None, True)], _shape(rows)  # refusal logged first, mid-flight (see queue_full test)
    refusal = next(r for r in rows if r.server_id is None)
    assert refusal.queue_wait_ms is not None and refusal.queue_wait_ms >= 350  # the whole 0.4 s wait
    assert refusal.server_id is None  # the wait was *on* a server; the refusal belongs to no one


async def test_server_offline_refusal_row_for_a_failed_waiter():
    """A server that dies while a request waits in its queue: the waiter is failed with 503
    `server_offline`. That refusal gets its own null-server row — the queue events bucket the
    loadtest tools count — while the request already dispatched to the engine finishes."""
    uid = uuid.uuid4().hex[:8]
    model = f"deadq133-{uid}"
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_engine(model, slow_s=0.8), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, engine_port, name=f"deadq133-srv-{uid}",
                                         max_concurrent=1)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
            r1 = asyncio.create_task(_chat(client, key, model))
            await asyncio.sleep(0.15)
            r2 = asyncio.create_task(_chat(client, key, model))  # queued behind r1
            await asyncio.sleep(0.2)
            scheduler_registry.fail_server(server_id, ConnectionError())  # the server dies
            r1, r2 = await r1, await r2
        assert (r1.status_code, r2.status_code) == (200, 503), (r1.text, r2.text)
        assert r2.json()["error"]["code"] == "server_offline"
        sched = scheduler_registry.peek(server_id)
        assert sched is not None and sched.queued == 0  # fail_server drained the waiters
    finally:
        await _shutdown(engine, router)

    rows = await _log_rows(model)
    assert _shape(rows) == [(503, "server_offline", False), (200, None, True)], _shape(rows)  # refusal logged first, mid-flight (see queue_full test)
    refusal = next(r for r in rows if r.server_id is None)
    assert refusal.model_resolved == model and refusal.queue_wait_ms is not None


async def test_sticky_target_unavailable_refusal_row():
    """A `/v1/responses` chain whose own server went degraded: `sticky_target_unavailable`
    (503) is an out-of-queue refusal too — null-server row, with the *chain's* model as
    `model_resolved` even though no candidate was ever selected."""
    uid = uuid.uuid4().hex[:8]
    model = f"sticky133-{uid}"
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_engine(model, responses=True), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, engine_port, name=f"sticky133-srv-{uid}")
        headers = {"Authorization": f"Bearer {key}"}
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                     headers=headers) as client:
            first = await client.post("/v1/responses", json={"model": model, "input": "hi"})
            assert first.status_code == 200, first.text
            response_id = first.json()["id"]

            await _set_status(server_id, ServerStatus.degraded)  # the chain's server goes down
            second = await client.post(
                "/v1/responses",
                json={"model": model, "input": "again", "previous_response_id": response_id},
            )
            assert second.status_code == 503, second.text
            assert second.json()["error"]["code"] == "sticky_target_unavailable"
    finally:
        await _shutdown(engine, router)

    rows = await _log_rows(model)
    assert _shape(rows) == [
        (200, None, True),
        (503, "sticky_target_unavailable", False),
    ], _shape(rows)
    assert rows[1].model_resolved == model  # the chain state knew the model even unattempted


# --------------------------------------------------------- the Responses-API state door (#670)
# `GET`/`DELETE /v1/responses/{id}` and `POST …/cancel` are the only door that answers for a chain
# that already exists (§6.8). Their single row-writing statement was the one in `_relay`'s `finally`,
# which runs only once an engine answered — so every refusal the door made about a chain it holds
# wrote nothing, and a machine that died mid-conversation left no trace anywhere an operator looks.
# Each of these rows names the route template in `model_requested` — the same string in every test —
# so they are read back per key with `_relay_rows`, which is also what proves the rows carry the
# caller's identity.
async def test_a_chain_read_that_cannot_reach_its_engine_logs_a_refusal_row():
    """#670: the door's `502 upstream_error` becomes a null-server row, in the fleet's error
    census and on nobody's server."""
    uid = uuid.uuid4().hex[:8]
    model = f"relay670-{uid}"
    started = utcnow() - timedelta(seconds=30)  # the window the analytics read below asks about
    engine_port, router_port, dead_port = _free_port(), _free_port(), _free_port()
    engine = await _start(_make_engine(model, responses=True), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key, key_id = await _create_key_row(admin_id)
        server_id = await _create_server(admin_id, engine_port, name=f"relay670-srv-{uid}")
        headers = {"Authorization": f"Bearer {key}"}
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", headers=headers) as client:
            first = await client.post("/v1/responses", json={"model": model, "input": "hi"})
            assert first.status_code == 200, first.text
            response_id = first.json()["id"]

            # Move the engine rather than kill it: a dead port is a transport failure, whereas a
            # killed listener may also be marked degraded by the health loop and answered 503 at
            # the target instead — a different rung, refused for a different reason.
            factory = get_session_factory()
            async with factory() as session:
                row = await session.get(Server, server_id)
                assert row is not None
                row.engine_url = f"http://127.0.0.1:{dead_port}"
                session.add(row)
                await session.commit()

            got = await client.get(f"/v1/responses/{response_id}")
            assert got.status_code == 502, got.text
            assert got.json()["error"]["code"] == "upstream_error"
    finally:
        await _shutdown(engine, router)

    rows = await _relay_rows(key_id, "/v1/responses/{response_id}")
    assert _shape(rows) == [(502, "upstream_error", False)], _shape(rows)
    row = rows[0]
    assert row.model_resolved == model  # the chain record named the model without asking an engine
    assert row.pin_state == "sticky" and row.streamed is False
    assert row.queue_wait_ms is None and row.latency_ms is not None  # no queue, but the caller waited
    assert row.conversation_id is not None  # the conversation that lost its machine is named
    assert row.conversation_id == (await _log_rows(model))[0].conversation_id
    # #752: the row still names no machine in `server_id`, and names it in `relay_server_id` — the
    # channel the ruling opened so this failure reaches the machine's own row without becoming one of
    # its attempts. The served row of the same chain names none: an engine that answered left nothing
    # to say about reachability (#66).
    assert row.server_id is None and row.relay_server_id == server_id
    assert (await _log_rows(model))[0].relay_server_id is None
    async with get_session_factory()() as session:
        assert (await analytics.relay_failures_by_server(session, since=started)).get(server_id) == 1

    # The two halves of #670 in one read: the ledger sees the failure (#338's arithmetic now
    # includes this door), and it does not land on the machine's own error rate (#133).
    async with get_session_factory()() as session:
        classes = {c["error_class"] for c in
                   await analytics.errors_by_class(session, since=started, limit=500)}
        assert "upstream_error" in classes
        scoped = {c["error_class"] for c in await analytics.errors_by_class(
            session, since=started, server_ids=[server_id], limit=500)}
        assert "upstream_error" not in scoped


async def test_a_chain_whose_machine_is_offline_logs_a_refusal_row():
    """#670: a chain's server going offline is a refusal the door makes about a chain it holds —
    the 503 `sticky_target_unavailable` gets its own row, and with it the ledger can finally tell
    "this chain's machine is unavailable" apart from "this id never existed" (which stays unlogged).
    """
    uid = uuid.uuid4().hex[:8]
    model = f"offline670-{uid}"
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_engine(model, responses=True), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key, key_id = await _create_key_row(admin_id)
        server_id = await _create_server(admin_id, engine_port, name=f"offline670-srv-{uid}")
        headers = {"Authorization": f"Bearer {key}"}
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", headers=headers) as client:
            first = await client.post("/v1/responses", json={"model": model, "input": "hi"})
            assert first.status_code == 200, first.text
            response_id = first.json()["id"]

            await _set_status(server_id, ServerStatus.degraded)
            got = await client.get(f"/v1/responses/{response_id}")
            assert got.status_code == 503, got.text
            assert got.json()["error"]["code"] == "sticky_target_unavailable"
    finally:
        await _shutdown(engine, router)

    rows = await _relay_rows(key_id, "/v1/responses/{response_id}")
    assert _shape(rows) == [(503, "sticky_target_unavailable", False)], _shape(rows)
    assert rows[0].model_resolved == model and rows[0].pin_state == "sticky"
    # #752: an offline machine is named on the row that refused it, so the machine's row can say how
    # many chain reads it lost while its answered-attempt rate stays what #133 promises.
    assert rows[0].server_id is None and rows[0].relay_server_id == server_id


async def test_an_unknown_response_id_still_logs_nothing():
    """#670's boundary: 404 is an answer about the caller's id, not the router failing at a chain.

    `model_not_found` logs nothing for the same reason (#133), and this is the one refusal at this
    door a caller can produce without limit by asking for ids it does not have — #338 measured what
    a storm of refusal rows costs the Analytics window. So the fix must not turn the door's cheapest
    answer into a row-per-guess.
    """
    uid = uuid.uuid4().hex[:8]
    model = f"ghost670-{uid}"
    engine_port, router_port, dead_port = _free_port(), _free_port(), _free_port()
    engine = await _start(_make_engine(model, responses=True), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key, key_id = await _create_key_row(admin_id)
        server_id = await _create_server(admin_id, engine_port, name=f"ghost670-srv-{uid}")
        headers = {"Authorization": f"Bearer {key}"}
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", headers=headers) as client:
            first = await client.post("/v1/responses", json={"model": model, "input": "hi"})
            assert first.status_code == 200, first.text
            response_id = first.json()["id"]

            got = await client.get("/v1/responses/resp-does-not-exist")
            assert got.status_code == 404, got.text
            assert got.json()["error"]["code"] == "response_not_found"
            gone = await client.delete("/v1/responses/resp-does-not-exist")
            assert gone.status_code == 404, gone.text
            cancelled = await client.post("/v1/responses/resp-does-not-exist/cancel")
            assert cancelled.status_code == 404, cancelled.text

            # The control: the same route, on the same template, refusing for a reason that is the
            # router's, must write its row — otherwise "the 404s wrote nothing" would also be true
            # of a door that never writes anything at all.
            factory = get_session_factory()
            async with factory() as session:
                row = await session.get(Server, server_id)
                assert row is not None
                row.engine_url = f"http://127.0.0.1:{dead_port}"
                session.add(row)
                await session.commit()
            failed = await client.get(f"/v1/responses/{response_id}")
            assert failed.status_code == 502, failed.text
    finally:
        await _shutdown(engine, router)

    rows = await _relay_rows(key_id, "/v1/responses/{response_id}")
    assert _shape(rows) == [(502, "upstream_error", False)], _shape(rows)
    assert await _relay_rows(key_id, "/v1/responses/{response_id}/cancel") == []


async def test_a_chain_with_an_unreadable_engine_key_logs_server_misconfigured():
    """#247's fault at this door wrote no row either: the router could not build the client for
    the machine that owns the chain, which is the door failing, so it is a refusal row like the
    others — same class the dispatch door writes for the same fault."""
    uid = uuid.uuid4().hex[:8]
    model = f"key670-{uid}"
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_engine(model, responses=True), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key, key_id = await _create_key_row(admin_id)
        server_id = await _create_server(admin_id, engine_port, name=f"key670-srv-{uid}")
        headers = {"Authorization": f"Bearer {key}"}
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", headers=headers) as client:
            first = await client.post("/v1/responses", json={"model": model, "input": "hi"})
            assert first.status_code == 200, first.text
            response_id = first.json()["id"]

            factory = get_session_factory()
            async with factory() as session:  # a key id this router does not accept (#247)
                row = await session.get(Server, server_id)
                assert row is not None
                row.engine_api_key_enc = "lrk1:deadbeef:not-a-ciphertext"
                session.add(row)
                await session.commit()

            got = await client.get(f"/v1/responses/{response_id}")
            assert got.status_code == 500, got.text
            assert got.json()["error"]["code"] == "server_misconfigured"
    finally:
        await _shutdown(engine, router)

    rows = await _relay_rows(key_id, "/v1/responses/{response_id}")
    assert _shape(rows) == [(500, "server_misconfigured", False)], _shape(rows)
    assert rows[0].model_resolved == model


# ------------------------------------------------------------- the request-side ceiling (#751)
async def _chunked_body(chunks: int, size: int):
    """An async body with no `Content-Length`, so the cap is caught by the post-read check.

    The announced-`Content-Length` refusal never reads the body, so it cannot show the other half of
    `_read_body`; a chunked upload is the case where the router has already taken bytes into memory
    when it decides they were too many. Both refusals have to write, or the count depends on whether
    the client happened to announce its size.
    """
    for _ in range(chunks):
        yield b"x" * size


async def test_an_oversized_body_logs_one_null_server_row():
    """#751's ruling: the request-side ceiling writes a row, on both of its refusal paths.

    The answer-side ceiling (`max_response_body_bytes`, #266) has recorded its refusals since it
    shipped, and `docs/api.md` presents the two caps as one pair — so an operator could count how often
    an engine's answer outgrew the buffer and could not count how often a client's upload outgrew the
    ceiling they themselves set. This is the request cap joining the `queue_full` family: a router-side
    protection, one null-server row per refusal.

    `model_requested` is the route template, because the body was refused unread and the model name is
    genuinely not known — the same convention the Responses-API state door uses, and why these rows are
    found by key rather than by model.
    """
    uid = uuid.uuid4().hex[:8]
    model = f"oversize-{uid}"
    router_port = _free_port()
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key, key_id = await _create_key_row(admin_id)
        with _settings(max_request_body_bytes=4096):
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
                big = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {key}"},
                    json={"model": model, "messages": [{"role": "user", "content": "x" * 8_000}]},
                )
                assert big.status_code == 413, big.text
                assert big.json()["error"]["code"] == "request_too_large"

                chunked = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {key}"},
                    content=_chunked_body(4, 2_048),
                )
                assert chunked.status_code == 413, chunked.text
                assert chunked.json()["error"]["code"] == "request_too_large"

                # The bound must not become a door that cannot be walked through: a body under it is
                # still routed, and routing this one fails on a dead engine, not on size.
                small = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {key}"},
                    json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
                )
                assert small.status_code == 404, small.text
    finally:
        await _shutdown(router)

    rows = await _relay_rows(key_id, "/v1/chat/completions")
    assert _shape(rows) == [(413, "request_too_large", False),
                            (413, "request_too_large", False)], _shape(rows)
    for row in rows:
        assert row.server_id is None, "a refusal the router made about a body names no machine (#133)"
        assert row.model_resolved is None and row.virtual_profile is None
        assert row.status == 413, "the caller was answered, so this is not a status-0 row"
        assert row.error_class == "request_too_large", "the same word the envelope carries (#432)"
        assert row.auth_source == "key" and row.key_id == key_id
        assert row.user_id == await _admin_id()
        assert row.queue_wait_ms is None, "refused before the queue existed"
        assert row.streamed is False
        assert row.pin_state is None and row.model_status is None
        assert row.client_ip is not None, "the address is what makes an oversized-upload client visible"


async def test_an_oversized_keyless_body_writes_its_row_as_keyless():
    """The public door's ceiling writes too, and says so: `auth_source = anonymous`, no key id.

    #208's keyless cap is the one request-size limit that differs by caller, so it is the refusal an
    operator most needs to count — a stranger pushing 1 MiB bodies at an open door. The row's shape is
    the credentialed one except for attribution, which follows the request: no key, no key id, and
    `auth_source` stating positively that there was no credential rather than leaving it blank (#208).

    The switch is opened with its address cap on purpose: `anonymous_access_allowed` reads the pair, so
    a test that reaches the admitted state has satisfied the rule rather than edited one checkbox — and
    this suite boots with that cap at 0, which is what turned the request into a 401 before it was set.
    """
    uid = uuid.uuid4().hex[:8]
    model = f"keyless-size-{uid}"
    baseline = await _last_log_id()
    router_port = _free_port()
    router = await _start(router_app, router_port)
    try:
        with _settings(allow_anonymous_access=True, rate_limit_per_ip_unauth_per_min=60,
                       anonymous_max_request_body_bytes=4096):
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
                big = await client.post(
                    "/v1/chat/completions",
                    json={"model": model, "messages": [{"role": "user", "content": "x" * 8_000}]},
                )
                assert big.status_code == 413, big.text
                assert "without a client key" in big.json()["error"]["message"]
    finally:
        await _shutdown(router)

    # Keyed by row id rather than by `key_id IS NULL`: this file's DB outlives one test, and a
    # keyless row for the same route from another module would otherwise read as a second refusal
    # here. The route is also this test's, but the id is exact.
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        rows = list((await session.exec(
            select(RequestLog).where(RequestLog.id > baseline,
                                     RequestLog.model_requested == "/v1/chat/completions")
        )).all())
    assert _shape(rows) == [(413, "request_too_large", False)], _shape(rows)
    assert rows[0].auth_source == "anonymous"
    assert rows[0].key_id is None and rows[0].user_id is None, "no credential, so nothing to attribute"
    assert rows[0].key_priority is None, "a keyless request has no key priority to record (#208)"


# --------------------------------------------------------------------------- realtime refusals
def _ws_uri(port: int, model: str) -> str:
    return f"ws://127.0.0.1:{port}/v1/realtime?model={model}"


async def _connect(router_port: int, model: str, key: str):
    return await connect(_ws_uri(router_port, model),
                         additional_headers={"Authorization": f"Bearer {key}"}, close_timeout=3)


async def _denial(router_port: int, model: str, key: str):
    """Attempt a handshake that must be denied; returns (status, error-object, headers)."""
    try:
        ws = await _connect(router_port, model, key)
    except InvalidStatus as exc:
        return exc.response.status_code, json.loads(exc.response.body)["error"], exc.response.headers
    await ws.close()
    raise AssertionError("expected the handshake to be denied")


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


async def test_realtime_handshake_denials_log_only_capacity_refusals():
    """A denied handshake never upgrades, but the 503 `model_unavailable` denial is an HTTP
    denial the client sees in its status histogram: it gets the same null-server row an HTTP
    request would. 404 denials (unknown model) log nothing, exactly like the HTTP surface."""
    uid = uuid.uuid4().hex[:8]
    ghost, noexist = f"rt133-ghost-{uid}", f"rt133-noexist-{uid}"
    router_port = _free_port()
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        await _create_unavailable_server(admin_id, f"rt133-dead-{uid}", ghost)

        status, err, headers = await _denial(router_port, ghost, key)
        assert (status, err["code"]) == (503, "model_unavailable")
        assert "retry-after" in headers  # denial carries it as a real HTTP header, like /v1

        status, err, _ = await _denial(router_port, noexist, key)
        assert (status, err["code"]) == (404, "model_not_found")
    finally:
        await _shutdown(router)

    rows = await _log_rows(ghost)
    assert _shape(rows) == [(503, "model_unavailable", False)], _shape(rows)
    assert rows[0].user_id == await _admin_id()
    assert await _log_rows(noexist) == []


async def test_realtime_turn_refusal_logs_null_server_row():
    """A busy server (max_concurrent=1, slow engine) refuses the second session's turn with
    503 `queue_full` — an `error` event, and the same null-server refusal row the HTTP path
    writes. The session survives the refusal and the first turn keeps its served row."""
    uid = uuid.uuid4().hex[:8]
    model = f"rt133-slow-{uid}"
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_engine(model, slow_s=1.0), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        await _create_server(admin_id, engine_port, name=f"rt133-srv-{uid}", max_concurrent=1)
        wsA = await _connect(router_port, model, key)
        try:
            a_done = asyncio.create_task(_turn(wsA, input="hi"))  # holds the slot ~1 s
            await asyncio.sleep(0.15)
            wsB = await _connect(router_port, model, key)
            try:
                with _settings(queue_global_depth=0):
                    b_events = await _turn(wsB, input="hi")
                assert b_events[-1]["type"] == "error", b_events
                assert b_events[-1]["error"]["code"] == "queue_full"
                a_events = await a_done
                assert a_events[-1]["type"] == "response.completed", a_events
            finally:
                await wsB.close()
        finally:
            await wsA.close()
    finally:
        await _shutdown(engine, router)

    rows = await _log_rows(model)
    assert sorted(_shape(rows), key=lambda t: t[0]) == sorted(
        [(200, None, True), (503, "queue_full", False)], key=lambda t: t[0]
    ), _shape(rows)  # A's turn: served, server-attributed as always; B's refusal: null server
    refusal = next(r for r in rows if r.server_id is None)
    assert refusal.model_resolved == model and refusal.queue_wait_ms is not None
    # #215: a realtime turn is a streamed turn — the refusal sits beside its served siblings in
    # the per-transport split rather than reading as plain HTTP traffic.
    assert refusal.streamed is True
    served_row = next(r for r in rows if r.server_id is not None)
    assert served_row.streamed is True


# --------------------------------------------------------------------------- analytics split
def _seed_unit() -> dict:
    """One fresh server + four log rows in one window: two refusals (different classes),
    one served attempt, one engine-attempt failure. Structural isolation: only these rows
    land after `since`, and only one server id is attributed."""
    tag = uuid.uuid4().hex[:10]
    model = f"unit133-{tag}"
    info: dict = {}

    async def _go() -> None:
        await flush_logs()          # drain anything older so the window is exactly this fixture
        await asyncio.sleep(0.01)   # keep `since` strictly after every pending stamp
        since = utcnow()
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(
                select(User).where(User.username == ADMIN_USER)
            )).first()
            if admin is None:  # same bootstrap idiom as test_admin_errors
                admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                             is_admin=True)
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            server = Server(owner_id=admin.id, name=f"unit133-srv-{tag}",
                            connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE)
            session.add(server)
            await session.commit()
            await session.refresh(server)
            rows = [
                # (server, status, error_class, latency, streamed) — the refusals deliberately
                # differ in transport (#215) so the split is exercised, not just the total.
                (None, 503, "queue_full", None, True),
                (None, 504, "queue_timeout", None, False),
                (server.id, 200, None, 120, False),
                (server.id, 502, "warm_probe_failed", 80, True),
            ]
            for i, (sid, status, cls, latency, streamed) in enumerate(rows):
                session.add(RequestLog(
                    ts=since + timedelta(seconds=i + 1),
                    server_id=sid, model_requested=model,
                    model_resolved=model if sid is not None else None,
                    user_id=admin.id, status=status, error_class=cls, latency_ms=latency,
                    streamed=streamed,
                ))
            await session.commit()
            info.update(since=since, model=model, user_id=admin.id, server_id=server.id)

    asyncio.run(_go())
    return info


def test_analytics_splits_refusals_from_server_attempts():
    """Window aggregates count refusals (`summary.refusals`, unscoped `errors_by_class`),
    `refusals_by_model` groups them by the model name the client asked for, and per-server
    views never show the null-server rows."""
    seed = _seed_unit()
    kw = {"since": seed["since"], "user_id": seed["user_id"]}

    async def _go() -> None:
        async with get_session_factory()() as session:
            summary = await analytics.summary(session, **kw)
            assert summary["total"] == 4          # refusals count in the window total
            assert summary["errors"] == 3         # both refusals + the failed attempt
            assert summary["refusals"] == 2       # ... and are reported separately
            assert summary["refusals_streamed"] == 1  # #215: one of them arrived on a stream

            by_server = await analytics.usage_by_server(session, **kw)
            mine = [g for g in by_server if g["server_id"] == seed["server_id"]]
            assert mine and mine[0]["count"] == 2          # served + failed attempt
            assert all(g["server_id"] is not None for g in by_server)  # no null group, ever

            by_routing = await analytics.routing_by_server(session, **kw)
            assert all(g["server_id"] is not None for g in by_routing)

            classes = await analytics.errors_by_class(session, **kw)  # unscoped = fleet view
            by_cls = {c["error_class"]: c["count"] for c in classes}
            assert by_cls == {
                "queue_full": 1, "queue_timeout": 1, "warm_probe_failed": 1,
            }
            scoped = await analytics.errors_by_class(
                session, since=seed["since"], user_id=seed["user_id"],
                server_ids=[seed["server_id"]],
            )  # scoped to a server: the refusals drop out — they are not its failures
            assert [c["error_class"] for c in scoped] == ["warm_probe_failed"]

            refusals = await analytics.refusals_by_model(session, **kw)
            mine = {r["error_class"]: r for r in refusals if r["model"] == seed["model"]}
            assert mine["queue_full"]["count"] == 1 and mine["queue_timeout"]["count"] == 1
            # #215: the transport half of each group, so a stream-only refusal is queryable
            assert mine["queue_full"]["streamed"] == 1 and mine["queue_timeout"]["streamed"] == 0
            assert all(r["last_ts"] is not None for r in mine.values())

    asyncio.run(_go())


def _seed_page() -> dict:
    """Heavy refusal mix on a dedicated model name (page/REST lists rank by count, and the
    suite's other refusals are all count-1 groups) plus one served row beside it."""
    tag = uuid.uuid4().hex[:10]
    model = f"page133-{tag}"
    info: dict = {}

    async def _go() -> None:
        await flush_logs()
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(
                select(User).where(User.username == ADMIN_USER)
            )).first()
            if admin is None:
                admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                             is_admin=True)
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            server = Server(owner_id=admin.id, name=f"page133-srv-{tag}",
                            connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE)
            session.add(server)
            await session.commit()
            await session.refresh(server)
            now = utcnow()
            for i in range(30):
                session.add(RequestLog(
                    ts=now + timedelta(seconds=i), server_id=None, model_requested=model,
                    user_id=admin.id, status=503, error_class="queue_full",
                ))
            session.add(RequestLog(
                ts=now + timedelta(seconds=40), server_id=server.id,
                model_requested=model, model_resolved=model, user_id=admin.id,
                status=200, latency_ms=100,
            ))
            await session.commit()
            info.update(model=model, server_id=server.id)

    asyncio.run(_go())
    return info


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def test_analytics_page_and_rest_surface_refusals():
    """The SSR analytics page carries the *Refusals by model* table + the stats chip, and
    `GET /admin/api/v1/analytics/refusals` answers with the same grouping — the record of
    capacity loss an outage used to erase."""
    seed = _seed_page()
    model = seed["model"]
    with TestClient(app=router_app) as c:
        _login(c)

        page = c.get("/analytics?window=1")
        assert page.status_code == 200
        assert "Refusals by model" in page.text
        assert "Refused pre-dispatch" in page.text   # the summary chip is present
        assert model in page.text                    # the heavy refusal group is shown

        r = c.get("/admin/api/v1/analytics/refusals?window=1h")
        assert r.status_code == 200
        entries = r.json()
        mine = [e for e in entries if e["model"] == model]
        assert mine and mine[0]["error_class"] == "queue_full" and mine[0]["count"] == 30

        s = c.get("/admin/api/v1/analytics/summary?window=1h")
        assert s.status_code == 200 and s.json()["refusals"] >= 30

        assert c.get("/admin/api/v1/analytics/refusals?window=1h").status_code == 200


# --------------------------------------------------------------------------- ts stamping (#155)
async def _rows_resolved(model: str) -> list[RequestLog]:
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        return list((await session.exec(
            select(RequestLog).where(RequestLog.model_resolved == model)
        )).all())


async def test_completion_row_ts_is_stamped_at_completion_not_flush(monkeypatch):
    """#155: a completion row's `ts` is the request's finish time, not the bulk flush's.
    If `ts` fell to the column default, `RequestLog(**row)` would evaluate `utcnow` at the
    next flush (~2 s later) and a whole batch would share one stamp — sub-2 s timeline
    forensics impossible. A fixed request-path clock makes the two cases exact: the row
    must carry the fixed stamp, never the real flush time."""
    uid = uuid.uuid4().hex[:8]
    model = f"stamp155-{uid}"
    engine_port, router_port = _free_port(), _free_port()
    stamp = utcnow() - timedelta(hours=1)  # reachable only through the request path
    monkeypatch.setattr(proxy_routes, "utcnow", lambda: stamp)
    engine = await _start(_make_engine(model), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        await _create_server(admin_id, engine_port, name=f"stamp155-srv-{uid}")
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
            r = await _chat(client, key, model)
            assert r.status_code == 200, r.text
    finally:
        await _shutdown(engine, router)

    rows = await _log_rows(model)
    assert _shape(rows) == [(200, None, True)], _shape(rows)
    assert rows[0].ts.replace(tzinfo=None) == stamp.replace(tzinfo=None)


async def test_relayed_responses_rows_are_ts_stamped(monkeypatch):
    """`_relay` (Responses-API passthrough) enqueues its row directly and gets the same
    #155 stamp. Both the routed POST row and the relayed GET row (engine 404 forwarded
    verbatim) must carry the fixed request-path clock, never the flush clock."""
    uid = uuid.uuid4().hex[:8]
    model = f"relay155-{uid}"
    engine_port, router_port = _free_port(), _free_port()
    stamp = utcnow() - timedelta(hours=1)
    monkeypatch.setattr(proxy_routes, "utcnow", lambda: stamp)
    engine = await _start(_make_engine(model, responses=True), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        await _create_server(admin_id, engine_port, name=f"relay155-srv-{uid}")
        headers = {"Authorization": f"Bearer {key}"}
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", headers=headers) as client:
            first = await client.post("/v1/responses", json={"model": model, "input": "hi"})
            assert first.status_code == 200, first.text
            got = await client.get(f"/v1/responses/{first.json()['id']}")
            assert got.status_code == 404, got.text  # the stub has no GET route; forwarded verbatim
    finally:
        await _shutdown(engine, router)

    rows = await _rows_resolved(model)
    assert [(r.status, r.model_requested) for r in rows] == sorted([
        (200, model), (404, "/v1/responses/{response_id}"),
    ]), [(r.status, r.model_requested) for r in rows]
    assert all(r.ts.replace(tzinfo=None) == stamp.replace(tzinfo=None) for r in rows)
