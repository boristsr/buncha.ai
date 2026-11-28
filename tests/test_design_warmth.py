"""**SPEC-E1** — warm beats score, and only while the model is actually resident.

Design test (#515): the ruling is the specification, and a red test here means the router does not do
what was asked, not that a test got stale.

Ruled in `docs/routing-principles.md`:

    A machine known to hold a model beats an eligible machine that would have to load it, whatever its
    latency scores say.

**Decides:** a cold box measured faster does not take traffic from a warm one — but a capability the warm
box lacks outranks warmth, and an engine that proved it cannot serve a route outranks both.

The two witnesses are comparator tests. `test_routing_units.py::test_scoring_warm_beats_cold_even_if_cold_is_faster`
writes `status=ModelStatus.ready` into one tuple and `loading` into the other, calls `rank_candidates`,
and asserts the order that comes back; `test_capability_routing.py::test_the_capability_tier_outranks_the_warm_preference`
is the same shape on the other tier boundary. Both are the right check for the comparator, and neither can
answer what the rule is about, for three reasons:

* **The warmth is fabricated.** The rule exists because acquiring residency costs time — the warm gate,
  a load the engine may refuse — and that is the expenditure a faster history must not be allowed to
  spend. A tuple with `ready` typed into it has never paid anything.
* **The speed advantage is a literal.** `tps=1.0` against `tps=100.0` in the test's own arguments is not
  a measurement the router has, which is what "whatever its latency scores say" is conceding to.
* **Nothing about the cold box is observable.** A candidate the router never touches leaves no ledger row
  and no engine ask, so a comparator test cannot assert the thing worth asserting: that the cold box paid
  **no** load and served **no** turn.

There is also a trap this file exists to avoid, and it is the reason the rig is not the obvious one. Two
separate mechanisms put a warm machine first: `rank_candidates`'s `_WARM_TIER` (§6.9), and #314's
startability door, `_prefer_startable`, which sends the candidates that can begin the request this instant
ahead of the ones that can only queue. A **cold** candidate can never start now — `_can_start_now` demands
the model be resident — so in a fleet where the warm box is idle both mechanisms agree, and neutering the
warm tier changes nothing: the door still picks the warm box, and a proof written that way would stay green
while the rule it claims to check was broken. The tier is load-bearing at exactly one place on traffic,
and it is the place the door is silent: **when no candidate can start now**, `_prefer_startable` returns the
list untouched and only the tier's ordering survives. That is the fleet below — the warm box is mid-turn,
the cold box has never loaded the model, and the choice is therefore *which machine's queue to wait in*.

Both boxes publish their load state (`native_load_state`, `engine_type="lmstudio"`) so residency is earned
and read rather than defaulted: a box the router has never served answers `not-loaded`, and §6.9's
best-effort `ready` default (#132) never enters the rig. Everything asserted is read from the engines' own
request logs and from the stored `ServerModel` verdicts, because "this box was spared a load" has no ledger
row. Checked by mutation in both directions: flattening `_WARM_TIER` to a single tier reddens the first
test — the faster cold box takes the traffic and pays a load for it; and making `warmth.confirm` keep the
models a single-model engine pushed out reddens the second, where residency has already ended and the
score should decide.
"""
from __future__ import annotations

import asyncio

import pytest
from sqlmodel import select

from llm_router.db import get_session_factory
from llm_router.models import ModelStatus, ServerModel
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

pytestmark = pytest.mark.slow

# The warm box is the *slow* machine on every term the score reads: a turn this long is also what holds
# it busy, which is the condition that makes the startability door stand aside. The cold box is 11 times
# faster, so a tier that stopped being the primary sort key would send the traffic away immediately.
SLOW_TURN_MS, FAST_TURN_MS = 700, 60
SLOW_TPS, FAST_TPS = 40.0, 440.0
SWAP_MS = 400

KNOBS = {
    # The gate's probe is the mechanism that makes residency true here, so it has to be allowed to
    # finish rather than time out into `loading`.
    "warm_probe_timeout_s": 5.0,
    "warm_probe_wait_s": 5.0,
    "warm_wait_timeout_s": 5.0,
    # The measured request waits behind the holder's turn. Generous so a `504` can only mean the queue
    # was not served, never that the rig was impatient.
    "queue_wait_timeout_s": 20.0,
}


