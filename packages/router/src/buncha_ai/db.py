"""Async SQLAlchemy engine + session factory, SQLite WAL setup (§2.3, §9)."""
from __future__ import annotations

from collections.abc import AsyncIterator

import anyio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session as _SyncSession
from sqlalchemy.pool import AsyncAdaptedQueuePool, StaticPool
from sqlalchemy.util import greenlet_spawn
from sqlmodel.ext.asyncio.session import AsyncSession

from .config import get_settings
from .logging_config import get_logger

_engine = None
_session_factory: async_sessionmaker[AsyncSession] | None = None

log = get_logger("db")


# #542(a): the read buffers SQLite was left choosing for itself. The default page cache is 2 MiB
# per connection, and with a 40-connection pool the hot pages — server rows, key rows, the
# model→server index, the whole small candidate side of the ledger — were re-read below the cache
# constantly. 8 MiB per connection clears the hot set with room to spare; the cache only grows as
# pages are touched, so the worst case (the measured ~35-connection plateau, ~280 MiB) is a ceiling
# on a DB far larger than this one, not a standing cost. `mmap_size` maps the file so a read is a
# page-cache fault instead of a copy into the connection's own buffer, and mapped pages are *shared*
# across connections by the OS — this is the cheap half, and it is capped well above any real DB
# file, reads beyond the mapping simply take the ordinary path. `temp_store=MEMORY` keeps the
# occasional sort off disk. This is the whole of the "increase memory buffers" half of the #542
# ruling; the second half (event-driven caching of the candidate-side data) waits behind it.
_PAGE_CACHE_KIB = -8_192  # negative = KiB, SQLite's unit dialect: 8 MiB per connection
_MMAP_BYTES = 64 * 1024 * 1024


def _configure_sqlite(dbapi_connection, _record):
    """Per-connection PRAGMAs: WAL for concurrent readers, NORMAL sync, FK enforcement,
    and the #542 read buffers (`cache_size`, `mmap_size`, `temp_store`)."""
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.execute(f"PRAGMA cache_size={_PAGE_CACHE_KIB}")
    cursor.execute(f"PRAGMA mmap_size={_MMAP_BYTES}")
    cursor.execute("PRAGMA temp_store=MEMORY")
    cursor.close()


# #395: file-backed SQLite used `NullPool` — one fresh connection per session checkout, which in
# aiosqlite means a thread start and every `_configure_sqlite` PRAGMA on the request's critical
# path. Measured at `caa32d5` (ticket): 21.4 ms of router CPU per dispatched request, and pooling
# the same code path bought 76.4 req/s from 60.8 (+26 %) and 14.4 ms/req (-33 %).
#
# The ceiling below is measured, not chosen. A router driving four fake engines held **24** live
# connections at 32 concurrent requests, **31** at 64, and **35** at 128 — demand *plateaus* around
# 35 because both checkouts a request makes are short (see the seam in `proxy/router.py`, and
# `_publish` in `routing/warmth.py`), while throughput *falls* past 64. `pool_size + max_overflow`
# = 40 sits above the worst measured peak with headroom, and keeps the reserve finite where `NullPool`
# was unbounded.
_POOL_SIZE = 20
_POOL_OVERFLOW = 20

# How long a checkout may wait for one of those 40 before the router refuses. `NullPool` had no wait,
# so this number is new, and the default (30 s) was wrong for a request path: held at 30 s, a
# saturated pool showed up as 41 % failures with a **30.4 s p50** — the ticket's `500 no_json_body`
# rows, which is exactly the shape this setting replaces with a named refusal (see
# `_db_pool_exhausted` in `main.py`). A checkout that has to wait at all is waiting on milliseconds
# of someone's admission read, so 10 s is a generous saturation signal, not a queue.
_POOL_TIMEOUT_S = 10.0


