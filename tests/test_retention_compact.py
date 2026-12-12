"""#716's second half: the space deleted rows were holding actually comes back.

Deleting is not shrinking. `DELETE` returns pages to SQLite's free list and the file keeps the size of
its busiest week, which is how the live instance's database reached a size its operator could not
reconcile with 30 days of retention. The maintainer's ask named both halves — "optimise/vacuum the
tables" — so these tests check the answers `compact_database` can give, the gate that keeps the rewrite
off a busy router, and the route that runs it now.

Two things about WAL make the measurement the interesting part rather than the plumbing. `page_count`
counts pages the database *can see*, including frames still in the `-wal` file, while
`freelist_count` and the file on disk know only the main file — so the job checkpoints before it
measures, and one test below asserts that a freshly-written database with a big log is not mistaken for
a big free list. And nothing here needs a database large enough to cross the real size thresholds: the
rule is checked at both ends (a decline at the real numbers, a run with the two module constants
lowered), which keeps this file in the quick set instead of inserting tens of megabytes of rows.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, text
from sqlmodel import select

from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import RequestLog, User, utcnow
from buncha_ai.monitor import retention
from buncha_ai.monitor.retention import (
    _sqlite_file_for,
    compact_database,
    optimise_database,
    truncate_wal,
)
from buncha_ai.routing.scheduler import scheduler_registry
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"


def _run(coro):
    return asyncio.run(coro)


def _database_file() -> Path:
    path = retention._database_file()
    assert path is not None, "the suite runs against a file-backed SQLite database"
    return path


def _checkpoint() -> None:
    """Fold the log so the main file shows what was written and what was deleted."""
    async def _go() -> None:
        async with retention._autocommit() as conn:
            await conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
    _run(_go())


def _idle(monkeypatch) -> None:
    monkeypatch.setattr(scheduler_registry, "global_queued", lambda: 0)
    monkeypatch.setattr(scheduler_registry, "global_active", lambda: 0)


def _pad_rows(marker: str, count: int) -> None:
    """Rows named something no other test uses, so deleting them is this file's business only."""
    payload = "x" * 400
    ts = utcnow()

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            session.add_all([
                RequestLog(ts=ts, model_requested=marker, model_resolved=marker,
                           status=200, latency_ms=10, admission_note=payload)
                for _ in range(count)
            ])
            await session.commit()
    _run(_go())


def _delete_rows(marker: str) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            result = await session.exec(delete(RequestLog).where(
                RequestLog.model_requested == marker))
            await session.commit()
            return int(result.rowcount or 0)
    return _run(_go())


def _row_count(marker: str) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            return int((await session.exec(
                select(func.count()).select_from(RequestLog)
                .where(RequestLog.model_requested == marker))).one())
    return _run(_go())


def _integrity() -> str:
    async def _go() -> str:
        async with get_engine().connect() as conn:
            return str((await conn.execute(text("PRAGMA integrity_check"))).scalar())
    return _run(_go())


def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    r = client.post("/login", data={"username": username, "password": password,
                                    "csrf_token": client.cookies.get("lr_csrf")},
                    follow_redirects=False)
    assert r.status_code == 303, r.text


# ------------------------------------------------------------------ which file is the database
@pytest.mark.parametrize(("url", "expected"), [
    # Four slashes: three from the scheme plus the absolute path's own. Splitting on `://` here names
    # `//tmp/...`, which the kernel opens and a log line misreads.
    ("sqlite+aiosqlite:////var/lib/buncha/buncha_ai.db", "/var/lib/buncha/buncha_ai.db"),
    ("sqlite+aiosqlite:///buncha_ai.db", "buncha_ai.db"),
    ("sqlite+pysqlite:///:memory:", None),
    ("sqlite://", None),
    ("sqlite+aiosqlite://file:/tmp/x.db?mode=ro", None),
    ("postgresql+asyncpg://u:pw@db.internal/buncha", None),
    ("not a url at all", None),
])
def test_only_a_file_backed_sqlite_database_is_rewritten(url: str, expected: str | None):
    path = _sqlite_file_for(url)
    assert path is None if expected is None else str(path) == expected
    assert _sqlite_file_for(url) is None or str(_sqlite_file_for(url)) == expected


