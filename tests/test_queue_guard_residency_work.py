"""#610's live reading: the guard has to see the work a machine does, not only what a caller waited.

Every residency figure `scripts/queue_guard.py` could report was milliseconds against milliseconds — the
wait a hold imposed, against the re-prefill *time* the planner estimated it avoided. The ruling recorded
on 2026-12-08 is that such a ratio cannot answer the question it is quoted as answering. On a machine
with one slot a hold costs the box no work at all, because the box was going to run the resident's turn
regardless; what the mechanism saves is the recomputation a chain no longer has to pay. Measured on
`box-anon` over 33 matched minutes on 2026-12-08: residency on, 2,531 output tokens per minute
at 18.6 tokens processed per token produced; residency off, 1,702 per minute at 30.3 — because
same-conversation continuity went from 71 % of turns to none, and a chain-changing turn paid 14.6× the
uncached prefill of a same-chain turn.

So the guard reports two readings and names which is which. Waiting stays, as the bound on the mechanism.
The work reading — uncached prefill tokens, output tokens, tokens processed per token produced, and how
often the turn after a turn came from the same conversation — is new to this script, and these tests are
what stop it from being quietly re-derived from a settings constant: it is arithmetic over the row's own
`prompt_tokens`, `cached_tokens` and `completion_tokens`, with every unreadable row excluded and counted
rather than read as a machine that did no work.

`scripts.queue_guard` is imported as a module, never run as a path (#527).
"""
from datetime import UTC, datetime, timedelta

from scripts.queue_guard import GAP, INFO, Row, _work_reading, check_residency_rules

_BASE = datetime(2026, 12, 8, 10, 0, 0, tzinfo=UTC)
_RESIDENCY_ON = {"conv_residency_enabled": True, "conv_residency_hold_cap_s": 300.0}
_SEQ = iter(range(1, 10_000))


def _turn(conv: str, at: int, prompt: int | None, completion: int | None,
          cached: int | None, **over) -> Row:
    """One served turn, admitted `at` seconds into the window, in the columns the guards read.

    `latency_ms` is fixed and `ts` is the completion stamp, so `start_s` reproduces the admission order
    the continuity half of the reading depends on: sorting by `ts` would order a window by who finished
    first, which is the mistake this script's other reads already avoid.
    """
    fields = {
        "id": next(_SEQ),
        "ts": _BASE + timedelta(seconds=at + 1),
        "server_id": 1,
        "server_name": "box-1",
        "model_resolved": "model-a",
        "status": 200,
        "error_class": None,
        "queue_wait_ms": 0,
        "residency_wait_ms": None,
        "residency_saved_ms": None,
        "warm_gate_ms": None,
        "latency_ms": 1_000,
        "backlog_verdict": None,
        "backlog_alt_startable": None,
        "admission_note": None,
        "pin_state": None,
        "conversation_id": conv,
        "key_priority": "medium",
        "request_priority": "medium",
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cached_tokens": cached,
    }
    fields.update(over)
    return Row(**fields)


# --------------------------------------------------------------------------- the work reading
def test_a_window_is_priced_in_tokens_and_says_what_it_produced():
    """The ruling's currency, computed from the rows: recomputation paid, against output earned."""
    rows = [
        _turn("conv-a", 0, 4_000, 500, 0),      # cold chain
        _turn("conv-a", 1, 5_000, 500, 4_000),  # same chain, warm
        _turn("conv-b", 2, 6_000, 500, 0),      # a chain change
    ]
    work = _work_reading(rows)
    assert work is not None
    # 4,000 + 1,000 + 6,000: the second turn only pays what its prefix no longer covered.
    assert work["uncached_prefill_tokens"] == 11_000, work
    assert work["output_tokens"] == 1_500
    assert work["cache_read_tokens"] == 4_000
    # (recomputation + output) / output: a unit of output priced in the only thing a machine spends.
    assert work["work_per_output"] == round((11_000 + 1_500) / 1_500, 1) == 8.3
    # Two turn pairs, one of them the same conversation.
    assert work["same_chain_turns"] == 1 and work["chain_change_turns"] == 1
    assert work["continuity_share"] == 0.5
    # The split that *is* the mechanism: the same chain paid 1,000 uncached tokens, a new chain 6,000.
    assert work["same_chain_uncached_tokens"] == 1_000
    assert work["chain_change_uncached_tokens"] == 6_000
    # The ruling's throughput figure, over the span this box was seen serving (starts at +0 s and +2 s).
    assert work["by_server"][0]["observed_minutes"] == round(2 / 60.0, 2)
    assert work["by_server"][0]["output_tokens_per_min"] == round(1_500 / (2 / 60.0), 1)
    assert work["box_minutes"] == round(2 / 60.0, 2)
    assert work["output_tokens_per_box_min"] == round(1_500 / (2 / 60.0), 1)