def get_engine():
    global _engine, _session_factory
    if _engine is None:
        settings = get_settings()
        kwargs: dict = {"echo": False, "future": True}
        # A single-file SQLite DB in a single process: share one connection pool
        # so WAL + in-thread writes stay coherent. (Multi-worker swap point — §2.3.)
        if settings.database_url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False}
            if ":memory:" in settings.database_url:
                # In-memory DB: one shared connection is the only way to keep it alive.
                kwargs["poolclass"] = StaticPool
            else:
                # File-backed SQLite + WAL, bounded pool (#395).
                #
                # Each connection still belongs to exactly one session at a time — never shared
                # between concurrent tasks — which is the property `NullPool` was chosen for and
                # what makes WAL + `busy_timeout` the thing that serialises the single writer. A
                # bounded pool changes *reuse*, not sharing: a connection is returned to the pool
                # when its session closes, and a pool checkout is the only way another task gets
                # one. That is safe for the same reason the ticket's A/B was: a connection is only
                # ever checked out for the length of a database operation.
                #
                # It was impossible while a request session spanned the upstream dispatch — one
                # checkout per in-flight request makes any pool smaller than the router's own
                # concurrency a deadlock, and the 30.4 s p50 above is what happens when you try it
                # anyway. The seam in `proxy/router.py` is what makes this safe; the two changes are
                # one mechanism and must be read together.
                kwargs["poolclass"] = AsyncAdaptedQueuePool
                kwargs["pool_size"] = _POOL_SIZE
                kwargs["max_overflow"] = _POOL_OVERFLOW
                kwargs["pool_timeout"] = _POOL_TIMEOUT_S
        _engine = create_async_engine(settings.database_url, **kwargs)
        event.listen(_engine.sync_engine, "connect", _configure_sqlite)
        _session_factory = async_sessionmaker(
            _engine, expire_on_commit=False, class_=AsyncSession
        )
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    get_engine()
    assert _session_factory is not None
    return _session_factory


# Hard cap on one teardown step (commit / rollback / close), #175. Must exceed SQLite's
# 5 s busy_timeout (see _configure_sqlite) so a wedged-but-finishing op is not cut off;
# a teardown outlasting this is cancelled in a bounded way instead of wedging the task.
_TEARDOWN_GUARD_S = 10.0


# ---------------------------------------------------------------------------
# #454: a teardown the guard cuts off used to lose the pool slot it was holding.
#
# Measured on this code (the shape of `tests/test_session_cancel_teardown.py`, the
# regression test added with this ticket): a request task cancelled while its write is
# wedged behind a real SQLite lock leaves #395's pool **one connection short forever**.
# The cancellation of a driver await makes SQLAlchemy mark the connection unusable, so by
# the time `session.close()` runs the pooled record has already been invalidated; the
# guard's deadline then cuts that close off, the ORM forgets the connection on its side,
# and nothing ever hands the record back. `pool.checkedout()` goes 0 → 1 and stays there:
# `gc.collect()` does not recover it, nor does time — only `engine.dispose()` does. One
# wedged cancel, one lost slot, and #395 sized 20 + 20 against a measured plateau of 35,
# so five of these turn `db_pool_exhausted` from a saturation signal into a leak nobody
# sized for. The ordinary client disconnect (cancelled at a non-DB await) does *not* take
# this path: its close finishes inside the guard and the slot comes back on its own.
#
# The fix is the same rule #175 rules, extended to the last step: hand the slot back
# explicitly, and bound the doing of it. A close that cannot complete costs its deadline
# and that one slot — today's outcome — and never wedges the teardown.
#
# The handle has to be taken *before* teardown: once the connection is invalidated the
# engine's `Connection` drops it and the session has nothing left to release, which is
# precisely why the plain close could not finish the job. So `Session.after_begin` — a
# documented ORM event, fired with the session, its transaction and the connection it
# began on — remembers this session's pool record *and the fairy it was handed*, and the
# teardown below hands back any of them the pool still counts as held by that same fairy.
# That identity test is what makes the check safe rather than merely plausible: a record the
# close *did* return goes back on the free queue, and between the close and this recovery the
# loop can run another request, which would otherwise be wearing the record as `in_use` right
# here. Recovering somebody else's live connection would make this fix the bug.
#
# `_checkin_failed` is the return path, chosen because it is SQLAlchemy's own for exactly
# this state (its comment: *"the record must be returned in any case; nothing else will
# ever return it"*): it invalidates the connection — the transactional state is unknown, so
# the slot is recycled on next checkout rather than reused dirty — and returns the record to
# the pool for certain.
# ---------------------------------------------------------------------------

# The recovery is 0.1 ms in every measured shape, because by then the driver is already
# terminated and the call is bookkeeping. It is bounded anyway, and deliberately *below*
# SQLite's 5 s busy_timeout: waiting out a wedged driver here is the thing being fixed.
_STRANDED_GUARD_S = 2.0

# Attribute #454's listener writes on the sync session: `(pool record, fairy)` pairs this
# session has been handed. Namespaced because it lives on an object this package does not
# own; nothing outside this file reads it.
_STRANDED_ATTR = "_buncha_pool_holds"

# #454's production-frequency count: how many pool slots this process has had to hand back
# because a teardown was cut off before it could. Every one is also logged as
# `db_stranded_connection_returned`, with the pool's own status beside it. A measurement,
# not a gate: nothing reads it to decide anything.
stranded_connection_returns = 0


