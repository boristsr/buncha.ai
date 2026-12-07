"""**SPEC-Q4** — a message in flight is never cut off.

Design tests (#509): the ruling is the specification, and a red test here means the router does not
do what was asked, not that a test got stale.

Ruled in `docs/routing-principles.md`:

    Once an engine is generating, nothing in the router interrupts it: a machine is yielded at a
    boundary — before a slot is taken, or between turns.

**Decides:** a slice, a swap or a residency window may end a conversation's *run*, never its current
*turn*; a bound shorter than one turn means "one message, whatever it costs". — #441

The witnesses (`tests/test_residency_enforcement.py`) drive the residency planner with a synthetic
`now` and assert the hold's verdict — `wait_ms`, `declined_by`. What they cannot do is run a turn
that is *longer than the slice it lives inside*, because the planner has no turn: the sentence the
in-flight branch in `hold_before_dispatch` (#446) actually answers to — "the turn already in flight
still runs to its end" — needs an engine with a duration that could be cut, plus an arrival that
shows up after the window has passed to see whether the machine is yielded at that turn's boundary
or defended a run that is already spent.

So this rig is the pathological ratio on purpose: a residency window **shorter than one turn**.
Shipped, the window is 60 s and a turn is tens of seconds, so live traffic never sees this shape;
scaled down here it makes the only possible reading of the rule unavoidable — a window that can
never land between turns can only mean "stop taking turns after this one". Two things are then
measured on the fleet's own records, not on the router's claim about itself: the turn the clock
overtook is answered in full on the *engine's* clock, and the conversation that arrived during it is
told to go and queue (#446) and is served at the boundary, ahead of the owner's next turn.
"""
from __future__ import annotations

import asyncio

import pytest

from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

pytestmark = pytest.mark.slow

# The ratio is the whole test. `tests/test_docs_currency.py` pins the shipped numbers; scaling them
# like this rig's siblings do is legitimate, because the assertion is about the shape of the
# schedule rather than the wall clock.
TURN_MS = 600
WINDOW_S = 0.25

KNOBS = {
    "conv_residency_enabled": True,
    # The floor exists because a re-prefill below it is cheap. This rig is measuring who gets the
    # machine, so the floor is taken out of the way rather than gamed — and the run *earns* its
    # reply floor by turns instead of having the char floor wave it through.
    "conv_residency_floor_chars": 0,
    "conv_residency_grace_s": 0.05,
    "conv_residency_window_s": WINDOW_S,
    # The shipped default, named so the rig states itself: the owner must have taken its floor
    # before the boundary is allowed to bind, or a red run here could be read as "the floor was
    # jumped", which is #480's separate rule.
    "conv_residency_slice_floor_replies": 3,
    # Deliberately far away from the window. The wait under test is the scheduler's queue behind a
    # turn; a cap near it would make the hold's own ceiling and the queue indistinguishable, which
    # is exactly the confusion #446 had to unpick from live rows.
    "conv_residency_hold_cap_s": 10.0,
    "queue_wait_timeout_s": 10.0,
    "warm_probe_timeout_s": 2.0,
}


def _fleet() -> dict:
    return {
        "engines": [EngineSpec(name="inflight", models=("m1",), turn_ms=TURN_MS)],
        "servers": [ServerSpec(name="inflight", engine="inflight", max_concurrent=1,
                               residency_enabled=True)],
        "keys": [KeySpec(label="caller")],
        "settings": KNOBS,
    }


async def _turn(fleet, chain: str, turn: int) -> int:
    resp = await fleet.chat("caller", "m1", chain=chain, turn=turn, history=True)
    return resp.status_code


async def _wait_for_engine_turn(engine, chain: str, n: int, deadline_s: float = 5.0) -> dict:
    """Block until the chain's `n`th turn has reached the engine and is still generating.

    Polling the engine's own timeline instead of sleeping a guessed fraction of a turn: the premise
    of this test is "the arrival came while the engine was generating", so the test has to know that
    it did, and a blind sleep would make a slower CI box silently change what is being measured.
    """
    deadline = asyncio.get_running_loop().time() + deadline_s
    while True:
        entries = [e for e in engine.timeline if e["chain"] == chain]
        if len(entries) >= n and entries[n - 1]["end"] is None:
            return entries[n - 1]
        if asyncio.get_running_loop().time() >= deadline:
            pytest.fail(f"the engine never had turn {n} of chain {chain!r} in flight: {entries}")
        await asyncio.sleep(0.005)