def test_a_box_that_never_serves_the_same_chain_twice_reports_that_as_a_number():
    """A one-slot machine with continuity 0 has a prefix cache it cannot use: the residency claim as a figure.

    This is the reading that decides residency on such a box, and the patience figures could not produce
    it — a hold that costs nothing to impose looks free whether or not the cache it protected was read.
    """
    rows = [_turn("conv-a", 0, 4_000, 500, 0), _turn("conv-b", 1, 4_000, 500, 0),
            _turn("conv-c", 2, 4_000, 500, 0)]
    work = _work_reading(rows)
    assert work["continuity_share"] == 0.0
    assert work["same_chain_uncached_tokens"] == 0
    assert work["chain_change_uncached_tokens"] == 8_000


def test_a_row_whose_engine_reports_nothing_is_excluded_and_counted_not_read_as_zero_work():
    """An engine that reports no usage is unmeasurable, and reading it as "did no work" repeats the error."""
    rows = [_turn("conv-a", 0, 4_000, 500, 0),
            _turn("conv-a", 1, None, None, None)]
    work = _work_reading(rows)
    assert work["rows_measured"] == 1
    assert work["rows_without_usage"] == 1
    # The unreadable turn still happened in order, so continuity still counts the pair; the token totals
    # do not gain a phantom 9,000-token prompt.
    assert work["continuity_share"] == 1.0
    assert work["uncached_prefill_tokens"] == 4_000


def test_an_engine_that_reports_no_prompt_cache_is_named_rather_than_charged_silently():
    """`cached_tokens` NULL means the engine has no cache field, so every prompt token is charged as computed.

    That flatters the cost side of the box, so the window says how much of it was measured at all: this is
    the difference between "this machine recomputes everything" and "this machine's engine reports
    nothing" — the first is a residency verdict, the second is an instrument gap.
    """
    rows = [_turn("conv-a", 0, 4_000, 500, None), _turn("conv-a", 1, 5_000, 500, None)]
    work = _work_reading(rows)
    assert work["uncached_prefill_tokens"] == 9_000
    assert work["rows_measured"] == 2
    assert work["cache_reporting_rows"] == 0, work
    # A cached count larger than the prompt is a reporting artefact, not negative recomputation.
    odd = _work_reading([_turn("conv-b", 0, 1_000, 500, 2_000)])
    assert odd["uncached_prefill_tokens"] == 0
    assert odd["cache_read_tokens"] == 1_000


def test_the_reading_separates_machines_because_the_ruling_is_per_machine_shape():
    """Residency economics differ box by box, so the guard may not answer with one fleet number alone."""
    rows = [_turn("conv-a", 0, 4_000, 500, 0, server_name="one-slot"),
            _turn("conv-a", 1, 5_000, 500, 4_000, server_name="one-slot"),
            _turn("conv-b", 2, 4_000, 500, 3_900, server_id=3, server_name="four-slot")]
    work = _work_reading(rows)
    assert [e["server_name"] for e in work["by_server"]] == ["one-slot", "four-slot"]
    warm, cold = work["by_server"]
    assert warm["continuity_share"] == 1.0 and cold["continuity_share"] is None, work["by_server"]
    assert warm["uncached_prefill_tokens"] == 4_000 + 1_000
    assert cold["uncached_prefill_tokens"] == 100
    # Ordered by work done, which is the order an operator should read the machines in.
    assert warm["uncached_prefill_tokens"] + warm["output_tokens"] > \
        cold["uncached_prefill_tokens"] + cold["output_tokens"]