def test_the_suite_database_is_the_one_the_url_names():
    assert _database_file().exists()


# ------------------------------------------------------------------ the size rule
def test_a_free_list_too_small_to_matter_declines(monkeypatch):
    """At the real thresholds, a rewrite that would save a few pages is not free."""
    _idle(monkeypatch)
    _checkpoint()
    result = _run(compact_database())
    if result["ran"]:
        # A suite database written and deleted all session may genuinely hold enough free pages to be
        # worth rewriting; then the rewrite happened and it saved what it said it saved.
        assert result["reclaimed_bytes"] >= 0
        assert result["bytes_after"] <= result["bytes_before"]
        return
    assert result["reason"] == "nothing_worth_reclaiming"
    freed, database_bytes = result["free_bytes"], result["database_bytes"]
    assert freed < retention._VACUUM_MIN_FREE_BYTES or \
        freed < database_bytes * retention._VACUUM_MIN_FREE_FRACTION


def test_a_rewrite_returns_the_space_deleted_rows_were_holding(monkeypatch):
    """With the size rule lowered: the rewrite is what puts the bytes back, and it loses nothing."""
    marker = f"compact-{uuid.uuid4().hex[:8]}"
    kept = f"kept-{uuid.uuid4().hex[:8]}"
    _idle(monkeypatch)
    monkeypatch.setattr(retention, "_VACUUM_MIN_FREE_BYTES", 0)
    monkeypatch.setattr(retention, "_VACUUM_MIN_FREE_FRACTION", 0.0)

    _pad_rows(kept, 5)
    _pad_rows(marker, 2_000)
    _checkpoint()
    assert _row_count(marker) == 2_000
    grew_to = _database_file().stat().st_size

    assert _delete_rows(marker) == 2_000
    _checkpoint()

    result = _run(compact_database())
    assert result["ran"] is True, result
    assert result["free_pages_before"] > 0
    assert result["bytes_before"] == pytest.approx(grew_to, rel=0.1)
    assert result["bytes_after"] < result["bytes_before"]
    assert result["reclaimed_bytes"] == result["bytes_before"] - result["bytes_after"]
    # In WAL mode the rewrite itself leaves the file its old size; the checkpoint that follows the
    # `VACUUM` is what returns the bytes, so a run that reports a reclaim has to have taken it.
    assert result["reclaim_pending"] is False

    # A rewrite is a rewrite: nobody else's rows went with it, and the file is still a database.
    assert _row_count(kept) == 5
    assert _integrity() == "ok"


def test_the_rewrite_waits_for_the_log_to_fold(monkeypatch):
    """A page sitting in the `-wal` file is not a free page: measuring before the fold lies twice."""
    marker = f"compact-{uuid.uuid4().hex[:8]}"
    _idle(monkeypatch)
    monkeypatch.setattr(retention, "_VACUUM_MIN_FREE_BYTES", 0)
    monkeypatch.setattr(retention, "_VACUUM_MIN_FREE_FRACTION", 0.0)

    _pad_rows(marker, 2_000)
    assert _delete_rows(marker) == 2_000
    # Deliberately no checkpoint: the writes and the deletes are both still in the log.
    path = _database_file()
    main_file = path.stat().st_size
    result = _run(compact_database())
    # Either it folded the log itself and then judged honestly, or it declined over an open reader;
    # what it must not do is report a reclaim computed from pages that were never on disk.
    if result["ran"]:
        assert result["bytes_after"] <= max(main_file, result["bytes_before"])
    else:
        assert result["reason"] in ("readers_open", "nothing_worth_reclaiming")
    assert _integrity() == "ok"


# ------------------------------------------------------------------ the gate and the schedule
def test_the_rewrite_declines_while_anything_is_in_flight(monkeypatch):
    """`VACUUM` takes the file; a waiting or running request must not pay `busy_timeout` for disk."""
    monkeypatch.setattr(scheduler_registry, "global_queued", lambda: 3)
    monkeypatch.setattr(scheduler_registry, "global_active", lambda: 0)
    monkeypatch.setattr(retention, "_VACUUM_MIN_FREE_BYTES", 0)
    monkeypatch.setattr(retention, "_VACUUM_MIN_FREE_FRACTION", 0.0)
    before = _database_file().stat().st_size

    result = _run(compact_database())
    assert result == {"ran": False, "reason": "traffic_in_flight", "queued": 3, "active": 0}
    assert _database_file().stat().st_size == before


