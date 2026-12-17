"""The SPEC-H1 read of #896's spare slot: the traffic the ruling moved is in no wait column at all.

`scripts/queue_guard.py`'s SPEC-H1 check reads holds. #896 (maintainer, 2026-12-17, Option B) decides that a
residency claim reserves the execution slot its conversation is warm on rather than the machine's whole
capacity, so on a box with slots to spare an arrival is **served** and pays nothing: no
`residency_wait_ms`, no `queue_wait_ms`, and no entry in `hold_endings`. Before the ruling that same arrival
was a hold, which means the only figure that separates a fleet with the rule from a fleet without it is the
count of rows naming `spare-slot` — `holds` alone reads the same either way, because a box that holds less
also waits less. That is why the count exists rather than a ratio over the waits.

Two readings the check has to keep apart, both of which a naive implementation collapses:

* a window with no holds and no endings is normally "nothing in it", but a `spare-slot`-only window is the
  ruling's intended steady state and has to be reported as such; and
* a `spare-slot` row that carries a hold wait is not a fleet result to interpret. It is possible — #572 rules
  that a caller the fleet award moved is asked twice, and the second box's answer is the one the row keeps —
  so it is counted apart rather than assumed impossible (#66: an instrument reports what it cannot explain).

`scripts.queue_guard` is imported as a module, never run as a path: `python scripts/queue_guard.py` shadows
the stdlib `locale` with `scripts/locale` and dies (#527).
"""
from datetime import UTC, datetime

from scripts.queue_guard import INFO, NODATA, Row, check_residency_rules

BOX = 1
_TS = datetime(2026, 12, 17, 10, 0, 0, tzinfo=UTC)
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
        "residency_wait_ms": 0,
        "residency_saved_ms": None,
        "warm_gate_ms": None,
        "latency_ms": 900,
        "backlog_verdict": None,
        "backlog_alt_startable": None,
        "admission_note": None,
        "pin_state": None,
        "conversation_id": "conv-1",
        "residency_asked_server_id": BOX,
        "residency_reask_server_id": None,
    }
    fields.update(over)
    return Row(**fields)


def _served(**over) -> Row:
    """#896's row: residency was asked, the box had a slot, and the caller was served into it."""
    fields = {
        "residency_declined_by": "spare-slot",
        "residency_pair_waiters": None,
        "conversation_id": "conv-stranger",
    }
    fields.update(over)
    return _row(**fields)


def _h1(rows: list[Row]):
    return next(c for c in check_residency_rules(rows, _KNOBS) if c.spec == "SPEC-H1")


def test_a_spare_slot_is_counted_and_is_not_reported_as_a_hold() -> None:
    """The ruling's own traffic: asked, answered, served, and it paid nothing anywhere."""
    rows = [_served(id=1), _served(id=2, conversation_id="conv-2"),
            _row(id=3, residency_wait_ms=4_000, conversation_id="conv-held")]
    check = _h1(rows)
    assert check.verdict == INFO, check.summary
    assert check.metrics["spare_slot_serves"] == 2, (
        "the two rows #896 moved out of the holds are not in the figure named after them")
    assert check.metrics["holds"] == 1, (
        "a spare-slot row joined the holds: the decline is written on a row that paid no hold, and the "
        "whole check is a read of the waits")
    assert check.metrics["hold_endings"].get("spare-slot", 0) == 0, (
        "`hold_endings` answers how a wait stopped; this caller never started one")


def test_a_spare_slot_only_window_is_the_mechanism_and_not_an_empty_window() -> None:
    """A box that held nothing because it had room is not a box this check has nothing to say about.

    The NODATA branch is for a window with no residency in it. Route a `spare-slot`-only window there and
    the guard reports the ruling working as a window to widen, which is the reading error the #624 expiry
    branch was added to avoid — with the difference that this one is the *steady state* of every
    multi-slot residency box, not a rare boundary.
    """
    rows = [_served(id=n) for n in range(1, 6)]
    check = _h1(rows)
    assert check.verdict != NODATA, (
        "five arrivals served out of a spare slot reported as no data: this is what a healthy two-slot "
        "residency box looks like after #896")
    assert check.metrics["spare_slot_serves"] == 5
    assert "spare-slot" in check.summary or "slot" in check.summary, check.summary


def test_a_spare_slot_row_that_paid_a_hold_is_counted_apart() -> None:
    """Possible, but only in one population, and the reader gets the count rather than a verdict."""
    rows = [
        _served(id=1),
        _served(id=2, residency_wait_ms=6_000, residency_reask_server_id=BOX,
                conversation_id="conv-moved"),
    ]
    check = _h1(rows)
    assert check.metrics["spare_slot_serves"] == 2
    assert check.metrics["spare_slot_rows_that_also_paid_a_hold"] == 1, (
        "the two-sided rows are the ones a reader must not read as a rule that held and released in the "
        "same instant, so they have to leave the metrics distinguishable")
    assert check.metrics["holds"] == 1


def test_the_window_with_neither_holds_nor_spares_still_reports_no_data() -> None:
    """The new branch may not swallow the old one: residency switched off is still no data."""
    rows = [_row(id=1, residency_asked_server_id=None),
            _row(id=2, residency_asked_server_id=None, conversation_id="conv-2")]
    check = _h1(rows)
    assert check.verdict == NODATA, (
        "a window where residency was never asked now reports a verdict, so the spare-slot branch has "
        "become the branch that explains nothing")


def test_the_spare_slot_figure_is_said_when_it_is_zero() -> None:
    """A 0 has two readings, and the summary has to name both.

    Either nothing in the window met a residency box with a slot free, or the router predates #896 and one
    defended pair still reserves the machine's whole capacity. A reader told only "0" cannot tell a quiet
    fleet from an undeployed rule, which is the same reason the #624 branch says when its own count is 0.
    """
    rows = [_row(id=1, residency_wait_ms=4_000)]
    check = _h1(rows)
    assert check.metrics["spare_slot_serves"] == 0
    assert "spare-slot" in check.summary, (
        "a window with holds and no spare-slot row has to say which of the two readings it is")
