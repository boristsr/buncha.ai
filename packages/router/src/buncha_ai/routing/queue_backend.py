"""The fleet queue's backend: the in-process heap, or shared rows (#1176 stage 3).

#1176 item 3 moves the fleet queue's authority behind one seam so the queue can outlive a single
process: `InProcessQueueBackend` is today's `WaitQueue` — chosen when one worker runs, with no
polling and no round-trip — and `SqliteQueueBackend` is the shared mode #1219 ruled (comment
39474, 2026-12-29): waiting entries and awards as rows, ordered by the same ladder through columns
and one `ORDER BY` (follow-on B1), a wake poll of about 50 ms for a cross-worker waiter, and
whoever frees a slot awarding it through one atomic `UPDATE` (follow-on C). The ruling's division of
truth: per-worker in-process counters stay authoritative for **local** headroom, while the rows
decide the **fleet** cap — an arrival's grab is an awaited atomic reserve here, and the four sync
doors keep their shape because shared mode gets its own award path rather than a rewrite of the
call sites (230 of them, measured in #1219).

This module is dormant groundwork: #985's boot guard still refuses a second worker
(`MULTI_WORKER_SUPPORTED = False`), so `choose_backend` selects the in-process backend in every
production boot today, and the shared path is exercised by tests instead. The stage's acceptance
bar is that one worker behaves identically with the backend installed, which is why every hook the
scheduler takes from this module is gated on `shared` and why `InProcessQueueBackend` is a no-op
rather than a re-implementation: the `WaitQueue` inside `ServerScheduler` **is** the in-process
queue, and this object is the chosen shape of that fact.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

import aiosqlite

from ..config import get_settings
from ..coordination import NODE_STALE_S, live_worker_count
from ..logging_config import get_logger

log = get_logger("queue_backend")

# #1176 item 3's wake poll: how often a waiter whose row may be awarded by another worker looks.
# 50 ms is below anything a queued request notices and above anything a SQLite read costs.
POLL_S = 0.05

# The storage format SQLModel's UTCDateTime leaves in SQLite (naive UTC, space-separated,
# microseconds), which the reclamation pass has to compare `workernode.heartbeat_at` against in
# raw SQL. Verified against what `report_worker_node` writes, not assumed from the ORM.
_HEARTBEAT_FMT = "%Y-%m-%d %H:%M:%S.%f"


@dataclass(frozen=True)
class QueueRow:
    """One `queueentry` row as read back: what the award pass and the watcher act on."""

    id: int
    worker_id: str
    server_id: int
    model: str
    family: str
    rank: int
    user_id: int | None
    state: str
    granted_by: int
    granted_at: float | None


_ROW_COLUMNS = "id, worker_id, server_id, model, family, \"rank\", user_id, state, granted_by, granted_at"


@dataclass(frozen=True)
class EnqueueFacts:
    """Everything one waiter's row carries, computed by the scheduler that owns the facts.

    The ladder key (`ladder_band`, `owner_flag`) is computed here rather than in SQL because
    `owner_id` is a machine's, and SQL cannot ask a machine anything. `enqueue_time` is wall-clock:
    the in-process field is a per-process monotonic reading, and a tiebreak that means nothing to
    another worker is not a tiebreak. `allowed` is #315's candidate list as a frozenset; the
    backend stores it comma-joined and empty means the caller recorded no rule.
    """

    server_id: int
    model: str
    family: str
    rank: int
    ladder_band: int
    owner_flag: int
    enqueue_time: float
    seq: int
    allowed: frozenset[int] = frozenset()
    user_id: int | None = None
    key_id: int | None = None
    conv_id: str | None = None
    stand_until: float | None = None
    stand_server_id: int | None = None
    pushed_at: float | None = None


class QueueBackend(Protocol):
    """The seam: `shared` says which world this is, the methods are the shared world's verbs.

    A real `typing.Protocol` — the two implementations inherit it explicitly, and the hooks gate
    every call on `shared` and so never reach a method the in-process backend does not answer with
    a no-op. The method set is the lifecycle in order: reserve the fleet's cap, enqueue the row,
    award it (wherever a slot was freed), poll it (where the waiter waits), finish or drop it, and
    reclaim what dead workers left behind.
    """

    shared: bool

    # The cadence at which a shared-mode watcher looks at its row. The SQLite backend sets it
    # from its constructor; the in-process backend never polls (every hook is gated on
    # `shared`), so the class default is never a cadence in practice.
    poll_s: float = POLL_S

    async def reserve(self, server_id: int, cap: int) -> bool:
        """Take one unit of this machine's fleet cap, or say no. `cap <= 0` is #697's unlimited."""

    async def release_reserve(self, server_id: int) -> None:
        """Give this worker's unit of `server_id`'s cap back."""

    async def enqueue_entry(self, facts: EnqueueFacts) -> int:
        """Write the waiting row; returns its id, 0 when rows are not this world's queue."""

    async def award_next(
        self, server_id: int, *, busy: Sequence[str] = (), blocked: Sequence[str] = (),
    ) -> QueueRow | None:
        """The ruling's one atomic `UPDATE` (#1219 follow-on C): flip the top eligible waiting row
        on `server_id` to `granted` and name the granter. `busy` is #98's in-flight-model gate and
        `blocked` the #400/#499 quiet-and-hold set, both passed by the machine freeing the slot so
        the gate stays inside the award rather than beside it."""

    async def poll_award(self, row_id: int) -> QueueRow | None:
        """The waiter's ~50 ms look: the row as it stands, or None once it is gone."""

    async def drop_if_waiting(self, row_id: int) -> None:
        """Remove a row that is still `waiting` — the waiter left without being awarded."""

    async def finish_award(self, row_id: int) -> None:
        """Remove the awarded row after its waiter has taken the slot it names."""

    async def reclaim_dead_workers(self, *, stale_after_s: float = NODE_STALE_S) -> int:
        """Take back every row and every reserve of a worker `workernode` says is not heartbeating."""

    async def close(self) -> None:
        """Release whatever the backend holds at shutdown. The in-process backend holds nothing."""