def test_a_box_that_reports_no_cache_field_is_named_rather_than_left_inside_the_fleet_number():
    """A fleet work figure that includes an unmeasurable box is read as a verdict about machines unless the box is named.

    `box-anon` on the live fleet does exactly this: on the 3 h window to 2026-12-08 12:55 UTC it carried
    40.7 M of the fleet's 59.3 M uncached prefill tokens while reporting no cache field at all, so the
    fleet's 51.2-tokens-per-output figure is mostly a statement about an instrument. The guard keeps the
    box in the totals — dropping it would flatter the fleet — and says how much of the work is attributable
    to boxes that can measure their cache.
    """
    rows = [_turn("conv-a", 0, 4_000, 500, 0, server_name="reports-cache"),
            _turn("conv-a", 1, 5_000, 500, 4_000, server_name="reports-cache"),
            _turn("conv-b", 2, 20_000, 500, None, server_id=5, server_name="blind-box"),
            _turn("conv-b", 3, 20_000, 500, None, server_id=5, server_name="blind-box")]
    _h1, _h2, h3 = check_residency_rules(rows, _RESIDENCY_ON)
    named = [h for h in h3.hints if "no prompt-cache field" in h]
    assert len(named) == 1, h3.hints
    assert "blind-box" in named[0] and "reports-cache" not in named[0], named[0]
    # 4,000 + 1,000: the work that is attributable to a box that can measure its own cache.
    assert "5,000 of this window's 45,000 uncached prefill tokens" in named[0], named[0]
    # The unmeasurable box is still counted, because excluding it would read as a healthy fleet.
    assert h3.metrics["work"]["by_server"][0]["server_name"] == "blind-box"


# --------------------------------------------------------------------------- SPEC-H3's two readings
def test_h3_reports_the_work_reading_and_names_the_wait_as_a_patience_figure():
    """A window with holds and no price decline still says what the holds were worth in work.

    Before #610 this check could only say "N holds cost X s of caller wait and the price rule refused
    nothing" — one number, in the currency the ruling rejects, read as the verdict on the mechanism.
    """
    rows = [_turn("conv-a", 0, 4_000, 500, 0, residency_wait_ms=30_000, residency_saved_ms=10_000),
            _turn("conv-a", 1, 5_000, 500, 4_000, residency_wait_ms=12_000, residency_saved_ms=10_000)]
    _h1, _h2, h3 = check_residency_rules(rows, _RESIDENCY_ON)
    assert h3.verdict == GAP, h3.summary  # holds happened, the gate was never consulted
    assert h3.metrics["holds"] == 2
    assert h3.metrics["total_hold_wait_ms"] == 42_000
    work = h3.metrics["work"]
    assert work is not None and work["output_tokens"] == 1_000
    assert work["uncached_prefill_tokens"] == 5_000
    # The wait is reported as what it is: a bound on the mechanism, never its denominator.
    assert "patience" in h3.summary, h3.summary
    assert any("never the denominator" in h for h in h3.hints), h3.hints
    # The ruling's own wording is in the check, so a reader cannot take the summary as the decision.
    assert "engine work" in h3.ruling and "tokens processed per token produced" in h3.ruling


def test_h3_says_the_work_reading_is_unavailable_instead_of_quoting_waiting_as_the_verdict():
    """A window whose engines report nothing measures patience only, and the guard has to admit that."""
    rows = [_turn("conv-a", 0, None, None, None,
                  residency_wait_ms=25_000, residency_saved_ms=8_000)]
    _h1, _h2, h3 = check_residency_rules(rows, _RESIDENCY_ON)
    assert h3.metrics["work"] is None
    assert "work reading is unavailable" in h3.summary, h3.summary


def test_h3_keeps_its_informational_verdict_when_the_gate_was_consulted():
    """The re-based reading may not turn a gate that fired into a gap: the verdict is the same read."""
    rows = [_turn("conv-a", 0, 4_000, 500, 0, residency_declined_by="price"),
            _turn("conv-a", 1, 5_000, 500, 4_000, residency_wait_ms=9_000, residency_saved_ms=10_000)]
    _h1, _h2, h3 = check_residency_rules(rows, _RESIDENCY_ON)
    assert h3.verdict == INFO, h3.summary
    assert h3.metrics["price_declines"] == 1
    assert h3.metrics["work"]["continuity_share"] == 1.0


