"""#1176 stage 3's scheduler hooks: the shared-mode verbs `acquire_slot` and `release` call.

The backend's own mechanics are pinned in `tests/test_queue_backend.py`; this module pins the
other half — that the scheduler actually takes them, at the places #1219's ruling (comment 39474,
option 1) put them: the awaited atomic reserve in front of the grab, the waiting row behind the
enqueue, the ~50 ms watcher that mirrors a cross-worker award into this process's grant, the
state-guarded retirement in the wait's `finally`, and the detached award pass behind the
synchronous `release`. The first test is the stage's acceptance bar — one worker with the
in-process backend installed behaves identically and leaves no rows — and the last one pins the
boot wiring in `main.py`, which selects the in-process backend while #985's guard is up.

Like `test_queue_backend.py`, deliberately not named `test_design_*`: these are hook wiring, not
a spec rule's currency proof.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import aiosqlite
import pytest
from fastapi.testclient import TestClient

from buncha_ai.config import get_settings
from buncha_ai.coordination import report_worker_node
from buncha_ai.db import get_session_factory
from buncha_ai.main import app as router_app
from buncha_ai.models import ConnectMode, Server, ShareScope, User
from buncha_ai.routing import scheduler as routing_scheduler
from buncha_ai.routing.queue_backend import (
    InProcessQueueBackend,
    SqliteQueueBackend,
    get_queue_backend,
    install_queue_backend,
)
from buncha_ai.routing.scheduler import Slot, acquire_slot, scheduler_registry
from buncha_ai.security import hash_password

# One waiter's rank: 50 is past `LOW_TIER_RANK`, so the ladder band the row carries is the bottom
# one, and it is the same figure `test_client_cancel.py`'s scheduler-level calls use.
_RANK = 50


def _db_path() -> str:
    """The session database file the backends open their own connections to (conftest: file-backed)."""
    return get_settings().database_url.removeprefix("sqlite+aiosqlite:///")


def _raw_conn():
    """A raw connection in autocommit — the same mode the backends use, so cleanups cannot be
    rolled back by an unclosed implicit transaction (see `test_queue_backend.py::_raw_conn`)."""
    return aiosqlite.connect(_db_path(), isolation_level=None)


async def _rows(table: str) -> list[dict[str, Any]]:
    async with _raw_conn() as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute(f"SELECT * FROM {table}")
        return [dict(r) for r in await cur.fetchall()]


async def _reserve_sum(server_id: int) -> int:
    """The fleet cap's ledger: every worker's held units of this machine, summed."""
    async with _raw_conn() as conn:
        cur = await conn.execute(
            "SELECT COALESCE(SUM(count), 0) FROM slotreserve WHERE server_id = ?", (server_id,),
        )
        row = await cur.fetchone()
    return int(row[0])


async def _wait_until(check: Callable[[], Awaitable[Any]], *, grace_s: float = 3.0,
                      message: str = "condition") -> None:
    """Poll an async predicate until it is true, or fail naming what it waited for.

    The shared mode's work is detached by design — award passes and row retirements are spawned
    tasks, exactly as they are behind `release` and the wait's `finally` — so the assertions that
    outlive a call have to wait for the loop to have run them, the way `sim_fleet.wait_until` does
    for the simulated fleet's waits. The predicate is a callable returning an awaitable, not a
    coroutine: the lambda must hand over the call, never its comparison.
    """
    deadline = time.monotonic() + grace_s
    while True:
        if await check():
            return
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {message}")
        await asyncio.sleep(0.01)


async def _table_empty(table: str) -> bool:
    async with _raw_conn() as conn:
        cur = await conn.execute(f"SELECT COUNT(*) FROM {table}")
        return int((await cur.fetchone())[0]) == 0


async def _sum_is(server_id: int, want: int) -> bool:
    return await _reserve_sum(server_id) == want


async def _drain_shared_tasks() -> None:
    """Let the module's detached tasks finish — the test-side half of `main.py`'s shutdown order
    (gather, then close), so a pass spawned by a test's last call never lands on a closed one."""
    await asyncio.gather(*list(routing_scheduler._shared_tasks), return_exceptions=True)


async def _owner() -> int:
    """A real account for the server row's foreign key; the waiters themselves stay keyless."""
    factory = get_session_factory()
    async with factory() as session:
        user = User(username=f"qh-{uuid.uuid4().hex[:8]}",
                    password_hash=hash_password("pw-hook-123"), is_admin=False)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return int(user.id)


