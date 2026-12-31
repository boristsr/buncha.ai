"""#1176 stage 3's backend seam: the in-process no-op, and the shared rows behind it.

#1219's ruling (comment 39474) split the fleet queue's truth in two: per-worker in-process
counters stay authoritative for local headroom, while the rows decide the fleet cap. These tests
exercise the half that lives in rows — the awaited atomic reserve, the B1 ordering columns under one
`ORDER BY`, the single-`UPDATE` award (follow-on C), the residency stand's machine binding (#497),
and the reclamation of a SIGKILLed worker's leftovers through `workernode` — plus the selection
rule that keeps one worker on the in-process fast path while #985's guard is up.

Deliberately not named `test_design_*`: `tests/test_routing_spec_currency.py` counts the simulated-
fleet proofs per spec id, and this module tests the backend's own mechanics, not a rule's currency.
"""
from __future__ import annotations

from datetime import timedelta

import aiosqlite
import pytest

from buncha_ai.config import get_settings
from buncha_ai.coordination import report_worker_node
from buncha_ai.models import utcnow
from buncha_ai.routing.queue_backend import (
    EnqueueFacts,
    InProcessQueueBackend,
    SqliteQueueBackend,
    choose_backend,
    get_queue_backend,
    install_queue_backend,
)


def _db_path() -> str:
    """The session database file the backend opens its own connection to.

    The suite's database is file-backed (conftest), so a second connection in WAL mode sees the
    same tables the app's pool writes — which is what lets the reclamation tests use the real
    `workernode` registry rather than a mock of it.
    """
    return get_settings().database_url.removeprefix("sqlite+aiosqlite:///")


def _raw_conn():
    """A raw connection in autocommit.

    The sqlite3 default (`isolation_level=""`) opens an implicit transaction on every DML
    statement and `close()` rolls it back uncommitted — which would silently un-do a cleanup
    DELETE and leak rows into the next test. The backend itself sets `isolation_level=None` for
    the same reason; the test helpers must agree with it.
    """
    return aiosqlite.connect(_db_path(), isolation_level=None)


@pytest.fixture(autouse=True)
async def _clean_state():
    """Every test starts from empty queue, reserve and registry tables.

    Module isolation wipes the schema between modules, not between tests, and these three tables
    are the whole state this module's tests create — so clearing them per test keeps each test
    independent of ordering without touching anything another module owns.
    """
    async with _raw_conn() as conn:
        await conn.execute("DELETE FROM queueentry")
        await conn.execute("DELETE FROM slotreserve")
        await conn.execute("DELETE FROM workernode")
    yield


@pytest.fixture
async def make_backend():
    """Build shared backends for this test and close their connections after it."""
    made: list[SqliteQueueBackend] = []

    def _make(worker_id: str, **kwargs) -> SqliteQueueBackend:
        backend = SqliteQueueBackend(_db_path(), worker_id, **kwargs)
        made.append(backend)
        return backend

    yield _make
    for backend in made:
        await backend.close()


def _facts(server_id: int = 1, **overrides) -> EnqueueFacts:
    """One waiter's row facts, with the ladder key the scheduler would have computed."""
    base = {
        "server_id": server_id, "model": "m", "family": "f", "rank": 3, "ladder_band": 0,
        "owner_flag": 1, "enqueue_time": 100.0, "seq": 1,
    }
    base.update(overrides)
    return EnqueueFacts(**base)


async def _count(table: str, **where) -> int:
    clause = " AND ".join(f"{k} = ?" for k in where)
    async with _raw_conn() as conn:
        async with conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {clause}", tuple(where.values())) as cur:
            return (await cur.fetchone())[0]


# -- the seam itself ----------------------------------------------------------------------


