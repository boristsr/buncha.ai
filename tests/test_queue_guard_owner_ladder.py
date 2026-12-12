"""SPEC-P1's live check reads the award, not two cohorts' median waits (#801).

The check used to decide `gap` from one comparison: the median `waited_ms` of rows whose caller owns the
machine and whose key is `low`, against the median of rows whose caller is a stranger and whose key is
`high`. Two cohorts of different traffic arrive at different machines at different moments, so that
comparison reads traffic shape. On `router.example`'s 48 h read it returned 0 ms against 2,694 ms and reported the
ladder not holding — on the same fleet whose verdict column showed the owner rung deciding 453 awards,
of which 450 named a rival inside the winner's own band and 3 named one in a better band. #622 had made
this same argument about SPEC-F2 and given that check a minimum-queued floor; SPEC-P1 had none, and it
compared `waited_ms`, which includes a residency hold the ladder has no say in (#570).

What settles the ruling is the pair #315 already books on every award it evaluated: the row that took
the slot, and `backlog_alt_rank`, the rank of the waiter a plain-rank queue would have preferred. The
ruling says ownership lifts inside a band and never across one, so the check compares the winner's band
with the rival's, award by award. A row that carries no rival rank is not a clean award; it is one this
check cannot classify, and counting it as compliance is #66's mistake.

`scripts.queue_guard` is imported as a module, never run as a path (#527).
"""
from datetime import UTC, datetime

from scripts.queue_guard import (
    GAP,
    MATCH,
    MIN_QUEUED_PER_TIER,
    NODATA,
    Row,
    check_priority,
)

_TS = datetime(2026, 12, 12, 4, 0, 0, tzinfo=UTC)


def _row(**over) -> Row:
    """One served attempt that took a slot without a verdict, what an unevaluated award writes."""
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
        "caller_is_owner": False,
    }
    fields.update(over)
    return Row(**fields)


def _owner_award(*, key: str, header: str, alt_rank: int | None, start_id: int,
                 **over) -> list[Row]:
    """`n` awards the shadow booked as decided by the owner rung, each naming its rival's rank."""
    n = over.pop("n", 1)
    return [_row(id=start_id + i, key_priority=key, request_priority=header, caller_is_owner=True,
                 backlog_verdict="owner_pass", backlog_alt_rank=alt_rank,
                 backlog_alt_model="model-a", backlog_alt_startable="resident", **over)
            for i in range(n)]


# --------------------------------------------------------------------------- the award-level ruling
def test_an_owner_award_inside_its_own_band_is_the_ruling_working():
    """The 450 rows of `router.example`'s week: the winner holds the machine and the rival sits on the same rung.

    A `medium` key asking for `medium` is rank 5, band 0; a rival at rank 5 or rank 2 is inside that
    band, which is what #386 ruling 2 means by lifting one tier — ownership orders within a band.
    """
    rows = (_owner_award(key="medium", header="medium", alt_rank=5, start_id=1, n=8)
            + _owner_award(key="medium", header="high", alt_rank=2, start_id=20, n=4))
    check = check_priority(rows, {})
    assert check.verdict == MATCH, check.summary
    assert check.metrics["owner_awards_with_rival_rank"] == 12
    assert check.metrics["owner_awards_ahead_of_a_better_band"] == 0
    assert "lifted inside their own band" in check.summary, check.summary


def test_an_owner_award_ahead_of_a_rival_in_a_better_band_is_a_gap_and_names_the_row():
    """The 3 rows of the same read: rank 8 (bottom band) won while a rank 5 rival was waiting.

    `Owner Low` sits below `Other High` in the ruled order, so an owner awarded ahead of a rival in the
    upper band is the crossing the ruling forbids. The check must name the rows, because the label is
    not proof — `_pick_reason` says the winner *is* the owner, not that the rung decided it (#405) — and
    the hint carries that caveat so a reader checks the capability screens before concluding anything.
    """
    rows = (_owner_award(key="low", header="medium", alt_rank=5, start_id=77)
            + _owner_award(key="medium", header="medium", alt_rank=5, start_id=88, n=5))
    check = check_priority(rows, {})
    assert check.verdict == GAP, check.summary
    assert check.metrics["owner_awards_ahead_of_a_better_band"] == 1
    assert check.metrics["crossing_rows"][0]["id"] == 77
    assert check.metrics["crossing_rows"][0]["rank"] == 8
    assert check.metrics["crossing_rows"][0]["alt_rank"] == 5
    assert "77" in check.summary, check.summary
    assert any("#405" in h for h in check.hints), check.hints


