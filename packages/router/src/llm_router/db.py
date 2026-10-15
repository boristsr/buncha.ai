"""Async SQLAlchemy engine + session factory, SQLite WAL setup (§2.3, §9)."""
from __future__ import annotations

from collections.abc import AsyncIterator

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


async def session_scope() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency / context manager yielding a committed session."""
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def dispose_engine() -> None:
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None
