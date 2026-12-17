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
  pinned one cannot serve it. §6.8 and `routing/displacement.py` used to resolve the turn to exactly
  one machine, and with that machine unavailable the request was refused rather than moved. #355 built
  the forced half of that ruling: a holder that **cannot serve the turn at all** — offline or switched
  off, its owner's account parked, or the chain's model blocked there by #99 — releases the turn to the
  ordinary routing path, and only when the request body carries the conversation. What is still not
  built is the priced half: moving a chain off a holder that is up but busy needs #414's measured
  hand-over price before the router is allowed to prefer it over queueing.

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
import collections
import itertools

import pytest

from buncha_ai.models import EngineType
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

pytestmark = pytest.mark.slow


# --------------------------------------------------------------------------- SPEC-M1
AGENTS = ("m1", "m2", "m3")
TURNS_PER_AGENT = 4
# The #400 brakes, switched off for the two controls below. They are brakes on *swapping*: leaving them in
# would let a coverage or fairness failure report the brake instead of what it measures, and both of those
# claims are about the router's rotation, which the brakes do not change.
SLICE_KNOBS = {
    "model_lease_s": 0.0,                # no lease: these rigs measure rotation, not residence
    "model_lease_idle_release_s": 0.0,
    "model_swap_cooldown_s": 0.0,
    "model_swap_cooldown_window_s": 1.0,
    "model_swap_cooldown_max_swaps": 100,
    "queue_wait_timeout_s": 4.0,   # short enough that a starved agent answers inside one test
    "warm_probe_timeout_s": 2.0,
}
# The same box with the ruled lease on. After #478 this is not "the brakes left in": the lease **is**
# SPEC-M1's slice — the thing that makes a machine keep a model long enough to be worth loading, and then
# move on. The scaled pair is the same 1/100 the lease rigs use (180 s → 1.8 s, 60 s → 0.6 s), and #333's
# cooldown and the rate cap stay off, because those are brakes and the residence claim is not about them.
# `queue_wait_timeout_s` is raised because a bounded lease is a wait, not a refusal (#400): with three
# models rotating on one slot the last one in the rotation waits about two leases, and a test that starves
# an agent would be measuring its own ceiling instead of the slice.
SLICE_LEASE_KNOBS = {
    **SLICE_KNOBS,
    "model_lease_s": 1.8,
    "model_lease_idle_release_s": 0.6,
    "queue_wait_timeout_s": 12.0,
}