def _fleet(*, resident_models: tuple[str, ...] = ("m1",), swap_guard_off: bool = False) -> dict:
    """Two boxes offering the same model, one of which will earn it and one of which will not.

    `resident` is the slow one and `cold` the fast one, deliberately: the ruling concedes the score
    entirely, so the only way to prove the tier is to let the score say the opposite of what the rule
    requires. `resident` advertises `resident_models` — a second model is what lets the second test take
    its residency away by making it load something else, which is how a one-resident-model engine
    actually loses a model.

    `swap_guard_off` is for the second test only. #400's lease defers pushing a resident model out for
    `model_lease_idle_release_s` and #333's ping-pong memory refuses to load a just-evicted model back
    for `model_swap_cooldown_s`, and both defaults are minutes — so without this the m2 load waits out a
    lease and the return to m1 is refused by the guard, and the test would read as a pass while proving
    #400 and #333 rather than the warm tier. The gate that earns residency is untouched: the two axes
    below are the *refusal* half of the guard, not #103's gate.
    """
    settings = dict(KNOBS)
    if swap_guard_off:
        settings.update({"model_lease_idle_release_s": 0.0, "model_swap_cooldown_s": 0.0})
    return {
        "engines": [
            EngineSpec(name="resident", models=resident_models, turn_ms=SLOW_TURN_MS,
                       swap_ms=SWAP_MS, native_load_state=True),
            EngineSpec(name="cold", models=("m1",), turn_ms=FAST_TURN_MS,
                       native_load_state=True),
        ],
        # `single_model_mode` twice: it is what puts a box in front of #103's warm gate — the path that
        # earns residency — and in the second test it is what makes loading another model cost this one.
        "servers": [
            ServerSpec(name="resident", engine="resident", single_model_mode=True,
                       engine_type="lmstudio"),
            ServerSpec(name="cold", engine="cold", single_model_mode=True,
                       engine_type="lmstudio"),
        ],
        # One key: the ruling is about what the router believes about the machines, not about who asks.
        "keys": [KeySpec(label="caller")],
        "settings": settings,
    }


def _probes(engine, model: str) -> list[dict]:
    """The gate's asks this box took, for `model` — client turns and the model-less discovery probe out.

    Same distinction `tests/test_design_residency_facts.py` draws: a warm-gate probe is a generation, so
    counting the timeline whole reads a served turn where there was only a probe, and the proof that a
    box was *spared* a load would then be satisfied by the very ask it is claiming never happened.
    """
    return [e for e in engine.timeline
            if not e["agent_turn"] and e["model"] == model and not e.get("gap")]


def _loads_for(engine, model: str) -> int:
    """Times this box changed resident model **to** `model`, rather than box-wide.

    `FakeEngine.load_count()` counts every model change on the box, and a box that earned one model and
    then lost it to another pays two — so a box-wide count here would be satisfied by the load this test
    is not talking about. Naming the model is what makes the assertion about the swap.
    """
    return sum(1 for e in engine.timeline if e["model_swap"] and e["model"] == model)


async def _verdicts(fleet) -> dict[str, dict[str, ModelStatus]]:
    """What the router has *stored* about each box: `{server: {model: status}}`.

    Read from the table rather than from the rig, because the premise of both tests is a fact the router
    derived itself — residency reached through the gate on one box and never reached on the other — and a
    premise the test wrote would be the same fabrication the witnesses are guilty of.
    """
    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.exec(select(ServerModel))).all()
    out: dict[str, dict[str, ModelStatus]] = {}
    for row in rows:
        if row.server_id in set(fleet.server_ids.values()):
            out.setdefault(fleet.server_name_of(row.server_id), {})[row.model_id] = row.status
    return out


