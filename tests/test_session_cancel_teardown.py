"""#175: a request cancelled mid-DB-await must not livelock the session teardown.

Live incident: an anyio cancel scope wrapping a request task re-delivered
``task.cancel()`` to a handler stuck in a SQLAlchemy await; the teardown of
``session_scope()`` ran through ``async with session``, whose ``_run_to_completion``
re-shields a never-completing close and swallows every redelivered cancellation — the
task never finished, the scope retried forever, and the router burned 100 % main-thread
CPU for hours (py-spy caught ``_outer_done_callback`` tasks.py:993/995 on all three
dumps of the live PID).

This test is that shape wired through the router's own dependency:

- a handler task enters ``session_scope()`` with FastAPI's yield-dependency protocol
  (``asend`` to enter, ``aclose`` for the exit-stack teardown);
- its write wedges behind an EXCLUSIVE lock held on the DB file by a second
  connection, so the per-connection 5 s ``busy_timeout`` keeps the await stuck;
- an enclosing anyio task group is cancelled mid-await — the storm origin.

The incident property the guard in ``db.py`` must keep: the handler unwinds into the
shielded teardown, the wedged write fails in a bounded way (cancellation, SQLite busy
timeout, or the teardown deadline — contention is real, that is fine), the task group
exits, and the DB serves writes again afterwards. If the guard is removed the handler
task never finishes at all: the scenario stays pending until the cap below (verified:
the unguarded version fails exactly that way) rather than hanging the suite.
"""
from __future__ import annotations

import asyncio
import sqlite3

import anyio
import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

from llm_router.config import get_settings
from llm_router.db import get_session_factory, session_scope

# Long set (#354): 11.6 s measured — measured cost, see the durations table on #354.
pytestmark = pytest.mark.slow


# Scenario timing (measured): cancel lands 1.5 s in while the write is wedged behind
# the EXCLUSIVE blocker; SQLite's busy_timeout is 5 s (db.py _configure_sqlite) and
# db.py's teardown guard caps a stuck teardown at 10 s, so the scenario closes in
# ~12 s worst case. 25 s is the regression cap — the #175 livelock never closes at
# all — not a tuning knob.
_CANCEL_AFTER_S = 1.5
_SCENARIO_CAP_S = 25.0

# What a wedged-under-contention teardown is allowed to fail with. All of these are
# correct bounded outcomes; a hang is the only outcome that means the livelock is back.
_BOUNDED_ERROR_FAMILY = (OperationalError, TimeoutError, asyncio.CancelledError)


def _db_path() -> str:
    return make_url(get_settings().database_url).database


async def _first_user_id() -> int:
    async with get_session_factory()() as session:
        row = await session.exec(text("SELECT id FROM user ORDER BY id LIMIT 1"))
    return row.scalar_one()


def _leaves(group: BaseExceptionGroup) -> list[BaseException]:
    flat: list[BaseException] = []
    for exc in group.exceptions:
        if isinstance(exc, BaseExceptionGroup):
            flat.extend(_leaves(exc))
        else:
            flat.append(exc)
    return flat


async def test_cancelled_wedged_handler_unwinds_and_exits() -> None:
    """A task cancelled mid-DB-await exits promptly once its session teardown is shielded."""
    user_id = await _first_user_id()

    # A second connection holding EXCLUSIVE blocks every writer (WAL readers still pass).
    blocker = sqlite3.connect(_db_path(), timeout=1)
    blocker.isolation_level = None
    blocker.execute("BEGIN EXCLUSIVE")

    teardown_finished = asyncio.Event()

    async def _handler() -> None:
        # FastAPI's yield-dependency protocol by hand: asend enters the dependency,
        # aclose is exactly what the request's AsyncExitStack runs on cancellation.
        agen = session_scope()
        session = await agen.__anext__()
        try:
            await session.exec(
                text("UPDATE user SET password_hash = password_hash WHERE id = :i").bindparams(i=user_id)
            )
            await agen.asend(None)  # clean-path commit arm; never reached while wedged
        finally:
            try:
                await agen.aclose()  # the #175 exposure: teardown under cancellation
            finally:
                # Set as soon as the teardown unwinds — cleanly or bounded by the guard
                # deadline. A livelocked teardown never gets here.
                teardown_finished.set()

    async def _scenario() -> None:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_handler)
            await anyio.sleep(_CANCEL_AFTER_S)  # handler is wedged mid-DB-await here
            tg.cancel_scope.cancel()  # storm origin: re-cancels until the task exits

    task = asyncio.create_task(_scenario())
    _done, pending = await asyncio.wait({task}, timeout=_SCENARIO_CAP_S)
    try:
        if pending:
            pytest.fail(
                "the handler never exited after cancellation: the #175 teardown "
                "livelock (SQLAlchemy cancel-swallow under an anyio cancel scope) is "
                "back — session_scope()'s teardown must stay shielded and time-capped"
            )
        assert teardown_finished.is_set(), "handler never unwound through the session teardown"

        # The wedged write legitimately fails; only its error family may surface.
        try:
            task.result()
        except BaseExceptionGroup as group:
            leaves = _leaves(group)
            assert leaves and all(isinstance(exc, _BOUNDED_ERROR_FAMILY) for exc in leaves), (
                f"unexpected teardown outcome: {[type(exc).__name__ for exc in leaves]}"
            )

        # The DB serves writes again right after the scenario: the same UPDATE now lands.
        blocker.rollback()
        blocker.close()
        async with get_session_factory()() as session:
            await session.exec(
                text("UPDATE user SET password_hash = password_hash WHERE id = :i").bindparams(i=user_id)
            )
            await session.commit()
    finally:
        for stuck in pending:
            stuck.cancel()
        try:
            if blocker.in_transaction:
                blocker.rollback()
        except sqlite3.ProgrammingError:  # already closed on the success path
            pass
        blocker.close()