async def test_in_process_backend_is_a_no_op_and_says_so():
    """One worker's choice: every shared verb answers the way the in-process path already behaves.

    This is the acceptance bar's other half — the hooks gate on `shared`, so nothing below ever
    runs while this is the chosen backend, and one worker's behaviour is what it was before the
    module existed.
    """
    backend = InProcessQueueBackend()
    assert backend.shared is False
    assert await backend.reserve(1, cap=2) is True
    assert await backend.release_reserve(1) is None
    assert await backend.enqueue_entry(_facts()) == 0
    assert await backend.award_next(1) is None
    assert await backend.poll_award(1) is None
    assert await backend.drop_if_waiting(1) is None
    assert await backend.finish_award(1) is None
    assert await backend.reclaim_dead_workers() == 0


async def test_install_and_get_round_trip():
    assert get_queue_backend() is None
    backend = InProcessQueueBackend()
    install_queue_backend(backend)
    assert get_queue_backend() is backend
    install_queue_backend(None)
    assert get_queue_backend() is None


# -- the fleet cap (#1219's division: rows decide the cap, counters decide local headroom) --


async def test_reserve_is_one_atomic_take_and_the_cap_holds_across_workers(make_backend):
    a = make_backend("worker-a")
    b = make_backend("worker-b")
    assert await a.reserve(1, cap=2) is True
    assert await b.reserve(1, cap=2) is True
    # The machine's last slot: a third take fails on either worker, and the rows show why.
    assert await a.reserve(1, cap=2) is False
    assert await b.reserve(1, cap=2) is False
    assert await _count("slotreserve", server_id=1) == 2
    # A released unit is the next take's room — the row is per worker, so a's release is b's chance.
    await a.release_reserve(1)
    assert await b.reserve(1, cap=2) is True


async def test_reserve_on_an_unlimited_machine_always_succeeds_and_writes_no_row(make_backend):
    """#697: `max_concurrent = 0` is no cap, and the count check *is* the cap."""
    backend = make_backend("worker-a")
    for _ in range(5):
        assert await backend.reserve(7, cap=0) is True
    assert await _count("slotreserve", server_id=7) == 0
    await backend.release_reserve(7)  # a no-op against a row that was never written


async def test_release_below_zero_is_clamped_and_the_row_goes_away(make_backend):
    backend = make_backend("worker-a")
    await backend.reserve(1, cap=4)
    await backend.release_reserve(1)
    assert await _count("slotreserve", server_id=1, worker_id="worker-a") == 0
    await backend.release_reserve(1)  # second release: nothing to clamp, nothing to delete
    assert await _count("slotreserve", server_id=1) == 0


# -- the waiting rows ----------------------------------------------------------------------


async def test_enqueue_poll_and_drop(make_backend):
    backend = make_backend("worker-a")
    row_id = await backend.enqueue_entry(_facts(model="llama", user_id=7, conv_id="c1"))
    assert row_id > 0
    row = await backend.poll_award(row_id)
    assert row is not None
    assert (row.worker_id, row.server_id, row.model, row.state) == ("worker-a", 1, "llama", "waiting")
    assert row.user_id == 7
    await backend.drop_if_waiting(row_id)
    assert await backend.poll_award(row_id) is None


async def test_drop_leaves_a_granted_row_to_the_award(make_backend):
    """A row another worker has already awarded is not this pass's to flip back."""
    backend = make_backend("worker-a")
    row_id = await backend.enqueue_entry(_facts())
    async with _raw_conn() as conn:
        await conn.execute("UPDATE queueentry SET state = 'granted' WHERE id = ?", (row_id,))
    await backend.drop_if_waiting(row_id)
    assert (await backend.poll_award(row_id)).state == "granted"
    await backend.finish_award(row_id)
    assert await backend.poll_award(row_id) is None


# -- the award: B1's columns under one ORDER BY, C's one UPDATE ------------------------------