def _remember_pool_hold(session: _SyncSession, _transaction, connection) -> None:
    """`Session.after_begin`: remember the pool slot behind this session's connection."""
    fairy = getattr(connection, "_dbapi_connection", None)
    record = getattr(fairy, "_connection_record", None)
    if record is None or fairy is None:
        return
    holds = getattr(session, _STRANDED_ATTR, None)
    if holds is None:
        holds = []
        setattr(session, _STRANDED_ATTR, holds)
    if not any(one[0] is record for one in holds):
        holds.append((record, fairy))


# Module scope, so it is registered once however many engines `get_engine()` makes.
event.listen(_SyncSession, "after_begin", _remember_pool_hold)


def _check_in_orphans(holds: list) -> int:
    """Return every slot in `holds` this session still owns and the pool still counts out."""
    returned = 0
    for record, fairy in holds:
        # `fairy_ref` is the pool's own note of who holds the slot: a checkin clears it, and
        # the next checkout sets it to the new holder's fairy. So "still the fairy we were
        # handed" is the whole test, and it answers both of the states a hold can be in by
        # now — the close got there first, or another request was handed the slot after the
        # close. Pulling a live connection out of another request would make #454's fix the
        # bug. A record cannot be handed to anyone while a fairy is attached to it: it is not
        # on the free queue until its holder checks it in.
        holder = record.fairy_ref() if record.fairy_ref is not None else None
        if holder is not fairy:
            continue
        record._checkin_failed(TimeoutError("session teardown cut off (#454)"))
        returned += 1
    return returned


async def _return_stranded_slots(holds: list) -> None:
    """#454: give back any pool slot the teardown above failed to return.

    Runs in its own `finally`, so a close that raised and a close that timed out both get
    this. It never raises: the caller is already unwinding a failed teardown, and a second
    failure there would only bury the first.
    """
    global stranded_connection_returns
    if not holds:
        return
    try:
        with anyio.CancelScope(shield=True), anyio.fail_after(_STRANDED_GUARD_S):
            # In a greenlet: `invalidate` inside it may reach the driver's terminate, and
            # that is SQLAlchemy's awaited-from-a-greenlet path. It is also atomic with the
            # ownership test in `_check_in_orphans` — no await means nothing else can be
            # handed the record between deciding it is ours and handing it back.
            returned = await greenlet_spawn(_check_in_orphans, holds)
    except Exception as exc:  # recovery is best-effort by design; a second failure buries the first
        log.warning("db_stranded_connection_return_failed", error=f"{type(exc).__name__}: {exc}")
        return
    if not returned:
        return
    stranded_connection_returns += returned
    log.warning("db_stranded_connection_returned", count=returned, pool=get_engine().pool.status())


async def session_scope() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency / context manager yielding a committed session.

    Teardown (#175): commit/rollback/close run in a shielded anyio scope with a hard
    timeout. When a request task is cancelled mid-DB-await it unwinds here while its
    session still has a wedged op queued. The plain ``async with session`` teardown —
    SQLAlchemy's ``_run_to_completion`` — swallows the cancel scope's re-delivered
    cancellations behind fresh ``asyncio.shield`` retries on a close that never
    completes, so the task never exits the scope and anyio re-delivers cancellation
    forever: the 100 % main-thread CPU livelock (SQLAlchemy/anyio cancellation
    interaction, see the ticket). Entering a shielded scope moves the task out of the
    delivery loop's reach (anyio skips shielded child scopes), and the deadline bounds
    a stuck teardown, so the task always leaves the cancel scope promptly.

    #454 adds the step the guard's deadline can leave undone: the pool slot. Whatever the
    close achieved, any slot this session was handed and the pool still counts as out on
    this session's fairy is handed back, under its own deadline.
    """
    factory = get_session_factory()
    session = factory()
    try:
        yield session
        with anyio.CancelScope(shield=True), anyio.fail_after(_TEARDOWN_GUARD_S):
            await session.commit()
    except Exception:
        with anyio.CancelScope(shield=True), anyio.fail_after(_TEARDOWN_GUARD_S):
            await session.rollback()
        raise
    finally:
        holds = list(getattr(session.sync_session, _STRANDED_ATTR, None) or ())
        setattr(session.sync_session, _STRANDED_ATTR, [])
        try:
            with anyio.CancelScope(shield=True), anyio.fail_after(_TEARDOWN_GUARD_S):
                await session.close()
        finally:
            await _return_stranded_slots(holds)


async def dispose_engine() -> None:
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None
