"""The drain owns work a failed background loop must not skip.

The quick set's `test_the_route_runs_the_job_for_an_admin_only` died on
`sqlite3.OperationalError: database is locked` at the *exit* of `with TestClient(app)`: the admin route
had run `VACUUM`, which holds the exclusive lock for the length of the file copy, the health loop's
leader-lease renewal landed on that lock, waited out `busy_timeout` (5 s) and raised. `run_as_leader`
reports a loop that died loudly by raising into whatever awaits it (#1176), so the error reached
`main.py`'s shutdown — which caught only `asyncio.CancelledError` — and the lifespan aborted there.
Everything after that line never ran: the log flush, the pin flush, the fleet-lease release, the final
metrics snapshot, the worker row, and `dispose_engine()`. The undisposed pool is why the same run also
failed two tests in a *later* module: a database this process still holds open makes #1182's boundary
fold report busy, and #716's job then answers `readers_open` for a reader nobody owns (#1224's symptom).

The failure stays visible — it is logged as `background_task_failed` naming the task it came from. What
it no longer holds is a veto over the rest of the shutdown.
"""
from __future__ import annotations

import asyncio
import time

from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from buncha_ai import db
from buncha_ai import main as router_main
from buncha_ai.coordination import live_worker_count
from buncha_ai.monitor.retention import _database_file
from conftest import _fold_wal


def _locked(statement: str) -> OperationalError:
    """The error SQLite answers with when a write waits out `busy_timeout`."""
    return OperationalError(statement, {}, Exception("database is locked"))


def _fast_clocks(monkeypatch) -> None:
    """The same leader wrapper `main.py` uses, on the clock the coordination tests use.

    The renew cadence is a module default, so a test that wants to watch a leader fail inside a
    second has to pass its own — otherwise the failure surfaces five seconds later than the test.
    """
    real = router_main.run_as_leader

    def faster(name, holder, factory, **kwargs):
        kwargs.setdefault("renew_s", 0.05)
        kwargs.setdefault("standby_s", 0.05)
        kwargs.setdefault("ttl_s", 0.3)
        return real(name, holder, factory, **kwargs)

    monkeypatch.setattr(router_main, "run_as_leader", faster)


def test_a_loop_that_died_on_a_locked_database_still_finishes_the_drain(monkeypatch):
    """One loop's database error must not skip the flush, the leases, the worker row or the dispose."""
    async def broken_loop() -> None:
        raise _locked("UPDATE leaderlease SET heartbeat_at=? WHERE name=? AND holder=?")

    monkeypatch.setattr(router_main, "health_check_loop", broken_loop)
    _fast_clocks(monkeypatch)

    async def _rows() -> int:
        return await live_worker_count()

    assert asyncio.run(_rows()) == 0, "the suite starts with no live worker row"
    with TestClient(router_main.app):
        assert asyncio.run(_rows()) == 1, "boot registers this process"
        # The loop is already dead by the time the drain begins, so `cancel()` finds nothing to
        # cancel and the await is what surfaces it: give the fast renew one tick to notice.
        time.sleep(0.2)

    # The engine must be gone before anything recreates it: `get_engine()` builds one on first use,
    # so a query here would hide the state this asserts on.
    assert db._engine is None, (
        "the drain must still dispose the engine: a pool left open keeps the database file held, "
        "which is what makes a fold in the next module report busy"
    )
    busy, _pages = _fold_wal(str(_database_file()))
    assert busy == 0, "a fold must not report busy over a pool this process has finished with"
    assert asyncio.run(_rows()) == 0, (
        "the drain must still delete the worker row: a stale row reads as a live worker to every "
        "per-worker budget, and the row is only removed at the end of shutdown"
    )


def test_the_failure_is_logged_naming_the_loop(capsys, monkeypatch):
    """Swallowing the error is not enough: the run has to say which loop died and why."""
    async def broken_loop(*_args) -> None:  # the metrics loop is started with its interval
        raise _locked("UPDATE leaderlease SET heartbeat_at=? WHERE name=? AND holder=?")

    monkeypatch.setattr(router_main, "metrics_snapshot_loop", broken_loop)
    _fast_clocks(monkeypatch)

    with TestClient(router_main.app):
        time.sleep(0.2)  # let the fast renew notice the loop is dead before the drain begins
    emitted = capsys.readouterr().out
    assert '"event": "background_task_failed"' in emitted, emitted
    assert '"task": "metrics"' in emitted and "database is locked" in emitted, emitted
