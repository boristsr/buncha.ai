"""SPEC-F4's live guard reading (#528): an empty displacement count has three causes, and the
guard has to name the one it actually knows.

`check_displacement` reports `nodata` when no row in the window carries `queue_displacements` or
`queue_times_displaced`. That is true — and useless on its own — for three different fleets: a build
older than #513, which writes none of the columns; a build with `queue_displacement_enabled` off, which
records nothing by design; and a current build whose fleet simply never answered at the depth bound
against a waiter it outranked. The first two mean the mechanism is not running, the third means it is
running and has not been tested.

Before #528 the function printed the same three hints whatever the router said, one of them asserting
"with `queue_displacement_enabled` off the mechanism records nothing". Measured on `router.example` at
2026-11-30 09:40 UTC, and again on the 24 h sweep to 2026-12-07 11:35 UTC: the router answers
`queue_displacement_enabled = True`, so the guard told the operator to switch on a switch that was
already on, and the real reason — no arrival reached the depth — went unreported.

So the switch is now read from the router, like `check_slice_boundary` reads
`conv_residency_slice_replies` (#480) and `_lease_knobs` reads the lease (#478), and each of the three
readings is pinned here. What is *not* pinned is a verdict: the verdict is the same `nodata` in every
case, because the ledger really does say nothing. What these tests check is the sentence attached to it.

`scripts.queue_guard` is imported as a module, never run as a path (#527).
"""
from datetime import UTC, datetime

from scripts.queue_guard import GAP, INFO, MATCH, NODATA, Row, check_displacement

_TS = datetime(2026, 12, 7, 10, 0, 0, tzinfo=UTC)
SWITCH_ON = {"queue_displacement_enabled": True}
SWITCH_OFF = {"queue_displacement_enabled": False}
NO_SWITCH = {}  # a router older than #513 does not publish the setting at all


def _row(**over) -> Row:
    """One served attempt with nothing recorded about displacement, which is what a quiet window writes."""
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


def _says_the_switch_is_off(hints: list[str]) -> bool:
    return any("is **off**" in h or "off the mechanism records nothing" in h for h in hints)


def test_an_empty_count_with_the_switch_on_is_reported_as_an_idle_mechanism():
    """#528's actual finding: the switch is on, so the hint may not blame it.

    This is the shape the live fleet produces — the 24 h sweep to 2026-12-07 11:35 UTC has 9,963 rows,
    no displacement count anywhere, and 0 refusals at a depth bound, on a router reporting the switch on.
    """
    check = check_displacement([_row()], SWITCH_ON)
    assert check.verdict == NODATA, check.summary
    assert check.metrics["displacement_enabled"] is True
    assert not _says_the_switch_is_off(check.hints), (
        f"the guard blamed a switch the router reports on: {check.hints}"
    )
    assert any("idle, not disabled" in h for h in check.hints), (
        f"the accurate reading — the fleet never answered at the depth — is missing: {check.hints}"
    )


def test_an_empty_count_with_the_switch_off_says_so():
    """The other half: when the switch really is off, that is the finding and the guard says it."""
    check = check_displacement([_row()], SWITCH_OFF)
    assert check.verdict == NODATA
    assert check.metrics["displacement_enabled"] is False
    assert _says_the_switch_is_off(check.hints), (
        f"the reader has to be told the mechanism is disabled, not idle: {check.hints}"
    )
    assert not any("idle, not disabled" in h for h in check.hints)


def test_an_empty_count_from_a_router_that_publishes_nothing_says_it_cannot_tell():
    """`None` is a setting this reader cannot see, and the guard labels it instead of guessing (#66).

    A build older than #513 answers the settings read without the key. Saying "the switch is off" there
    would be inventing a fact about a build, and saying "the fleet is idle" would credit a mechanism
    that build never had.
    """
    check = check_displacement([_row()], NO_SWITCH)
    assert check.verdict == NODATA
    assert check.metrics["displacement_enabled"] is None
    assert any("cannot tell a disabled mechanism from an idle fleet" in h for h in check.hints), (
        f"the guard asserted a switch state it did not read: {check.hints}"
    )


def test_no_hint_asserts_a_switch_state_the_read_does_not_carry():
    """The defect, guarded directly: an unread setting never appears as an assertion.

    #528 is not only the wrong sentence — it is a hint list written without the router's settings. This
    is the check that keeps the function from growing an assumption again: with nothing in `knobs`, no
    hint may state what the switch is doing.
    """
    check = check_displacement([_row()], NO_SWITCH)
    assert not _says_the_switch_is_off(check.hints)
    assert not any("is **on**" in h for h in check.hints)
    # …and the same rule holds when the switch *was* read: the state named has to be the state read.
    for knobs, expected in ((SWITCH_ON, "on"), (SWITCH_OFF, "off")):
        stated = [h for h in check_displacement([_row()], knobs).hints if "is **on**" in h
                  or "is **off**" in h]
        assert stated and all(f"is **{expected}**" in h for h in stated), (
            f"with {knobs} the guard stated {stated}"
        )


def test_a_window_with_the_columns_and_no_push_reports_info_and_names_the_switch():
    """The `info` branch is the same question one step later: the build records, and nothing moved.

    `nodata` says the columns are absent; `info` says they are present and null. Both read as an
    untested mechanism, so both have to say whether the mechanism is even switched on (#528).
    """
    rows = [_row(id=1, queue_displacements=0, queue_times_displaced=0)]
    check = check_displacement(rows, SWITCH_ON)
    assert check.verdict == INFO, check.summary
    assert check.metrics["displacement_enabled"] is True
    assert any("the switch is on here" in h for h in check.hints), check.hints
    off = check_displacement(rows, SWITCH_OFF)
    assert off.verdict == INFO
    assert any("queue_displacement_enabled` on" in h for h in off.hints), off.hints


def test_a_displacement_that_happens_reports_the_switch_it_ran_under():
    """A verdict that *does* read the mechanism still names the setting it read (#528).

    The gap case is the ruling being broken — a low-tier arrival pushing an upper-band waiter, or a
    displaced waiter refused with `queue_full`. The match case is the ruling holding. Neither is
    interpretable later without knowing what the switch was set to at the time, which is why the state
    rides the metrics rather than only the hints.
    """
    # An upper-band waiter (rank 5) pushed by a low-tier arrival (rank 8): the direction the ladder
    # never allows.
    violated = _row(id=2, queue_times_displaced=1, queue_pushed_by_rank=8,
                    key_priority="medium", request_priority="medium")
    gap = check_displacement([violated], SWITCH_ON)
    assert gap.verdict == GAP, gap.summary
    assert gap.metrics["violations_low_tier_pushing_upper_band"] == 1
    assert gap.metrics["displacement_enabled"] is True

    # The same push from an arrival that outranks the waiter: the mechanism doing what #513 rules.
    ruled = _row(id=3, queue_times_displaced=1, queue_pushed_by_rank=2,
                 key_priority="low", request_priority="medium")
    pusher = _row(id=4, queue_displacements=1, key_priority="high", request_priority="high")
    matched = check_displacement([ruled, pusher], SWITCH_ON)
    assert matched.verdict == MATCH, matched.summary
    assert matched.metrics["displacement_enabled"] is True
