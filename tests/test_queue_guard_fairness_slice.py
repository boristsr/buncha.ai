"""**#749: SPEC-F1's gap count asks whether the machine could run the rule before it blames it.**

`check_fairness` counted a pair as a gap whenever a run kept the machine past the reply its slice boundary
fired at *and* another conversation was refused or waiting during it. It never asked the two questions that
decide whether a boundary existed to be exceeded — the fleet's `conv_residency_enabled`, and that server's
own `residency_enabled`. On a box with either off the router writes no boundary decision and no hold row at
all, so a "run past its slice" there is a shape in the ledger, not a rule the router broke. The check's own
hint had promised "reported rather than counted" since #473; the count did not do it, and on `router.example`'s 7-day
window to 2026-12-11 12:43 UTC that was the difference between `info` and `gap`: one contended pair on
`box-anon`, a box #473 measured with residency **off** and which only recently carries
`residency_enabled: true`, with nothing in the report dating the switch.

SPEC-H4 (#541) is the precedent: it publishes which machines were residency-enabled before calling a count
compliance, and SPEC-F3 refuses to emit `match` or `gap` on a fleet where nothing could obey. SPEC-F1 had
`meta` in its signature and used none of it.

The ordering that matters most is the one a careless fix gets wrong: a fleet switch this reader cannot see
counts as **on**. Reading an unknown as off would suppress the only finding this check produces, which is
the ruling #528 made for SPEC-F4's displacement switch.

`scripts.queue_guard` is imported as a module, never run as a path: `python scripts/queue_guard.py` shadows
the stdlib `locale` with `scripts/locale` and dies (#527).
"""

from datetime import UTC, datetime, timedelta

from scripts.queue_guard import GAP, INFO, MATCH, Row, check_fairness

RES_BOX = 1
OFF_BOX = 2

META = {
    RES_BOX: {"name": "res-box", "single_model_mode": False, "residency_enabled": True},
    OFF_BOX: {"name": "off-box", "single_model_mode": False, "residency_enabled": False},
}

T0 = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)
SLICE_S = 90.0
FLOOR = 5
REPLY_MS = 30_000


def _turn(**over) -> Row:
    """One ledger attempt completing 30 s after it started; `n` picks its place on the clock."""
    n = over.pop("n", 1)
    fields = {
        "id": n,
        "ts": T0 + timedelta(seconds=REPLY_MS / 1000 * n),
        "server_id": RES_BOX,
        "server_name": "res-box",
        "model_resolved": "model-a",
        "status": 200,
        "error_class": None,
        "queue_wait_ms": 0,
        "residency_wait_ms": None,
        "residency_saved_ms": None,
        "warm_gate_ms": None,
        "latency_ms": REPLY_MS,
        "backlog_verdict": None,
        "backlog_alt_startable": None,
        "admission_note": None,
        "pin_state": None,
        "conversation_id": "conv-a",
        # #749: `0` is the residency gate's own answer for "asked, owed nothing" — what an owner's own
        # turns record on a box with residency on. It is also the ledger's proof that the gate ran on
        # this machine at this moment, which is what makes a slice overrun attributable to the rule.
        # Set it back to None (via `_pair(unproven=True)`) to write a row from a box that never met the
        # gate: an off machine, or a build older than the columns.
        "residency_declined_by": 0,
    }
    fields.update(over)
    return Row(**fields)


def _pair(
    *,
    turns: int = 7,
    reply_ms: int = REPLY_MS,
    server: int = RES_BOX,
    name: str = "res-box",
    unproven: bool = False,
) -> list[Row]:
    """One conversation's unbroken run, plus a second conversation served on the same box.

    The second turn is what makes the pair sliceable at all — a pair with one conversation is not two
    callers wanting a machine — and it is placed *after* the run so it cannot split it. Seven 30 s replies
    is 210 s of ownership: the boundary walk fires at the 5th reply, so the run ends 2 replies past it,
    an overrun rather than a run that stopped at the boundary.

    `unproven=True` writes the rows as a machine with residency off writes them: no residency column set.
    """
    never_asked = {"residency_declined_by": None} if unproven else {}
    holder = [
        _turn(n=i + 1, latency_ms=reply_ms, server_id=server, server_name=name, **never_asked) for i in range(turns)
    ]
    other = _turn(
        n=turns + 1,
        conversation_id="conv-b",
        latency_ms=reply_ms,
        server_id=server,
        server_name=name,
        **never_asked,
    )
    return [*holder, other]


