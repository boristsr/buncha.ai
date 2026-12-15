"""Async SQLAlchemy engine + session factory, SQLite WAL setup (§2.3, §9)."""
from __future__ import annotations

from collections.abc import AsyncIterator

import anyio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import AsyncAdaptedQueuePool, StaticPool
from sqlmodel.ext.asyncio.session import AsyncSession

from .config import get_settings

_engine = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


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
        with anyio.CancelScope(shield=True), anyio.fail_after(_TEARDOWN_GUARD_S):
            await session.close()


async def dispose_engine() -> None:
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None