class InProcessQueueBackend(QueueBackend):
    """The one-worker choice: no rows, no polling, no round-trip (#1219 option 1).

    Every method answers the way the in-process path already behaves — the grab always has room the
    rows can see, there is nothing to award across a process boundary, and there is no dead worker
    to reclaim from — so the scheduler's shared-mode hooks, gated on `shared`, never fire while
    this is the chosen backend, and one worker's behaviour is byte-for-byte what it was before this
    module existed. That is the stage's acceptance bar, and it is why the no-op is the point
    rather than a placeholder.
    """

    shared = False

    async def reserve(self, server_id: int, cap: int) -> bool:
        return True

    async def release_reserve(self, server_id: int) -> None:
        return None

    async def enqueue_entry(self, facts: EnqueueFacts) -> int:
        return 0

    async def award_next(
        self, server_id: int, *, busy: Sequence[str] = (), blocked: Sequence[str] = (),
    ) -> QueueRow | None:
        return None

    async def poll_award(self, row_id: int) -> QueueRow | None:
        return None

    async def drop_if_waiting(self, row_id: int) -> None:
        return None

    async def finish_award(self, row_id: int) -> None:
        return None

    async def reclaim_dead_workers(self, *, stale_after_s: float = NODE_STALE_S) -> int:
        return 0

    async def close(self) -> None:
        return None


