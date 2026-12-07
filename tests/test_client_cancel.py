"""A client that vanishes is cancelled out of the queue (#169) and out of the attempt (#322),
and its hang-up inside the warm gate's wait is attributed to it rather than to the engine (#361).

The B4a lesson (#156): under overload the router kept tens of thousands of queue
entries for clients that had already gone — queue capacity and warm-up effort spent on
responses nobody awaited. Cancel-on-disconnect (default on, `cancel_queued_on_disconnect`)
drops a queued waiter as soon as its ASGI transport reports `http.disconnect`:
`499 client_cancelled` lands in the requestlog as a null-server refusal row (#133 shape,
its own fault bucket for #134), and the queue depth frees for connected waiters.

The tests cover both halves of the explicit rule #169 demands:
- cancelled **while queued** — a raw socket closes mid-queue and the entry disappears
  within a few poll cycles (real uvicorn, real sockets, no mocks);
- **the granted slot outranks the queued poller** — a request that already holds its slot
  is not cancelled by *that* poller, even when the signal fires simultaneously;
plus the queued kill switch (`cancel_queued_on_disconnect=False` restores the pre-#169
dispatch-anyway behaviour) and queue-order integrity around a cancelled waiter.

#322 extended the same watch **over the dispatched attempt**, because #169's boundary cost
engine time: #321 measured a two-slot `2080ti` spending 900 of its 671 engine seconds on
callers who had already timed out. So this file also covers:
- abandoned **dispatch** — a client whose own timeout fires mid-attempt gets the slot back
  within one poll, with one attributed `499 client_cancelled` row and the engine asked once;
- its kill switch (`cancel_inflight_on_disconnect=False`), which is also the only way the third
  state is reached today — no client to poll — and must never read as a disconnect;
- the two switches being independent: with only the queued one off, a vanished waiter is still
  granted its slot and then abandoned a poll later.

**#404** widens that attribution to the other two waits the gate spends — polling out a load the engine
said it was doing (`loading_timeout`), and queueing behind another model's probe on the same machine
(`probe_busy`) — because #361's read sat inside the `probe_failed` branch and the other verdicts reached
the same `continue` without it. The rule the two tests share: the class follows **the wait**, not the
verdict, and a verdict that spent no time at all (`cooldown`) gets no abandon row because nothing was
abandoned. What widens the row does not widen the memory: `loading_timeout` still books #312's
load-failure record, and whether an abandoned wait should book it is #602's question.

**#361** covers the third phase, which neither switch watches: the warm-handoff gate's wait (#103)
runs *after* the slot grant and *before* the engine call, so #322's poller is not running across it.
A caller that hangs up during it leaves the row behind — and on 2026-11-05 `2080ti` that row was a
`502 warm_probe_failed` charging a 5xx to a machine that had only been warming (`warm_gate_ms`
180 052, the client gone sixty seconds earlier). The tests below pin the correction: the row is the
caller's own class with the machine and its gate window kept, the wait itself still runs to
`warm_probe_timeout_s` because #360 holds the question of whether it should end early, and the
attribution is not governed by #322's kill switch — that switch decides whether the watch *acts*,
not which class a departed caller's row gets.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import time
import uuid
from datetime import timedelta

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient  # noqa: F401  (mirrors test_refusal_log's harness imports)
from sqlmodel import select

from buncha_ai import models
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app as router_app
from buncha_ai.models import (
    CLIENT_CANCELLED,
    ClientKey,
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    ShareScope,
    User,
    utcnow,
)
from buncha_ai.monitor import analytics
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.proxy.errors import OpenAIAPIError
from buncha_ai.routing import warmth
from buncha_ai.routing.log_writer import flush_logs
from buncha_ai.routing.metrics import metrics_registry
from buncha_ai.routing.scheduler import acquire_slot, scheduler_registry
from buncha_ai.security import hash_password

# Long set (#354): 26.3 s measured — each test pays real argon2 hashes and waits on real router timers
# (the #361 pair waits out a whole `warm_probe_timeout_s`, which is the point of them).
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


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


async def _seed_admin() -> int:
    """Bootstrap admin + tables before app startup (startup skips the bootstrap once a
    user exists)."""
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(models.SQLModel.metadata.create_all)
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        if admin is None:
            admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                         is_admin=True)
            session.add(admin)
            await session.commit()
            await session.refresh(admin)
        return admin.id


async def _create_key(user_id: int) -> str:
    raw = generate_client_key()
    factory = get_session_factory()
    async with factory() as session:
        session.add(ClientKey(
            user_id=user_id, name="cancel-key", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False,
        ))
        await session.commit()
    return raw


async def _create_server(owner_id: int, engine_port: int, *, name: str,
                         max_concurrent: int | None = None,
                         single_model_mode: bool = False) -> int:
    """A live direct server discovered from the mock engine (real routing shape).

    `single_model_mode=True` makes it a one-resident-model host, which is what puts the warm
    handoff gate (#103) on the request path — the phase #361 is about.
    """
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


async def _bare_server(owner_id: int, name: str, max_concurrent: int) -> Server:
    """A server row for pure-scheduler tests: no discovery, no engine — the queue
    mechanics under test read only the scheduler built from this row."""
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url="http://127.0.0.1:9/", share_scope=ShareScope.all,
            max_concurrent=max_concurrent,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
    return server


def _make_engine(model: str, slow_s: float,
                 hits: dict[str, int] | None = None) -> FastAPI:
    """Mock engine advertising one model; every completion takes `slow_s` so slots stay
    held while other clients queue. `hits` counts the completions it was actually asked to
    answer, which is how #322 sees that an abandoned attempt is not repeated elsewhere."""
    app = FastAPI(openapi_url=None)

    @app.get("/v1/models")
    async def _models():
        return {"object": "list", "data": [{"id": model, "object": "model", "owned_by": "mock"}]}

    @app.post("/v1/chat/completions")
    async def _chat(request: Request):
        body = await request.json()
        if hits is not None:
            hits["asked"] += 1
        if slow_s:
            await asyncio.sleep(slow_s)
        return {
            "id": "chatcmpl-1", "object": "chat.completion", "model": body.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    return app


def _make_never_engine(model: str, hits: dict[str, int]) -> FastAPI:
    """An opaque one-resident-model engine that advertises `model` and then **never answers** a
    completion: every completion request sleeps past the router's probe timeout. That is the
    `2080ti` shape from #361's run — a JIT engine carrying a load that outlives the caller's own
    timeout, so the warm gate's wait, not the generation, is what holds the slot.

    The sleep is 4 s: longer than the 3 s `warm_probe_timeout_s` these tests set (so the router's
    probe genuinely times out) and short enough that `_shutdown`'s 5 s bound still drains the
    engine cleanly. `hits` counts what the engine was asked, so a test can say the gate probed once.
    """
    app = FastAPI(openapi_url=None)

    @app.get("/v1/models")
    async def _models():
        return {"object": "list", "data": [{"id": model, "object": "model", "owned_by": "mock"}]}

    @app.post("/v1/chat/completions")
    async def _chat(request: Request):
        body = await request.json()
        hits["asked"] += 1
        await asyncio.sleep(4.0)
        return {
            "id": "chatcmpl-1", "object": "chat.completion", "model": body.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    return app


def _make_loading_engine(model: str, hits: dict[str, int]) -> FastAPI:
    """An LM-Studio-like one-resident-model engine that reports `model` as **loading forever**.

    #404's worse half: an engine that answers a cold model with "loading" and never finishes —
    #312's own example is LM Studio. The gate reads that native state and polls it out to
    `warm_wait_timeout_s` without ever probing, so this is a hold-out that touches no engine at all,
    and the rich `state` object is what makes the fingerprinter classify the mock as LM Studio and
    Tier 1 read it as native load state.
    """
    app = FastAPI(openapi_url=None)

    @app.get("/v1/models")
    async def _models():
        return {"object": "list", "data": [{"id": model, "object": "model", "owned_by": "mock"}]}

    @app.get("/api/v0/models")
    async def _native_models():
        return {"data": [{"id": model, "type": "llm", "state": "loading", "publisher": "mock",
                          "max_context_length": 4096}]}

    @app.post("/v1/chat/completions")
    async def _chat(request: Request):
        body = await request.json()
        hits["asked"] += 1
        return {
            "id": "chatcmpl-1", "object": "chat.completion", "model": body.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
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
    """(status, error_class, server-attributed?) — the #133 reconciliation tuple."""
    return [(r.status, r.error_class, r.server_id is not None) for r in rows]


async def _chat(client: httpx.AsyncClient, key: str, model: str) -> httpx.Response:
    return await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "messages": [{"role": "user", "content": "hello"}]},
    )


def _raw_queued_request(port: int, key: str, model: str) -> socket.socket:
    """A real HTTP/1.1 client that sends its request and then never reads — the raw
    socket is the disconnect instrument: close() is the client vanishing mid-queue.
    """
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": "hello"}]})
    head = (
        "POST /v1/chat/completions HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Authorization: Bearer {key}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body.encode())}\r\n"
        "Connection: close\r\n\r\n"
    )
    s = socket.create_connection(("127.0.0.1", port), timeout=15)
    s.sendall(head.encode() + body.encode())
    return s


async def _wait_sched(server_id: int, cond, max_wait_s: float = 10.0):
    """Poll the live scheduler for a saturated server until `cond` holds."""
    deadline = time.monotonic() + max_wait_s
    while time.monotonic() < deadline:
        sched = scheduler_registry.peek(server_id)
        if sched is not None and cond(sched):
            return sched
        await asyncio.sleep(0.05)
    sched = scheduler_registry.peek(server_id)
    raise AssertionError(
        f"scheduler never reached state (active={getattr(sched, 'active', None)} "
        f"queued={getattr(sched, 'queued', None)})"
    )


# --------------------------------------------------------------------------- live cancel via real sockets
async def test_client_socket_close_cancels_queued_waiter():
    """A + B + C on a max_concurrent=1 server: A holds the slot (slow engine), B and C
    queue. C's raw socket closes mid-queue -> C is cancelled within a few poll cycles
    (499 `client_cancelled`, null-server row carrying its queue wait, no engine attempt)
    while the still-connected B survives and succeeds."""
    uid = uuid.uuid4().hex[:8]
    model = f"cc-{uid}"
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_engine(model, slow_s=1.5), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _seed_admin()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, engine_port,
                                         name=f"cc-srv-{uid}", max_concurrent=1)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                     timeout=30) as c:
            holder = asyncio.create_task(_chat(c, key, model))  # occupies the only slot
            await _wait_sched(server_id, lambda s: s.active == 1)
            waiter = asyncio.create_task(_chat(c, key, model))  # queue #1 — must survive
            await _wait_sched(server_id, lambda s: s.queued == 1)

            sock = _raw_queued_request(router_port, key, model)  # queue #2 — will vanish
            await _wait_sched(server_id, lambda s: s.queued == 2)
            sock.close()  # the client disconnects while still queued

            # Cancellation lands within a few poll cycles (poll interval is 0.25 s).
            await _wait_sched(server_id, lambda s: s.queued == 1, max_wait_s=4.0)

            r_hold = await holder
            r_wait = await waiter
            assert r_hold.status_code == 200
            assert r_wait.status_code == 200  # the connected waiter got the freed order
        sched = await _wait_sched(server_id, lambda s: s.active == 0 and s.queued == 0)
    finally:
        await _shutdown(engine, router)

    rows = await _log_rows(model)
    assert sorted(_shape(rows)) == [
        (200, None, True),
        (200, None, True),
        (499, "client_cancelled", False),  # the null-server refusal row (#133 shape)
    ], _shape(rows)
    cancel = next(r for r in rows if r.status == 499)
    assert cancel.error_class == "client_cancelled"  # its own fault bucket (#134)
    assert cancel.queue_wait_ms is not None          # it really waited in the queue
    assert cancel.latency_ms is None                 # ...and never reached an engine
    assert sched is not None and sched.queued == 0 and sched.active == 0


