"""#526: SPEC-Q1's live guard states the share, and its hint carries the history.

`cross_server` and `idle_fill` are verdicts the current dispatcher is not meant to write (#497 removed the
queue shape they describe, and #606 stopped a residency stand booking them). So a window that holds them is
either old rows or something the dispatcher is doing that it should not.

What the guard used to say, unconditionally whenever `locality > 0`, was which of those it was: **"the
window reaches back past #497 or past #606."** Nothing in the guard knows where the window starts. Measured
at 2026-11-30 03:03 UTC with a 1-hour window (02:03–03:03), every row in it had been written by the build
#497 shipped, and the clause fired anyway on 6 of 17 awards — awards that were the deployed dispatcher
disagreeing with the single-queue model. An operator reads that as "the window is stale", narrows nothing,
and moves on: a `gap` verdict laundered into an excuse.

The ruling of 2026-12-13 is option 1 — the summary states only the share and what the rows carry, and the
existing hint ("Narrow the window to after #606's deploy") is where the history belongs, because the
operator is the one who knows when they deployed. Option 2 (a `--deployed-at` flag) and option 3 (a boundary
derived from the router, which needs #605's build identity) were both rejected rather than left untried, so
these tests also pin that the guard does not start claiming a boundary again.

`scripts.queue_guard` is imported as a module, never run as a path (#527).
"""
from datetime import UTC, datetime

from scripts.queue_guard import GAP, MATCH, Row, check_queue_shape

_TS = datetime(2026, 12, 13, 10, 0, 0, tzinfo=UTC)


def _row(row_id: int, verdict: str | None, *, residency_wait_ms: int | None = None) -> Row:
    """One evaluated award: `verdict=None` is the steady state (`same` is written by the shadow, and the
    guard counts any non-empty verdict as an evaluated award)."""
    return Row(
        id=row_id, ts=_TS, server_id=1, server_name="box-1", model_resolved="model-a", status=200,
        error_class=None, queue_wait_ms=120, residency_wait_ms=residency_wait_ms, residency_saved_ms=None,
        warm_gate_ms=None, latency_ms=900, backlog_verdict=verdict or "same", backlog_alt_startable=None,
        admission_note=None, pin_state=None, conversation_id=f"conv-{row_id}",
        key_priority="medium", request_priority="medium",
    )


def _claims_history(text: str) -> bool:
    """Any sentence that says where the window sits relative to a deploy."""
    return "reaches back past" in text or "predates" in text


def test_a_locality_window_states_the_share_and_not_its_history():
    """The finding, pinned: the count is the measurement, and the build attribution is not the guard's to make."""
    rows = [_row(1, "idle_fill"), _row(2, "cross_server"), _row(3, None), _row(4, None)]
    check = check_queue_shape(rows, {})
    assert check.verdict is GAP, "locality rows are still a gap — the ruling changed the wording, not the verdict"
    assert "2 of 4 evaluated awards" in check.summary
    assert "this dispatcher is not meant to write" in check.summary
    assert not _claims_history(check.summary), check.summary


def test_what_the_rows_carry_is_still_said():
    """The residency split is a measurement on the rows themselves, so it stays in the summary.

    A locality row that also paid a residency wait is the #606 shape and one that paid none is pre-#497
    history — the only reading a window can reach without provenance, which is why the ruling kept it and
    dropped the guess around it.
    """
    rows = [_row(1, "idle_fill", residency_wait_ms=4_000), _row(2, "idle_fill", residency_wait_ms=None),
            _row(3, None)]
    check = check_queue_shape(rows, {})
    assert "1 of those rows carry a residency wait" in check.summary
    assert check.metrics["locality_with_residency_wait"] == 1
    assert check.metrics["locality_share"] == 0.6667  # 2 of 3, rounded to the share the report prints


def test_the_hint_carries_the_two_cut_offs_and_the_way_out():
    """Where the history belongs: the operator narrows the window, because only they know the deploy time."""
    rows = [_row(1, "idle_fill", residency_wait_ms=4_000), _row(2, "cross_server"), _row(3, None)]
    hints = " ".join(check_queue_shape(rows, {}).hints)
    assert "#497" in hints and "#606" in hints
    assert "Narrow the window" in hints
    # #605 is named as the thing that would let the row itself answer, so the hint does not read as permanent.
    assert "#605" in hints


def test_a_clean_window_says_the_shape_it_found():
    """With no locality row the summary is a positive statement, and nothing about history appears."""
    rows = [_row(1, None), _row(2, "owner_pass")]
    check = check_queue_shape(rows, {})
    assert check.verdict is MATCH
    assert "of a shape #497 can produce" in check.summary
    assert not _claims_history(check.summary)
