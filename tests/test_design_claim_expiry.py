"""**SPEC-H1** — a residency claim expires, and the freed pair goes to the conversation waiting for it (#624).

Design test: the ruling is the specification, and a red test here means the router does not do what was
asked, not that a test got stale.

Ruled by the maintainer on 2026-12-13 (#624 comment 22882, **Option A**), read against #571's ruling of
2026-12-04:

    When the slice bound fires **and** the run has reached the reply floor
    (`conv_residency_min_replies`, per #664), the resident's claim is deregistered: its next arrival
    competes like any other, and the freed (machine, model) pair goes to the conversation that has
    waited longest for it. … The expiry only fires when someone is genuinely waiting.

Why an event had to be invented for this. #624 read a residency box for 24 h and found that the event the
ruling described did not exist: the boundary verdict landed on whichever stranger happened to ask
(`window-elapsed`), while the owner's own next turn was answered "nothing owed" by the continuation branch
and simply took the pair again — 99 replies over 847 s read as 98 "nothing owed" plus one boundary verdict,
and 52 over 1,544 s read as 51 plus one. "*No code path currently produces a moment where the pair is free
and somebody is entitled to it*" was the ticket's finding, and Option A is the path that produces it. Two
things are needed to do that, and both are here: the claim is **cleared** at the boundary when somebody
waits (`routing/residency.py`), and the arrival whose claim just expired **does not step past the line** for
a free slot (`proxy/router.py` → `acquire_slot(must_queue=True)`). They are proved apart because each fails
differently: with the grab left in place the served order becomes `A A A A B` and the first two tests below
fall (the second's own assertion names it), while with the answer given and the claim left standing the
order still looks right — `must_queue` is what moves the pair — and what breaks instead is #624's
sub-question, the next run on the pair inheriting a window it never ran, which is caught by
`tests/test_residency_enforcement.py::test_a_finished_run_does_not_re_take_a_pair_somebody_is_waiting_for`.

Three readings, in the order a reader should take them:

1. The lever, measured at the scheduler where the shape is exact rather than timed: a free slot, a waiter
   standing on a residency hold for the same machine, and a same-rung arrival that has just lost its claim.
   `ServerScheduler.try_acquire` compares **ranks**, not arrivals — `_outranked_by_stand`'s own docstring
   calls a same-rung rival "fair competition" — so that arrival takes the slot today. `must_queue` is what
   makes the ruling's "the conversation that has waited longest" true inside a rung, and it changes nothing
   about the ladder above the rung: SPEC-P1 and the capability gates stay where they are, which is what
   #624 lists as *not* up for review.
2. The hand-over end to end on a booted engine: the owner's run ends at the boundary #664 rules, a
   conversation is standing for the pair, and the owner's next turn **waits** — recorded on its own row as
   `claim-expired`, with its wait in `queue_wait_ms` and not `residency_wait_ms`.
3. The control the ruling insists on: with nobody waiting, an uncontested run keeps its pair and nothing in
   its rows moves. The ruling did not shorten a single run; ¶3 gates the expiry on a real waiter for exactly
   that reason, and #664's reversal of `pair-contended` stays the only way a queue could end a run early —
   which this build does not do.

The second and third are timed on a scaled clock, in the manner of `tests/test_design_inflight.py`: the
shipped window is 60 s and a turn is tens of seconds, so the rig scales both and asserts the shape of the
schedule rather than the wall clock.
"""
from __future__ import annotations

import asyncio
import time
import uuid

import pytest

from buncha_ai.routing.residency import HOLD_DECLINED_CLAIM_EXPIRED
from buncha_ai.routing.scheduler import ResidencyStand, scheduler_registry
from sim_fleet import (
    EngineSpec,
    KeySpec,
    ServerSpec,
    admin_id,
    bare_server,
    drop_waiters,
    park_waiter,
    sim_fleet,
    wait_scheduler,
)