async def test_kill_switch_restores_dispatch_anyway():
    """`cancel_queued_on_disconnect=False` routes exactly as before #169: the vanished
    client stays queued, eventually gets its slot, and the dispatch completes (the dead
    response is dropped by the transport, the row is a normal 200).

    #322 gave the dispatched phase its own switch, so "pre-#169 exactly" now needs both off:
    with only the queued one off, the vanished waiter is still granted and then cancelled as
    soon as it holds its slot — that combination is the next test."""
    uid = uuid.uuid4().hex[:8]
    model = f"ccoff-{uid}"
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_engine(model, slow_s=1.5), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _seed_admin()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, engine_port,
                                         name=f"ccoff-srv-{uid}", max_concurrent=1)
        with _settings(cancel_queued_on_disconnect=False, cancel_inflight_on_disconnect=False):
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                         timeout=30) as c:
                holder = asyncio.create_task(_chat(c, key, model))
                await _wait_sched(server_id, lambda s: s.active == 1)
                waiter = asyncio.create_task(_chat(c, key, model))
                await _wait_sched(server_id, lambda s: s.queued == 1)
                sock = _raw_queued_request(router_port, key, model)
                await _wait_sched(server_id, lambda s: s.queued == 2)
                sock.close()
                # Several poll intervals past where #169 would have cancelled it:
                # with the switch off the waiter is still in the queue.
                await asyncio.sleep(0.8)
                sched = scheduler_registry.peek(server_id)
                assert sched.queued == 2
                r_hold = await holder
                r_wait = await waiter
                assert r_hold.status_code == 200 and r_wait.status_code == 200
            await _wait_sched(server_id, lambda s: s.active == 0 and s.queued == 0)
    finally:
        await _shutdown(engine, router)

    rows = await _log_rows(model)
    # All three dispatched: the vanished client completed too — pre-#169 behavior exactly.
    assert sorted(_shape(rows)) == [
        (200, None, True), (200, None, True), (200, None, True),
    ], _shape(rows)