def _refusal(id_: int, *, conversation: str = "conv-c", at: timedelta = timedelta(seconds=100)) -> Row:
    """A caller refused for the same model while the run held the machine: #472's waiting evidence."""
    return _turn(
        n=id_,
        id=id_,
        conversation_id=conversation,
        server_id=None,
        server_name=None,
        status=503,
        # a row that never reached a machine was never the gate's to answer, so it carries no residency
        # answer either way and cannot corroborate that the rule ran on a pair.
        residency_declined_by=None,
        error_class="queue_full",
        latency_ms=0,
        queue_wait_ms=0,
        ts=T0 + at,
    )


def _check(rows: list[Row], knobs: dict) -> object:
    return check_fairness(rows, META, knobs, slice_s=SLICE_S, floor_replies=FLOOR)


def test_a_contended_overrun_on_a_residency_box_is_a_gap():
    """The finding itself, and the control for everything below: rule in force, someone waiting."""
    check = _check([*_pair(), _refusal(9)], {"conv_residency_enabled": True})
    assert check.verdict == GAP, check.summary
    assert check.metrics["pairs_over_while_waited"] == 1
    assert check.metrics["pairs_over_while_waited_out_of_reach"] == 0
    assert check.metrics["out_of_reach_pairs"] == []
    # control for the attribution test below: these rows carry a residency answer, so the ledger itself
    # says the gate was running on this box.
    assert check.metrics["pairs_over_while_waited_unproven"] == 0


def test_the_same_rows_on_a_box_with_residency_off_are_named_and_not_counted():
    """The whole of #749: the identical ledger on a box with no boundary is not a violation.

    `info`, not `match` — the overruns are still there — and the pair is named in the summary, so an
    `info` verdict never reads as "nothing was kept while others waited".
    """
    check = _check([*_pair(server=OFF_BOX, name="off-box"), _refusal(9)], {"conv_residency_enabled": True})
    assert check.verdict == INFO, check.summary
    assert check.metrics["pairs_over_while_waited"] == 0, (
        "a contended overrun on a machine that writes no boundary decision is counted as a rule the "
        "router broke — the gap #749 is about"
    )
    assert check.metrics["pairs_over_while_waited_out_of_reach"] == 1
    assert [p["pair"] for p in check.metrics["out_of_reach_pairs"]] == ["off-box x model-a"]
    assert "off-box x model-a" in check.summary, check.summary
    assert "not in force" in check.summary, check.summary


def test_the_fleet_switch_off_takes_the_gap_from_every_pair():
    """`conv_residency_enabled` false means no machine holds, so no slice ran anywhere in the window."""
    check = _check([*_pair(), _refusal(9)], {"conv_residency_enabled": False})
    assert check.verdict == INFO, check.summary
    assert check.metrics["pairs_over_while_waited"] == 0
    assert check.metrics["pairs_over_while_waited_out_of_reach"] == 1
    assert check.metrics["fleet_residency_enabled"] is False


def test_an_unseen_fleet_switch_does_not_suppress_the_gap():
    """The ordering #528 ruled: what the reader could not see is not read as off.

    Without this, `knobs={}` — a router the guard could not reach for settings — would turn every gap
    into a quiet `info`, and the check would stop finding the thing it exists to find.
    """
    check = _check([*_pair(), _refusal(9)], {})
    assert check.verdict == GAP, check.summary
    assert check.metrics["fleet_residency_enabled"] is None
    assert check.metrics["pairs_over_while_waited"] == 1


