"""**SPEC-M1** and **SPEC-C1** — the two thrashes the queue is supposed to prevent.

Design tests (#467). Ruled on 2026-11-25 (#386 comment 14113):

* **SPEC-M1** (ruling 4) — a one-resident-model machine runs **a 2–3 minute slice** of one model,
  drains what that model has queued, loads the next, takes another slice if the queue still holds
  requests, and may yield a slice early after **10 s of quiet**. The swap **rate cap falls out** of
  that shape and is then not needed. Today the machine has the quiet period and the rate cap, and no
  slice: `#98`'s rule is "a different-model request queues until the model being served drains", so
  a model with a continuous stream of requests defines the slice length by *never* draining, and the
  other models wait on it.
* **SPEC-C1** (ruling 3) — "`previous_response_id` is a **hint**" for staying on the machine that
  holds a conversation's prefix, not a hard route; a chain may resume on another machine when the
  pinned one cannot serve it. Today it is a hard constraint: §6.8 and `routing/displacement.py`
  resolve the turn to exactly one machine, and if that machine is unavailable the request is refused
  rather than moved.

Measured against the fake engine in `tests/sim_fleet.py`, which charges itself for both kinds of
thrash — `swap_ms` to change resident model, `cold_chain_ms` to re-prefill a cold prefix — so "the
router cost us X seconds of avoidable engine work" is a number rather than an argument. The direct
comparison the maintainer made (two agents straight to an engine: ~90 % of the time in prefill
thrash) is the control these tests run against.

These run through the real router and the real routing path, because residency and pinning are
routing decisions. `slow`: each test boots a router and one or two engines.
"""
from __future__ import annotations

import asyncio

import pytest

from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

pytestmark = pytest.mark.slow


# --------------------------------------------------------------------------- SPEC-M1
AGENTS = ("m1", "m2", "m3")
TURNS_PER_AGENT = 4
# The #400 brakes, switched off for the slice measurement. They are brakes on *swapping*; leaving them
# in would let a test fail because a brake held and report something about a brake, when the ruling is
# about the slice — the thing that is supposed to make a machine move on from a model *and* keep it
# long enough to be worth loading. `tests/queue_guard` reports the same shape with the brakes on.
SLICE_KNOBS = {
    "model_swap_quiet_period_s": 0.0,
    "model_swap_cooldown_s": 0.0,
    "model_swap_cooldown_window_s": 1.0,
    "model_swap_cooldown_max_swaps": 100,
    "queue_wait_timeout_s": 4.0,   # short enough that a starved agent answers inside one test
    "warm_probe_timeout_s": 2.0,
}


def _one_box_fleet() -> dict:
    """Three agents' worth of demand on one one-slot, single-model box.

    The box charges itself 300 ms to load a model and 60 ms to answer a turn — the ratio that makes
    the ruling matter: at one load per turn, the machine spends ~84 % of its time loading, which is
    the maintainer's direct-to-engine observation ("90 % of the time is spent prefill thrashing").
    """
    return {
        "engines": [EngineSpec(name="onebox", models=AGENTS, turn_ms=60, swap_ms=300)],
        "servers": [ServerSpec(name="onebox", engine="onebox", max_concurrent=1,
                               single_model_mode=True)],
        "keys": [KeySpec(label="agent")],
        "settings": dict(SLICE_KNOBS),
    }


async def _three_agents(fleet) -> tuple[dict[str, list[int]], list]:
    """Each agent works its own model, sequentially, like a real one: turn N+1 waits for turn N."""
    async def _work(short_model: str) -> list[int]:
        codes = []
        for n in range(1, TURNS_PER_AGENT + 1):
            resp = await fleet.chat("agent", short_model, chain=f"agent-{short_model}", turn=n)
            codes.append(resp.status_code)
        return codes

    results = await asyncio.gather(*[_work(m) for m in AGENTS])
    per_agent = dict(zip(AGENTS, results, strict=True))
    rows = await fleet.wait_rows(TURNS_PER_AGENT * len(AGENTS))
    return per_agent, rows


