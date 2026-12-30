"""#1182: the suite shares one database and never folded its log, so #716's job declined over it.

`tests/test_retention_compact.py` failed three tests in a full quick run and passed the same three when
it ran alone: `compact_database()` folds the log with `PRAGMA wal_checkpoint(TRUNCATE)` before it
measures, and with the log grown to a few thousand pages by 240 earlier modules that fold is slow enough
to overlap a pooled read or a background loop's write. It returns busy, so the job answers
`readers_open` — a correct answer for a router with a reader, and a wrong one for a test that wants to
know what a *quiet* database looks like — and the on-demand route's shutdown then died on
`database is locked`.

These cases hold the boundary fold from the three ends that matter: the frames really are in the log and
not yet in the main file (so a session that never folds does accumulate), a fold moves them and leaves
the rows intact (so folding is not a lossy tidy-up), and the fixture is applied to every test so it
cannot be dropped while the retention module silently depends on it.

#1224 moved the fold and compaction cases onto a database they own. The coin flip on the shared file was
not this module's doing: a handle another module abandoned — an event loop torn down with a pooled
connection still open on it — holds a read mark on the suite's file forever, and a fold over that file
reports busy through no fault of the test doing the folding (measured: ~8 open handles on a failing run
against 3 on a passing one). A file nothing else has ever opened has no such handles, so `busy == 0` is
a property of the file the test created rather than a draw from the suite's luck. The mechanism case and
the boundary fixture still run against the shared file on purpose: one demonstrates the mode on the file
the suite actually accumulates over, and the other is what keeps the retention module's fold honest.
"""
from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from sqlalchemy import delete, event, func
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession

from buncha_ai.db import _configure_sqlite, get_session_factory
from buncha_ai.models import RequestLog, utcnow
from buncha_ai.monitor.retention import _database_file, compact_database
from buncha_ai.routing.scheduler import scheduler_registry
from conftest import _fold_wal


@pytest.fixture
def private_db(tmp_path, monkeypatch):
    """A database file this test owns end to end, with the router's seams pointed at it (#1224).

    The engine carries the router's own per-connection PRAGMAs — WAL mode among them — so the file
    behaves like a router database, not like a test fixture's toy. The two module globals in
    `buncha_ai.db` and the retention module's file lookup are redirected for the duration of the test,
    which is what makes the code under test run unchanged against a file it cannot share:
    `get_session_factory()` writes here, and `compact_database()`'s autocommit connection and its file
    measurement land here too. `monkeypatch` puts the shared engine back, so the next module never
    learns this file existed.
    """
    path = tmp_path / "buncha_ai.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{path}",
        connect_args={"check_same_thread": False},
    )
    event.listen(engine.sync_engine, "connect", _configure_sqlite)

    async def _create_schema() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)

    asyncio.run(_create_schema())
    monkeypatch.setattr("buncha_ai.db._engine", engine)
    monkeypatch.setattr(
        "buncha_ai.db._session_factory",
        async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession),
    )
    monkeypatch.setattr("buncha_ai.monitor.retention._database_file", lambda: path)

    yield path

    asyncio.run(engine.dispose())


def _path() -> str:
    path = _database_file()
    assert path is not None, "the suite runs against a file-backed SQLite database"
    return str(path)


def _wal_bytes(db: str) -> int:
    wal = f"{db}-wal"
    return os.stat(wal).st_size if os.path.exists(wal) else 0


def _pad(marker: str, count: int) -> None:
    """Rows named something no other test uses, so this file's writes are its own to measure."""
    payload = "x" * 400
    ts = utcnow()

    async def _go() -> None:
        async with get_session_factory()() as session:
            session.add_all([
                RequestLog(ts=ts, model_requested=marker, model_resolved=marker,
                           status=200, latency_ms=10, admission_note=payload)
                for _ in range(count)
            ])
            await session.commit()
    asyncio.run(_go())