async def test_queued_switch_off_still_cancels_once_granted():
    """The two switches are independent, and half-off is a state an operator can reach: with
    `cancel_queued_on_disconnect=False` the vanished client keeps its queue entry (so it is not
    dropped out of the order), but the dispatched watch — on by default since #322 — ends the
    attempt as soon as it holds the slot. That gap is exactly #321's ghost work: the caller had
    gone long before the grant, and the engine spent its seconds anyway."""
    uid = uuid.uuid4().hex[:8]
    model = f"ccmix-{uid}"
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_engine(model, slow_s=1.5), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _seed_admin()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, engine_port,
                                         name=f"ccmix-srv-{uid}", max_concurrent=1)
        with _settings(cancel_queued_on_disconnect=False):
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                         timeout=30) as c:
                holder = asyncio.create_task(_chat(c, key, model))
                await _wait_sched(server_id, lambda s: s.active == 1)
                sock = _raw_queued_request(router_port, key, model)
                await _wait_sched(server_id, lambda s: s.queued == 1)
                sock.close()
                await asyncio.sleep(0.8)  # several polls past where #169 would have dropped it
                sched = scheduler_registry.peek(server_id)
                assert sched is not None and sched.queued == 1, "the queued switch is off"

                r_hold = await holder
                assert r_hold.status_code == 200
                # Granted at the drain, cancelled a poll later: the slot does not stay held.
                await _wait_sched(server_id, lambda s: s.active == 0 and s.queued == 0)
    finally:
        await _shutdown(engine, router)

    rows = await _log_rows(model)
    # Two rows only: one served, one abandoned after its grant — never a retried attempt.
    assert sorted(_shape(rows)) == [
        (200, None, True), (499, CLIENT_CANCELLED, True),
    ], _shape(rows)