async def test_a_one_model_machine_gives_every_waiting_model_its_turn():
    """SPEC-M1 coverage half: every model with waiting traffic is served — no model starves.

    Green today, and the control for the residence test below: the router does rotate among the
    models, so what it gets wrong is not "which models get served" but "how much it pays for it".
    """
    async with sim_fleet(**_one_box_fleet()) as fleet:
        per_agent, rows = await _three_agents(fleet)
        served = {m: sum(1 for r in rows if r.model_resolved == fleet.model(m) and r.status == 200)
                  for m in AGENTS}
        refused = {m: [c for c in per_agent[m] if c >= 500] for m in AGENTS}
        assert all(served[m] == TURNS_PER_AGENT for m in AGENTS), (
            f"SPEC-M1: agents {AGENTS} each queued {TURNS_PER_AGENT} turns on a one-slot machine that "
            f"can hold one model; 200s per model {served}, refusals {refused}. Design: every model with "
            f"waiting traffic gets a slice, so no agent waits the queue out on a machine that is "
            f"working somebody else's model."
        )


@pytest.mark.xfail(strict=False, reason=(
    "SPEC-M1 residence half (#386 comment 14113, ruling 4): 'run a slice of one model, drain what that "
    "model has queued, load the next'. Measured on a one-slot single-model machine with three agents "
    "each holding a continuous stream of four turns, the machine loads its model once per **turn** — "
    "so a slice is one request long and the box pays its model-load cost on every answer. Counts are "
    "in the failure text; `turns / loads` is the number to watch as this moves."))
async def test_a_model_slice_keeps_its_model_loaded_long_enough_to_be_worth_loading():
    """The ruling's actual content: a slice is a **run** of turns, not one request.

    "Drain what that model has queued" means a load pays for itself: the machine that just loaded
    `m2` should answer the `m2` traffic that is already waiting before it thinks about `m1`. Measured
    here as turns served per model load — with four turns per agent queued and no quiet period, the
    design's floor is that a load services more than one turn; today it services exactly one.
    """
    async with sim_fleet(**_one_box_fleet()) as fleet:
        await _three_agents(fleet)
        engine = fleet.engine("onebox")
        turns, loads, per_load = (engine.agent_turn_count(), engine.load_count(),
                                  engine.turns_per_load())
        assert per_load >= 2.0, (
            f"SPEC-M1: {turns} agent turns on one box needed {loads} model loads — {per_load:.2f} "
            f"turns per load. {engine.avoidable_time_s():.2f}s of the "
            f"{sum(e['cost_s'] for e in engine.timeline):.2f}s this box spent was model loading it did "
            f"not have to pay. Design: a slice serves a **run** of a model's queued turns "
            f"(here {TURNS_PER_AGENT} per agent, all continuously queued) before moving on."
        )


async def test_the_waiting_an_agent_pays_does_not_depend_on_which_model_it_wants():
    """Fairness across models: rotating slices mean the queue cost is shared, not model-dependent.

    A machine that stays resident on one model makes the wait an attribute of the model you asked
    for, which is the shape an agent-facing queue must not have: nothing about choosing `m3` should
    make a request 3× slower than choosing `m1`.

    Green today, and worth its keep: it says the router's *waiting* is fair and pins what is wrong to
    the engine cost the residence test above measures. The distinction is the one the maintainer's
    "it looks like it's working" report turns on — the agents are served, the box is thrashing.
    """
    async with sim_fleet(**_one_box_fleet()) as fleet:
        _, rows = await _three_agents(fleet)
        waited = {m: sum((r.queue_wait_ms or 0) + (r.residency_wait_ms or 0)
                         for r in rows if r.model_resolved == fleet.model(m)) for m in AGENTS}
        busiest, quietest = max(waited.values()), min(waited.values()) or 1
        assert busiest <= 3 * quietest, (
            f"SPEC-M1: waiting per model was {waited} ms — the busiest agent waited "
            f"{busiest / quietest:.1f}× what the quietest did, so which agent pays is decided by "
            f"which model it asked for. Design: bounded slices rotate, so every agent pays roughly "
            f"the same for a shared machine."
        )