async def _server(owner_id: int, servers: list[int], *, max_concurrent: int = 1,
                  single_model_mode: bool = False) -> Server:
    """A server row for pure-scheduler tests (the `test_client_cancel.py::_bare_server` shape):
    no discovery, no engine — the hooks under test read only this row and the scheduler built
    from it. The id is tracked so the fixture can drop the scheduler after the test."""
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=f"qh-{uuid.uuid4().hex[:8]}",
            connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:9/",
            share_scope=ShareScope.all, max_concurrent=max_concurrent,
            single_model_mode=single_model_mode,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
    servers.append(int(server.id))
    return server


@pytest.fixture(autouse=True)
async def _clean_state():
    """Empty the queue's tables around every test, and leave no registry row behind.

    The `workernode` rows the tests stamp are test artefacts: a live row left behind would be a
    second worker to #985's guard and to the boot test's claim, so the wipe runs after every test
    rather than only before.
    """
    async with _raw_conn() as conn:
        await conn.execute("DELETE FROM queueentry")
        await conn.execute("DELETE FROM slotreserve")
    yield
    async with _raw_conn() as conn:
        await conn.execute("DELETE FROM workernode")


@pytest.fixture
async def shared():
    """Install a shared backend as worker "w1", with a fast poll, and tear it all down after.

    The teardown drains the module's detached tasks before closing the connection — the same
    ordering `main.py`'s shutdown keeps (gather, then close) — so a release pass or a row
    retirement spawned by the test's last call finishes against an open backend instead of
    reopening a closed one mid-statement.
    """
    backend = SqliteQueueBackend(_db_path(), "w1", poll_s=0.01)
    await report_worker_node("w1")  # a w1 whose heartbeat ages out would be reclaimed by design
    install_queue_backend(backend)
    servers: list[int] = []
    try:
        yield backend, servers
    finally:
        await _drain_shared_tasks()
        for server_id in servers:
            scheduler_registry.drop(server_id)
        install_queue_backend(None)
        await backend.close()


async def test_in_process_backend_changes_nothing():
    """The acceptance bar: one worker, the in-process backend installed, nothing moves.

    Every hook is gated on `shared`, and the in-process backend answers `shared = False` — so the
    grab, the wait and the local grant here run exactly the pre-stage code path, and the rows the
    shared mode would have written stay unwritten. This is the test that makes the no-op backend
    the point rather than a placeholder.
    """
    install_queue_backend(InProcessQueueBackend())
    try:
        owner = await _owner()
        servers: list[int] = []
        server = await _server(owner, servers, max_concurrent=1)
        slot1 = await acquire_slot(server, None, _RANK, model="m-x")
        waiter = asyncio.create_task(acquire_slot(server, None, _RANK, model="m-x"))
        await asyncio.sleep(0.05)  # the waiter is parked; nothing may have touched a row
        assert not await _rows("queueentry")
        assert not await _rows("slotreserve")
        slot1.release()
        slot2 = await asyncio.wait_for(waiter, 5.0)
        assert isinstance(slot2, Slot)
        assert slot2.server_id == server.id
        assert not await _rows("queueentry")
        slot2.release()
        sched = scheduler_registry.peek(server.id)
        assert sched is not None and sched.active == 0
    finally:
        install_queue_backend(None)


async def test_fleet_cap_makes_a_second_arrival_wait(shared):
    """The whole shared path end to end: reserve gates, the row carries the facts, the watcher
    mirrors a cross-worker award, and both retirement verbs leave the row gone.

    The machine is saturated the whole time until the award flips the row — a local dispatch could
    not have granted the waiter (no headroom), so the grant that resolves it is the row-award path
    and nothing else. `award_next` is called directly here; in production it rides the release pass
    of whichever worker frees the slot, which `test_local_grant_wins_and_the_row_still_retires`
    pins from the other side.
    """
    backend, servers = shared
    owner = await _owner()
    server = await _server(owner, servers, max_concurrent=1)
    slot1 = await acquire_slot(server, None, _RANK, model="m-x")
    assert await _reserve_sum(server.id) == 1  # the grab spent a fleet unit

    waiter = asyncio.create_task(acquire_slot(server, None, _RANK, model="m-x"))
    rows = await _rows("queueentry")
    while not rows:  # the row write is awaited inside `acquire_slot`; poll until the task parks
        await asyncio.sleep(0.01)
        rows = await _rows("queueentry")
    assert len(rows) == 1
    row = rows[0]
    assert row["worker_id"] == "w1"
    assert row["state"] == "waiting"
    assert row["model"] == "m-x"
    assert row["ladder_band"] == 1  # rank 50 sits in the bottom band (#386's ladder key)
    assert row["owner_flag"] == 1  # a keyless caller is never on the owner's rung
    # The arrival is wall clock, not this process's monotonic reading: a tiebreak that means
    # nothing to another worker is not a tiebreak (#1176 stage 3, `_row_facts`).
    assert abs(row["enqueue_time"] - time.time()) < 5
    assert not waiter.done()  # the fleet cap refused the grab: the waiter holds no unit
    assert await _reserve_sum(server.id) == 1

    awarded = await backend.award_next(server.id)
    assert awarded is not None
    assert awarded.state == "granted"
    assert awarded.granted_by == server.id  # the grant names the machine, the registry's key

    slot2 = await asyncio.wait_for(waiter, 5.0)
    assert isinstance(slot2, Slot)
    assert slot2.server_id == server.id
    sched = scheduler_registry.peek(server.id)
    assert sched is not None
    assert sched.active == 2  # both holds are real in this process's one counter
    assert sched.queued == 0  # the mirror unparked the waiter exactly as `_dispatch_next` would
    assert sched.wait_queue.waiting() == []  # the granted entry is skipped by every selection
    await _wait_until(lambda: _table_empty("queueentry"),
                      message="queueentry empty")  # the watcher's finish_award and the wait's finally, whichever ran first
    slot1.release()
    slot2.release()
    assert sched.active == 0
    await _wait_until(lambda: _sum_is(server.id, 0),
                      message="the release passes returned the units")