# --------------------------------------------------------------------------- #322: the dispatched phase
async def test_abandoned_dispatch_returns_its_slot_and_names_the_caller():
    """#322: a client that hangs up **after** its slot was granted no longer owns that slot for
    the rest of the engine's answer. One request on a max_concurrent=1 server whose engine takes
    3 s to answer, with the client's own timeout at 0.4 s — the shape #321 measured on `2080ti`
    (client gave up at 120 s, engine held the slot to its 300 s read timeout). The router must
    notice within a poll interval, hand the slot back while the engine is still working, ask that
    engine once (a caller that is gone is not a reason to try another machine), and write one row
    that names the machine it held — unlike #169's null-server refusal.
    """
    uid = uuid.uuid4().hex[:8]
    model = f"cd-{uid}"
    hits: dict[str, int] = {"asked": 0}
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_engine(model, slow_s=3.0, hits=hits), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _seed_admin()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, engine_port,
                                         name=f"cd-srv-{uid}", max_concurrent=1)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                     timeout=0.4) as c:
            with pytest.raises(httpx.TimeoutException):
                await _chat(c, key, model)
        # Measured from the moment the client is gone (its socket closes as the `async with`
        # exits): the poll interval is 0.25 s, so a watching router frees the slot well inside
        # 2 s. Pre-#322 the slot stayed held until the engine answered at ~3 s, so this wait
        # *is* the measurement — it is the difference between a cancelled attempt and #321's
        # ghost work.
        await _wait_sched(server_id, lambda s: s.active == 0, max_wait_s=2.0)
    finally:
        await _shutdown(engine, router)

    assert hits["asked"] == 1, f"the walk went back to an engine after its caller left: {hits}"
    rows = await _log_rows(model)
    assert _shape(rows) == [(499, CLIENT_CANCELLED, True)], _shape(rows)
    row = rows[0]
    assert row.server_id == server_id, "#322's row names the machine that was held (#321)"
    assert row.error_class == CLIENT_CANCELLED, "the same bucket #169 uses while queued"
    # The attempt's real wall time is the capacity that caller cost; it must be well short of
    # the engine's 3 s answer, which is the proof the row was written at the cancel.
    assert row.latency_ms is not None and 300 <= row.latency_ms < 2_500, row.latency_ms
    assert row.queue_wait_ms is not None and row.queue_wait_ms < 100, (
        f"it never queued: {row.queue_wait_ms}")
    assert metrics_registry.peek(server_id) is None, (
        "a caller leaving is not an engine fault: no EWMA sample, no outcome, no demotion")


