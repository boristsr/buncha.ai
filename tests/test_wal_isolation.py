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
"""
from __future__ import annotations

import asyncio
import os
import uuid

from sqlalchemy import delete, func
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.models import RequestLog, utcnow
from buncha_ai.monitor.retention import _database_file, compact_database
from buncha_ai.routing.scheduler import scheduler_registry
from conftest import _fold_wal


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


def test_a_fold_moves_those_pages_into_the_main_file_and_keeps_the_rows():
    """What the boundary fold does: the log ends empty, the data is still there, nothing is busy.

    `busy == 0` is the fact the retention module needs — a fold that reports busy is what makes
    `compact_database()` decline — and `pages == 0` is the fold having finished. The rows surviving it is
    the check that folding is isolation and not a cleanup that discards something.
    """
    marker = f"walfold-{uuid.uuid4().hex[:8]}"
    db = _path()
    _pad(marker, 300)
    assert _wal_bytes(db) > 0

    busy, pages_left = _fold_wal(db)
    assert busy == 0, "a fold on a database nobody is reading completes"
    assert pages_left == 0, "the fold took every frame, not part of them"
    assert _wal_bytes(db) == 0, "TRUNCATE leaves an empty log behind, not a file full of old frames"
    assert _count(marker) == 300, "the rows are in the database still, which is the whole point"

    _drop(marker)


def test_a_folded_log_does_not_make_the_compaction_job_decline(monkeypatch):
    """The retention module's complaint, checked directly: on a folded log it does not say readers_open.

    This is the assertion that would have failed in a full run before #1182 — the job folded, the fold
    reported busy, and the reason came back `readers_open` for a reader this test had not opened. The
    traffic gate is pinned idle because the job asks it first and this suite has no requests in flight.
    """
    monkeypatch.setattr(scheduler_registry, "global_queued", lambda: 0)
    monkeypatch.setattr(scheduler_registry, "global_active", lambda: 0)
    db = _path()
    _fold_wal(db)

    result = asyncio.run(compact_database())
    assert result["reason"] != "readers_open", result


def test_the_module_boundary_fold_is_applied_to_every_test(request):
    """The fixture is autouse and module-scoped, so no module can run without it.

    `tests/test_retention_compact.py` depends on the boundary without naming it, which is exactly the
    shape a fixture gets deleted by. `request.fixturenames` is pytest's own list of what was applied, so
    this fails the moment the fixture is dropped or scoped away.
    """
    assert "_fold_the_write_ahead_log" in request.fixturenames