async def test_award_orders_by_the_ladder_not_by_arrival(make_backend):
    """The 2026-11-25 ruling's ladder, computed into columns and read back by SQL.

    Owner Medium beats Other High, Other Medium beats Owner Low — the two halves of #386's ruling,
    one field apart, with arrival and seq deciding only inside a rung.
    """
    backend = make_backend("worker-a")
    ids = {
        "other_high": await backend.enqueue_entry(_facts(rank=2, ladder_band=0, owner_flag=1, enqueue_time=90.0)),
        "owner_medium": await backend.enqueue_entry(_facts(rank=5, ladder_band=0, owner_flag=0, enqueue_time=99.0)),
        "other_medium": await backend.enqueue_entry(_facts(rank=6, ladder_band=0, owner_flag=1, enqueue_time=50.0)),
        "owner_low": await backend.enqueue_entry(_facts(rank=8, ladder_band=1, owner_flag=0, enqueue_time=10.0)),
    }
    awarded = []
    for _ in range(4):
        row = await backend.award_next(1)
        assert row is not None
        awarded.append(row.id)
        await backend.finish_award(row.id)
    assert awarded == [ids["owner_medium"], ids["other_high"], ids["other_medium"], ids["owner_low"]]


async def test_award_inside_a_rung_is_first_come_then_seq_then_id(make_backend):
    backend = make_backend("worker-a")
    await backend.enqueue_entry(_facts(enqueue_time=101.0, seq=1))  # the late arrival, behind both
    early = await backend.enqueue_entry(_facts(enqueue_time=100.0, seq=2))
    assert (await backend.award_next(1)).id == early  # arrival decides first …
    await backend.finish_award(early)
    # … then seq inside one instant …
    same = await backend.enqueue_entry(_facts(enqueue_time=100.0, seq=5))
    first = await backend.enqueue_entry(_facts(enqueue_time=100.0, seq=3))
    assert (await backend.award_next(1)).id == first
    await backend.finish_award(first)
    # … then the row id, the fleet-wide tiebreak the per-process seq cannot be.
    twin_a = await backend.enqueue_entry(_facts(enqueue_time=100.0, seq=3))
    twin_b = await backend.enqueue_entry(_facts(enqueue_time=100.0, seq=3))
    assert twin_a < twin_b
    assert (await backend.award_next(1)).id == twin_a
    assert same > 0  # the un-awarded row is still standing


async def test_award_honours_the_busy_and_blocked_sets(make_backend):
    """#98's model gate and the #400/#499 quiet-and-hold set ride inside the award (#393)."""
    backend = make_backend("worker-a")
    m1 = await backend.enqueue_entry(_facts(model="m1", rank=5))
    m2 = await backend.enqueue_entry(_facts(model="m2", rank=3))  # better rank, but not in flight
    row = await backend.award_next(1, busy=["m1"])
    assert row is not None and row.id == m1
    await backend.finish_award(m1)
    # The blocked set excludes by model, ahead of any order.
    row = await backend.award_next(1, blocked=["m2"])
    assert row is None
    row = await backend.award_next(1)
    assert row is not None and row.id == m2


async def test_award_crosses_machines_only_through_the_allowed_list(make_backend):
    """SPEC-Q1: standing at the front of the fleet's line means every machine allowed to answer."""
    backend = make_backend("worker-a")
    stray = await backend.enqueue_entry(_facts(server_id=2))  # no rule recorded: #66 says no guess
    candidate = await backend.enqueue_entry(_facts(server_id=2, allowed=frozenset({1, 2})))
    row = await backend.award_next(1)
    assert row is not None and row.id == candidate  # the candidate, admitted against machine 2
    await backend.finish_award(candidate)
    assert await backend.award_next(1) is None  # the stray stays bound to its machine …
    home = await backend.award_next(2)  # … until its own machine frees a slot
    assert home is not None and home.id == stray