async def test_kill_switch_lets_an_abandoned_dispatch_run_on():
    """`cancel_inflight_on_disconnect=False` is #322's kill switch — and the only way the
    third state is reached today: with the switch off there is **no client to poll**, and that
    must never read as a disconnect, or every router-authored load (#334's pre-warm arriving
    through #315's queue) would cancel the instant it started. The attempt therefore runs to
    the engine's answer exactly as before #322: the slot is held for the whole generation and
    the row is a plain served 200.
    """
    uid = uuid.uuid4().hex[:8]
    model = f"cdoff-{uid}"
    hits: dict[str, int] = {"asked": 0}
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_engine(model, slow_s=1.5, hits=hits), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _seed_admin()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, engine_port,
                                         name=f"cdoff-srv-{uid}", max_concurrent=1)
        with _settings(cancel_inflight_on_disconnect=False):
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                         timeout=0.4) as c:
                with pytest.raises(httpx.TimeoutException):
                    await _chat(c, key, model)
            # The client is gone and nothing is watching: several poll intervals later the
            # slot is still held, which is pre-#322 behaviour stated as an assertion.
            await _wait_sched(server_id, lambda s: s.active == 1)
            await asyncio.sleep(0.8)
            sched = scheduler_registry.peek(server_id)
            assert sched is not None and sched.active == 1, (
                "a switch-off attempt must not be cancelled: it has no client to poll")
            await _wait_sched(server_id, lambda s: s.active == 0)
    finally:
        await _shutdown(engine, router)

    assert hits["asked"] == 1
    rows = await _log_rows(model)
    assert _shape(rows) == [(200, None, True)], _shape(rows)