def _count(marker: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            return int((await session.exec(
                select(func.count()).select_from(RequestLog)
                .where(RequestLog.model_requested == marker))).one())
    return asyncio.run(_go())


def _drop(marker: str) -> None:
    async def _go() -> None:
        async with get_session_factory()() as session:
            await session.exec(delete(RequestLog).where(RequestLog.model_requested == marker))
            await session.commit()
    asyncio.run(_go())


def test_a_modules_writes_are_in_the_log_and_not_yet_in_the_main_file():
    """The mechanism #1182 is about: writing lands in `-wal`, and the main file does not move.

    WAL mode writes frames to the log and leaves the main file alone until something checkpoints, so a
    session that never checkpoints accumulates a log nobody measures. That is how the retention module
    came to ask for a fold over ~18 MB of other modules' frames. Kept well under SQLite's
    auto-checkpoint threshold (1,000 pages) so the assertion is about the mode, not about a fold that
    happened by itself.
    """
    marker = f"walframe-{uuid.uuid4().hex[:8]}"
    db = _path()
    main_before = os.stat(db).st_size

    _pad(marker, 300)
    assert _count(marker) == 300

    assert _wal_bytes(db) > 0, "the writes are frames in the log, not pages in the main file"
    assert os.stat(db).st_size == main_before, "WAL mode leaves the main file untouched until a fold"

    _drop(marker)


def test_a_fold_moves_those_pages_into_the_main_file_and_keeps_the_rows(private_db):
    """What the boundary fold does: the log ends empty, the data is still there, nothing is busy.

    `busy == 0` is the fact the retention module needs — a fold that reports busy is what makes
    `compact_database()` decline — and on a file this test owns it is true by construction: the only
    handles on it are this test's own, and a pooled connection whose transaction has committed holds
    no read mark (#1224). `pages == 0` is the fold having finished. The rows surviving it is the check
    that folding is isolation and not a cleanup that discards something.
    """
    marker = f"walfold-{uuid.uuid4().hex[:8]}"
    db = str(private_db)
    _pad(marker, 300)
    assert _wal_bytes(db) > 0

    busy, pages_left = _fold_wal(db)
    assert busy == 0, "a fold on a database nobody is reading completes"
    assert pages_left == 0, "the fold took every frame, not part of them"
    assert _wal_bytes(db) == 0, "TRUNCATE leaves an empty log behind, not a file full of old frames"
    assert _count(marker) == 300, "the rows are in the database still, which is the whole point"


def test_a_folded_log_does_not_make_the_compaction_job_decline(private_db, monkeypatch):
    """The retention module's complaint, checked directly: a job that can fold does not say readers_open.

    This is the assertion that would have failed in a full run before #1182 — the job folded, the fold
    reported busy, and the reason came back `readers_open` for a reader this test had not opened. On the
    shared file that reader was another module's abandoned handle (#1224); on a file this test owns
    there is no such reader, so the job's own fold — over the frames padded below, which is the state
    the flaky runs died in — completes and the job answers on the merits. The traffic gate is pinned
    idle because the job asks it first and this suite has no requests in flight.
    """
    monkeypatch.setattr(scheduler_registry, "global_queued", lambda: 0)
    monkeypatch.setattr(scheduler_registry, "global_active", lambda: 0)
    _pad(f"compactfold-{uuid.uuid4().hex[:8]}", 300)

    result = asyncio.run(compact_database())
    assert result["reason"] != "readers_open", result


def test_the_module_boundary_fold_is_applied_to_every_test(request):
    """The fixture is autouse and module-scoped, so no module can run without it.

    `tests/test_retention_compact.py` depends on the boundary without naming it, which is exactly the
    shape a fixture gets deleted by. `request.fixturenames` is pytest's own list of what was applied, so
    this fails the moment the fixture is dropped or scoped away.
    """
    assert "_fold_the_write_ahead_log" in request.fixturenames