def test_a_fleet_with_both_kinds_counts_only_the_pair_the_rule_can_reach():
    """Mixed window: the residency box is the gap, the other is reported beside it, both visible."""
    rows = (
        _pair()
        + _pair(server=OFF_BOX, name="off-box")
        + [_refusal(9), _refusal(10, conversation="conv-d", at=timedelta(seconds=110))]
    )
    check = _check(rows, {"conv_residency_enabled": True})
    assert check.verdict == GAP, check.summary
    assert check.metrics["pairs_over_while_waited"] == 1
    assert check.metrics["pairs_over_while_waited_out_of_reach"] == 1
    assert check.metrics["residency_off_machines_in_window"] == ["off-box"]


def test_the_monopoly_read_still_prints_on_the_non_gap_verdict():
    """#473 item 3 is the instrument for exactly these machines, so it must survive the verdict change.

    A box with residency off writes no hold and no boundary; if the slice verdict stopped reporting it,
    a conversation keeping that box for 7 replies in a row would say nothing at all.
    """
    check = _check([*_pair(server=OFF_BOX, name="off-box"), _refusal(9)], {"conv_residency_enabled": True})
    assert check.verdict == INFO
    assert check.metrics["run_length_histogram"]["5-9"] == 1
    assert check.metrics["worst_single_run"] == {"pair": "off-box x model-a", "turns": 7}
    assert check.metrics["biggest_engine_share"]["pair"] == "off-box x model-a"
    assert any("monopoly evidence" in h for h in check.hints), check.hints


def test_a_pair_that_never_reached_the_floor_is_not_out_of_reach_either():
    """Below the floor the router is not allowed to cut, so no run can be past its slice at all.

    Keeps the residency-off reading from becoming a new way to call ordinary traffic a problem: this pair
    is reported in neither count, on either kind of machine.
    """
    held = _pair(turns=3, reply_ms=20_000, server=OFF_BOX, name="off-box")
    rows = [*held, _refusal(5, at=timedelta(seconds=40))]
    check = _check(rows, {"conv_residency_enabled": True})
    assert check.verdict == MATCH, check.summary
    assert check.metrics["runs_past_slice"] == 0
    assert check.metrics["pairs_over_while_waited"] == 0
    assert check.metrics["pairs_over_while_waited_out_of_reach"] == 0


def test_worst_pairs_say_which_rows_the_rule_could_act_on():
    """`worst_pairs` is the detail a reader follows up from, so each entry carries its own state."""
    rows = (
        _pair()
        + _pair(server=OFF_BOX, name="off-box")
        + [_refusal(9), _refusal(10, conversation="conv-d", at=timedelta(seconds=110))]
    )
    check = _check(rows, {"conv_residency_enabled": True})
    in_force = {p["pair"]: p["rule_in_force"] for p in check.metrics["worst_pairs"]}
    assert in_force["res-box x model-a"] is True
    assert in_force["off-box x model-a"] is False
    consulted = {p["pair"]: p["residency_consulted_rows"] for p in check.metrics["worst_pairs"]}
    assert consulted["res-box x model-a"] == 8
    assert consulted["off-box x model-a"] == 8


def test_a_counted_gap_the_rows_cannot_corroborate_is_still_a_gap_and_says_who_says_so():
    """The checkbox says the rule runs there today; the rows in this window never met it.

    That is exactly `box-anon` on the live 7 d read that prompted #749: residency on *now*, and the
    contended overrun is old enough that it may have been written before the switch. The gap is still
    counted — a build older than #532's columns would otherwise hide a real one, which is the same
    ordering as the unseen-switch test above — but the report attributes it to the checkbox instead of
    letting the number imply the ledger agreed.
    """
    check = _check([*_pair(unproven=True), _refusal(9)], {"conv_residency_enabled": True})
    assert check.verdict == GAP, check.summary
    assert check.metrics["pairs_over_while_waited"] == 1
    assert check.metrics["pairs_over_while_waited_unproven"] == 1
    assert [p["pair"] for p in check.metrics["unproven_pairs"]] == ["res-box x model-a"]
    assert "res-box x model-a" in check.summary, check.summary
    assert "the switch, not the ledger" in check.summary, check.summary
    assert any("unproven_pairs" in h for h in check.hints), check.hints