def test_h3_counts_the_mid_turn_class_apart_from_the_class_it_joined():
    """#466's ruling ¶4 gave the gate a second name, and this check has to keep both countable.

    The ruling extended the price test to holds asked while the resident's turn is still running, and wrote
    that refusal as `price-in-flight` rather than reusing `price`. A guard that summed the two would put back
    exactly the blindness #438 reported: on `box-anon` 38 % of the bounded waits were mid-turn, so a
    window of between-turns refusals alone says nothing about whether the expensive half was ever priced. The
    split is in the metrics and in the summary line for that reason.
    """
    mid_turn = [_turn("conv-a", 0, 4_000, 500, 0, residency_declined_by="price-in-flight"),
                _turn("conv-a", 1, 5_000, 500, 4_000,
                      residency_wait_ms=9_000, residency_saved_ms=10_000)]
    _h1, _h2, h3 = check_residency_rules(mid_turn, _RESIDENCY_ON)
    assert h3.verdict == INFO, h3.summary  # the gate spoke, so this is not the "never fires" gap
    assert h3.metrics["price_declines"] == 1
    assert h3.metrics["price_declines_mid_turn"] == 1
    assert h3.metrics["price_declines_between_turns"] == 0
    assert "1 mid-turn" in h3.summary, h3.summary

    # The same count written by the older half of the rule reads differently, and says so.
    between = [_turn("conv-a", 0, 4_000, 500, 0, residency_declined_by="price"),
               _turn("conv-a", 1, 5_000, 500, 4_000,
                     residency_wait_ms=9_000, residency_saved_ms=10_000)]
    _h1, _h2, h3 = check_residency_rules(between, _RESIDENCY_ON)
    assert h3.metrics["price_declines"] == 1
    assert h3.metrics["price_declines_mid_turn"] == 0
    assert h3.metrics["price_declines_between_turns"] == 1
    assert "0 mid-turn" in h3.summary, (
        f"a window that has priced only between turns reads {h3.summary!r}: the reader has to be able to see "
        "that the class #466 measured is the one this window never refused")


def test_a_hold_split_across_two_columns_is_counted_as_the_wait_the_caller_paid() -> None:
    """#532: the ledger files each ask separately, and every reading here adds them back.

    The split is the record's gain — each wait beside the machine that priced it — and its risk is a
    reader that takes `residency_wait_ms` for the whole hold. A dispatch the fleet award moved would then
    report half of what its caller waited, and the guard exists to catch that class of mis-reading on
    someone's fleet. These are the readings that would do it, pinned on the row shape that has two asks.
    """
    moved = _turn("conv-a", 0, 4_000, 500, 0, residency_wait_ms=300_000,
                  residency_reask_wait_ms=40_000, residency_asked_server_id=2,
                  residency_reask_server_id=1, residency_saved_ms=10_000)
    single = _turn("conv-b", 1, 5_000, 500, 4_000, residency_wait_ms=63_000,
                   residency_asked_server_id=1, residency_saved_ms=10_000)
    never_asked = _turn("conv-c", 2, 6_000, 500, 0)

    assert moved.hold_wait_ms == 340_000, "the two asks are not summed, so a moved row is half-reported"
    assert moved.waited_ms == 340_000, "the queue window lost the hold term"
    assert single.hold_wait_ms == 63_000, "a one-ask row gained a term it never paid"
    assert never_asked.hold_wait_ms == 0, "a row residency never consulted reads as a free hold"

    _h1, _h2, h3 = check_residency_rules([moved, single, never_asked], _RESIDENCY_ON)
    assert h3.metrics["holds"] == 2, h3.metrics
    assert h3.metrics["total_hold_wait_ms"] == 403_000, (
        f"the window's hold time is {h3.metrics['total_hold_wait_ms']} ms, which is not the 403,000 ms its "
        "callers waited: a summed-column reading of a split row")


def test_a_row_written_before_the_split_is_still_the_whole_hold() -> None:
    """A `None` second term means "this build put both asks in one column", never "the second owed nothing".

    The guard reads live deployments, so it will see ledgers written before #532 for as long as any router
    in the fleet is old. Halving those rows would look like the mechanism got cheaper.
    """
    old = _turn("conv-a", 0, 4_000, 500, 0, residency_wait_ms=340_000)
    assert old.residency_reask_wait_ms is None
    assert old.hold_wait_ms == 340_000, "a pre-split row was read as owing only part of its hold"
