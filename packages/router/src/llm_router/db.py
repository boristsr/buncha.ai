"""Async SQLAlchemy engine + session factory, SQLite WAL setup (§2.3, §9)."""
from __future__ import annotations

from collections.abc import AsyncIterator

import anyio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool, StaticPool
from sqlmodel.ext.asyncio.session import AsyncSession

from .config import get_settings

_engine = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def _configure_sqlite(dbapi_connection, _record):
    """Per-connection PRAGMAs: WAL for concurrent readers, NORMAL sync, FK enforcement."""
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.close()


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
                # File-backed SQLite + WAL: give each session its own connection so
                # concurrent discovery / auth / logging tasks never share one connection.
                # WAL + busy_timeout serialize the single writer. (Multi-worker swap — §2.3.)
                kwargs["poolclass"] = NullPool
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
