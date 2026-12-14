"""#865's guard reading: the pin-flip census, and the split `flip_outranking` exists for.

`check_pin_flip` reports what #352's pin-displacement shadow saw in a window. The ticket's claim is the
reason the check can be written at all: on a fleet where each model lives on exactly one authorized
machine, `displaced` and `cooldown` are unreachable by construction, so a census of `flip_verdict`
alone cannot tell "the rule almost never fires" from "the rule is never asked". `flip_outranking`
(#673) is the population that was missing: how many waiters on the pinned machine held a strictly
better rank than this request when the verdict was weighed.

What these tests pin is the reading contract #673's ruling settled:

* `no_alt` with `0` is a caller who is merely late; `no_alt` with a non-zero count is a starved caller
  with nowhere to move — the case the rule exists for — and the ratio between them is the fleet figure;
* `NULL` is kept apart from both. It means the count was never taken: the switch off, no pin, the pin
  startable, or the `chain` verdict, whose door answers before any rank question. A verdict row with a
  NULL count is a build older than #673 and is named, never counted as late (#66 — folding NULLs into
  either answer hides the rule);
* the empty census has three causes wearing one face (#528's shape), and the switch read from the router
  says which: an older build, the switch off, or a fleet whose pins never contended.

`scripts.queue_guard` is imported as a module, never run as a path (#527).
"""
from datetime import UTC, datetime

from scripts.queue_guard import INFO, NODATA, Row, check_pin_flip

_TS = datetime(2026, 12, 14, 10, 0, 0, tzinfo=UTC)
SWITCH_ON = {"pin_flip_shadow_enabled": True}
SWITCH_OFF = {"pin_flip_shadow_enabled": False}
NO_SWITCH = {}  # a router older than #352 does not publish the setting at all


def _row(**over) -> Row:
    """One served attempt with nothing recorded about the pin-flip shadow, which is what a quiet
    window writes."""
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
        "flip_verdict": None,
        "flip_outranking": None,
    }
    fields.update(over)
    return Row(**fields)


def _says_the_switch_is_off(hints: list[str]) -> bool:
    return any("is **off**" in h or "off the mechanism records nothing" in h
               or "records nothing" in h for h in hints)


def test_an_empty_census_with_the_switch_on_is_reported_as_an_idle_shadow():
    """#528's shape applied to the pin-flip shadow: the switch is on, so the hint may not blame it.

    The empty census then means the pin-flip question never arose — every pinned request's machine
    could start it at dispatch, or no pin was present — which is a fleet that did not test the shadow,
    not a shadow that is switched off.
    """
    check = check_pin_flip([_row()], SWITCH_ON)
    assert check.verdict == NODATA, check.summary
    assert check.metrics["pin_flip_shadow_enabled"] is True
    assert not any("is **off**" in h for h in check.hints), (
        f"the guard blamed a switch the router reports on: {check.hints}"
    )
    assert any("idle, not disabled" in h for h in check.hints), (
        f"the accurate reading — the pins never contended — is missing: {check.hints}"
    )


def test_an_empty_census_with_the_switch_off_says_so():
    """The other half: when the switch really is off, that is the finding and the guard says it."""
    check = check_pin_flip([_row()], SWITCH_OFF)
    assert check.verdict == NODATA
    assert check.metrics["pin_flip_shadow_enabled"] is False
    assert any("records nothing" in h for h in check.hints), (
        f"the reader has to be told the shadow is disabled, not idle: {check.hints}"
    )
    assert not any("idle, not disabled" in h for h in check.hints)


def test_an_empty_census_from_a_router_that_publishes_nothing_says_it_cannot_tell():
    """`None` is a setting this reader cannot see, and the guard labels it instead of guessing (#66).

    A build older than #352 answers the settings read without the key. Saying "the switch is off"
    there would be inventing a fact about a build, and saying "the fleet never contended a pin" would
    credit a shadow that build never had.
    """
    check = check_pin_flip([_row()], NO_SWITCH)
    assert check.verdict == NODATA
    assert check.metrics["pin_flip_shadow_enabled"] is None
    assert any("cannot tell a disabled shadow from an idle fleet" in h for h in check.hints), (
        f"the guard asserted a switch state it did not read: {check.hints}"
    )


def test_no_hint_asserts_a_switch_state_the_read_does_not_carry():
    """The defect #528 was written against, guarded directly: an unread setting never becomes a
    sentence. With nothing in `knobs`, no hint may state what the switch is doing."""
    check = check_pin_flip([_row()], NO_SWITCH)
    assert not _says_the_switch_is_off(check.hints)
    assert not any("is **on**" in h for h in check.hints)
    # …and the same rule holds when the switch *was* read: the state named has to be the state read.
    for knobs, expected in ((SWITCH_ON, "on"), (SWITCH_OFF, "off")):
        stated = [h for h in check_pin_flip([_row()], knobs).hints
                  if "is **on**" in h or "is **off**" in h]
        assert stated and all(f"is **{expected}**" in h for h in stated), (
            f"with {knobs} the guard stated {stated}"
        )