class SqliteQueueBackend(QueueBackend):
    """The shared mode: the queue as rows, one dedicated connection, explicit transactions.

    Its own `aiosqlite` connection rather than the app's pool, for the one property the pool does
    not offer: `isolation_level=None` with hand-written `BEGIN IMMEDIATE`, which is what makes the
    reserve's check-then-take one atomic act across processes (SQLite serialises writers; the
    `busy_timeout` below is how a contender waits its turn instead of failing). The app's pool
    keeps its invariant — a connection checked out only for the length of one operation — and this
    connection belongs to this backend alone. WAL is already the file's mode; the pragma is restated
    so a database this backend created for itself is in the same world as one the app made.

    Concurrency inside one process is an `asyncio.Lock` around the transactional reserve: two
    arrivals' reserves must not interleave their `BEGIN`/`COMMIT` on the one connection, and the
    lock costs nothing the rows do not already cost. Single-statement operations (the award, the
    polls, the drops) are atomic by themselves and take no lock.

    What this class deliberately does **not** settle is the cross-process accounting a live
    multi-worker fleet would expose — a granted waiter's slot return, the residual race between a
    local dispatch grant and this pass's award of the same row, the `queue_full` depth a shared
    line publishes. Those are the guard-lift ticket's with live-fleet evidence; #985's guard keeps
    every one of them out of production until then, and #1219's ruling is what keeps the shape here
    from having to guess them.
    """

    shared = True

    def __init__(
        self, database_path: str, worker_id: str, *, poll_s: float = POLL_S,
        stale_after_s: float = NODE_STALE_S,
    ) -> None:
        self._path = str(database_path)
        self.worker_id = worker_id
        self.poll_s = poll_s
        self.stale_after_s = stale_after_s
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    # -- connection ---------------------------------------------------------------

    async def _db(self) -> aiosqlite.Connection:
        if self._conn is None:
            self._conn = await aiosqlite.connect(self._path, isolation_level=None)
            await self._conn.execute("PRAGMA busy_timeout=5000")
            await self._conn.execute("PRAGMA journal_mode=WAL")
        return self._conn

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @asynccontextmanager
    async def _tx(self) -> AsyncGenerator[aiosqlite.Cursor]:
        """One `BEGIN IMMEDIATE` transaction, serialised against this backend's own tasks."""
        async with self._lock:
            conn = await self._db()
            cur = await conn.cursor()
            await cur.execute("BEGIN IMMEDIATE")
            try:
                yield cur
                await cur.execute("COMMIT")
            except BaseException:
                await cur.execute("ROLLBACK")
                raise

    # -- the fleet cap -------------------------------------------------------------

    async def reserve(self, server_id: int, cap: int) -> bool:
        """The ruling's awaited atomic reserve: sum the machine's rows, take one unit if under.

        One transaction, so two workers cannot between them take the machine's last slot and no
        context switch can land between the sum and the take. `cap <= 0` is #697's unlimited
        machine: the count check **is** the cap, and a cap of zero says there is none.
        """
        if cap <= 0:
            return True
        now = time.time()
        async with self._tx() as cur:
            await cur.execute(
                "SELECT COALESCE(SUM(count), 0) FROM slotreserve WHERE server_id = ?",
                (server_id,),
            )
            row = await cur.fetchone()
            if row is not None and row[0] >= cap:
                return False
            await cur.execute(
                "INSERT INTO slotreserve (server_id, worker_id, count, max_concurrent, updated_at)"
                " VALUES (?, ?, 1, ?, ?)"
                " ON CONFLICT(server_id, worker_id) DO UPDATE SET"
                " count = count + 1, max_concurrent = excluded.max_concurrent,"
                " updated_at = excluded.updated_at",
                (server_id, self.worker_id, cap, now),
            )
        return True

    async def release_reserve(self, server_id: int) -> None:
        """Give this worker's unit back; a row that reaches zero is removed, not parked at zero.

        The two statements need no transaction between them: the intermediate `count = 0` state is
        visible to a concurrent sum and costs it nothing (zero units held), and each statement is
        atomic on its own.
        """
        conn = await self._db()
        await conn.execute(
            "UPDATE slotreserve SET count = count - 1, updated_at = ?"
            " WHERE server_id = ? AND worker_id = ? AND count > 0",
            (time.time(), server_id, self.worker_id),
        )
        await conn.execute(
            "DELETE FROM slotreserve WHERE server_id = ? AND worker_id = ? AND count <= 0",
            (server_id, self.worker_id),
        )

    # -- the waiting rows ----------------------------------------------------------

    async def enqueue_entry(self, facts: EnqueueFacts) -> int:
        """Write the waiting row. One INSERT, atomic by itself, so no transaction and no lock."""
        conn = await self._db()
        cur = await conn.execute(
            "INSERT INTO queueentry (worker_id, server_id, model, family, \"rank\", ladder_band,"
            " owner_flag, enqueue_time, seq, pushed_at, stand_until, stand_server_id, allowed,"
            " user_id, key_id, conv_id, state, granted_by, granted_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'waiting', 0, NULL)",
            (
                self.worker_id, facts.server_id, facts.model, facts.family, facts.rank,
                facts.ladder_band, facts.owner_flag, facts.enqueue_time, facts.seq,
                facts.pushed_at, facts.stand_until, facts.stand_server_id,
                ",".join(str(s) for s in sorted(facts.allowed)),
                facts.user_id, facts.key_id, facts.conv_id,
            ),
        )
        return int(cur.lastrowid or 0)

    async def award_next(
        self, server_id: int, *, busy: Sequence[str] = (), blocked: Sequence[str] = (),
    ) -> QueueRow | None:
        """Follow-on C's one atomic `UPDATE`, with B1's columns doing the ordering.

        The subselect is the eligibility the in-process pop family enforces, expressed where the
        award can see it: still waiting, admitted against this machine or carrying it in #315's
        candidate list, and not paying a residency hold **here** right now (#473 — a hold owed on
        another machine excludes nothing, #497). `busy` is #98's gate (a drained single-model
        server's freed slot goes to the model in flight) and `blocked` the #400/#499 quiet-and-
        hold set; both are facts of the machine freeing the slot, passed in so the owner stays
        inside the gate rather than above it (#393's invariant). The order is #386's ladder key —
        band, owner flag, rank, arrival, seq — with the row id as the fleet-wide tiebreak the
        per-process `seq` cannot be. `RETURNING` hands the awarded row back in the same act, which
        is what keeps "who was awarded" from being a second read that can disagree with the first.
        """
        now = time.time()
        clauses = [
            "state = 'waiting'",
            "(server_id = ? OR (allowed != '' AND (',' || allowed || ',') LIKE '%,' || ? || ',%'))",
            # #473's hold excludes a row from the machine it binds and no other (#497): a hold
            # owed here is a place this machine's dispatcher must not jump, a hold owed on
            # another machine says nothing about this one's freed slot.
            "(stand_until IS NULL OR stand_until <= ? OR stand_server_id != ?)",
        ]
        # Placeholder order follows the SQL text: the SET clause's two first, then the subselect's.
        params: list[object] = [server_id, now, server_id, server_id, now, server_id]
        if busy:
            clauses.append(f"model IN ({','.join('?' * len(busy))})")
            params.extend(busy)
        if blocked:
            clauses.append(f"model NOT IN ({','.join('?' * len(blocked))})")
            params.extend(blocked)
        sql = (
            f"UPDATE queueentry SET state = 'granted', granted_by = ?, granted_at = ?"
            f" WHERE id = (SELECT id FROM queueentry WHERE {' AND '.join(clauses)}"
            f' ORDER BY ladder_band, owner_flag, "rank", enqueue_time, seq, id LIMIT 1)'
            f" RETURNING {_ROW_COLUMNS}"
        )
        conn = await self._db()
        async with conn.execute(sql, tuple(params)) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return _row_from(row)

    async def poll_award(self, row_id: int) -> QueueRow | None:
        """The waiter's look. None means the row is gone — dropped, awarded and finished, or
        reclaimed with its worker — and the waiter stops looking."""
        conn = await self._db()
        async with conn.execute(
            f"SELECT {_ROW_COLUMNS} FROM queueentry WHERE id = ?", (row_id,)
        ) as cur:
            row = await cur.fetchone()
        return _row_from(row) if row is not None else None

    async def drop_if_waiting(self, row_id: int) -> None:
        """The waiter left without being awarded (timeout, disconnect, cancellation): the row goes
        only if it is still `waiting`, so a row another worker has already awarded is left for the
        award to stand by — flipping it back is this pass's caller's act, not the door's."""
        conn = await self._db()
        await conn.execute(
            "DELETE FROM queueentry WHERE id = ? AND state = 'waiting'", (row_id,)
        )

    async def finish_award(self, row_id: int) -> None:
        """The awarded waiter's own removal, once it holds the slot the row named."""
        conn = await self._db()
        await conn.execute(
            "DELETE FROM queueentry WHERE id = ? AND state = 'granted'", (row_id,)
        )

    # -- the dead ------------------------------------------------------------------

    async def reclaim_dead_workers(self, *, stale_after_s: float = NODE_STALE_S) -> int:
        """`workernode` says who is heartbeating; everything of everyone else goes.

        A SIGKILLed worker leaves a heartbeat that ages out and rows nobody will ever finish —
        waiters that can no longer be polled and reserve units that can no longer be released.
        The registry is the same liveness source #1176 stage 1 built for the boot guard, and the
        cutoff is compared in the storage format the ORM leaves behind (naive UTC, microseconds),
        which the tests pin against what `report_worker_node` actually writes.
        """
        cutoff = (datetime.now(UTC) - timedelta(seconds=stale_after_s)).strftime(_HEARTBEAT_FMT)
        conn = await self._db()
        cur = await conn.execute(
            "DELETE FROM queueentry WHERE worker_id NOT IN"
            " (SELECT worker_id FROM workernode WHERE heartbeat_at >= ?)",
            (cutoff,),
        )
        removed = cur.rowcount or 0
        cur = await conn.execute(
            "DELETE FROM slotreserve WHERE worker_id NOT IN"
            " (SELECT worker_id FROM workernode WHERE heartbeat_at >= ?)",
            (cutoff,),
        )
        removed += cur.rowcount or 0
        return removed