# --------------------------------------------------------------------------- SPEC-C1
def _two_box_fleet() -> dict:
    """Two healthy boxes serving the same model, each charging itself for a cold prefix.

    Engines and servers share names so the `served_by` an engine echoes is also the name a test
    takes down.
    """
    return {
        "engines": [EngineSpec(name="a", models=("m1",), turn_ms=40, cold_chain_ms=200),
                    EngineSpec(name="b", models=("m1",), turn_ms=40, cold_chain_ms=200)],
        "servers": [ServerSpec(name="a", engine="a"), ServerSpec(name="b", engine="b")],
        "keys": [KeySpec(label="agent")],
        "settings": {"queue_wait_timeout_s": 5.0},
    }


async def test_a_chain_returns_to_the_machine_that_holds_its_prefix():
    """The half of SPEC-C1 that is built, and the half that must not regress: while the chain's
    machine is up, the follow-up turn goes back to it, because that is where the prefix is warm.

    Green today, and here for the same reason as the fairness test above: the ruling is "hint", not
    "ignore it", so a change that drops the pin would be caught by this corpus and not only by a
    thrash number nobody reads.
    """
    async with sim_fleet(**_two_box_fleet()) as fleet:
        first = await fleet.response("agent", "m1", chain="chain-hint", turn=1)
        assert first.status_code == 200, first.text
        home = first.json()["served_by"]
        second = await fleet.response("agent", "m1", chain="chain-hint", turn=2,
                                      previous_response_id=first.json()["id"])
        assert second.status_code == 200, second.text
        assert second.json()["served_by"] == home, (
            f"turn 2 left the machine turn 1 ran on ({home} → {second.json()['served_by']}) while it "
            f"was healthy: the pin stopped holding. SPEC-C1 keeps the pin, only not as a hard route"
        )


@pytest.mark.xfail(strict=False, reason=(
    "SPEC-C1 (#386 comment 14113, ruling 3): `previous_response_id` is a hint, so a chain continues "
    "somewhere else when the machine it was built on cannot serve it. Today it is a hard route (§6.8): "
    "the turn resolves to exactly one machine, and with that box gone the follow-up is refused. "
    "Measured 502 on a fleet of two, one of which was idle and able to serve the turn. Status and "
    "error code are in the failure text."))
async def test_a_chain_moves_to_another_machine_when_its_prefix_holder_is_gone():
    """The hint half: a dead prefix holder must not be a dead conversation.

    This is the ruling's practical consequence for an agent — the case that decides whether a long
    chain survives a box going out for maintenance. A moved chain costs one cold re-prefill on the
    new machine; a refused chain costs the conversation.
    """
    async with sim_fleet(**_two_box_fleet()) as fleet:
        first = await fleet.response("agent", "m1", chain="chain-down", turn=1)
        assert first.status_code == 200, first.text
        home, rid = first.json()["served_by"], first.json()["id"]
        await fleet.bring_down(home)
        # The chain record is written as the response completes, and the box has to be noticed as
        # gone; a moment here is the gap a real agent's own thinking would cover. Without it the
        # follow-up can read as an unknown id (400) rather than as the design question.
        await asyncio.sleep(1.0)

        follow = await fleet.response("agent", "m1", chain="chain-down", turn=2,
                                      previous_response_id=rid)
        error = (follow.json().get("error") or {}) if follow.content else {}
        assert follow.status_code == 200, (
            f"SPEC-C1: the machine holding the chain ({home}) is down and the follow-up turn got "
            f"{follow.status_code} {error.get('code') or error.get('type')}. The other box in the "
            f"fleet was idle and hosts the same model. Design: the pin is a hint — pay the cold "
            f"re-prefill elsewhere and answer, rather than refuse a conversation because one box left."
        )
        assert follow.json()["served_by"] != home
