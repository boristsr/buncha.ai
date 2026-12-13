"""#642's guard reading: of the `queue_full` refusals, **which depth bound spoke**.

Both surviving admission bounds answer the caller's one `503 queue_full` — #393 comment 13464 ruled that a
third refusal class would make the ledger's refusal histogram lie about what happened — so before
`RequestLog.queue_bound` the guard's SPEC-R1 check reported one depth figure for two conditions with
nothing in the window to separate them. The conditions are not alike: `queue_global_depth` refusing means
the fleet is out of slots and the fix is capacity, while #342's `queue_per_key_depth` refusing means one
credential holds its own share of the line and the fix is that key's `waiting_bound` exception.

#338 is the measured case, not a hypothetical: 140,275 refusals in an hour from one throwaway key, which
in the old reading was indistinguishable from a fleet at 256 with every caller in it. The check here is
still `match` — a per-key bound refusing is the fleet behaving exactly as ruled — so what this file pins is
that the **number and the sentence** name the right bound, since that is all an operator has to act on.

`scripts.queue_guard` is imported as a module, never run as a path (#527).
"""
from datetime import UTC, datetime

from scripts.queue_guard import MATCH, Row, check_refusals

_TS = datetime(2026, 12, 13, 8, 0, 0, tzinfo=UTC)


def _row(**over) -> Row:
    """One depth refusal with no machine, as the ledger stores it (#133)."""
    fields = {
        "id": 1,
        "ts": _TS,
        "server_id": None,
        "server_name": None,
        "model_resolved": None,
        "model_requested": "model-a",
        "status": 503,
        "error_class": "queue_full",
        "queue_wait_ms": 0,
        "residency_wait_ms": None,
        "residency_saved_ms": None,
        "warm_gate_ms": None,
        "latency_ms": None,
        "backlog_verdict": None,
        "backlog_alt_startable": None,
        "admission_note": None,
        "pin_state": None,
        "conversation_id": None,
        "key_priority": "medium",
        "request_priority": "medium",
        "queue_bound": None,
    }
    fields.update(over)
    return Row(**fields)


def _rows(n: int, bound: str | None, **over) -> list[Row]:
    return [_row(id=i, queue_bound=bound, **over) for i in range(1, n + 1)]


def test_the_two_bounds_are_reported_apart_because_their_fixes_are_nothing_alike() -> None:
    """The split a window is read from: the fleet's line, and one credential's share of it."""
    rows = _rows(2, "fleet") + _rows(9, "per_key")
    check = check_refusals(rows)
    assert check.metrics["queue_full_at_a_depth_bound"] == 11
    assert check.metrics["queue_full_fleet_bound"] == 2
    assert check.metrics["queue_full_per_key_bound"] == 9
    assert check.metrics["queue_full_bound_unrecorded"] == 0
    # The sentence matters as much as the JSON: this is the line an operator pastes into a ticket, and
    # "11 at a depth bound" is the diagnosis that sent #338 down the capacity path.
    assert "2 were the fleet's own line and 9 one credential's share of it" in check.summary


def test_a_window_of_per_key_refusals_says_so_rather_than_reading_as_a_fleet_at_its_depth() -> None:
    """#338's storm re-read on the new column: one hammering key, not a fleet out of slots.

    The posture stays `match` because the bound that refused is one of the two SPEC-R1 admits. What
    changes is what the check tells the operator to do next.
    """
    check = check_refusals(_rows(20, "per_key"))
    assert check.verdict == MATCH
    assert check.metrics["queue_full_fleet_bound"] == 0
    assert check.metrics["queue_full_per_key_bound"] == 20
    assert "0 were the fleet's own line and 20 one credential's share of it" in check.summary


def test_rows_a_router_did_not_record_stay_visible_instead_of_folding_into_a_bound() -> None:
    """A refusal written before #642 recorded nothing, and that is not the same reading as `fleet`.

    Folding the nulls anywhere would silently charge a window's whole history to whichever bound the code
    happened to test first, and #66 rules the other way: the gap is shown as a gap. It is the state of the
    instrument, not of the fleet, and a mixed window has to be identifiable as one.
    """
    rows = _rows(3, None) + _rows(1, "fleet")
    check = check_refusals(rows)
    assert check.metrics["queue_full_fleet_bound"] == 1
    assert check.metrics["queue_full_per_key_bound"] == 0
    assert check.metrics["queue_full_bound_unrecorded"] == 3
    assert "3 written by a router that did not record which" in check.summary


def test_a_bound_is_only_counted_on_the_rows_it_answered() -> None:
    """The patience refusal and the served row carry no bound, so they enter no figure here.

    A caller that queued was admitted **past** both depth bounds, so naming one on its row would be an
    answer the router never had; a `queue_timeout` is the patience bound speaking. Neither belongs in the
    depth split, which is why the column is null on them rather than defaulted.
    """
    rows = (_rows(2, "fleet")
            + _rows(3, None, error_class="queue_timeout", status=504)
            + [_row(id=99, server_id=4, status=200, error_class=None, queue_bound=None)])
    check = check_refusals(rows)
    assert check.metrics["queue_full_at_a_depth_bound"] == 2
    assert check.metrics["queue_full_fleet_bound"] == 2
    assert check.metrics["queue_full_per_key_bound"] == 0
    assert check.metrics["queue_full_bound_unrecorded"] == 0
    assert check.metrics["queue_timeout"] == 3
    # And when no bound is recorded anywhere the summary stays the old sentence: the split is added only
    # when there is a bound to name, so a window from an older router is not reported as a zero fleet.
    assert "of those depth refusals" not in check_refusals(_rows(4, None)).summary
