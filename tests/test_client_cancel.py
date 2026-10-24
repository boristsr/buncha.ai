"""#169: a client that vanishes while queued is cancelled out of the queue.

The B4a lesson (#156): under overload the router kept tens of thousands of queue
entries for clients that had already gone — queue capacity and warm-up effort spent on
responses nobody awaited. Cancel-on-disconnect (default on, `cancel_queued_on_disconnect`)
drops a queued waiter as soon as its ASGI transport reports `http.disconnect`:
`499 client_cancelled` lands in the requestlog as a null-server refusal row (#133 shape,
its own fault bucket for #134), and the queue depth frees for connected waiters.

The tests cover both halves of the explicit rule the ticket demands:
- cancelled **while queued** — a raw socket closes mid-queue and the entry disappears
  within a few poll cycles (real uvicorn, real sockets, no mocks);
- **granted dispatches** — a request that already holds its slot is never cancelled,
  even when the disconnect signal fires simultaneously;
plus the kill switch (`cancel_queued_on_disconnect=False` restores the pre-#169 dispatch-
anyway behavior) and queue-order integrity around a cancelled waiter.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import time
import uuid

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient  # noqa: F401  (mirrors test_refusal_log's harness imports)
from sqlmodel import select

from llm_router import models
from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.config import get_settings
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app as router_app
from llm_router.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    ShareScope,
    User,
)
from llm_router.proxy.discovery import discover_server
from llm_router.proxy.errors import OpenAIAPIError
from llm_router.routing.log_writer import flush_logs
from llm_router.routing.scheduler import acquire_slot, scheduler_registry
from llm_router.security import hash_password

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]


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
                         max_concurrent: int | None = None) -> int:
    """A live direct server discovered from the mock engine (real routing shape)."""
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


def _make_engine(model: str, slow_s: float) -> FastAPI:
    """Mock engine advertising one model; every completion takes `slow_s` so slots stay
    held while other clients queue."""
    app = FastAPI(openapi_version=None)

    @app.get("/v1/models")
    async def _models():
        return {"object": "list", "data": [{"id": model, "object": "model", "owned_by": "mock"}]}

    @app.post("/v1/chat/completions")
    async def _chat(request: Request):
        body = await request.json()
        if slow_s:
            await asyncio.sleep(slow_s)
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
    response is dropped by the transport, the row is a normal 200)."""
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
        with _settings(cancel_queued_on_disconnect=False):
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
    """The explicit #169 rule: cancellation applies only while queued. A slot granted
    mid-race outranks the disconnect poller — the request proceeds to dispatch even
    though the poller would have cancelled it a moment later."""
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