async def test_reserve_sums_across_workers(shared):
    """The fleet cap is the fleet's: a unit held by another worker's row gates this arrival.

    Two backends over one database stand in for two processes — the reserve sums every worker's
    `slotreserve` rows, so w2's arrival is refused while w1 holds the machine's last unit, and the
    row w2 writes carries w2's worker id. The award then rides w1's side of the pair (release the
    unit, award), and it is w2's watcher that mirrors the grant.
    """
    backend_w1, servers = shared  # installed as "w1" by the fixture
    backend_w2 = SqliteQueueBackend(_db_path(), "w2", poll_s=0.01)
    await report_worker_node("w2")
    try:
        owner = await _owner()
        server = await _server(owner, servers, max_concurrent=1)
        slot1 = await acquire_slot(server, None, _RANK, model="m-x")  # w1's unit
        install_queue_backend(backend_w2)  # this process now behaves as worker w2
        waiter = asyncio.create_task(acquire_slot(server, None, _RANK, model="m-x"))
        rows: list[dict[str, Any]] = []
        while not rows:
            await asyncio.sleep(0.01)
            rows = await _rows("queueentry")
        assert rows[0]["worker_id"] == "w2"
        assert rows[0]["state"] == "waiting"
        assert await _reserve_sum(server.id) == 1  # w1's unit; w2 was refused

        # w1 frees the slot: its release pass gives the unit back, then awards (#1219 follow-on C).
        await backend_w1.release_reserve(server.id)
        assert await _reserve_sum(server.id) == 0
        awarded = await backend_w1.award_next(server.id)
        assert awarded is not None and awarded.granted_by == server.id
        slot2 = await asyncio.wait_for(waiter, 5.0)  # w2's watcher mirrored the grant
        assert isinstance(slot2, Slot)
        await _wait_until(lambda: _table_empty("queueentry"), message="queueentry empty")
        slot1.release()  # the release passes ride the installed backend (w2): harmless no-ops here
        slot2.release()
        sched = scheduler_registry.peek(server.id)
        assert sched is not None and sched.active == 0
    finally:
        # The passes the cleanup releases spawned ride w2: drain them while it is still open,
        # the same gather-then-close order `main.py`'s shutdown keeps.
        await _drain_shared_tasks()
        await backend_w2.close()


async def test_reserve_unit_goes_back_when_the_grab_fails(shared):
    """A reserve the grab does not spend is returned before the line is joined.

    #98's model gate is the honest failure here: the machine has headroom (cap 2, one in flight),
    so the reserve succeeds, and `try_acquire` then refuses a different-model grab on a
    single-model server. The unit goes straight back — a queued waiter holds no fleet unit — and
    the row is still written, because the waiter is waiting for the in-flight model to drain.
    """
    _backend, servers = shared
    owner = await _owner()
    server = await _server(owner, servers, max_concurrent=2, single_model_mode=True)
    slot1 = await acquire_slot(server, None, _RANK, model="m-a")
    assert await _reserve_sum(server.id) == 1

    other = asyncio.create_task(acquire_slot(server, None, _RANK, model="m-b"))
    rows: list[dict[str, Any]] = []
    while not rows:
        await asyncio.sleep(0.01)
        rows = await _rows("queueentry")
    assert rows[0]["model"] == "m-b"
    assert not other.done()
    # The row exists, and the row is written **after** the grab block ran — so the unit's return
    # is not a future event: it already happened, before the line was joined. slot1's own unit is
    # the 1 left: had the failed grab's unit not gone back, the sum would read 2.
    assert await _reserve_sum(server.id) == 1

    other.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await other
    await _wait_until(lambda: _table_empty("queueentry"), message="queueentry empty")
    slot1.release()