def test_the_census_splits_no_alt_into_late_and_starved():
    """The reading #673's count exists for, on a window that carries every verdict at once.

    `no_alt` with `0` is a caller who is merely late — nobody outranked it, and nowhere else to go.
    `no_alt` with a non-zero count is the starved caller with nowhere to move: waiters ahead of it on
    the pinned machine, and no other machine that could start the model. The census keeps them apart,
    reports the share, and says plainly what the starved rows are: an availability fact, not a gap.
    """
    rows = [
        _row(id=1, flip_verdict="no_alt", flip_outranking=0),
        _row(id=2, flip_verdict="no_alt", flip_outranking=3),
        _row(id=3, flip_verdict="displaced", flip_outranking=2),
        _row(id=4, flip_verdict="load", flip_outranking=0),
        _row(id=5, flip_verdict="chain", flip_outranking=None),
        _row(id=6),  # a row the shadow never weighed: kept out of the census entirely
    ]
    check = check_pin_flip(rows, SWITCH_ON)
    assert check.verdict == INFO, check.summary
    m = check.metrics
    assert m["rows_carrying_a_verdict"] == 5
    assert m["verdicts"] == {"chain": 1, "displaced": 1, "load": 1, "no_alt": 2}
    assert m["no_alt_late"] == 1
    assert m["no_alt_starved_nowhere_to_move"] == 1
    assert m["no_alt_starved_share"] == 0.5
    assert m["chain_verdict_rows"] == 1
    assert m["verdict_rows_without_a_count"] == 0
    assert any("starved caller with nowhere to move" in h for h in check.hints), check.hints
    assert any("not a routing failure" in h for h in check.hints), (
        f"the starved rows have to be read as an availability fact: {check.hints}"
    )


def test_a_verdict_row_without_a_count_is_named_never_counted_as_late():
    """#66's rule on this column: a NULL count is "never taken", and the two reasons stay apart.

    A `chain` row keeps the count NULL by design — that door answers before any rank question. Any
    *other* verdict with a NULL count is a build older than #673, which wrote the verdict before the
    column existed: neither late nor starved, and the census says so instead of folding the rows into
    the 0 bucket, which is the direction that hides the rule.
    """
    rows = [
        _row(id=1, flip_verdict="chain", flip_outranking=None),
        _row(id=2, flip_verdict="no_alt", flip_outranking=None),   # pre-#673 build
        _row(id=3, flip_verdict="displaced", flip_outranking=None),  # pre-#673 build
    ]
    check = check_pin_flip(rows, SWITCH_ON)
    assert check.verdict == INFO, check.summary
    m = check.metrics
    assert m["no_alt_late"] == 0, "a NULL count is not an answer of 'nobody outranked them'"
    assert m["no_alt_starved_nowhere_to_move"] == 0
    assert m["chain_verdict_rows"] == 1
    assert m["verdict_rows_without_a_count"] == 2
    assert any("older than #673" in h for h in check.hints), (
        f"the pre-#673 rows have to be named as what they are: {check.hints}"
    )


def test_a_single_machine_fleet_reads_the_split_the_verdict_column_cannot():
    """The ticket's headline: a census of verdicts is silent here, and the count is not.

    On a fleet where each model lives on exactly one authorized machine, `displaced` and `cooldown`
    are unreachable by construction — every pinned request the machine cannot start now lands on
    `no_alt`. Read from `flip_verdict` alone the window says nothing. Read with the count, the same
    window separates the callers who were merely late from the ones starved with waiters ahead and
    nowhere to move — and the verdict stays `info`, because the ruling names no bound to check
    against: a starved caller with nowhere to go is an availability fact about the fleet.
    """
    rows = [
        _row(id=1, flip_verdict="no_alt", flip_outranking=0),
        _row(id=2, flip_verdict="no_alt", flip_outranking=0),
        _row(id=3, flip_verdict="no_alt", flip_outranking=0),
        _row(id=4, flip_verdict="no_alt", flip_outranking=1),
    ]
    check = check_pin_flip(rows, SWITCH_ON)
    assert check.verdict == INFO, check.summary
    m = check.metrics
    assert m["verdicts"] == {"no_alt": 4}
    assert m["no_alt_late"] == 3
    assert m["no_alt_starved_nowhere_to_move"] == 1
    assert m["no_alt_starved_share"] == 0.25
    assert "merely late" in check.summary and "nowhere to move" in check.summary


def test_a_census_without_no_alt_says_the_split_has_nothing_to_split():
    """The complement: every pinned request either started on its own machine or had somewhere to
    move. The census still reports what it saw; the split is named as untested rather than zero."""
    rows = [_row(id=1, flip_verdict="displaced", flip_outranking=2)]
    check = check_pin_flip(rows, SWITCH_ON)
    assert check.verdict == INFO, check.summary
    assert check.metrics["no_alt_late"] == 0
    assert check.metrics["no_alt_starved_nowhere_to_move"] == 0
    assert check.metrics["no_alt_starved_share"] is None
    assert any("nothing to split" in h for h in check.hints), check.hints