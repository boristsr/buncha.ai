"""SPEC-F2's live guard reading measured what no fleet was doing (#622).

`check_priority_holds` compared the median wait of **every row in the window**, tier against tier, and
called the ruling broken when the top tier's median was not strictly the smallest. On a fleet that
admits most attempts onto an empty queue, that median is 0 ms for every tier: 10,685 of 69,140 rows on
`router.example`'s 7 days to 2026-12-09 waited for a slot at all, so four attempts in five waited 0 ms, `0 >= 0`
satisfied the condition, and the guard reported a **gap** — priority "not deciding" — on a window that
contained no contention for priority to decide in, while the fleet was never asked to rank anything.

An admission that met no queue is not evidence about anyone's rank, in either direction. What the ruling
is about is the queue, so two populations are read now:

* the **queued** attempts (`queue_wait_ms > 0`), which is the only place "who wins the freed slot"
  happens; a cohort too thin to compare says `nodata` with its counts rather than a verdict;
* the router's own **displacement** record (#513) on rows that paid a residency hold, which is the
  direct read of a rank deciding an order — and the only one of the two that can produce `match`.

The wait figures beside them are printed as the confounded proxy they are: a tier that arrives into a
quiet queue waits less than one that arrives into a full one, which is traffic shape and not the ruling.
The hints also used to narrate the pre-#473 mechanism as current ("the residency hold is awaited before
the queue", "the simulated corpus is red on this rule today"); both stopped being true at `09b8be8`, and
SPEC-F2's corpus rigs have been green since.

`scripts.queue_guard` is imported as a module, never run as a path (#527).
"""
from datetime import UTC, datetime

from scripts.queue_guard import (
    GAP,
    INFO,
    MATCH,
    MIN_QUEUED_PER_TIER,
    NODATA,
    Row,
    check_priority_holds,
)

_TS = datetime(2026, 12, 9, 4, 0, 0, tzinfo=UTC)
KNOBS = {"queue_displacement_enabled": True, "conv_residency_hold_cap_s": 300}
CAP_LINE = 300  # conv_residency_hold_cap_s as this fixture sets it


def _row(**over) -> Row:
    """One served attempt with nothing recorded about queue rank or residency, what a quiet window writes."""
    fields = {
        "id": 1,
        "ts": _TS,
        "server_id": 1,
        "server_name": "box-1",
        "model_resolved": "model-a",
        "status": 200,
        "error_class": None,
        "queue_wait_ms": 0,
        "residency_wait_ms": None,
        "residency_saved_ms": None,
        "warm_gate_ms": None,
        "latency_ms": 900,
        "backlog_verdict": None,
        "backlog_alt_startable": None,
        "admission_note": None,
        "pin_state": None,
        "conversation_id": "conv-1",
        "key_priority": "medium",
        "request_priority": "medium",
    }
    fields.update(over)
    return Row(**fields)


def _cohort(tier: str, n: int, queue_wait_ms: int, *, start_id: int = 1, **over) -> list[Row]:
    """`n` attempts from one tier, all waiting the same time, so the median is that time."""
    return [_row(id=start_id + i, key_priority=tier, request_priority=tier,
                 queue_wait_ms=queue_wait_ms, **over) for i in range(n)]


# --------------------------------------------------------------------------- the false gap
def test_a_window_that_never_contended_says_nodata_instead_of_a_gap():
    """#622's actual finding: the guard reported a rule failing on a window with nothing to decide.

    Every tier here is admitted straight away, which is what 84 % of `router.example`'s 7 days of rows are. The
    old comparison read `0 ms >= 0 ms` as the top tier waiting longer than the tiers below it.
    """
    rows = (_cohort("high", 60, 0) + _cohort("medium", 3_000, 0, residency_wait_ms=4_000)
            + _cohort("low", 2_000, 0))
    check = check_priority_holds(rows, KNOBS)
    assert check.verdict != GAP, f"a gap was reported with no contention in the window: {check.summary}"
    assert check.verdict == NODATA, check.summary
    assert check.metrics["rows_that_queued"] == 0
    assert "nothing to decide" in check.summary, check.summary
    assert any("medians of 0 ms" in h for h in check.hints), check.hints