# --------------------------------------------------------------------------- #361: the warm gate's wait
async def test_abandoning_the_warm_gate_is_the_caller_not_the_engine():
    """#361: the gate's wait is the one long await neither disconnect switch watches, and its row
    used to blame the engine.

    One request on a `single_model_mode` server whose engine advertises the model and then never
    answers a completion — the `2080ti` shape from #361's run, where the caller gave up at 120 s and
    the router answered `502 warm_probe_failed` sixty seconds after nobody was listening, at
    `warm_gate_ms` 180 052. Here the client vanishes while the gate is still probing, and what the
    ledger must say is: the **caller** ended this attempt, on **that** machine, having spent that
    machine's whole gate window. The wait is deliberately *not* cut short — #360 holds the question
    of whether the gate should hand its slot back — so `active` only reaches 0 when the probe times
    out, and that wait is what makes the assertion below a measurement rather than a hope.
    """
    uid = uuid.uuid4().hex[:8]
    model = f"cg-{uid}"
    hits: dict[str, int] = {"asked": 0}
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_never_engine(model, hits), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _seed_admin()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, engine_port, name=f"cg-srv-{uid}",
                                         max_concurrent=1, single_model_mode=True)
        with _settings(warm_probe_timeout_s=3.0):
            sock = _raw_queued_request(router_port, key, model)
            # The slot is granted, and the gate holds it while it probes: `active` 1 is the gate
            # running, not the engine serving.
            await _wait_sched(server_id, lambda s: s.active == 1)
            sock.close()  # the caller hangs up inside the gate's wait
            # #361 does not stop the wait, so the slot returns only when the probe times out (~3 s).
            # Waiting for the release also lets the walk finish and its rows land.
            await _wait_sched(server_id, lambda s: s.active == 0, max_wait_s=20.0)
    finally:
        await _shutdown(engine, router)

    assert hits["asked"] == 1, f"the departed caller cost the engine more than one probe: {hits}"
    rows = await _log_rows(model)
    # The caller's own class, attributed to the machine it held, plus the `model_warming` refusal the
    # walk answers with (#133's null-server row). No `502 warm_probe_failed` anywhere.
    assert sorted(_shape(rows)) == [
        (499, CLIENT_CANCELLED, True), (503, "model_warming", False),
    ], _shape(rows)
    cancel = next(r for r in rows if r.status == 499)
    assert cancel.server_id == server_id, "the machine that was held is still named (#321's rule)"
    assert cancel.warm_gate_ms is not None and cancel.warm_gate_ms >= 2_000, (
        f"the gate's window must survive the reclassification: {cancel.warm_gate_ms}")
    assert cancel.latency_ms is not None and cancel.latency_ms >= 2_000, cancel.latency_ms
    assert cancel.queue_wait_ms is not None and cancel.queue_wait_ms < 1_000, cancel.queue_wait_ms
    assert not [r for r in rows if r.error_class == "warm_probe_failed"], _shape(rows)
    assert metrics_registry.peek(server_id) is None, (
        "a warming engine is not a failing engine: no EWMA sample, no outcome, no demotion")

    # The two read surfaces, in the directions #361 needs: out of the fault view, still on the
    # Requests page. `usage_by_server`'s `errors` column is `_FAULT_FLAG` (#234/#322), and
    # `recent_requests` is the listing behind that page.
    since = utcnow() - timedelta(minutes=5)
    factory = get_session_factory()
    async with factory() as session:
        servers = await analytics.usage_by_server(session, since=since, limit=200)
        listed = await analytics.recent_requests(
            session, since=since, user_id=None, limit=200, errors_only=True
        )
    mine = next((row for row in servers if row["server_id"] == server_id), None)
    assert mine is not None and mine["count"] == 1 and mine["errors"] == 0, mine
    shown = [row for row in listed if row["model"] == model and row["server_id"] == server_id]
    assert [(row["status"], row["error_class"]) for row in shown] == [
        (499, CLIENT_CANCELLED)], shown
    assert shown[0]["warm_gate_ms"] is not None, shown[0]