def _row_from(row: Sequence) -> QueueRow:
    return QueueRow(
        id=row[0], worker_id=row[1], server_id=row[2], model=row[3], family=row[4],
        rank=row[5], user_id=row[6], state=row[7], granted_by=row[8], granted_at=row[9],
    )


# -- selection ------------------------------------------------------------------------

_backend: QueueBackend | None = None


def install_queue_backend(backend: QueueBackend | None) -> None:
    """Set the process's backend. `None` puts the scheduler back on its own doors with no seam."""
    global _backend
    _backend = backend


def get_queue_backend() -> QueueBackend | None:
    """What this process chose at boot; None until `install_queue_backend` has run."""
    return _backend


async def choose_backend(worker_id: str) -> QueueBackend:
    """#1176 item 3's selection: one live worker is the in-process fast path, more is the rows.

    `live_worker_count` is the registry #1176 stage 1 built for the boot guard, and its docstring
    already names this as the source: "``1`` is what selects the in-process fast path everywhere
    else." With #985's guard up the count cannot exceed 1 in production, so this selects the
    in-process backend at every boot today — the mechanism is here so lifting the guard is a
    guard change and not a second design. A database that cannot be shared across processes
    (an in-memory URL) stays in-process by necessity, not by choice.
    """
    count = await live_worker_count()
    url = get_settings().database_url
    if count > 1 and url.startswith("sqlite+aiosqlite:///") and ":memory:" not in url:
        backend = SqliteQueueBackend(url.removeprefix("sqlite+aiosqlite:///"), worker_id)
        log.info("queue_backend_shared", worker_id=worker_id, live_workers=count)
        return backend
    log.debug("queue_backend_in_process", worker_id=worker_id, live_workers=count)
    return InProcessQueueBackend()
