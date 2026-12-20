"""#454: a session teardown that is cut off still hands its pool slot back.

The slow, real version of this shape lives in `tests/test_session_cancel_teardown.py`: a
write wedged behind a real SQLite lock, a cancelled request task, ~12 s and a second
connection on the DB file. These are the same mechanism at machine speed — the close is cut
off by the teardown guard's deadline, and what is measured is whether the pool still counts
that connection as checked out afterwards.

The distinction that matters is that the router never waits for the recovery. `db.py`'s
teardown guard exists because a teardown that blocks livelocked the router for hours (#175),
so this gets its own deadline: a recovery that cannot finish costs that deadline and the one
slot it was already losing — today's outcome — and never adds a second stall to a teardown
that already failed, nor a second exception on top of the one an operator needs.
"""
from __future__ import annotations

import time

import anyio
import pytest
from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession
from structlog.testing import capture_logs

from buncha_ai import db
from buncha_ai.db import get_engine, session_scope

# Well below SQLite's 5 s busy_timeout (db.py `_configure_sqlite`) and far above what a
# bookkeeping call takes: this is the guard being cut off, not its length being tested.
_CUT_OFF_GUARD_S = 0.2


def _pool_counts() -> tuple[int, int]:
    pool = get_engine().pool
    return pool.checkedin(), pool.checkedout()


async def _run_request(monkeypatch: pytest.MonkeyPatch, *, cut_off_close: bool) -> None:
    """One request through FastAPI's yield-dependency protocol, then its teardown.

    The request writes, and the generator is closed *without* the `asend` that would
    commit: a commit returns the connection to the pool on its own, so a session that
    commits before teardown cannot strand anything, and the shape under test would pass
    whether or not the fix existed. Closing without the commit is what a cancelled or
    failed request does — the exit stack calls `aclose()` while the session still holds
    its connection, and `close()` is the step that has to hand it back.

    `cut_off_close` replaces `AsyncSession.close` with an await that never completes, which
    is what a write wedged behind a lock does to a close: #175's guard cuts it off at its
    deadline and the session's pooled connection is left with nobody holding its end.
    """
    if cut_off_close:
        async def _never_closes(self) -> None:
            await anyio.sleep(30)

        monkeypatch.setattr(AsyncSession, "close", _never_closes)

    agen = session_scope()
    session = await agen.__anext__()
    # A write, not a read: the ORM lets go of the pooled connection as soon as a read's
    # result is done, and a session not holding one cannot strand a slot — the shape would
    # pass whether or not the fix existed. The value written is the row's own.
    await session.exec(text("UPDATE user SET password_hash = password_hash WHERE id = :i").bindparams(i=1))
    await agen.aclose()


@pytest.fixture
def short_teardown_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink #175's teardown guard so a cut-off close costs milliseconds."""
    monkeypatch.setattr(db, "_TEARDOWN_GUARD_S", _CUT_OFF_GUARD_S)