async def test_entry_granted_by_enqueue_leaves_no_row(shared):
    """An entry the enqueue itself granted is not waiting, and gets no row.

    `must_queue` skips the grab but not the dispatch: the machine has headroom, the enqueued entry
    is granted by the dispatch `enqueue` runs, and the row write — gated on the future not being
    done — never happens. A phantom row for a served waiter would be a waiter another worker could
    award a second slot to.
    """
    _backend, servers = shared
    owner = await _owner()
    server = await _server(owner, servers, max_concurrent=2)
    slot1 = await acquire_slot(server, None, _RANK, model="m-x")
    slot2 = await acquire_slot(server, None, _RANK, model="m-x", must_queue=True)
    assert isinstance(slot2, Slot)
    assert not await _rows("queueentry")
    assert await _reserve_sum(server.id) == 1  # the must_queue arrival skipped the grab entirely
    slot1.release()
    slot2.release()


async def test_local_grant_wins_and_the_row_still_retires(shared):
    """When the local line is served first, the row still goes — by either of the two guarded verbs.

    The release dispatches this machine's own line synchronously (the watcher never mirrors: the
    future is done before its next look), then the detached release pass returns the unit and runs
    the award, and the wait's `finally` retires the row. Which of the award and the retirement
    lands first is a race the state guards exist for: `drop_if_waiting` removes a row still
    `waiting`, `finish_award` one already `granted`, so the row is gone in every interleaving.
    """
    _backend, servers = shared
    owner = await _owner()
    server = await _server(owner, servers, max_concurrent=1)
    slot1 = await acquire_slot(server, None, _RANK, model="m-x")
    waiter = asyncio.create_task(acquire_slot(server, None, _RANK, model="m-x"))
    rows: list[dict[str, Any]] = []
    while not rows:
        await asyncio.sleep(0.01)
        rows = await _rows("queueentry")
    assert await _reserve_sum(server.id) == 1

    slot1.release()  # local dispatch grants first; the row is the wait's finally to retire
    slot2 = await asyncio.wait_for(waiter, 5.0)
    assert isinstance(slot2, Slot)
    sched = scheduler_registry.peek(server.id)
    assert sched is not None
    assert sched.active == 1  # the local grant occupied once; the watcher never mirrored
    await _wait_until(lambda: _table_empty("queueentry"),
                      message="queueentry empty")  # the retirement, whichever side of the award race it lost
    await _wait_until(lambda: _sum_is(server.id, 0),
                      message="the release pass returned the unit")
    slot2.release()
    assert sched.active == 0


async def test_cancelled_waiter_retires_its_row(shared):
    """A wait ended by its caller's own cancellation takes its row with it, and returns no unit.

    The waiter never held a fleet unit (the cap refused its reserve), so the cancellation gives
    back nothing but the row — `drop_if_waiting` removes it while it is still `waiting`, and the
    unit the first holder spent stays spent until that holder releases.
    """
    _backend, servers = shared
    owner = await _owner()
    server = await _server(owner, servers, max_concurrent=1)
    slot1 = await acquire_slot(server, None, _RANK, model="m-x")
    waiter = asyncio.create_task(acquire_slot(server, None, _RANK, model="m-x"))
    rows: list[dict[str, Any]] = []
    while not rows:
        await asyncio.sleep(0.01)
        rows = await _rows("queueentry")
    assert rows[0]["state"] == "waiting"
    assert await _reserve_sum(server.id) == 1

    waiter.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await waiter
    await _wait_until(lambda: _table_empty("queueentry"), message="queueentry empty")
    assert await _reserve_sum(server.id) == 1  # cancellation returns no unit: it held none

    slot1.release()
    await _wait_until(lambda: _sum_is(server.id, 0),
                      message="the release pass returned the unit")


async def test_boot_installs_the_in_process_backend():
    """`main.py`'s wiring: boot chooses the backend, shutdown takes it back down.

    #985's guard is up, so the one worker that claims the lease is the only live worker and
    `choose_backend` selects the in-process fast path — the shape every production boot takes
    today. The assertion after the context names the other half: shutdown uninstalls, so a
    restarted app (or the next test) never inherits a closed or stale backend.
    """
    with TestClient(router_app):
        backend = get_queue_backend()
        assert isinstance(backend, InProcessQueueBackend)
        assert backend.shared is False
    assert get_queue_backend() is None