async def test_the_gate_row_is_not_governed_by_the_dispatch_switch():
    """#361's classification is a fact about who left, not an act of cancellation, so #322's kill
    switch must not resurrect the row that blamed the engine.

    `cancel_inflight_on_disconnect=False` is the pre-#322 state for the dispatched call — nothing
    polls, nothing closes, the attempt runs to the engine's answer. The gate's wait was never watched
    either way, so with the switch off the abandoned gate still reads `499 client_cancelled`: an
    operator turning the watch off gets the old *behaviour*, never the old *lie*.
    """
    uid = uuid.uuid4().hex[:8]
    model = f"cgs-{uid}"
    hits: dict[str, int] = {"asked": 0}
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_never_engine(model, hits), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _seed_admin()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, engine_port, name=f"cgs-srv-{uid}",
                                         max_concurrent=1, single_model_mode=True)
        with _settings(cancel_inflight_on_disconnect=False, warm_probe_timeout_s=3.0):
            sock = _raw_queued_request(router_port, key, model)
            await _wait_sched(server_id, lambda s: s.active == 1)
            sock.close()
            await _wait_sched(server_id, lambda s: s.active == 0, max_wait_s=20.0)
    finally:
        await _shutdown(engine, router)

    assert hits["asked"] == 1
    rows = await _log_rows(model)
    assert sorted(_shape(rows)) == [
        (499, CLIENT_CANCELLED, True), (503, "model_warming", False),
    ], _shape(rows)
    assert metrics_registry.peek(server_id) is None, (
        "the switch governs the watch, not the attribution: the machine is still not charged")


# --------------------------------------------------------------------------- #404: the gate's other waits
async def test_a_load_wait_the_caller_abandoned_is_the_caller():
    """#404: #361's read sat inside the `probe_failed` branch, so the gate's longest wait — the one
    that never touches an engine at all — kept blaming nobody.

    An LM-Studio-like one-model engine that reports the model as `loading` and never finishes it
    (#312's own example), on a `single_model_mode` server. The gate polls that state out to
    `warm_wait_timeout_s` and holds the slot for the whole poll, so this is the hold-out with the
    most wall time and the least engine contact: `hits` must stay 0. The caller hangs up inside the
    poll. Before #404 the ledger held one row for it — a `503 model_warming` null-server refusal,
    which tells the operator a model is warming when nothing reached an engine, and names no machine
    for the slot that poll held. It must now read the caller's own class, on that machine, with the
    poll's real duration kept, exactly as #361 made the probe verdict read.
    """
    uid = uuid.uuid4().hex[:8]
    model = f"lt-{uid}"
    hits: dict[str, int] = {"asked": 0}
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_loading_engine(model, hits), engine_port)
    router = await _start(router_app, router_port)
    try:
        warmth.reset()
        admin_id = await _seed_admin()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, engine_port, name=f"lt-srv-{uid}",
                                         max_concurrent=1, single_model_mode=True)
        with _settings(warm_wait_timeout_s=1.5, warm_state_cache_s=0.3):
            sock = _raw_queued_request(router_port, key, model)
            await _wait_sched(server_id, lambda s: s.active == 1)
            sock.close()  # the caller vanishes while the gate is polling a load that will not finish
            await _wait_sched(server_id, lambda s: s.active == 0, max_wait_s=20.0)
    finally:
        await _shutdown(engine, router)

    assert hits["asked"] == 0, f"a loading hold-out must not probe the engine: {hits}"
    rows = await _log_rows(model)
    assert sorted(_shape(rows)) == [
        (499, CLIENT_CANCELLED, True), (503, "model_warming", False),
    ], _shape(rows)
    cancel = next(r for r in rows if r.status == 499)
    assert cancel.server_id == server_id, "the machine whose slot the poll held is still named"
    assert cancel.warm_gate_ms is not None and cancel.warm_gate_ms >= 1_000, (
        f"the poll is what this caller paid for: {cancel.warm_gate_ms}")
    assert cancel.latency_ms is not None and cancel.latency_ms >= 1_000, cancel.latency_ms
    assert not [r for r in rows if r.error_class == "warm_probe_failed"], _shape(rows)
    assert metrics_registry.peek(server_id) is None, (
        "no engine was asked anything: no EWMA sample, no outcome, no demotion")
    # What this ticket deliberately left alone: the wait still books #312's memory. Whether an
    # abandoned wait should book it at all is #602's question, not this one's.
    assert warmth.load_failure_retry_after(server_id, model) >= 1, (
        "the load-failure memory is unchanged by the reclassification (#602 owns it)")


# `probe_busy` is covered by the same branch, and it has no full-stack witness on purpose:
# #180's own test (`tests/test_warm_guard.py::test_second_probe_queued_behind_the_gate_gives_up_as_
# probe_busy`) records why — the pin-headroom rule (#122) queues a cold arrival behind a busy
# single-model server *before* its probe can reach the engine gate, so at the HTTP layer the bounded
# wait is not producible deterministically. Attempting it here produced two ordinary probes and two
# `probe_failed` rows, which is that rule working, not this change failing.