pytestmark = pytest.mark.slow

# The ratio is the rig. A turn is long enough that the window runs out well before the reply floor is met,
# so the floor — not the clock — is what ends the run, which is the only moment an expiry can happen
# (replies are counted as they complete). It is also long enough that the ~20 ms it takes the rig to park a
# waiter is a small fraction of the turn the waiter has to be parked inside, which is premise 1 below.
TURN_MS = 900
WINDOW_S = 1.0
GRACE_S = 2.0
CAP_S = 30.0
MIN_REPLIES = 3

_KNOBS = {
    "conv_residency_enabled": True,
    # The char floor exists because a short prefix is cheap to rebuild. This rig is measuring who gets the
    # machine, so it is taken out of the way rather than negotiated with; the run still has to *earn* its
    # way past the window with `conv_residency_min_replies` replies.
    "conv_residency_floor_chars": 0,
    "conv_residency_window_s": WINDOW_S,
    "conv_residency_grace_s": GRACE_S,
    "conv_residency_min_replies": MIN_REPLIES,
    "conv_residency_hold_cap_s": CAP_S,
    # Far away: the wait under test is the boundary and the queue, and a borrower ceiling near them would
    # make `borrower-cap-spent` the author of a release this file is attributing to the claim's expiry.
    "conv_residency_borrower_cap_s": 60.0,
    "queue_wait_timeout_s": 30.0,
    "warm_probe_timeout_s": 2.0,
}


def _rig() -> dict:
    return {
        "engines": [EngineSpec(name="expiry", models=("m1",), turn_ms=TURN_MS)],
        "servers": [ServerSpec(name="expiry", engine="expiry", max_concurrent=1,
                               residency_enabled=True)],
        "keys": [KeySpec(label="caller")],
        "settings": _KNOBS,
    }


def _uid() -> str:
    return uuid.uuid4().hex[:6]


async def _turn(fleet, chain: str, turn: int) -> int:
    return (await fleet.chat("caller", "m1", chain=chain, turn=turn, history=True)).status_code


async def _turn_in_flight(fleet, engine, chain: str, n: int, deadline_s: float = 8.0) -> dict:
    """Block until the chain's `n`th turn has reached the engine and is still generating."""
    deadline = asyncio.get_running_loop().time() + deadline_s
    while True:
        entries = [e for e in engine.timeline if e["chain"] == chain]
        if len(entries) >= n and entries[n - 1]["end"] is None:
            return entries[n - 1]
        if asyncio.get_running_loop().time() >= deadline:
            pytest.fail(f"the engine never had turn {n} of chain {chain!r} in flight: {entries}")
        await asyncio.sleep(0.005)


async def _standing_for(fleet, resid: int, model: str, *, want: int = 1,
                        deadline_s: float = 8.0) -> None:
    """Block until `want` waiter(s) are parked on this machine for `model` on a residency hold.

    The rig's second premise, read from the queue rather than assumed: #473 item 1 parks a held caller in
    the queue **before** it pays its hold, which is what makes it one of `pair_waiters` and therefore what
    the expiry is allowed to fire on. A test that skipped this would be asserting a hand-over that a
    stranger queued dry would have produced anyway.
    """
    sched = scheduler_registry.peek(resid)
    assert sched is not None, "the rig's residency box has no scheduler"
    deadline = asyncio.get_running_loop().time() + deadline_s
    while True:
        held = [e for e in sched.wait_queue.waiting(resid)
                if e.model == model and e.stand is not None and not e.stand.open]
        if len(held) >= want:
            return
        if asyncio.get_running_loop().time() >= deadline:
            pytest.fail(f"no waiter stood on a residency hold for the pair: "
                        f"{[(e.model, e.stand is not None) for e in sched.wait_queue.waiting(resid)]}")
        await asyncio.sleep(0.005)