async def test_award_skips_a_stand_owed_here_and_not_one_owed_elsewhere(make_backend):
    """#473's hold binds the machine it was asked on; #497 says it excludes no other."""
    backend = make_backend("worker-a")
    held = await backend.enqueue_entry(_facts(stand_until=1e12, stand_server_id=1))
    cross = await backend.enqueue_entry(_facts(rank=6, stand_until=1e12, stand_server_id=2))
    expired = await backend.enqueue_entry(_facts(stand_until=1.0, stand_server_id=1))
    assert (await backend.award_next(1)).id == expired  # a hold that has run out is no hold
    assert (await backend.award_next(1)).id == cross  # a hold owed on machine 2 is nothing to machine 1
    await backend.finish_award(expired)
    await backend.finish_award(cross)
    assert await backend.award_next(1) is None  # the machine-1 hold still stands
    assert held > 0


async def test_award_names_the_granter_and_the_moment(make_backend):
    backend = make_backend("worker-a")
    row_id = await backend.enqueue_entry(_facts())
    row = await backend.award_next(1)
    assert row is not None
    assert row.state == "granted" and row.granted_by == 1 and row.granted_at is not None
    async with _raw_conn() as conn:
        async with conn.execute("SELECT state, granted_by FROM queueentry WHERE id = ?", (row_id,)) as cur:
            assert (await cur.fetchone()) == ("granted", 1)


# -- the dead ------------------------------------------------------------------------------


async def test_reclaim_takes_everything_a_dead_worker_left_behind(make_backend):
    """A SIGKILLed worker's waiters can never be polled and its reserves never released.

    `workernode` is the liveness source #1176 stage 1 built for the boot guard, and the registry
    row here is written by `report_worker_node` with an aged `now` — the same write a crashed
    worker's last heartbeat became, read 30 seconds later.
    """
    await report_worker_node("live-w", now=utcnow())
    await report_worker_node("dead-w", now=utcnow() - timedelta(seconds=120))
    live = make_backend("live-w")
    dead = make_backend("dead-w")
    live_entry = await live.enqueue_entry(_facts())
    dead_entry = await dead.enqueue_entry(_facts())
    await live.reserve(1, cap=4)
    await dead.reserve(1, cap=4)
    removed = await live.reclaim_dead_workers(stale_after_s=30)
    assert removed == 2  # the dead worker's one row and its one reserve unit
    assert await live.poll_award(live_entry) is not None
    assert await live.poll_award(dead_entry) is None
    assert await _count("slotreserve", server_id=1, worker_id="dead-w") == 0
    assert await _count("slotreserve", server_id=1, worker_id="live-w") == 1


# -- the selection rule ----------------------------------------------------------------------


async def test_choose_backend_keeps_one_worker_on_the_in_process_path():
    """#1219 measured it: with one worker and no polling, the in-process backend is the choice —
    and while #985's guard is up this is what every production boot selects."""
    await report_worker_node("only-worker")
    backend = await choose_backend("only-worker")
    assert isinstance(backend, InProcessQueueBackend)
    assert backend.shared is False


async def test_choose_backend_goes_shared_only_when_several_workers_live():
    await report_worker_node("worker-a")
    await report_worker_node("worker-b")
    backend = await choose_backend("worker-a")
    assert isinstance(backend, SqliteQueueBackend)
    assert backend.shared is True
    await backend.close()


async def test_choose_backend_stays_in_process_with_no_registry_rows():
    """A registry that says nothing is not a fleet: the count is zero, and zero is one worker's world."""
    backend = await choose_backend("ghost")
    assert isinstance(backend, InProcessQueueBackend)


async def test_choose_backend_refuses_a_memory_database(monkeypatch):
    """An in-memory URL cannot be shared across processes, so it stays in-process by necessity."""
    import buncha_ai.routing.queue_backend as qb

    class _MemSettings:
        database_url = "sqlite+aiosqlite:///:memory:"

    monkeypatch.setattr(qb, "get_settings", lambda: _MemSettings())
    await report_worker_node("worker-a")
    await report_worker_node("worker-b")
    backend = await qb.choose_backend("worker-a")
    assert isinstance(backend, InProcessQueueBackend)
