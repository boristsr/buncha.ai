"""#609's guard reading: a hop the ledger can name, and the three things its absence can mean.

`check_queue_full_hops` counts #314's hop from `requestlog.queue_full_skipped_ids` — the column #609 added
because the request a hop **saved** wrote a row identical to one that never tried the full machine. The
rig that proves the mechanism end to end is `tests/test_queue_full_hop.py`; this file pins what the guard
*reports*, because the interesting half of this check is not the count, it is the three readings of a zero:

* a fleet that never filled any queue;
* a fleet that filled one and then filled **every** candidate, so every hop ended in a refusal — which the
  refusals' own #341 notes show even though no served row does;
* a router older than #609, which writes no such column.

The first and the third are not separable from the ledger, and #605 (no build identity on any endpoint) is
why the guard says so instead of choosing. What the check must never do is report a hop rate it cannot see,
or name the machine a request served as a machine it skipped.

`scripts.queue_guard` is imported as a module, never run as a path (#527).
"""
from datetime import UTC, datetime

from scripts.queue_guard import GAP, MATCH, NODATA, Row, check_queue_full_hops

_TS = datetime(2026, 12, 9, 8, 0, 0, tzinfo=UTC)


def _row(**over) -> Row:
    """One served attempt with nothing recorded about a hop, which is what a quiet window writes."""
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
        "queue_full_skipped_ids": None,
    }
    fields.update(over)
    return Row(**fields)


def test_a_hop_that_was_recorded_is_counted_and_the_machine_it_skipped_is_named() -> None:
    """Two served rows hopped past box 2; the group-by names box 2, not the boxes that served."""
    rows = [
        _row(id=1, server_id=1, queue_full_skipped_ids="2"),
        _row(id=2, server_id=3, queue_full_skipped_ids="2 7"),
        _row(id=3, server_id=1),
    ]
    check = check_queue_full_hops(rows)
    assert check.verdict == MATCH, check.summary
    assert check.metrics["hop_rows"] == 2, check.metrics
    assert check.metrics["hops_total"] == 3, check.metrics
    by_machine = {m["server_id"]: m["hops"] for m in check.metrics["skipped_by_machine"]}
    assert by_machine == {2: 2, 7: 1}, by_machine
    assert check.metrics["hop_rate_pct"] == 66.67, check.metrics
    assert any("refused at most often" in h for h in check.hints), check.hints
    assert any("unmeasured" in h for h in check.hints), (
        "a hop row's `queue_wait_ms` is the wait at the machine that took the request, and the check has "
        f"to say that rather than let the count imply a price; read {check.hints}"
    )


def test_a_hop_list_cut_by_the_column_bound_says_what_it_dropped() -> None:
    """`(+N more)` is part of the record: the hops are counted, and named as truncated."""
    check = check_queue_full_hops([_row(id=1, server_id=1, queue_full_skipped_ids="2 3 (+4 more)")])
    assert check.verdict == MATCH, check.summary
    assert check.metrics["hops_total"] == 6, check.metrics
    assert check.metrics["hops_truncated"] == 4, check.metrics
    assert any("bound" in h for h in check.hints), check.hints


def test_a_row_naming_its_own_server_as_hopped_past_is_a_gap() -> None:
    """#314 walks past the candidate it refused, so a row cannot serve a machine it skipped."""
    check = check_queue_full_hops([_row(id=1, server_id=4, queue_full_skipped_ids="4 9")])
    assert check.verdict == GAP, check.summary
    assert "also the machine" in check.summary, check.summary
    assert check.metrics["hop_rows"] == 1, check.metrics


def test_an_unreadable_hop_value_is_reported_as_a_broken_record() -> None:
    """A value that is neither ids nor the truncation tail is the writer's bug, not this reader's noise."""
    check = check_queue_full_hops([_row(id=1, server_id=1, queue_full_skipped_ids="box-2")])
    assert check.verdict == GAP, check.summary
    assert check.metrics["malformed_rows"] == 1, check.metrics


def test_no_hop_and_no_full_queue_anywhere_reads_as_a_fleet_that_never_filled() -> None:
    """Nothing hopped and nothing was refused for capacity: the window says nothing about the hop."""
    check = check_queue_full_hops([_row(id=1, server_id=1), _row(id=2, server_id=1, status=502,
                                                                 error_class="upstream_error")])
    assert check.verdict == NODATA, check.summary
    assert "never answered `queue_full`" in check.summary, check.summary
    assert any("#605" in h for h in check.hints), (
        "an older build writes no column, so this reading is only safe when the build is identifiable — "
        f"which it is not until #605; read {check.hints}"
    )


def test_refusals_that_name_a_full_queue_are_a_different_absence() -> None:
    """Every hop ended with every candidate full — or the router predates the column. The guard says both."""
    rows = [
        _row(id=1, server_id=1),
        _row(id=2, server_id=None, status=503, error_class="queue_full",
             admission_note="1:queue_full 2:queue_full"),
    ]
    check = check_queue_full_hops(rows)
    assert check.verdict == NODATA, check.summary
    assert check.metrics["all_full_refusals"] == 1, check.metrics
    assert "every candidate full" in check.summary, check.summary
    assert "#609" in check.summary, (
        "the other reading of this shape is a router that does not write the column, and the summary has "
        f"to name it; read {check.summary}"
    )


def test_a_hop_column_written_without_a_hop_reads_as_the_mechanism_idle() -> None:
    """The build records hops and there were none: idle mechanism, not a missing instrument."""
    check = check_queue_full_hops([_row(id=1, server_id=1, queue_full_skipped_ids=""),
                                   _row(id=2, server_id=2, queue_full_skipped_ids="")])
    assert check.verdict == NODATA, check.summary
    assert check.metrics["hop_rows"] == 0, (
        "an empty string is not a hop: `hop_rows` counts rows whose value says a machine was skipped "
        f"({check.metrics['hop_rows']})"
    )