def test_admitted_immediately_rows_no_longer_drown_the_ones_that_queued():
    """The queued population is measured on its own, so a quiet majority cannot flatten it.

    12 High attempts queued 8,206 ms each against 200 admitted at once, and Medium queued 7,010 ms: the
    all-row medians are 0 for every tier, exactly the reading that produced the false gap. The queued
    medians — 8,206 against 7,010 and 10,166 — are what the check now compares, and here they are
    **partly** inverted: High waits more than Medium and less than Low, on a ladder that legitimately
    ranks an owner's Medium above a stranger's High (#386 ruling 2), so that is reported, not scored.
    These are the live 7-day medians to 2026-12-09.
    """
    rows = (_cohort("high", 12, 8_206, start_id=1) + _cohort("high", 200, 0, start_id=9_000)
            + _cohort("medium", 30, 7_010, start_id=10_000)
            + _cohort("low", 30, 10_166, start_id=20_000))
    check = check_priority_holds(rows, KNOBS)
    assert check.metrics["by_tier"]["high"]["queued_rows"] == 12
    assert check.metrics["by_tier"]["high"]["wait_ms"]["p50"] == 0.0, \
        "the all-row median is kept for the record, and it is still 0"
    assert check.metrics["by_tier"]["high"]["queued_wait_ms"]["p50"] == 8_206.0
    assert check.verdict == INFO, check.summary
    assert "partly inverted" in check.summary, check.summary
    assert "8,206 ms" in check.summary and "7,010 ms" in check.summary and "10,166 ms" in check.summary


def test_the_top_tier_waiting_longer_than_every_tier_below_it_is_a_gap():
    """The gap verdict survives, measured where it can actually be true.

    Every tier had enough queued attempts and the top tier waits at least as long as both others: among
    contended attempts that is the ruling failing, which is the shape #473 item 1 measured before the fix.
    """
    rows = (_cohort("high", 12, 9_000) + _cohort("medium", 30, 1_000, start_id=1_000)
            + _cohort("low", 30, 2_000, start_id=2_000))
    check = check_priority_holds(rows, KNOBS)
    assert check.verdict == GAP, check.summary
    assert "priority is not deciding" in check.summary, check.summary
    assert any("confounded by traffic shape" in h for h in check.hints), \
        f"a verdict from the wait figures has to say what confounds it: {check.hints}"


def test_a_thin_queued_cohort_is_reported_and_not_compared():
    """Three queued High attempts cannot carry a verdict about a whole tier."""
    rows = (_cohort("high", 3, 9_000) + _cohort("medium", 30, 1_000, start_id=1_000)
            + _cohort("low", 30, 2_000, start_id=2_000))
    check = check_priority_holds(rows, KNOBS)
    assert check.verdict == NODATA, check.summary
    assert check.metrics["by_tier"]["high"]["queued_rows"] == 3
    assert check.metrics["min_queued_per_tier"] == MIN_QUEUED_PER_TIER
    assert "10 queued attempts" in check.summary, check.summary


def test_a_favourable_queued_read_is_info_and_says_it_is_not_match():
    """Waiting least is what a window's traffic did, not proof the fleet was made to rank.

    Only the displacement record shows the mechanism deciding an order, so the check may report agreement
    as `info` and name the missing evidence rather than hand out `match` from medians.
    """
    rows = _cohort("high", 12, 500) + _cohort("medium", 30, 5_000, start_id=1_000) \
        + _cohort("low", 30, 8_000, start_id=2_000)
    check = check_priority_holds(rows, KNOBS)
    assert check.verdict == INFO, check.summary
    assert "not `match`" in check.summary, check.summary


# --------------------------------------------------------------------------- the direct read
def test_a_held_waiter_pushed_by_a_lower_band_is_a_gap_whatever_the_waits_say():
    """The shape the #473 item 1 stand exists to prevent, read off the victim's own row.

    A Medium waiter (rank 5, upper band) with a residency hold, pushed by a Low-tier arrival (rank 8,
    bottom band): the direction the ladder never allows. The tier medians would read `info` here, so the
    direct read has to win.
    """
    victim = _row(id=1, key_priority="medium", request_priority="medium", queue_wait_ms=40_000,
                  residency_wait_ms=6_000, queue_times_displaced=1, queue_pushed_by_rank=8)
    rows = [victim, *_cohort("high", 12, 100, start_id=1_000),
            *_cohort("medium", 30, 200, start_id=2_000), *_cohort("low", 30, 300, start_id=3_000)]
    check = check_priority_holds(rows, KNOBS)
    assert check.verdict == GAP, check.summary
    assert check.metrics["held_waiters_pushed"] == 1
    assert check.metrics["held_pushes_from_a_lower_band"] == 1
    assert "lower band" in check.summary, check.summary