async def test_a_healthy_teardown_returns_its_slot_and_needs_no_recovery(
    short_teardown_guard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The common path: the close finishes inside the guard, so there is nothing to recover."""
    checked_in_before, checked_out_before = _pool_counts()
    returned_before = db.stranded_connection_returns

    await _run_request(monkeypatch, cut_off_close=False)

    checked_in_after, checked_out_after = _pool_counts()
    # Unchanged, not +1: the session takes the pool's one spare connection and puts it back,
    # which is the whole of the healthy path. What matters is that nothing is left out.
    assert checked_out_after == checked_out_before
    assert checked_in_after == checked_in_before
    assert db.stranded_connection_returns == returned_before, (
        "the recovery fired on a teardown that completed on its own"
    )


async def test_a_cut_off_close_still_returns_the_pool_slot(
    short_teardown_guard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#454: the guard's deadline ends the close, not the router's need for the slot.

    Before the fix this read `checkedout()` +1 and stayed there: the cancelled driver await
    had already invalidated the connection, the deadline cut the close off before it could
    hand anything back, and nothing else ever returns an invalidated record — neither
    `gc.collect()` nor time. Only `engine.dispose()`.
    """
    checked_out_before = _pool_counts()[1]
    returned_before = db.stranded_connection_returns

    with pytest.raises(TimeoutError):
        await _run_request(monkeypatch, cut_off_close=True)

    assert _pool_counts()[1] == checked_out_before, (
        "a teardown cut off at the guard stranded a pool slot (#395 sized "
        f"{db._POOL_SIZE} + {db._POOL_OVERFLOW} against a measured plateau of 35 live connections)"
    )
    assert db.stranded_connection_returns == returned_before + 1, (
        "the slot came back, but not through the recovery: this test is no longer testing the fix"
    )

    # And the returned slot is usable. The recovery invalidates the connection rather than
    # reuse state it cannot read, so the pool builds a new one under the same record.
    async with get_engine().connect() as conn:
        assert (await conn.execute(text("SELECT 1"))).scalar() == 1


async def test_a_failed_recovery_never_replaces_the_teardown_error(
    short_teardown_guard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recovery is best-effort: it may cost itself a log line, never a second failure.

    Its caller is already unwinding a teardown that timed out. A recovery that raised would
    bury the error an operator needs under one they do not.
    """
    stranded: list = []

    def sabotage(holds: list) -> int:
        stranded.extend(holds)
        raise RuntimeError("boom")

    monkeypatch.setattr(db, "_check_in_orphans", sabotage)
    returned_before = db.stranded_connection_returns

    with capture_logs() as logs, pytest.raises(TimeoutError):
        await _run_request(monkeypatch, cut_off_close=True)

    assert db.stranded_connection_returns == returned_before
    events = [one for one in logs if one["event"] == "db_stranded_connection_return_failed"]
    assert events and "RuntimeError" in events[0]["error"]

    # Scenario housekeeping, not an assertion. The sabotage above is the only reason a
    # connection is still out here, so the test hands it back the way the recovery would
    # (`monkeypatch.undo()` first, or the cleanup is sabotaged too). Left stranded, it holds
    # this scenario's write lock and the plain sqlite3 connection the autouse fixture in
    # `conftest.py` uses after every test waits SQLite's whole 5 s busy_timeout for it.
    monkeypatch.undo()
    assert stranded, "the sabotage never ran, so nothing below is being cleaned up"
    await db._return_stranded_slots(stranded)


async def test_a_recovery_that_cannot_finish_costs_its_deadline_not_the_teardown(
    short_teardown_guard, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#454's other half of the ruling: the recovery is bounded, so it cannot re-stall a #175.

    #175 exists because a teardown that blocks holds a request task and livelocks the router
    for hours. A recovery with no deadline would put that risk back on the path the guard
    was built to protect, so it gets one of its own (well under SQLite's 5 s busy_timeout).

    Here the hand-back itself is made to take 1 s. The guard cuts it off, the teardown
    finishes at about its own length, the counter stays where it was (the slot is lost, as
    the ruling accepts), and the only thing added is a log line.
    """
    hang = 1.5
    stranded: list = []

    async def slow_spawn(fn, *args, **kwargs):  # type: ignore[no-untyped-def]
        stranded.extend(args[0] if args else [])
        await anyio.sleep(hang)
        return fn(*args, **kwargs)

    monkeypatch.setattr(db, "_STRANDED_GUARD_S", _CUT_OFF_GUARD_S)
    monkeypatch.setattr(db, "greenlet_spawn", slow_spawn)
    returned_before = db.stranded_connection_returns

    started = time.monotonic()
    with capture_logs() as logs, pytest.raises(TimeoutError):
        await _run_request(monkeypatch, cut_off_close=True)
    elapsed = time.monotonic() - started

    assert elapsed < hang, (
        f"the recovery ran to its own length ({elapsed:.2f}s) instead of being cut off at "
        f"{_CUT_OFF_GUARD_S}s — #175's livelock needs the teardown bounded at every step"
    )
    assert db.stranded_connection_returns == returned_before, "an unbounded recovery also handed the slot back"
    events = [one for one in logs if one["event"] == "db_stranded_connection_return_failed"]
    assert events and "TimeoutError" in events[0]["error"]

    # Scenario housekeeping, as in the test above: this shape deliberately loses the slot, so
    # the test gives it back by hand afterwards rather than making the autouse fixture in
    # `conftest.py` wait SQLite's busy_timeout for the lock it still holds.
    monkeypatch.undo()
    await db._return_stranded_slots(stranded)


class _Fairy:
    """Stand-in for `_ConnectionFairy`: an identity, nothing else."""


class _Record:
    """Stand-in for `_ConnectionRecord`: the only thing the guard reads is `fairy_ref`."""

    def __init__(self, holder: _Fairy | None) -> None:
        self.fairy_ref = (lambda f=holder: f) if holder is not None else None
        self.checked_in_with: BaseException | None = None

    def _checkin_failed(self, err: BaseException) -> None:
        self.checked_in_with = err


async def test_the_recovery_only_touches_slots_it_can_see_are_still_its_own() -> None:
    """The guard's one rule, on the three states a hold can be in by the time it is reached.

    Between a session's close and this recovery the event loop runs other requests, so
    "this teardown stranded it" cannot be read off the pool's counters alone. Both refusals
    matter: recovering a slot the pool has already handed to another request would pull a
    live connection out from under it — making #454's fix the bug it was written to stop —
    and checking in a slot the close already returned is a double check-in the pool logs as
    a warning and, on a record someone else has since taken, exactly the case above.

    The real shapes (close cut off, close finished) are the tests above; this one covers the
    branch between them, which integration timing cannot aim at.
    """
    ours = _Fairy()
    ours_record = _Record(ours)
    theirs_record = _Record(_Fairy())  # returned, then handed to another request
    returned_record = _Record(None)  # this close checked it in

    holds = [(ours_record, ours), (theirs_record, _Fairy()), (returned_record, ours)]
    returned = db._check_in_orphans(holds)

    assert returned == 1
    assert ours_record.checked_in_with is not None
    assert theirs_record.checked_in_with is None, "the recovery took a slot another request is holding"
    assert returned_record.checked_in_with is None, "the recovery double-checked-in a returned slot"
