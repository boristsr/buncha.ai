"""The SPEC-H1 read of #624's claim expiry: an expiry is not a hold ending, and the guard must not say it is.

`scripts/queue_guard.py`'s SPEC-H1 check has always read **holds**: rows whose caller paid a residency wait,
and the name each one carries for the bound that ended it. #624's `claim-expired` row is a different animal,
and the difference is not cosmetic. It is the former resident's own arrival, answered "your run is over and
somebody is waiting", so it paid **no** hold (`residency_wait_ms` 0) and the waiting the ruling causes is the
queue's, which lives in `queue_wait_ms` (#439 keeps the two windows apart on purpose). Folding it into
`hold_endings` would report a wait that never happened and inflate the very figure the check exists to read
honestly — the same error #66 was written to prevent, in the other direction.

So it is counted apart, and the pair of figures is the point: the ruling hands the freed pair to the
conversation standing for it, so an expiry whose row then queued is the hand-over, and one that walked into a
free slot is the half #624 measured and `must_queue` removes. A window where the two figures differ is a
build without the lever, and that is the reading the guard is for.

`scripts.queue_guard` is imported as a module, never run as a path: `python scripts/queue_guard.py` shadows
the stdlib `locale` with `scripts/locale` and dies (#527).
"""
from datetime import UTC, datetime

from scripts.queue_guard import Row, check_residency_rules

BOX = 1
_TS = datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC)
_KNOBS = {"conv_residency_hold_cap_s": 300, "conv_residency_borrower_cap_s": 20}


def _row(**over) -> Row:
    """One served row, defaulted to an ordinary one: no hold, no queue, nothing recorded."""
    fields = {
        "id": 1,
        "ts": _TS,
        "server_id": BOX,
        "server_name": "box-a",
        "model_resolved": "model-a",
        "status": 200,
        "error_class": None,
        "queue_wait_ms": 0,
        "residency_wait_ms": 5_000,
        "residency_saved_ms": None,
        "warm_gate_ms": None,
        "latency_ms": 900,
        "backlog_verdict": None,
        "backlog_alt_startable": None,
        "admission_note": None,
        "pin_state": None,
        "conversation_id": "conv-1",
        "residency_asked_server_id": BOX,
    }
    fields.update(over)
    return Row(**fields)


def _expired(**over) -> Row:
    """The #624 row: the resident's own arrival, refused a continuation and handed to the queue."""
    fields = {
        "residency_wait_ms": 0,
        "residency_declined_by": "claim-expired",
        "residency_pair_waiters": 1,
        "conversation_id": "conv-owner",
    }
    fields.update(over)
    return _row(**fields)


def _h1(rows: list[Row]):
    return next(c for c in check_residency_rules(rows, _KNOBS) if c.spec == "SPEC-H1")


def test_an_expiry_is_counted_and_is_not_reported_as_a_hold_ending() -> None:
    """The two figures #624 is for, and the one column it must never appear in.

    Row 1 is an ordinary hold that ended at the window; row 2 is the expiry. The check has to read one hold
    and one expiry, and `hold_endings` must still name only `window-elapsed`: an expiry row paid nothing,
    so counting it among the endings would tell a reader that a caller waited on a residency hold that this
    build deliberately refused to impose.
    """
    rows = [
        _row(id=1, residency_declined_by="window-elapsed", residency_wait_ms=9_000),
        _expired(id=2, queue_wait_ms=1_200),
    ]
    m = _h1(rows).metrics
    assert m["holds"] == 1, (
        f"the guard saw {m['holds']} hold(s) in a window with one: an expiry row is not a hold, and "
        "counting it makes every hold figure wrong by however many runs ended")
    assert m["hold_endings"]["window-elapsed"] == 1
    assert "claim-expired" not in m["hold_endings"], (
        "`claim-expired` appeared among the hold endings: that column answers how a wait ended, and this "
        "row's wait was the queue's (#439's two windows)")
    assert m["claim_expiries"] == 1 and m["claim_expiries_that_queued"] == 1
    assert m["queue_wait_ms_after_claim_expiry"] == 1_200


def test_an_expiry_that_did_not_queue_is_visible_as_one_that_did_not() -> None:
    """The difference between the two figures is the finding, not a rounding.

    Row 2 expired and then took a free slot: `try_acquire` compares ranks, not arrivals, so on the same rung
    nothing stopped it, and the conversation standing for the pair got nothing. That is #624's defect
    exactly, and a guard that counted both rows the same way could not tell a fleet with the lever from one
    without it.
    """
    rows = [_expired(id=1, queue_wait_ms=800), _expired(id=2, queue_wait_ms=0)]
    m = _h1(rows).metrics
    assert m["claim_expiries"] == 2 and m["claim_expiries_that_queued"] == 1, (
        "the guard counted both expiries alike: the one that never queued is the case the ruling was "
        "written about, and it has to read apart")
    assert m["queue_wait_ms_after_claim_expiry"] == 800


def test_a_window_with_no_expiry_says_the_rule_was_not_seen_rather_than_not_needed() -> None:
    """Zero is a reading, and on a router without #624 it is not evidence about the rule.

    The summary is what an operator reads, so the absence has to name its own ambiguity: a quiet box and a
    build without the rule both answer 0, and a line that implied "no runs needed yielding" would let the
    second read as a measurement.
    """
    rows = [_row(id=1, residency_declined_by="window-elapsed", residency_wait_ms=9_000)]
    check = _h1(rows)
    assert check.metrics["claim_expiries"] == 0
    assert "no row names `claim-expired`" in check.summary, (
        "the summary reported the absence without saying that a router predating #624 writes no such rows: "
        "the two are not the same finding")
    assert "claim-expired" not in check.summary.split("no row names")[0]


def test_an_expiry_only_window_is_read_rather_than_reported_as_no_data() -> None:
    """A box that stopped holding and started handing over is the state worth reading.

    With no holds and no recorded hold endings the check used to short-circuit to NODATA, which would report
    a fleet of expiries as a window with nothing in it — the one shape where the mechanism changed
    behaviour and the ledger stopped showing waits.
    """
    rows = [_expired(id=1, queue_wait_ms=600), _expired(id=2, queue_wait_ms=900)]
    check = _h1(rows)
    assert check.metrics["claim_expiries"] == 2, (
        f"the check reported {check.verdict} for a window of two expiries: "
        f"{check.summary}")
    assert "2 run(s) ended their claim at the boundary" in check.summary