def test_a_held_waiter_pushed_by_traffic_that_outranks_it_is_a_match():
    """The ruling holding, recorded rather than inferred from wait figures.

    A Low-tier waiter (rank 8) holding a residency wait, pushed by a High-tier arrival (rank 2): the
    displacement ran **down** the ladder, which is what #472 rules and #473 item 1 protects.
    """
    victim = _row(id=1, key_priority="low", request_priority="low", queue_wait_ms=60_000,
                  residency_wait_ms=9_000, queue_times_displaced=2, queue_pushed_by_rank=2)
    rows = [victim, *_cohort("high", 12, 30_000, start_id=1_000),
            *_cohort("medium", 30, 1_000, start_id=2_000), *_cohort("low", 30, 2_000, start_id=3_000)]
    check = check_priority_holds(rows, KNOBS)
    assert check.verdict == MATCH, check.summary
    assert check.metrics["held_waiters_pushed"] == 1
    assert check.metrics["held_pushes_ranked_below_the_pushed"] == 1
    assert check.metrics["displacement_enabled"] is True


def test_pushes_that_never_touched_a_held_caller_name_the_untested_half():
    """#513 tested is not #473 item 1 tested.

    Displacements exist, and none of them happened to a caller paying a residency hold, so this window
    says nothing about a held caller keeping its place. The verdict is `info` and the summary has to say
    which half went unmeasured, instead of letting a healthy displacement count read as agreement.
    """
    pushed = _row(id=1, key_priority="low", request_priority="low", queue_wait_ms=15_000,
                  queue_times_displaced=1, queue_pushed_by_rank=4)
    rows = [pushed, *_cohort("high", 12, 100, start_id=1_000),
            *_cohort("low", 30, 40_000, start_id=2_000)]
    check = check_priority_holds(rows, KNOBS)
    assert check.verdict == INFO, check.summary
    assert check.metrics["waiters_pushed"] == 1
    assert check.metrics["held_waiters_pushed"] == 0
    assert "left the hold half untested" in check.summary, check.summary


# --------------------------------------------------------------------------- the stale wording
def test_no_hint_narrates_the_pre_473_mechanism_as_current():
    """The hints explained how the bug worked, and the bug was fixed at `09b8be8`.

    Two sentences in this check described the residency hold as standing outside the queue and the
    simulated corpus as red on the rule. Both were true until #473 item 1 landed and are false now, and a
    guard that explains a design defect as current behaviour sends the reader to fix something that is
    already fixed.
    """
    no_tier = check_priority_holds([_row(id=1, key_priority=None, request_priority=None)], KNOBS)
    assert no_tier.verdict == NODATA
    text = [no_tier.summary, *no_tier.hints]
    assert not any("awaited before the queue" in t for t in text), text
    assert not any("is red on this rule today" in t for t in text), text

    contended = check_priority_holds(
        _cohort("high", 12, 9_000) + _cohort("medium", 30, 1_000, start_id=1_000)
        + _cohort("low", 30, 2_000, start_id=2_000), KNOBS)
    assert contended.verdict == GAP
    text = [contended.summary, *contended.hints]
    assert not any("awaited before the queue" in t for t in text), text
    assert not any("the residency hold is awaited before" in t for t in text), text


def test_the_hold_cap_half_still_rides_the_metrics():
    """#473 item 2's read (holds that ran the whole cap) is untouched by the wait fix.

    12 holds ran `conv_residency_hold_cap_s = 300 s` on `router.example`'s 7 days, 10 of them carrying
    `hold-cap-reached`. The figures are printed whatever the priority verdict is, so the run-length half
    of #473 stays readable from the same call.
    """
    held = [_row(id=100 + i, key_priority="medium", request_priority="medium", queue_wait_ms=0,
                 residency_wait_ms=300_000, residency_declined_by="hold-cap-reached")
            for i in range(12)]
    rows = held + _cohort("high", 12, 500, start_id=1_000) + _cohort("low", 30, 8_000, start_id=2_000)
    check = check_priority_holds(rows, KNOBS)
    assert check.metrics["cap_s"] == CAP_LINE
    assert check.metrics["by_tier"]["medium"]["holds_at_cap"] == 12
    assert "12 at the 300 s cap" in check.summary, check.summary