# --------------------------------------------------------------------------- queue mechanics
async def test_cancelled_waiter_frees_depth_without_stranding_others():
    """Scheduler level: cancelling a waiter decrements the queue accounting, the heap
    skips it, and the two connected waiters are granted in original order — a bail-out
    never strands a later waiter (#154 order preserved, fairness per the ticket)."""
    uid = uuid.uuid4().hex[:8]
    admin_id = await _seed_admin()
    server = await _bare_server(admin_id, f"ccq-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(server)
    results: list = []
    try:
        assert sched.try_acquire("m-x")  # hold the only slot as an in-flight request

        async def _waiter(tag: str, *, gone: bool) -> None:
            check = (lambda: _gone()) if gone else None
            try:
                slot = await acquire_slot(server, admin_id, 50, model="m-x",
                                          disconnect_check=check)
            except OpenAIAPIError as exc:
                results.append((tag, exc.status, exc.code))
                return
            results.append(tag)
            slot.release()

        async def _gone() -> bool:
            return True

        t1 = asyncio.create_task(_waiter("w1", gone=False))  # queued first
        await _wait_sched(server.id, lambda s: s.queued == 1)
        t2 = asyncio.create_task(_waiter("gone", gone=True))  # bails out almost at once
        await asyncio.wait_for(t2, timeout=5)  # the disconnect poller cancels it
        assert results[-1] == ("gone", 499, "client_cancelled")
        # Accounting: the bail-out freed its queue slot immediately — only w1 remains.
        assert sched.queued == 1

        t3 = asyncio.create_task(_waiter("w3", gone=False))  # queued last
        await _wait_sched(server.id, lambda s: s.queued == 2)

        sched.release("m-x")  # the held request completes: the freed slot goes to w1,
        # never to the bailed waiter — the heap skips it.
        await asyncio.wait_for(t1, timeout=5)
        await asyncio.wait_for(t3, timeout=5)
        # Completion order mirrors grant order: a waiter can only finish after its
        # grant, and w3's grant can only come from w1's release — so w1 was granted
        # first (the bailed-out waiter was skipped) and w3 was never stranded.
        assert results == [("gone", 499, "client_cancelled"), "w1", "w3"], results
        assert sched.queued == 0 and sched.active == 0
    finally:
        scheduler_registry.drop(server.id)


async def test_granted_slot_beats_a_simultaneous_disconnect():
    """#169's rule at the queue: a slot granted mid-race outranks *this* poller, so the
    request proceeds to dispatch even though the queued poller would have cancelled it a
    moment later. Since #322 the dispatched attempt has its own watch, in the router rather
    than in the scheduler, so a granted slot no longer means the request is immune to its
    client leaving — see the abandoned-dispatch tests above."""
    uid = uuid.uuid4().hex[:8]
    admin_id = await _seed_admin()
    server = await _bare_server(admin_id, f"ccg-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(server)
    polled = asyncio.Event()

    async def _slow_check() -> bool:
        polled.set()  # the poller has started racing the queue for this waiter
        await asyncio.sleep(0.6)  # would say "gone" at +0.6 s...
        return True

    try:
        assert sched.try_acquire("m-x")  # only slot held
        results: list = []

        async def _waiter() -> None:
            try:
                slot = await acquire_slot(server, admin_id, 50, model="m-x",
                                          disconnect_check=_slow_check)
            except OpenAIAPIError as exc:
                results.append((exc.status, exc.code))
                return
            results.append("granted")
            slot.release()

        t = asyncio.create_task(_waiter())
        await _wait_sched(server.id, lambda s: s.queued == 1)
        await polled.wait()  # poller is live; grant the slot before its check answers
        sched.release("m-x")

        await asyncio.wait_for(t, timeout=5)
        assert results == ["granted"]  # not (499, "client_cancelled")
        assert sched.queued == 0 and sched.active == 0
    finally:
        scheduler_registry.drop(server.id)