async def _seed_scores(fleet) -> dict[str, tuple[float | None, float | None]]:
    """Give both boxes a measured history, with the cold one better on both timing terms.

    Seeding rather than earning it is deliberate and matches `tests/test_design_state.py`: earning the
    cold box's speed would require routing traffic to it, which is the decision under test. The figures
    go through the router's own registry, so the tier is beaten by a measurement the router holds rather
    than by a literal in the test.
    """
    from llm_router.routing.metrics import metrics_registry

    metrics_registry.get(fleet.server_ids["resident"]).update(tps=SLOW_TPS, latency_ms=SLOW_TURN_MS,
                                                              ok=True)
    metrics_registry.get(fleet.server_ids["cold"]).update(tps=FAST_TPS, latency_ms=FAST_TURN_MS, ok=True)
    return {
        name: (round(rt.ewma_latency_ms, 1), round(rt.ewma_tps, 1))
        if rt else (None, None)
        for name, rt in ((n, metrics_registry.peek(fleet.server_ids[n]))
                         for n in ("resident", "cold"))
    }


async def _hold_warm_box_busy(fleet) -> asyncio.Task:
    """Put a turn in flight on `resident` and wait until the router knows it is there.

    The wait is not cosmetic: `_can_start_now` reads the scheduler's live counters, so asking before the
    holder is admitted would leave the warm box startable, put the door back in charge, and quietly turn
    this file into a proof of #314. The holder is a turn on a conversation of its own so it cannot share
    an identity with the measured request below.
    """
    holder = asyncio.create_task(fleet.chat("caller", "m1", chain="holder", turn=1, history=True))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5.0
    while loop.time() < deadline:
        timeline = fleet.engine("resident").timeline
        if any(e["agent_turn"] and e["end"] is None for e in timeline):
            return holder
        await asyncio.sleep(0.02)
    raise AssertionError("the holder turn never reached the warm box's engine: the rig is broken")


async def test_a_warm_box_keeps_the_traffic_when_the_cold_box_is_measured_faster():
    """The ruled fact, on traffic, at the one point where only the tier can decide it.

    Warmth is earned by the first turn (which pays the gate's probe on `resident`), the cold box is then
    given a history 11 times better on latency and throughput, and the warm box is held mid-turn while a
    second request arrives. Neither candidate can start now — the warm one has no slot, the cold one has
    no model — so #314's door finds nothing to reorder and the request's fate is the tier's: it waits in
    the warm box's queue and is served there.

    The other side of the ruling is the half no comparator test can state: the cold box paid **nothing**.
    No client turn, no gate probe, no model load.
    """
    async with sim_fleet(**_fleet()) as fleet:
        warm, cold = fleet.engine("resident"), fleet.engine("cold")
        m1 = fleet.model("m1")

        # 1. Earn residency. Both boxes advertise m1 and neither holds it, so this first turn is the
        #    gate's to pay, and it is paid by whichever box the tie-break picks — not by a rig that
        #    declared one warm.
        first = await fleet.chat("caller", "m1", chain="earn", turn=1, history=True)
        assert first.status_code == 200, first.text
        assert first.json()["served_by"] == "resident", (
            f"the turn that is supposed to earn residency went to "
            f"{first.json()['served_by']!r}; the tier below is then not the warm one this fleet made")
        assert _probes(warm, m1), (
            "the warm box never paid a warm-gate probe: residency here was not earned through "
            "#103's gate, which is the expenditure this rule exists to protect")
        assert not _probes(cold, m1) and cold.agent_turn_count() == 0, (
            "the box this test expects to stay cold was already asked about m1 during the warm-up phase")

        stored = await _verdicts(fleet)
        assert stored["resident"][m1] == ModelStatus.ready, (
            f"the served box is not stored as resident: {stored}")
        assert stored["cold"][m1] == ModelStatus.unloaded, (
            f"the unserved box is not stored as cold: {stored}. An engine that publishes load state "
            "answers `not-loaded`, so §6.9's best-effort `ready` default (#132) must not be in this rig")

        # 2. Make the cold box the better machine on every term the score reads.
        scored = await _seed_scores(fleet)
        assert scored["cold"][0] < scored["resident"][0], f"the seeding did not make cold faster: {scored}"

        # 3. Hold the warm box busy, so neither candidate is startable and the door is a no-op.
        holder = await _hold_warm_box_busy(fleet)
        try:
            resp = await fleet.chat("caller", "m1", chain="trade", turn=1, history=True)
            assert resp.status_code == 200, resp.text

            assert resp.json()["served_by"] == "resident", (
                f"a cold box measured {scored['cold']} against the warm box's {scored['resident']} "
                f"took the traffic ({resp.json()['served_by']!r}). Both were unable to start this "
                "request this instant, so nothing but SPEC-E1's warm tier ordered them — flattening "
                "_WARM_TIER reproduces exactly this failure")

            rows = await fleet.wait_rows(2, models=["m1"])
            traded = rows[-1]
            assert traded.server_id == fleet.server_ids["resident"]
            assert traded.queue_wait_ms and traded.queue_wait_ms > 0, (
                f"the request claims it waited, but its row says {traded.queue_wait_ms} ms: it took "
                "a slot that was already free, which means the warm box was never busy and the door "
                "was deciding after all")

            # The cold side: spared entirely, which is the assertion a comparator cannot make because a
            # candidate the router never reaches leaves no row anywhere.
            assert cold.agent_turn_count() == 0, (
                f"the cold box served {cold.agent_turn_count()} client turn(s) it was ranked behind for "
                f"(its timeline: {cold.served_models()})")
            assert not _probes(cold, m1), (
                "the cold box was probed for m1: the walk paid a load for a machine the warm tier had "
                "already passed over")
            assert cold.load_count() == 0, (
                f"the cold box changed resident model {cold.load_count()} time(s) — the cost SPEC-E1 "
                "exists to keep off the cold box")
        finally:
            await holder