async def test_a_caller_that_lost_its_claim_does_not_step_past_the_line() -> None:
    """The lever, measured where the shape is exact: a free slot, a standing waiter, a same-rung arrival.

    Untimed on purpose, and `tests/test_design_residency_award_release.py` is the method it copies: the
    machine is held idle by SPEC-F2's stand, which is the state in which a free slot exists beside somebody
    waiting. `must_queue` is the only thing between that slot and the conversation that lost its claim.

    The stand's own figure is kept **inside** SPEC-F2's price bound (`_stand_head` will not hold a machine's
    turn for longer than one served turn, and an unmeasured box prices that at
    `conv_residency_grace_s`), because a stand the dispatcher refuses to hold for is a stand nothing is
    waiting on: the assertion would then pass for the wrong reason, with the slot free and unheld.
    """
    uid = _uid()
    admin = await admin_id()
    now = time.monotonic()

    box = await bare_server(admin, f"h1-expiry-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(box)
    assert sched.try_acquire("m"), "the box has to be busy while its resident's run is"

    stand = ResidencyStand(server_id=box.id, arrived_at=now, until=now + 5.0,
                           cap_at=now + 5.0, reask_at=now + 0.25, wake=asyncio.Event())
    standing = await park_waiter(box, user_id=admin, rank=2, model="m",
                                 allowed=frozenset({box.id}), tag="standing", stand=stand,
                                 conv_id="b")
    await wait_scheduler(box.id, lambda s: s.queued == 1, message="waiter standing for the pair")

    sched.release("m")  # the run ends: the box is free, and it is held for the standing waiter
    await asyncio.sleep(0.05)
    assert sched.active == 0 and not standing.outcome_settled(), (
        "the rig's premise: SPEC-F2's stand keeps this machine's freed slot from going to anybody else "
        "while the hold is owed, which is the moment the expired holder used to walk into")

    try:
        former = await park_waiter(box, user_id=admin, rank=2, model="m",
                                   allowed=frozenset({box.id}), tag="former-resident",
                                   conv_id="a", must_queue=True)
        await wait_scheduler(box.id, lambda s: s.queued == 2, message="expired holder queued")
        await asyncio.sleep(0.05)
        assert not former.outcome_settled(), (
            "#624: the conversation whose claim expired took a free slot out of order. `try_acquire` "
            "compares ranks, not arrivals, so nothing else stops a same-rung arrival here")
        assert sched.active == 0, "the slot the ruling is holding for the standing waiter was occupied"

        # What the caller's own hold-await does when its re-ask finds nobody resident (#473 item 1): open
        # the stand, name the instant, re-run the dispatcher. That is the hand-over, and it is the standing
        # waiter that gets the machine — the pair went to the conversation that waited longest.
        stand.open = True
        stand.opened_at = time.monotonic()
        sched.redispatch()
        assert await standing.result(timeout=2.0) == "granted", (
            "the standing waiter was not granted when its hold ended: the queue had it ahead of the "
            "expired holder, which is the ruling's whole point")
        assert not former.outcome_settled(), (
            "the expired holder was served out of turn: it arrived at the machine after the conversation "
            "it was standing behind, and inside a rung that is what decides")
        await standing.release()
        assert await former.result(timeout=2.0) == "granted", (
            "the expired holder was never served: 'competes like any other' is a place in the line, not "
            "a refusal")
        await former.release()
    finally:
        await drop_waiters(standing)

    # The control, on a second box: without the flag the same arrival takes the slot the stand is holding.
    # This is the proof that the flag — and not the stand, the ladder, or the box's own state — is what
    # #624 changes, and it is the half that keeps the first box's assertion honest: a queue that already
    # refused a same-rung arrival would make `must_queue` look like it did something it did not do.
    control = await bare_server(admin, f"h1-control-{uid}", max_concurrent=1)
    sched2 = scheduler_registry.get(control)
    assert sched2.try_acquire("m")
    control_now = time.monotonic()
    stand2 = ResidencyStand(server_id=control.id, arrived_at=control_now, until=control_now + 5.0,
                            cap_at=control_now + 5.0, reask_at=control_now + 0.25,
                            wake=asyncio.Event())
    holder = await park_waiter(control, user_id=admin, rank=2, model="m",
                               allowed=frozenset({control.id}), tag="standing-2", stand=stand2,
                               conv_id="b")
    await wait_scheduler(control.id, lambda s: s.queued == 1, message="control waiter standing")
    sched2.release("m")
    await asyncio.sleep(0.05)
    assert not holder.outcome_settled(), (
        "the control's premise: the standing waiter is held, so the slot below is genuinely unclaimed")
    try:
        plain = await park_waiter(control, user_id=admin, rank=2, model="m",
                                  allowed=frozenset({control.id}), tag="same-rung-arrival",
                                  conv_id="a")
        assert await plain.result(timeout=2.0) == "granted", (
            "the control broke: an ordinary same-rung arrival no longer takes a slot the stand is holding, "
            "so the first box's assertion would pass for the wrong reason")
        await plain.release()
    finally:
        await drop_waiters(holder)


async def test_a_finished_run_gives_the_machine_to_the_conversation_standing_for_it() -> None:
    """Option A's event, on the shipped path: the run ends, the pair moves, and the row says so.

    The timing the rig arranges, in the order the events are observed rather than in wall-clock terms:

    * A takes two turns, then a third. The window (`WINDOW_S`) runs out inside the second, so the third
      turn is generating against a spent clock and an unmet reply floor — and a floor-held run owes a
      stranger a **hold**, which is what makes B a standing waiter rather than a dry queue entry.
    * B arrives while A's third turn is generating, and is parked on that hold. Its arrival is also what
      makes the expiry admissible: ¶3 gates it on somebody genuinely waiting.
    * A's third turn completes. That reply is the floor, so the machine is now free, the run is over, and
      A's fourth turn is issued the instant its third lands, as an agent loop does (#446: 88 of 88 gaps
      under 2 s, median about zero).

    Under the ruled rule the fourth turn is a **queued** arrival: `claim-expired` on its row, its wait in
    `queue_wait_ms`, and B served before it. Before #624 it was waved through by the continuation branch,
    took the free slot — `try_acquire` compares ranks, and B is on the same rung — and B paid a further
    turn of a run that had already ended.
    """
    async with sim_fleet(**_rig()) as fleet:
        engine = fleet.engine("expiry")
        resid = fleet.server_ids["expiry"]
        model = fleet.model("m1")

        for n in (1, 2):
            assert await _turn(fleet, "a", n) == 200, f"turn {n} was refused"

        third = asyncio.create_task(_turn(fleet, "a", 3))
        third_entry = await _turn_in_flight(fleet, engine, "a", 3)
        b_task = asyncio.create_task(_turn(fleet, "b", 1))
        await _standing_for(fleet, resid, model)
        assert third_entry["end"] is None, (
            "the rig's premise: B has to ask about a pair whose run is still inside its reply floor, or "
            "B is told to go and queue and there is no standing conversation to hand the pair to")

        assert await third == 200, "A's third turn is legitimate traffic and has to be served"
        fourth = await _turn(fleet, "a", 4)
        assert fourth == 200 and await b_task == 200, (
            "every turn here is legitimate traffic: the ruling moves the order of service, it does not "
            "refuse anybody")

        rows = await fleet.wait_rows(5)
        order = fleet.service_order(rows)
        a_conv = order[0][1]
        seq = ["A" if conv == a_conv else "B" for _start, conv, _model in order]
        assert seq == ["A", "A", "A", "B", "A"], (
            f"served order was {seq}, and Option A rules A A A B A. B asked while A's third turn was "
            f"generating and has stood for the pair ever since; A's run ended at that turn's completion "
            f"(window {WINDOW_S} s, floor {MIN_REPLIES} replies), so A's fourth turn competes for the "
            "machine instead of re-arming the claim — the fourth A is what #624 measured as "
            "'nothing owed'.")

        a_rows = [r for r in rows if str(r.conversation_id) == a_conv]
        b_rows = [r for r in rows if str(r.conversation_id) != a_conv]
        assert len(a_rows) == 4 and len(b_rows) == 1
        boundary_row = sorted(a_rows, key=lambda r: int(r.id or 0))[-1]
        assert boundary_row.residency_declined_by == HOLD_DECLINED_CLAIM_EXPIRED, (
            f"the turn at the boundary read {boundary_row.residency_declined_by!r}: the answer #624 "
            "measured 98 of was the silent 'nothing owed', and a row that still reads that way is the "
            "expiry not firing.")
        assert (boundary_row.residency_pair_waiters or 0) >= 1, (
            "the expiry fired on a row that recorded nobody waiting — ¶3 of the ruling gates it on a "
            "conversation genuinely standing for the pair, so the row has to show that conversation")
        assert (boundary_row.queue_wait_ms or 0) > 0, (
            f"the expired holder waited {boundary_row.queue_wait_ms} ms in the queue: with a free machine "
            "and a standing waiter this arrival either queued or stepped past the line, and only the "
            "first is the ruling.")
        assert boundary_row.residency_wait_ms == 0, (
            f"the expired holder paid {boundary_row.residency_wait_ms} ms of residency hold: its own run "
            "was over, so it has nothing left to defend and #439's two windows stay two windows.")
        assert (b_rows[0].residency_wait_ms or 0) > 0, (
            "B paid no hold, so it was never standing for the pair and the order assertion above is "
            "measuring a race rather than the hand-over")

        # What this rig does *not* claim to see: whether the expired claim was cleared or left standing
        # behind the answer. B's dispatch replaces the pair's resident either way, so the record reads the
        # same, and the distinction #624's sub-question turns on — *"does it re-enter as a fresh claim, or
        # inherit what it had?"* — is pinned where it is observable instead:
        # `tests/test_residency_enforcement.py::test_a_finished_run_does_not_re_take_a_pair_somebody_is_waiting_for`
        # reads the pair after the expiry (no resident) and the first stranger's hold after the next
        # dispatch (a whole fresh window, which an inherited `owner_since` would have spent).


async def test_an_uncontested_run_keeps_its_pair_and_its_whole_window() -> None:
    """The control ¶3 requires: no waiter, no expiry, and nothing in the rows moves.

    #624's ruling is explicit that the mid-run cost is accepted only where somebody is genuinely waiting,
    and #664 is explicit that a run ends at the window **and** the floor *regardless of waiters* — so an
    uncontested run past its boundary that gave its pair up would be the reversal #664 ruled out
    (`pair-contended`), not the event Option A asked for. Five gapless turns against a 1 s window is the
    shape: under the rule every one of them is served without waiting and no row names the expiry.
    """
    async with sim_fleet(**_rig()) as fleet:
        codes = [await _turn(fleet, "a", n) for n in range(1, 6)]
        assert codes == [200] * 5, f"an uncontested run was refused part-way: {codes}"

        rows = await fleet.wait_rows(5)
        named = [r for r in rows if r.residency_declined_by == HOLD_DECLINED_CLAIM_EXPIRED]
        assert named == [], (
            f"{len(named)} row(s) of an uncontested run name the expiry: with nobody standing for the pair "
            "there is nothing to hand it to, and an erasure here would end a warm claim to nobody's gain")
        for row in rows:
            assert not row.residency_wait_ms, (
                f"turn {row.id} paid {row.residency_wait_ms} ms of hold on a box nothing else wanted: "
                "a conversation continuing its own pair is the answer residency exists to give")
            assert not row.queue_wait_ms, (
                f"turn {row.id} waited {row.queue_wait_ms} ms in a queue with one conversation in it")
