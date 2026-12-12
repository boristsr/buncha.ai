"""The SPEC-H1 read of #570's capped population (#765): what each shape on the ledger has to report.

#632 built a cap and #569 added two ledger columns so its population could be counted. They do not count
it. The cap's predicate (`_borrower_left_ms` in `routing/residency.py`) starts from a fact about the
**caller** — is it the owner of the machine the residency question was asked about — and a stranger
waiting behind *another* stranger on somebody else's engine reads exactly like the capped row across the
two holder relations. So the guard's `holds_defending_a_stranger_on_anothers_box` was a superset, and the
superset was labelled the population, which is the worst direction for a labelling error to go: the
figures looked like the answer to the question the cap was ruled for.

`residency_caller_owns_asked` is the missing relation, and these tests are the reading it makes possible.
The shape that matters most is the live one this ticket found — endings present, population unclassifiable
— because on a router that predates the column every row answers unknown, and a check that reported that
as "the cap reached nobody" would be reporting the absence of a column as a measurement of zero. It is
not zero; it is unreadable, and it has to say so.

`scripts.queue_guard` is imported as a module, never run as a path: `python scripts/queue_guard.py`
shadows the stdlib `locale` with `scripts/locale` and dies (#527).
"""
from datetime import UTC, datetime

from scripts.queue_guard import Row, check_residency_rules

BOX = 1
_TS = datetime(2026, 12, 13, 10, 0, 0, tzinfo=UTC)
_KNOBS = {"conv_residency_hold_cap_s": 300, "conv_residency_borrower_cap_s": 20}


def _hold(**over) -> Row:
    """One row that paid a residency hold: 12 s behind somebody, nothing else said."""
    fields = {
        "id": 1,
        "ts": _TS,
        "server_id": BOX,
        "server_name": "box-a",
        "model_resolved": "model-a",
        "status": 200,
        "error_class": None,
        "queue_wait_ms": 0,
        "residency_wait_ms": 12_000,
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


def _h1(rows: list[Row]):
    return next(c for c in check_residency_rules(rows, _KNOBS) if c.spec == "SPEC-H1")


def test_the_cap_three_relations_together_and_a_stranger_behind_a_stranger_is_not_the_population():
    """The distinction #765 exists for: identical holder relations, different populations.

    Row 1 is the capped population — the box's own owner, held out by a different account whose own claim
    is not the box's. Row 2 differs from it in exactly one recorded fact, the caller's relation, and that
    is enough for #570 ¶3 to leave it alone: borrower-vs-borrower keeps today's rules. If the guard
    counts both, the cap's share of holds is wrong by however many third accounts happen to share an
    engine, which on a multi-tenant box is most of them.
    """
    rows = [
        _hold(id=1, residency_holder_same_account=False, residency_holder_owns_asked=False,
              residency_caller_owns_asked=True),
        _hold(id=2, residency_holder_same_account=False, residency_holder_owns_asked=False,
              residency_caller_owns_asked=False),
    ]
    m = _h1(rows).metrics
    assert m["holds"] == 2
    # The holder-shaped superset still counts both, because both statements about the holder are true.
    assert m["holds_defending_a_stranger_on_anothers_box"] == 2, (
        "the holder read is a measurement of the holder; making it the population was #765's error, but "
        "shrinking it to the population would throw away the reading it legitimately makes"
    )
    assert m["holds_borrower_cap_population"] == 1, (
        "the cap's population is three relations, and a caller that is not the box's owner is outside it "
        "by the ruling's own words"
    )
    assert m["hold_wait_ms_borrower_cap_population"] == 12_000


def test_a_window_of_endings_with_no_caller_relation_says_the_population_is_unreadable():
    """The live shape this ticket found, and the reason the check cannot be a simple population count.

    `router.example`'s 2026-12-13 seven-day read carried 11,331 holds and 42 rows that ended at the cap, and not
    one row whose population could be classified, because the column did not exist when they were
    written. Both readings are defensible and one of them is a fabrication: reporting 0 "in play" would
    tell the maintainer the cap guards nobody, when what is true is that the router was not asked to say.
    So the check reports the ending count it *can* read and names the population as unclassifiable.
    """
    rows = [
        _hold(id=1, residency_declined_by="borrower-cap-spent", residency_wait_ms=20_000,
              residency_wait_bound="borrower-cap"),
        _hold(id=2, residency_declined_by="borrower-cap-spent", residency_wait_ms=20_000,
              residency_wait_bound="borrower-cap"),
        _hold(id=3, residency_holder_same_account=None, residency_holder_owns_asked=None,
              residency_caller_owns_asked=None, residency_wait_bound="grace"),
    ]
    check = _h1(rows)
    m = check.metrics
    # What the window *can* read: the endings the router wrote. This is the figure that survives the
    # missing column, and it is why the check is not simply gated on the population being non-empty.
    assert m["hold_endings"]["borrower-cap-spent"] == 2, (
        "the endings are on the rows and must still be counted — they are the cap's own evidence"
    )
    # What it cannot: how many arrivals the cap was guarding. The population block is about the
    # three-relation read, so it stays an honest 0 rather than reaching for the superset to fill in.
    assert m["holds_borrower_cap_population"] == 0
    assert m["holds_borrower_cap_ended"] == 0
    assert m["holds_borrower_cap_bounded"] == 0
    # The summary and the hint are the parts an operator reads. Neither may let the 0 above be taken
    # for a finding about the fleet rather than about the build that wrote the rows.
    assert "cap could not be classified on any of them" in check.summary, (
        f"the summary must not imply the population was measured: {check.summary}")
    assert "2 ended at it" in check.summary, (
        f"and it must keep the reading that is available: {check.summary}")
    hint = next((h for h in check.hints if "residency_caller_owns_asked" in h), None)
    assert hint is not None, (
        f"a window with cap endings and no classifiable population has to be told which column it is "
        f"missing: {check.hints}")


def test_the_population_separates_what_the_cap_ended_from_what_it_only_bounded():
    """In play is not the same as fired, and the pair is the measurement #632's ruling asked for.

    A capped hold is short, so it hides in the wait distribution: 42 endings in a window of 11,331 holds
    says nothing about how often 20 s was the narrowest bound and the resident released first. `bounded`
    counts the rows where the cap *was* the narrowest bound the router recorded; `ended` counts the ones
    it actually ended. The ratio between them is what a maintainer would use to judge the total, and it
    is unreadable without the third relation on the row.
    """
    rows = [
        _hold(id=1, residency_holder_same_account=False, residency_holder_owns_asked=False,
              residency_caller_owns_asked=True, residency_wait_bound="borrower-cap",
              residency_declined_by="borrower-cap-spent", residency_wait_ms=20_000),
        _hold(id=2, residency_holder_same_account=False, residency_holder_owns_asked=False,
              residency_caller_owns_asked=True, residency_wait_bound="grace",
              residency_declined_by="grace-elapsed", residency_wait_ms=3_000),
        # Beside them, a row the cap must never reach: same two holder relations, caller is a stranger.
        _hold(id=3, residency_holder_same_account=False, residency_holder_owns_asked=False,
              residency_caller_owns_asked=False, residency_wait_bound="grace",
              residency_declined_by="grace-elapsed", residency_wait_ms=3_000),
    ]
    m = _h1(rows).metrics
    assert m["holds_borrower_cap_population"] == 2
    assert m["holds_borrower_cap_ended"] == 1
    assert m["holds_borrower_cap_bounded"] == 1, (
        "the cap was the narrowest bound on exactly the row that says so, and folding these two figures "
        "together loses the difference between a cap that fires and a cap that waits"
    )