def test_an_owner_award_with_no_rival_rank_is_not_counted_as_compliance():
    """A missing column is "cannot classify", never "the ladder held" (#66).

    An older build writes the verdict and not the rival's rank. The old check had nothing to say about
    that either way; the new one reports the read as unrun rather than reporting zero crossings, which
    is the difference between an absence of evidence and a finding of health.
    """
    rows = _owner_award(key="medium", header="medium", alt_rank=None, start_id=1, n=6)
    check = check_priority(rows, {})
    assert check.verdict == NODATA, check.summary
    assert check.metrics["owner_awards_ahead_of_a_better_band"] == 0
    assert check.metrics["owner_awards_with_rival_rank"] == 0
    assert "could not run" in check.summary, check.summary
    assert any("backlog_alt_rank" in h for h in check.hints), check.hints


# --------------------------------------------------------------------------- the cohort shape #622 caught
def test_a_quiet_owner_cohort_alone_cannot_call_the_ladder_broken():
    """#801's live finding: 0 ms against 2,694 ms used to be a `gap` with nothing to decide.

    The owner's low-tier traffic here is admitted straight away, so its median is 0 ms by construction,
    while a stranger's high-tier traffic arrives into busy machines. The instrument is running (every
    row carries a `same` verdict) and no award was lifted across a band, so the wait figures cannot make
    this a gap: they are reported as context and the verdict comes from the awards.
    """
    awards = _owner_award(key="medium", header="medium", alt_rank=5, start_id=1, n=6)
    admitted = [_row(id=100 + i, key_priority="low", request_priority="medium", caller_is_owner=True,
                     backlog_verdict="same", queue_wait_ms=0) for i in range(40)]
    queued_owners = [_row(id=200 + i, key_priority="low", request_priority="medium",
                          caller_is_owner=True, backlog_verdict="same", queue_wait_ms=5)
                     for i in range(15)]
    busy = [_row(id=400 + i, key_priority="high", request_priority="high", caller_is_owner=False,
                 backlog_verdict="same", queue_wait_ms=2_694) for i in range(30)]
    check = check_priority(awards + admitted + queued_owners + busy, {})
    assert check.verdict == MATCH, check.summary
    assert check.metrics["owner_pass_verdicts"] == 6
    cohort = check.metrics["queued_cohort_comparison"]
    assert cohort["stranger_high_waits_longer"] is True, cohort
    assert cohort["owner_low_queued"]["n"] == 15 and cohort["other_high_queued"]["n"] == 30
    assert any("traffic shape" in h for h in check.hints), check.hints


def test_the_cohort_half_is_measured_on_the_queue_wait_not_the_residency_hold():
    """A hold is not the ladder's decision (#570), so it does not belong in the ladder's figures.

    Owners here pay a long residency hold and no queue wait. The context figures used to add the two
    together and print "owners waited longer"; the queued comparison sees a cohort that never queued and
    reports it as too thin to compare rather than as owners losing their place in a line.
    """
    held = [_row(id=10 + i, key_priority="low", request_priority="medium", caller_is_owner=True,
                 backlog_verdict="same", queue_wait_ms=0, residency_wait_ms=40_000)
            for i in range(12)]
    queued = [_row(id=60 + i, key_priority="high", request_priority="high", caller_is_owner=False,
                   backlog_verdict="same", queue_wait_ms=1_200) for i in range(12)]
    check = check_priority(held + queued, {})
    assert check.verdict == MATCH, check.summary
    cohort = check.metrics["queued_cohort_comparison"]
    assert cohort["owner_low_queued_n"] == 0 and cohort["comparable"] is False
    assert f"{MIN_QUEUED_PER_TIER}" in cohort["why"], cohort["why"]
    # the total-wait figures are still there, labelled as the wider window they are
    assert check.metrics["waited_ms_owner"]["p50"] == 40_000


# --------------------------------------------------------------------------- no instrument
def test_a_window_with_no_verdicts_and_no_owner_says_nodata():
    """The shadow off and no owner resolved: there is no ladder read to report (#315, #471)."""
    rows = [_row(id=1 + i, caller_is_owner=None, key_priority=None, request_priority=None,
                 backlog_verdict=None) for i in range(20)]
    check = check_priority(rows, {})
    assert check.verdict == NODATA, check.summary
    assert any("backlog_shadow_enabled" in h for h in check.hints), check.hints


def test_a_window_where_the_owner_rung_never_bit_is_reported_as_such():
    """Not a violation and not a health finding: the instrument ran, the rule never had a chance."""
    rows = [_row(id=1 + i, caller_is_owner=False, backlog_verdict="same") for i in range(30)]
    check = check_priority(rows, {})
    assert check.verdict == MATCH, check.summary
    assert "no award in the window was decided by the owner rung" in check.summary, check.summary
    assert check.metrics["owner_pass_share_of_evaluated"] in (0, "0")
