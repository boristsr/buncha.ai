"""#641's guard reading: how much of the fleet's line one model takes, and when the read cannot say.

SPEC-R1 retired the per-machine waiting cap and left a sentence behind in `config.py`'s
`queue_global_depth` block: *"The bound that replaces it for exposure is `queue_per_key_depth` below; what
remains open is the per-model bound, which gets its own ticket and its own name."* No gate reads a model's
depth, so #641 filed both halves — the instrument, and the ruling on whether a bound belongs at all. This
file pins the instrument.

The read is deliberately an **instrument** and not a verdict: #648 ruled A (2026-12-23) declined a per-model
bound on the live read, so a window where one model takes every refusal is reported as a number, not as a
`gap`, and the read stays a monitoring instrument (revisit only if the fleet bound starts firing). The two
units — one model fleet-wide, or one model on one machine (the unit #473 measures and SPEC-R1 retired as a
cap) — stay recorded here as the rejected candidates, never averaged away.

Two units are reported, and they disagree on purpose. Refusal concentration counts the model the caller
**asked for**, because a request a depth bound turned away resolved no machine and so has no
`model_resolved` (#133's silence) — counting it on the resolved name would drop every refusal from its own
denominator. The deepest-pair read counts the **engine** model, because a residency pair is
(machine, engine model) and a profile that fans across two machines has its crowd split between them. That
disagreement is the finding #641 has to rule on, so it is not averaged away.

`scripts.queue_guard` is imported as a module, never run as a path (#527).
"""
from datetime import UTC, datetime

from scripts.queue_guard import INFO, MATCH, Row, check_refusals

_TS = datetime(2026, 12, 10, 8, 0, 0, tzinfo=UTC)


def _row(**over) -> Row:
    """One refused attempt at the fleet's line, with no machine and so nothing resolved."""
    fields = {
        "id": 1,
        "ts": _TS,
        "server_id": None,
        "server_name": None,
        "model_resolved": None,
        "model_requested": "model-a",
        "status": 503,
        "error_class": "queue_full",
        "queue_wait_ms": None,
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
    }
    fields.update(over)
    return Row(**fields)


def _depth(n: int, model: str, **over) -> list[Row]:
    return [_row(id=i, model_requested=model, **over) for i in range(1, n + 1)]


# --------------------------------------------------------------------------- the concentration
def test_one_model_taking_every_depth_refusal_is_named_with_its_share() -> None:
    """The number #641 needs before anyone can rule on a bound: who is actually holding the line."""
    rows = _depth(9, "model-a") + _depth(1, "model-b")
    check = check_refusals(rows)
    exposure = check.metrics["model_exposure_on_depth_refusal"]
    assert exposure == {
        "depth_refusals": 10,
        "with_a_requested_model": 10,
        "models": 2,
        "top_model": "model-a",
        "top_model_refusals": 9,
        "top_model_share": 0.9,
    }
    # The concentration is stated in prose too: an operator who reads the text report, and not the JSON,
    # still learns that one model is the whole of the fleet's pressure.
    assert "model-a took 9" in check.summary
    assert "90.0 %" in check.summary


def test_the_instrument_never_invents_a_verdict_for_a_bound_that_was_never_ruled() -> None:
    """A window where one model takes *all* the refusals is still `match`, not a `gap`.

    This is the pin that keeps the declined bound from coming back as a guard verdict. SPEC-R1 admits two
    bounds; #648 ruled A declined a per-model one, so the fleet behaving as those two bounds imply is
    `match` however lopsided the resulting distribution is. A future ruling for a bound would change this
    test in the commit that builds the gate, not in a guard that guessed ahead of it.
    """
    check = check_refusals(_depth(20, "model-a"))
    assert check.verdict == MATCH
    assert check.metrics["model_exposure_on_depth_refusal"]["top_model_share"] == 1.0
    assert any("no bound counts one model" in h for h in check.hints)
    assert "declined" in check.summary.lower()


def test_a_refusal_with_no_machine_still_counts_because_that_is_what_a_depth_refusal_is() -> None:
    """The reason `Row` carries the requested model at all.

    A request turned away at the fleet's line resolved nothing, so `model_resolved` is NULL on every row
    in this population. An exposure read built on the resolved name would not be incomplete here, it
    would be empty — and would report "no model dominates" off a denominator of zero.
    """
    rows = _depth(3, "model-a")
    assert all(r.model_resolved is None for r in rows)
    check = check_refusals(rows)
    exposure = check.metrics["model_exposure_on_depth_refusal"]
    assert exposure["top_model"] == "model-a"
    assert exposure["with_a_requested_model"] == 3


def test_only_the_depth_bound_counts_because_that_is_the_bound_exposure_is_about() -> None:
    """A patience timeout and an upstream failure are not a model holding the line.

    `queue_timeout` says a caller waited out `queue_wait_timeout_s`, and `server_error` says a machine
    was broken; neither is a crowd at an admission bound. Folding them in would let a bad engine
    masquerade as a popular model, which is the opposite of the evidence #641 is asking for.
    """
    rows = (_depth(2, "model-a")
            + _depth(3, "model-b", error_class="queue_timeout", status=504)
            + _depth(3, "model-c", error_class="server_error", status=500))
    exposure = check_refusals(rows).metrics["model_exposure_on_depth_refusal"]
    assert exposure["depth_refusals"] == 2
    assert exposure["models"] == 1
    assert exposure["top_model_share"] == 1.0
    # The other classes are still counted where they belong, on the posture the check already reported.
    assert check_refusals(rows).metrics["queue_timeout"] == 3