def test_a_request_holding_a_slot_counts_as_in_flight(monkeypatch):
    """A drained queue is not an idle router: the row write is still coming, and it is the lock."""
    monkeypatch.setattr(scheduler_registry, "global_queued", lambda: 0)
    monkeypatch.setattr(scheduler_registry, "global_active", lambda: 1)
    monkeypatch.setattr(retention, "_VACUUM_MIN_FREE_BYTES", 0)
    monkeypatch.setattr(retention, "_VACUUM_MIN_FREE_FRACTION", 0.0)
    result = _run(compact_database())
    assert result["ran"] is False
    assert result["reason"] == "traffic_in_flight"
    assert result["active"] == 1


def test_the_schedule_rule_reads_the_setting():
    """`0` switches the schedule off without switching the prune off, and the interval is honest."""
    assert retention._compact_is_due(1_000.0, 2_000.0, 0.0) is False
    assert retention._compact_is_due(1_000.0, 1_099.0, 100.0) is False
    assert retention._compact_is_due(1_000.0, 1_100.0, 100.0) is True
    assert retention._compact_is_due(1_000.0, 9_999.0, 3_600.0) is True


def test_a_database_without_a_file_declines_all_three(monkeypatch):
    """In-memory and non-SQLite backends have nothing to reclaim, and say so instead of failing."""
    monkeypatch.setattr(retention, "_database_file", lambda: None)
    assert _run(compact_database()) == {"ran": False, "reason": "not_a_sqlite_file"}
    assert _run(optimise_database()) == {"ran": False, "reason": "not_a_sqlite_file"}
    assert _run(truncate_wal()) == {"ran": False, "reason": "not_a_sqlite_file"}


def test_the_wal_fold_reports_without_touching_a_small_log():
    """Checking the log costs a stat, which is why the loop can ask on every pass."""
    wal = _database_file().with_name(_database_file().name + "-wal")
    result = _run(truncate_wal())
    if wal.exists() and wal.stat().st_size < retention._WAL_TRUNCATE_MIN_BYTES:
        assert result == {"ran": False, "reason": "wal_small", "wal_bytes": wal.stat().st_size}
    else:
        assert result["ran"] is True or result["reason"] == "readers_open"


# ------------------------------------------------------------------ the on-demand route
def test_the_route_runs_the_job_for_an_admin_only():
    with TestClient(app) as client:
        _login(client, ADMIN_USER, ADMIN_PASS)
        r = client.post("/admin/api/v1/database/compact")
        assert r.status_code == 200, r.text
        body = r.json()
        assert isinstance(body["ran"], bool)
        # The cheap half always runs: statistics for the planner, and the log fold.
        assert body["optimised"] is True
        assert body["wal"]["reason"] in ("truncated", "wal_small", "readers_open",
                                         "not_a_sqlite_file")
        assert body["ran"] is True or body["reason"] in (
            "traffic_in_flight", "nothing_worth_reclaiming", "readers_open", "not_a_sqlite_file")

        stranger = f"compact-stranger-{uuid.uuid4().hex[:8]}"

        async def _make() -> None:
            factory = get_session_factory()
            async with factory() as session:
                session.add(User(username=stranger, password_hash=hash_password(USER_PASS),
                                 is_admin=False))
                await session.commit()
        _run(_make())
        with TestClient(app) as other:
            _login(other, stranger, USER_PASS)
            assert other.post("/admin/api/v1/database/compact").status_code == 403


def test_the_route_names_the_traffic_when_it_declines(monkeypatch):
    monkeypatch.setattr(scheduler_registry, "global_queued", lambda: 7)
    monkeypatch.setattr(scheduler_registry, "global_active", lambda: 2)
    with TestClient(app) as client:
        _login(client, ADMIN_USER, ADMIN_PASS)
        body = client.post("/admin/api/v1/database/compact").json()
    assert body["ran"] is False
    assert body["reason"] == "traffic_in_flight"
    assert body["queued"] == 7
    assert body["active"] == 2