async def test_a_turn_longer_than_the_residency_window_runs_out_and_the_machine_yields_after_it():
    """SPEC-Q4: the window ends the run, never the turn — and the yield lands at the turn's boundary.

    The shape a real agent loop produces (#446 measured 88 of 88 inter-turn gaps under 2 s, median
    near zero): the owner dispatches its next turn at the instant its last one completes, so an
    arrival that came mid-turn either goes into the queue behind that turn *now*, or it waits behind
    a gap that does not exist. The residency window is the only thing standing between those two
    outcomes, and this rig lets the window pass while the owner is still generating.
    """
    async with sim_fleet(**_fleet()) as fleet:
        engine = fleet.engine("inflight")

        # The owner takes its reply floor first, one turn at a time as a client sends them.
        for n in range(1, 4):
            assert await _turn(fleet, "a", n) == 200, f"floor turn {n} was refused"

        # Turns 4..6 back to back, no gap: the run is long past its 250 ms window from the moment
        # turn 4 starts, and each turn is longer than the window could ever fit.
        owner = asyncio.create_task(_sequential(fleet, "a", (4, 5, 6)))
        inflight = await _wait_for_engine_turn(engine, "a", 4)

        # B arrives while A's turn 4 is generating.
        b_code = await _turn(fleet, "b", 1)
        codes = await owner
        assert codes == [200, 200, 200] and b_code == 200, (
            "every turn of this rig has to be answered: A's continuous run and the conversation "
            "that arrived during it are both legitimate traffic")

        # 1. Nothing cut the turn the clock overtook. The engine's own entry is the fact; the
        #    router's latency column is only what the router believes.
        a_entries = [e for e in engine.timeline if e["chain"] == "a"]
        assert len(a_entries) == 6, f"A's six turns did not all reach the engine: {a_entries}"
        fourth = a_entries[3]
        assert fourth is inflight and fourth["end"] is not None, (
            "SPEC-Q4: A's fourth turn — the one already generating when its slice ran out — has no "
            "end: it was cut off rather than run out. The ruling is that a window ends a run, never "
            "the message inside it (#441).")
        spent = fourth["end"] - fourth["asked_at"]
        assert spent >= TURN_MS / 1000.0 * 0.9, (
            f"SPEC-Q4: A's fourth turn cost {spent:.3f} s on the engine's clock for a "
            f"{TURN_MS / 1000.0:.3f} s turn: the router interrupted a turn in flight. The window is "
            f"{WINDOW_S} s and a turn is {TURN_MS / 1000.0} s, which is the ratio the ruling says "
            "means 'one message, whatever it costs'.")

        # 2. The mid-turn arrival queued *where the ruling says*: behind the turn in flight, in the
        #    scheduler's line. Being held at the residency door for a window that has already passed
        #    is the #441/#446 failure the in-flight branch exists to remove — defending a run that
        #    is spent is worse than defending none.
        rows = await fleet.wait_rows(7)
        served = sorted((r for r in rows if r.status < 400),
                        key=lambda r: r.ts.timestamp() - (r.latency_ms or 0) / 1000.0)
        assert len(served) == 7, f"not every turn was served: {len(served)} rows of 7"
        b_row = next(r for r in served if r.conversation_id != served[0].conversation_id)
        assert b_row.residency_wait_ms is not None and b_row.residency_wait_ms < 200, (
            f"SPEC-Q4: B paid {b_row.residency_wait_ms} ms held at the residency door while A's run "
            f"was past its {WINDOW_S} s window — the hold is what #446 corrected to 'go and queue'.")
        assert b_row.queue_wait_ms is not None and b_row.queue_wait_ms > 100, (
            f"SPEC-Q4: B waited {b_row.queue_wait_ms} ms in the scheduler queue; the ruling puts it "
            "behind the turn in flight, so its wait belongs in this column. Zero here means B walked "
            "past a generating engine, which is the other half of 'never cut off'.")

        # 3. The machine was yielded *at the boundary*: B, which asked while A was generating, is
        #    served before A's turn 5. This is the #446 live-fleet failure — the waiter that could
        #    never catch a gap between turns, because an agent loop does not leave one.
        seq = ["A" if r.conversation_id == served[0].conversation_id else "B" for r in served]
        assert seq[:5] == ["A", "A", "A", "A", "B"], (
            f"SPEC-Q4: served order was {seq}; the ruling is A A A A B — B asked while A's fourth "
            "turn was still generating, A's run was past its window, and A's fifth turn (issued the "
            "instant its fourth landed, as agent loops do) must not spend the machine B was waiting "
            "for. A gap the client never created is what bought A's extra turn.")


async def _sequential(fleet, chain: str, turns: tuple[int, ...]) -> list[int]:
    """One conversation's turns, dispatched back to back with no client-side gap between them.

    Deliberately not `asyncio.gather`: sequential per conversation is what makes the demand
    continuous, and a gap here would hand the machine to B through a door the test opened.
    """
    return [await _turn(fleet, chain, n) for n in turns]
