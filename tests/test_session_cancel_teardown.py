"""#175: a request cancelled mid-DB-await must not livelock the session teardown.
#454: and the same cancellation must not lose the pool slot it was holding.

Live incident (#175): an anyio cancel scope wrapping a request task re-delivered
``task.cancel()`` to a handler stuck in a SQLAlchemy await; the teardown of
``session_scope()`` ran through ``async with session``, whose ``_run_to_completion``
re-shields a never-completing close and swallows every redelivered cancellation — the
task never finished, the scope retried forever, and the router burned 100 % main-thread
CPU for hours (py-spy caught ``_outer_done_callback`` tasks.py:993/995 on all three
dumps of the live PID).

Live consequence (#454): the same shape, measured after #175's guard stopped the livelock,
leaves the pool one connection short *permanently* — the guard's deadline cuts the close
off, the connection is already invalidated by the cancelled driver await, and nothing ever
hands the record back. `pool.checkedout()` stays at 1; only `engine.dispose()` clears it.
#395 sized 20 + 20 against a measured plateau of 35, so this is a leak with a five-event
fuse on the refusal that was meant to signal saturation.

These tests are those shapes wired through the router's own dependency:

- a handler task enters ``session_scope()`` with FastAPI's yield-dependency protocol
  (``asend`` to enter, ``aclose`` for the exit-stack teardown);
- for the wedged shape, its write wedges behind an EXCLUSIVE lock held on the DB file by a
  second connection, so the per-connection 5 s ``busy_timeout`` keeps the await stuck;
- an enclosing anyio task group is cancelled mid-await — the storm origin.

#175's property: the handler unwinds into the shielded teardown, the wedged write fails in
a bounded way (cancellation, SQLite busy timeout, or the teardown deadline — contention is
real, that is fine), the task group exits, and the DB serves writes again afterwards. If
the guard is removed the handler task never finishes at all: the scenario stays pending
until the cap below (verified: the unguarded version fails exactly that way) rather than
hanging the suite.

#454's property: the pool counts the same number of connections checked out afterwards as
before, so a wedged cancel costs a request and not a slot.
"""
from __future__ import annotations

import asyncio
import sqlite3

import anyio
import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

from buncha_ai import db
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory, session_scope

# Long set (#354): the wedged shape costs 11.6 s measured — measured cost, see the
# durations table on #354. The plain-disconnect shape costs ~1.7 s and is here because it
# is the same scenario with one await moved, not because it is slow.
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


def _pool_counts() -> tuple[int, int]:
    pool = get_engine().pool
    return pool.checkedin(), pool.checkedout()


def _leaves(group: BaseExceptionGroup) -> list[BaseException]:
    flat: list[BaseException] = []
    for exc in group.exceptions:
        if isinstance(exc, BaseExceptionGroup):
            flat.extend(_leaves(exc))
        else:
            flat.append(exc)
    return flat


async def _run_cancelled_handler(*, wedge: bool) -> tuple[bool, asyncio.Task, list]:
    """Drive one handler through FastAPI's yield-dependency protocol and cancel it.

    Returns (teardown_finished, the scenario task, the leaves of whatever it raised).
    The handler exits by raising; the caller reads the task, so the scenario is not
    awaited here — the #175 failure mode is the task never finishing, and `await` would
    hang the suite instead of reporting it.
    """
    user_id = await _first_user_id()
    teardown_finished = asyncio.Event()

    async def _handler() -> None:
        # FastAPI's yield-dependency protocol by hand: asend enters the dependency,
        # aclose is exactly what the request's AsyncExitStack runs on cancellation.
        agen = session_scope()
        session = await agen.__anext__()
        try:
            if wedge:
                await session.exec(
                    text("UPDATE user SET password_hash = password_hash WHERE id = :i").bindparams(i=user_id)
                )
            else:
                # A write here too: the ORM lets go of the pooled connection as soon as a
                # read's result is done, and a session that is not holding one cannot strand
                # a slot — the shape would pass whether or not the fix existed.
                await session.exec(
                    text("UPDATE user SET password_hash = password_hash WHERE id = :i").bindparams(i=user_id)
                )
                await anyio.sleep(30)  # the caller is gone before this finishes
            await agen.asend(None)  # clean-path commit arm; never reached while wedged
        finally:
            try:
                await agen.aclose()  # the exposure: teardown under cancellation
            finally:
                # Set as soon as the teardown unwinds — cleanly or bounded by the guard
                # deadline. A livelocked teardown never gets here.
                teardown_finished.set()

    async def _scenario() -> None:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_handler)
            await anyio.sleep(_CANCEL_AFTER_S)  # handler is mid-await here
            tg.cancel_scope.cancel()  # storm origin: re-cancels until the task exits

    task = asyncio.create_task(_scenario())
    _done, pending = await asyncio.wait({task}, timeout=_SCENARIO_CAP_S)
    if pending:  # pragma: no cover - the #175 regression path
        for stuck in pending:
            stuck.cancel()
        return False, task, []

    try:
        task.result()
    except BaseExceptionGroup as group:  # the expected outcome: the task group's leaves
        return True, task, _leaves(group)
    except BaseException as exc:  # reported to the caller, not swallowed here
        return True, task, [exc]
    return True, task, []