def test_a_virtual_profile_is_its_own_bucket_because_that_is_what_a_caller_can_flood() -> None:
    """The unit choice, stated as a test because #641's ruling question is exactly this.

    Two engine models behind one profile appear here as one line, because the profile is the name the
    caller asked for and the name a bound would have to count from the caller's side. #641 may yet rule
    the other way, in which case this test moves with the ruling.
    """
    rows = _depth(4, "fast-chat", model_resolved="llama-3b") + _depth(
        4, "fast-chat", model_resolved="qwen-4b")
    exposure = check_refusals(rows).metrics["model_exposure_on_depth_refusal"]
    assert exposure["models"] == 1
    assert exposure["top_model"] == "fast-chat"
    assert exposure["top_model_share"] == 1.0


# --------------------------------------------------------------------------- what a zero means
def test_a_router_that_carried_no_requested_model_says_it_is_blind_not_that_nothing_dominates() -> None:
    """The API path against a router older than this read: absent is not a value (#66).

    A share computed from rows that name no model would be 0/0, and the summary must not turn that into
    "no model dominates" — a reader would close the ticket on a fleet that was never measured.
    """
    rows = _depth(6, None)
    check = check_refusals(rows)
    exposure = check.metrics["model_exposure_on_depth_refusal"]
    assert exposure["depth_refusals"] == 6
    assert exposure["with_a_requested_model"] == 0
    assert exposure["top_model"] is None
    assert exposure["top_model_share"] is None
    assert "stays unmeasured" in check.summary
    assert "no model" not in check.summary.lower().replace("model name", "")


def test_a_window_with_no_refusals_reports_the_posture_it_already_did() -> None:
    """The quiet-window return is untouched: nothing to posture against, and no new claim invented."""
    check = check_refusals([_row(status=200, error_class=None, server_id=1)])
    assert check.verdict == INFO
    assert "no refusals" in check.summary
    assert "model_exposure_on_depth_refusal" not in check.metrics


def test_a_quiet_fleet_still_gets_the_hint_it_needs_to_explain_its_own_zero() -> None:
    """Refusals exist but none is a depth refusal: the exposure read is real and says so.

    `models: 0` on a window with traffic is the honest answer, and it reads differently from the blind
    case above because `with_a_requested_model` and `depth_refusals` are both 0 rather than 0 of 6.
    """
    check = check_refusals(_depth(3, "model-a", error_class="queue_timeout", status=504))
    exposure = check.metrics["model_exposure_on_depth_refusal"]
    assert exposure == {"depth_refusals": 0, "with_a_requested_model": 0, "models": 0,
                        "top_model": None, "top_model_refusals": 0, "top_model_share": None}
    assert not any("no bound counts one model" in h for h in check.hints)


# --------------------------------------------------------------------------- the depth sample
def test_the_deepest_crowd_residency_ever_priced_is_named_with_the_model_it_was_standing_for() -> None:
    """#446's `residency_pair_waiters` is the ledger's only direct sample of simultaneous depth.

    No column records a queue's length, so this is the closest the guard can come to measuring what
    #641's missing bound would have bounded — and it counts the **engine** model, which is why it can
    name a different unit from the concentration read above.
    """
    rows = [
        _row(id=1, status=200, error_class=None, server_id=1, model_resolved="llama-3b",
             residency_pair_waiters=2),
        _row(id=2, status=200, error_class=None, server_id=1, model_resolved="qwen-4b",
             residency_pair_waiters=7),
        _row(id=3, status=200, error_class=None, server_id=2, model_resolved="qwen-4b",
             residency_pair_waiters=1),
        *_depth(2, "qwen-4b"),
    ]
    check = check_refusals(rows)
    deepest = check.metrics["deepest_pair_as_residency_saw_it"]
    assert deepest["rows_with_the_sample"] == 3
    assert deepest["deepest_pair_others"] == 7
    assert deepest["deepest_pair_model"] == "qwen-4b"
    assert deepest["deepest_pair_median_others"] == 2
    assert "7 other caller(s) standing for qwen-4b" in check.summary


def test_a_fleet_with_residency_off_reports_not_measured_rather_than_nobody_queued() -> None:
    """`rows_with_the_sample: 0` means the sample was never taken, which is not a depth of zero.

    The read is only taken on a hold, so it is blind to exactly the machines #473's monopoly read was
    written for; a flat zero here must never be read as "no pair ever had a crowd".
    """
    check = check_refusals(_depth(4, "model-a"))
    assert check.metrics["deepest_pair_as_residency_saw_it"] == {"rows_with_the_sample": 0}
    assert "deepest crowd" not in check.summary