def _one_box_fleet(*, lease: bool = False) -> dict:
    """Three agents' worth of demand on one one-slot, single-model box.

    The box charges itself 300 ms to load a model and 60 ms to answer a turn — the ratio that makes
    the ruling matter: at one load per turn, the machine spends ~84 % of its time loading, which is
    the maintainer's direct-to-engine observation ("90 % of the time is spent prefill thrashing").
    `lease=True` runs the same box under the ruled lease, which is the shape SPEC-M1's residence half
    is written against.
    """
    return {
        "engines": [EngineSpec(name="onebox", models=AGENTS, turn_ms=60, swap_ms=300)],
        "servers": [ServerSpec(name="onebox", engine="onebox", max_concurrent=1,
                               single_model_mode=True, engine_type=EngineType.omlx.value)],
        "keys": [KeySpec(label="agent")],
        "settings": dict(SLICE_LEASE_KNOBS if lease else SLICE_KNOBS),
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


async def test_a_model_slice_keeps_its_model_loaded_long_enough_to_be_worth_loading():
    """SPEC-M1's residence half (#478): a slice is a **run** of turns, not one request.

    "Drain what that model has queued" means a load pays for itself: the machine that just loaded `m2`
    answers the `m2` traffic that is already waiting before it thinks about `m1`. The mechanism that makes
    that happen is the model lease (#478), so this rig runs **with** it — the lease is not one of the
    #400/#333 brakes the other rigs switch off, it is the residence the ruling asks for. Measured as turns
    served per model load, with the box's own load-to-answer ratio (300 ms to load, 60 ms to answer) making
    a one-turn slice a third of a second wasted per answer, and every agent's turns answered: a slice that
    made an agent starve would be the same failure in the other direction.
    """
    async with sim_fleet(**_one_box_fleet(lease=True)) as fleet:
        per_agent, _rows = await _three_agents(fleet)
        engine = fleet.engine("onebox")
        turns, loads, per_load = (engine.agent_turn_count(), engine.load_count(),
                                  engine.turns_per_load())
        served = {m: sum(1 for c in codes if c == 200) for m, codes in per_agent.items()}
        refused = {m: [c for c in codes if c >= 500] for m, codes in per_agent.items()}
        assert per_load >= 2.0, (
            f"SPEC-M1: {turns} agent turns on one box needed {loads} model loads — {per_load:.2f} "
            f"turns per load. {engine.avoidable_time_s():.2f}s of the "
            f"{sum(e['cost_s'] for e in engine.timeline):.2f}s this box spent was model loading it did "
            f"not have to pay. Design: a slice serves a **run** of a model's queued turns "
            f"(here {TURNS_PER_AGENT} per agent) before moving on."
        )
        assert all(served[m] == TURNS_PER_AGENT for m in AGENTS), (
            f"SPEC-M1: {per_load:.2f} turns per load, but the slices were not all served — 200s per "
            f"agent {served}, refusals {refused}. A lease that a model cannot get its turns through is a "
            f"refusal machine, which #400 ruled it must never become."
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


# --------------------------------------------------------------------------- SPEC-M1 / SPEC-M4: the lease
# The maintainer's ruling of 2026-11-26 (#478), quoted in `docs/routing-principles.md` (`SPEC-M1`):
#
#     "When a model is loaded, it is loaded for X minutes. IF no requests come in for that model in Y
#     seconds, it can be yielded early. A starting value could be 3 minutes, and 60 seconds grace period."
#
# X = 180 s and Y = 60 s, both scaled for the corpus; the scale and why it is 1/100 are given below.
# What is being asserted is the shape of a schedule, and `tests/test_docs_currency.py` is what pins the
# shipped wall clock.
#
# The knobs are the **ruled** ones, not the ones #400 shipped: the grace is 60 s scaled (0.6 s), not the
# 10 s #400 started with. #400's cooldown and the swap rate cap are switched off for the reason
# `SLICE_KNOBS` gives: they are brakes on swapping, and a brake that holds here reports on the brake
# instead of on the lease. Left at their shipped values at this scale the shape is not a lease at all but a
# refusal — half of `m1`'s turns come back 503 `model_swap_cooldown`, which is #407's "the rate cap has no
# off value" showing up as traffic loss.
# X = 180 s and Y = 60 s, scaled by 1/100 for the corpus. The scale is chosen by the ratio the ruling is
# written against, not by the scale `tests/test_design_fairness.py` uses for its own window: what has to be
# measurable is **turns per lease**, and the fleet's is 180 s / ~3.7 s ≈ 49. At 1/100 this box answers a
# request in ~0.2 s (its `turn_ms` plus the load the fake engine charges for the swap), so one lease spans
# about nine turns and one idle release about three — enough turns inside a window to tell a run that ended
# on its lease from a run that ended on its traffic. At 1/300 a lease was 0.6 s against a 0.2 s turn, i.e.
# three turns, and a hand-over every turn read the same either way: the window was shorter than the
# instrument measuring it. `tests/test_docs_currency.py` is what pins the shipped wall clock.
LEASE_SCALE = 100.0
LEASE_S = 180.0 / LEASE_SCALE          # 1.8 s in corpus time
LEASE_GRACE_S = 60.0 / LEASE_SCALE     # 0.6 s in corpus time
# #887 (ruled 2026-12-17, option A): the two lease floors below take a stated fraction of the lease rather
# than the lease exactly. Both are read load-start to load-start (`entry["asked_at"]` in `_agent_runs`)
# while the lease itself runs from the residency grant, so the two clocks differ by the router's own
# dispatch phase, and that phase is not a constant: #529's removal of one connection-setup hop moved the
# measured interval by 5-9 ms, which is what put #884's proof red 2 runs in 8 at 1.7935 s against a 1.80 s
# lease. The rule held; the ruler moved. A **fraction** rather than a millisecond allowance is ruled
# because the phase is a share of the margin, not a fixed cost — it moves with `LEASE_SCALE` and with every
# request-path change, so a bespoke constant would be the next knife-edge. `0.9` is the corpus precedent
# (`SPEC-Q4`'s `spent >= TURN_MS / 1000.0 * 0.9` in `tests/test_design_inflight.py`), and it is nowhere
# near a mechanism failure: what #478's lease is defending against is a box that re-loads on every turn,
# which lands ~0.2 s after a load — a factor of 9 outside this floor, not 10 %.
LEASE_TOLERANCE = 0.9
LEASE_TURNS = 20        # each model's own demand outlasts a lease, so a short run is a yield, not a drain
LEASE_KNOBS = {
    "model_lease_s": LEASE_S,                     # the bound #478 added: 180 s scaled
    "model_lease_idle_release_s": LEASE_GRACE_S,  # the grace, renamed from #400's quiet period
    "model_swap_cooldown_s": 0.0,
    "model_swap_cooldown_window_s": 1.0,
    "model_swap_cooldown_max_swaps": 100,
    "queue_wait_timeout_s": 8.0,                  # a lease is a wait, never a refusal (#400 ruled it)
    "warm_probe_timeout_s": 2.0,
}


def _lease_box() -> dict:
    """One single-model box, two models wanted, and a load that costs four turns.

    `swap_ms` 150 against `turn_ms` 40 is the ratio the ruling is written against: a hand-over costs
    more than the answer it serves, so a machine that changes model per request pays a load for every
    turn it answers — the 2026-11-05 `2080ti` shape #333 names (`warm_gate_ms` p50 7.7 s against
    `latency_ms` p50 3.7 s).
    """
    return {
        "engines": [EngineSpec(name="leasebox", models=("m1", "m2"), turn_ms=40, swap_ms=150)],
        "servers": [ServerSpec(name="leasebox", engine="leasebox", max_concurrent=1,
                               single_model_mode=True, engine_type=EngineType.omlx.value)],
        "keys": [KeySpec(label="caller")],
        "settings": dict(LEASE_KNOBS),
    }


async def _two_agents(fleet, *, turns: int = LEASE_TURNS) -> tuple[dict[str, list[int]], list]:
    """Two agents, one model each, each working its own turns sequentially like a real one.

    The demand is deliberately **continuous**: a lease only bounds a model that is still wanted, so the
    test that measures the lease cannot be the one where the model goes quiet — that shape is legitimate
    early release, and `test_a_model_nobody_is_asking_for_is_yielded_before_its_lease_ends` is where it is
    measured. With both models' streams unbroken, every change of resident model has to be a lease ending.
    """
    async def _work(short_model: str) -> list[int]:
        codes = []
        for n in range(1, turns + 1):
            codes.append((await fleet.chat("caller", short_model, chain=f"caller-{short_model}",
                                           turn=n, history=True)).status_code)
        return codes

    results = await asyncio.gather(*[_work(m) for m in ("m1", "m2")])
    per_agent = dict(zip(("m1", "m2"), results, strict=True))
    rows = await fleet.wait_rows(turns * 2)
    return per_agent, rows


def _agent_runs(engine) -> list[dict]:
    """Unbroken runs of one model on the box, in the order the box actually served them.

    Read off the engine's own timeline, not the ledger: the ledger's `ts` is a completion stamp, and a
    residence claim is about when a model *started* holding the box. Warm-up probes are excluded the way
    `FakeEngine.agent_entries` excludes them — a box that loads its model for a probe and for nothing
    else is not serving a turn.
    """
    runs: list[dict] = []
    for entry in engine.agent_entries():
        if runs and runs[-1]["model"] == entry["model"]:
            run = runs[-1]
            run["turns"] += 1
            run["until"] = entry["end"] or entry["asked_at"]
        else:
            runs.append({"model": entry["model"], "turns": 1, "from": entry["asked_at"],
                         "until": entry["end"] or entry["asked_at"]})
    return runs


def _handover_intervals(runs: list[dict]) -> list[float]:
    """Seconds between one change of resident model on the box and the next.

    The machine's side of the lease: #478's ruling bounds this interval from below (a model is loaded
    *for* its lease) and from above (the lease ends, and the next wanted model gets its turn). A run
    list of 20 one-turn visits says the bound is not being honoured in either direction.
    """
    return [later["from"] - earlier["from"] for earlier, later in itertools.pairwise(runs)]


def _ping_pong_returns(runs: list[dict]) -> list[dict]:
    """Each `m1 → m2 → m1` on the box: how long the model held before it was dropped, and the
    interval between the two times it was loaded.

    `SPEC-M4` is about this shape, and the number that matters is `cycle_s`: the time between one load
    of a model and the next. A cycle shorter than the lease is the definition of paying for the same
    model twice. `shadow_lease_age_ms` records the same interval on a live fleet (#381 Phase 1), from
    the refusal side rather than the service side.
    """
    out = []
    for earlier, middle, later in zip(runs, runs[1:], runs[2:], strict=False):
        if earlier["model"] == later["model"] and middle["model"] != earlier["model"]:
            out.append({"model": earlier["model"], "cycle_s": later["from"] - earlier["from"],
                        "dropped_after_s": middle["from"] - earlier["from"]})
    return out


async def test_a_wanted_model_is_not_handed_over_inside_its_lease():
    """SPEC-M1's floor (#478): a model that is being asked for keeps the machine for its lease.

    Demand is continuous on both models, so no hand-over here is justified by silence: every change of
    resident model should be a lease ending, not a gap in the traffic. Measured on the machine's own
    service order — the interval between consecutive changes — and on `turns_per_load`, which is the
    number a lease exists to raise. `SPEC-M3`'s release-to-a-waiter rule (#400) is what makes the
    *early* yield legitimate; nothing today makes a hand-over wait.
    """
    async with sim_fleet(**_lease_box()) as fleet:
        per_agent, _rows = await _two_agents(fleet)
        engine = fleet.engine("leasebox")
        runs = _agent_runs(engine)
        intervals = _handover_intervals(runs)
        fastest = min(intervals, default=float("inf"))
        per_load = engine.turns_per_load()
        served = {m: sum(1 for c in codes if c == 200) for m, codes in per_agent.items()}
        assert fastest >= LEASE_S * LEASE_TOLERANCE and per_load >= 2.0, (
            f"SPEC-M1/SPEC-M4: {len(runs)} runs on one box, fastest change of resident model "
            f"{fastest:.3f}s against a {LEASE_S * LEASE_TOLERANCE:.2f}s floor (the {LEASE_S:.2f}s lease "
            f"less the {1 - LEASE_TOLERANCE:.0%} dispatch-phase tolerance #887 rules for this family, the "
            f"same fraction SPEC-Q4's proof in tests/test_design_inflight.py takes); "
            f"{engine.agent_turn_count()} turns needed "
            f"{engine.load_count()} model loads — {per_load:.2f} turns per load, "
            f"{engine.avoidable_time_s():.2f}s of the box's time spent loading models it did not have to "
            f"re-load. Served 200s per agent: {served}. Ruled 2026-11-26: 'when a model is loaded, it is "
            f"loaded for X minutes' — a wanted model holds the machine for a **run**, and the other model "
            f"waits for the lease, not for a gap in the traffic."
        )


async def test_a_model_is_not_dropped_and_brought_back_inside_its_lease():
    """SPEC-M4 (#478): a lease is what makes the ping-pong *prevented* rather than measured.

    Two bounds, both read off the ruled lease. No model may be loaded again inside its own lease — a
    cycle shorter than the lease is the definition of paying for the same model twice. And no model may
    be loaded more often than the number of leases that fit in the time the box spent busy, which is the
    same claim counted from the engine's side instead of from the schedule's.

    #887's tolerance is on the first bound only, and the second is left exact on purpose: it already holds
    a whole lease of slack (the `+ 1`), so the dispatch phase the allowance pays for could not flip it, and
    widening a bound that was never at risk only hides where the next margin goes.
    """
    async with sim_fleet(**_lease_box()) as fleet:
        per_agent, _rows = await _two_agents(fleet)
        engine = fleet.engine("leasebox")
        runs = _agent_runs(engine)
        returns = _ping_pong_returns(runs)
        fastest_cycle = min((r["cycle_s"] for r in returns), default=float("inf"))
        busy = runs[-1]["until"] - runs[0]["from"] if runs else 0.0
        leases_that_fit = busy / LEASE_S + 1
        loads = collections.Counter(e["model"] for e in engine.timeline if e["model_swap"])
        busiest_model, busiest_loads = max(loads.items(), key=lambda kv: kv[1], default=("-", 0))
        shortest_visit = min((r["dropped_after_s"] for r in returns), default=0.0)
        refused = {m: sum(1 for c in codes if c >= 500) for m, codes in per_agent.items()}
        assert fastest_cycle >= LEASE_S * LEASE_TOLERANCE and busiest_loads <= leases_that_fit, (
            f"SPEC-M4: {len(returns)} ping-pong cycles, shortest {fastest_cycle:.3f}s against a "
            f"{LEASE_S * LEASE_TOLERANCE:.2f}s floor (the {LEASE_S:.2f}s lease less the "
            f"{1 - LEASE_TOLERANCE:.0%} dispatch-phase tolerance #887 rules for this family — this interval "
            f"spans two hand-overs, so the phase can enter it twice; the same fraction SPEC-Q4's proof in "
            f"tests/test_design_inflight.py takes), while a model was dropped {shortest_visit:.3f}s after "
            f"being loaded and re-loaded {fastest_cycle:.3f}s after that load). `{busiest_model}` was loaded "
            f"{busiest_loads} times in {busy:.2f}s of busy time, which fits {leases_that_fit:.1f} leases. "
            f"Refusals per agent: {refused} — #400 ruled a hand-over is a wait, never a refusal, so a "
            f"lease that starts refusing callers fails this test too. Ruled: ping-pong is prevented, so "
            f"a model that is wanted is not re-loaded inside the time it was loaded for."
        )


async def test_a_model_nobody_is_asking_for_is_yielded_before_its_lease_ends():
    """SPEC-M1's release half, green today and it must stay green: silence, not demand, ends a run.

    "IF no requests come in for that model in Y seconds, it can be yielded early" — 60 s shipped, the
    shape #400's quiet period already implements. So this is a control on #478, not a red test: the lease
    bounds how long a **wanted** model holds a machine, and it must not become a floor under a silent one
    and turn a 60 s release into a 180 s wait for a caller that is here now. `SPEC-M3` (#400) is the same
    rule from the waiter's side.
    """
    async with sim_fleet(**_lease_box()) as fleet:
        for n in range(1, 4):
            answer = await fleet.chat("caller", "m1", chain="caller-m1", turn=n, history=True)
            assert answer.status_code == 200, answer.text
        engine = fleet.engine("leasebox")
        waiting = await fleet.chat("caller", "m2", chain="caller-m2", turn=1, history=True)
        served = engine.agent_entries()
        m1_last = max((e["end"] or e["asked_at"] for e in served if e["model"] == fleet.model("m1")),
                      default=0.0)
        m2_first = next((e["asked_at"] for e in served if e["model"] == fleet.model("m2")),
                        float("inf"))
        silence_s = m2_first - m1_last
        assert waiting.status_code == 200, waiting.text
        assert silence_s < LEASE_S, (
            f"SPEC-M1: the box took {silence_s:.3f}s after its last `m1` turn to serve `m2`, against a "
            f"{LEASE_S:.2f}s lease ({LEASE_GRACE_S:.2f}s grace + one ~0.2s warm-gate load window fits "
            f"inside it). Ruled: 60 seconds of nobody asking releases the machine early. A lease that "
            f"makes this wait out the lease is the wrong mechanism: it bounds a wanted model, not a "
            f"silent one."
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


async def test_a_chain_that_carries_its_history_moves_when_its_prefix_holder_is_gone():
    """SPEC-C1's forced half, now built (#355): a dead prefix holder is not a dead conversation.

    The ruling's practical consequence for an agent — the case that decides whether a long chain
    survives a box going out for maintenance. The body carries its own history, which is what makes
    the turn replayable, so the router pays one cold re-prefill on the box the fleet already picks
    instead of refusing the conversation. The turn is then *recorded* on the new machine, so the
    chain stays there rather than bouncing back to a box that cannot answer.
    """
    async with sim_fleet(**_two_box_fleet()) as fleet:
        first = await fleet.response("agent", "m1", chain="chain-moved", turn=1, history=True)
        assert first.status_code == 200, first.text
        home, rid = first.json()["served_by"], first.json()["id"]
        await fleet.bring_down(home)
        await fleet.mark_unlive(home)

        follow = await fleet.response("agent", "m1", chain="chain-moved", turn=2,
                                      previous_response_id=rid, history=True)
        error = (follow.json().get("error") or {}) if follow.content else {}
        assert follow.status_code == 200, (
            f"SPEC-C1: the machine holding the chain ({home}) is gone and the follow-up turn got "
            f"{follow.status_code} {error.get('code') or error.get('type')}. The other box in the "
            f"fleet was idle and hosts the same model, and the body carried the conversation — the "
            f"case #355's ruling says continue rather than refuse."
        )
        moved = follow.json()["served_by"]
        assert moved != home, f"the turn went back to the box that cannot answer: {moved}"

        # The chain has to *stay* moved. `previous_response_id` is re-recorded on the machine that
        # served the turn, so turn 3 continues from `moved`; if it went back to the dead box the
        # re-home would be a one-request reprieve rather than a new holder.
        third = await fleet.response("agent", "m1", chain="chain-moved", turn=3,
                                     previous_response_id=follow.json()["id"], history=True)
        assert third.status_code == 200, third.text
        assert third.json()["served_by"] == moved, (
            f"turn 3 went to {third.json()['served_by']!r} instead of staying on {moved!r}, the box "
            f"that re-prefilled this conversation"
        )

        rows = await fleet.wait_rows(3)
        moved_row, last_row = rows[-2], rows[-1]
        assert (moved_row.chain_rehome_reason, moved_row.chain_rehome_server_id) == (
            "offline", fleet.server_ids[home]), (
            "the moved turn does not name the machine it left and why it could not be served")
        assert moved_row.chain_reconstructable == "messages", (
            "the row does not record that the body carried the conversation the move replayed")
        assert moved_row.chain_replay_cost_ms is not None and moved_row.chain_replay_cost_ms > 0, (
            "a chain that moved for free: the cold re-prefill the move paid is not priced on the row")
        assert last_row.chain_rehome_server_id is None and last_row.chain_rehome_reason is None, (
            "a turn that ran the pinned route reads as if it had moved too")


async def test_a_chain_that_carries_only_its_new_turn_waits_for_the_machine_that_holds_it():
    """The half of #355's ruling that stays refused, and the reason the moving half is not a licence.

    A Responses client that trusts `previous_response_id` sends a bare string: the conversation lives
    only on the machine holding it, so no other box could answer this turn without inventing it. The
    ruling is option 2 — yield **only when the conversation can be reconstructed**, judged from the
    request in hand — so this turn keeps §6.8's hard route and the `503 sticky_target_unavailable`
    that says what happened. A re-home that swallowed this case would move chains onto machines that
    cannot see them, which is the failure the ruling was written against.
    """
    async with sim_fleet(**_two_box_fleet()) as fleet:
        first = await fleet.response("agent", "m1", chain="chain-turn-only", turn=1)
        assert first.status_code == 200, first.text
        home, rid = first.json()["served_by"], first.json()["id"]
        await fleet.bring_down(home)
        await fleet.mark_unlive(home)

        follow = await fleet.response("agent", "m1", chain="chain-turn-only", turn=2,
                                      previous_response_id=rid)
        error = (follow.json().get("error") or {}) if follow.content else {}
        assert follow.status_code == 503, (
            f"SPEC-C1: a turn-only body moved anyway ({follow.status_code} "
            f"{error.get('code')}), which is the half of the ruling #355 kept refused"
        )
        assert error.get("code") == "sticky_target_unavailable", error

        rows = await fleet.wait_rows(2)
        refusal = rows[-1]
        assert refusal.chain_reconstructable == "turn-only", (
            "the refusal row does not say the body was the reason nothing moved")
        assert refusal.chain_rehome_server_id is None and refusal.chain_rehome_reason is None, (
            "a chain that was never moved reads in the ledger as if it had been")