async def test_the_warm_preference_ends_when_the_model_is_no_longer_resident():
    """The other edge of the same rule: the tier rewards *residency*, not the machine that once served.

    `resident` holds m1, then is made to load m2 — the only box advertising it — which on a
    single-model engine pushes m1 out. Asking m1 again should now be an ordinary scored choice, and the
    cold box that is 11 times faster should take it and pay its own load. A tier that read "this box served
    m1 earlier" instead of "this box holds m1 now" would keep the traffic on the slow machine, which is
    the failure #227 rule 3 and #366's one-way projection exist to prevent.
    """
    async with sim_fleet(**_fleet(resident_models=("m1", "m2"), swap_guard_off=True)) as fleet:
        warm, cold = fleet.engine("resident"), fleet.engine("cold")
        m1, m2 = fleet.model("m1"), fleet.model("m2")

        first = await fleet.chat("caller", "m1", chain="earn", turn=1, history=True)
        assert first.status_code == 200 and first.json()["served_by"] == "resident", first.text

        # Loading m2 costs m1: `resident` is the only box that advertises it, so the router has no
        # choice about the swap, and a one-resident-model engine cannot hold both.
        swapped = await fleet.chat("caller", "m2", chain="other", turn=1, history=True)
        assert swapped.status_code == 200 and swapped.json()["served_by"] == "resident", swapped.text
        assert _loads_for(warm, m2) == 1, (
            f"the box made to load m2 reported {_loads_for(warm, m2)} model changes to it: the engine "
            "did not charge itself for the swap, so m1 may never have been pushed out")

        stored = await _verdicts(fleet)
        assert stored["resident"][m1] == ModelStatus.unloaded, (
            f"m1 is still stored resident on the box that loaded something else: {stored}. A mirrored "
            "claim cannot outlive the fact it mirrors, and the warm tier would keep honouring it")
        assert stored["resident"][m2] == ModelStatus.ready, f"m2 is not resident: {stored}"

        await _seed_scores(fleet)

        resp = await fleet.chat("caller", "m1", chain="after-swap", turn=1, history=True)
        assert resp.status_code == 200, resp.text
        assert resp.json()["served_by"] == "cold", (
            f"m1 went to {resp.json()['served_by']!r} after its residency was pushed out, even though "
            "the other box is measured faster on both timing terms. Nothing holds m1 on `resident` "
            "now, so the warm tier has nothing to rank on")
        assert _probes(cold, m1), (
            "the box that took m1 after the swap never paid a gate probe for it: the load the tier was "
            "supposed to release is not visible on the engine, so this assertion proves nothing")