async def test_cancelled_wedged_handler_unwinds_and_exits() -> None:
    """A task cancelled mid-DB-await exits promptly once its session teardown is shielded."""
    user_id = await _first_user_id()

    # A second connection holding EXCLUSIVE blocks every writer (WAL readers still pass).
    blocker = sqlite3.connect(_db_path(), timeout=1)
    blocker.isolation_level = None
    blocker.execute("BEGIN EXCLUSIVE")

    try:
        finished, _task, leaves = await _run_cancelled_handler(wedge=True)
        if not finished:
            pytest.fail(
                "the handler never exited after cancellation: the #175 teardown "
                "livelock (SQLAlchemy cancel-swallow under an anyio cancel scope) is "
                "back — session_scope()'s teardown must stay shielded and time-capped"
            )

        # The wedged write legitimately fails; only its error family may surface.
        assert all(isinstance(exc, _BOUNDED_ERROR_FAMILY) for exc in leaves), (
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
        try:
            if blocker.in_transaction:
                blocker.rollback()
        except sqlite3.ProgrammingError:  # already closed on the success path
            pass
        blocker.close()


async def test_a_wedged_cancel_gives_its_pool_slot_back() -> None:
    """#454: the #175 shape must cost a request, not one of #395's 40 slots, forever.

    Before the fix this read `checkedout()` 1 after the scenario and stayed there:
    `gc.collect()` did not recover the slot and neither did time — the record had been
    invalidated by the cancelled driver await and the guard's deadline then cut the close
    off before it could hand anything back.
    """
    blocker = sqlite3.connect(_db_path(), timeout=1)
    blocker.isolation_level = None
    blocker.execute("BEGIN EXCLUSIVE")
    checked_in_before, checked_out_before = _pool_counts()
    returned_before = db.stranded_connection_returns

    try:
        finished, _, leaves = await _run_cancelled_handler(wedge=True)
        assert finished, "the #175 guard stopped working; see its test above"
        assert all(isinstance(exc, _BOUNDED_ERROR_FAMILY) for exc in leaves)

        # The slot is back in the pool, not merely counted: a fresh checkout succeeds and
        # the same UPDATE lands once the blocker is gone.
        checked_in_after, checked_out_after = _pool_counts()
        assert checked_out_after == checked_out_before, (
            f"a wedged cancelled teardown stranded a pool slot: checkedout "
            f"{checked_out_before} -> {checked_out_after} (#454; #395 sized "
            f"{db._POOL_SIZE} + {db._POOL_OVERFLOW} against a measured plateau of 35)"
        )
        assert checked_in_after >= checked_in_before, (
            f"the slot left the fleet rather than coming back: checkedin "
            f"{checked_in_before} -> {checked_in_after}"
        )
        assert db.stranded_connection_returns > returned_before, (
            "the recovery that returns the slot did not run, so the assertion above "
            "is passing for some other reason"
        )
    finally:
        try:
            if blocker.in_transaction:
                blocker.rollback()
        except sqlite3.ProgrammingError:
            pass
        blocker.close()

    async with get_engine().connect() as conn:
        await conn.execute(text("SELECT 1"))


async def test_a_plain_disconnect_gives_its_slot_back_without_the_recovery() -> None:
    """#454's other half: the ordinary client disconnect was never the broken shape.

    Cancelled at a non-DB await, the close finishes inside the guard and the connection
    comes back whole. That distinction is what the recovery must not blur: forcing an
    invalidation on every cancelled request would throw away a healthy pooled connection
    under load, so the recovery keys on the pool's own `in_use` flag and does nothing when
    the close got there first. The unchanged counters and the untouched counter below are
    that claim: the teardown completed, and #454 did not run.
    """
    checked_in_before, checked_out_before = _pool_counts()
    returned_before = db.stranded_connection_returns

    finished, _, leaves = await _run_cancelled_handler(wedge=False)
    assert finished
    assert all(isinstance(exc, _BOUNDED_ERROR_FAMILY) for exc in leaves)

    checked_in_after, checked_out_after = _pool_counts()
    assert checked_out_after == checked_out_before
    assert checked_in_after == checked_in_before, (
        "the healthy disconnect stopped returning its own connection: checkedin "
        f"{checked_in_before} -> {checked_in_after}"
    )
    assert db.stranded_connection_returns == returned_before, (
        "the #454 recovery fired on a teardown that did not need it"
    )
