"""**SPEC-E4** — resident is what three current facts agree on.

Design test (#510): the ruling is the specification, and a red test here means the router does not
do what was asked, not that a test got stale.

Ruled in `docs/routing-principles.md`:

    A model is resident where this process's warm flags, the engine's own load-state answer, or a
    request in flight on the scheduler say so. Those facts reach the scheduler by one-way
    projection, and every mirrored claim carries the deadline of the claim it mirrors. `unknown` is
    never folded into `loadable`, and an engine calling a model absent does not lift a router's
    hold.

**Decides:** a copy cannot outlive the fact it copies, and a machine nobody routed to recently is
not "empty". — #366, #397

The witnesses (`tests/test_startability.py`) build the three facts directly and assert what
`startability` projects from them: `test_no_fact_is_unknown_and_never_loadable`,
`test_the_projection_expires_when_the_warm_proof_does`, `test_a_model_in_flight_here_is_resident_
whatever_the_mirror_says`. That is the right check for the projection, and it cannot reach the half
of the rule that decides whether a caller ever finds out: the warm gate. `ensure_warm` is where an
engine's answer is *read*, and it is the only place the difference between "the engine said
`loaded`", "the engine said `not-loaded`" and "nobody answered" costs or saves an engine a round
trip. Until this file the rig had no box that could answer: `FakeEngine` spoke plain OpenAI, which
makes every box in the design corpus the `unknown` case by construction, so the ruled distinction
between *cold* and *unaskable* has never been in a fleet-level test at all.

**The rig adds that box here** (`EngineSpec.native_load_state`): a second engine surface, LM
Studio's `GET /api/v0/models`, whose per-model `state` field its OpenAI list omits, and the state is
derived from what that box actually holds rather than fixed in the spec — it says `loading` while it
is bringing a model up and `loaded` only once the model is resident. Two boxes, identical except for
that one surface:

* `native` — `engine_type="lmstudio"`, publishes load state, holds m2 once its traffic loads it, and
  advertises m1 it has never held.
* `opaque` — publishes nothing, holds m3 once its traffic loads it, advertises the same m1.

Both are `single_model_mode`, so both pass #103's warm gate, and `warm_valid_s` is shortened to its
floor so this process's warm proof *expires* while the engine still holds the model. That expiry is
the test. With the router's own copy gone, only the engine's answer is left, and the two boxes have
opposite answers available: one can say `loaded`, the other says nothing at all. The ruling says the
first is admitted on the engine's word and the second is re-proven — `unknown` is never folded into
`loadable` — and the measurement is the engine's own request log, which records a gate probe as a
separate ask from a client turn.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest

from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

pytestmark = pytest.mark.slow

SWAP_MS, TURN_MS = 450, 100

KNOBS = {
    "warm_guard_enabled": True,
    # `max(1.0, warm_valid_s)` is the floor this process puts on its own warm proof; the shipped
    # value is 120 s, so live traffic never watches the proof die while the engine still holds the
    # model. Here it is at the floor, and the wait below is longer than it: the router's copy is
    # gone, the engine's copy is not.
    "warm_valid_s": 1.0,
    # The native read is cached for this long, so the re-ask gets a *fresh* engine answer rather
    # than one the router kept in its pocket. Left at the shipped 2 s it would be a second copy of
    # the fact the test is trying to isolate.
    "warm_state_cache_s": 0.25,
    "warm_probe_timeout_s": 5.0,
    "warm_probe_wait_s": 5.0,
    "warm_wait_timeout_s": 5.0,
    "queue_wait_timeout_s": 15.0,
}


def _fleet() -> dict:
    return {
        "engines": [
            EngineSpec(name="native", models=("m1", "m2"), turn_ms=TURN_MS, swap_ms=SWAP_MS,
                       native_load_state=True),
            EngineSpec(name="opaque", models=("m1", "m3"), turn_ms=TURN_MS, swap_ms=SWAP_MS),
        ],
        # `single_model_mode` is what puts a box in front of the warm gate at all: #103's gate is
        # the one that asks an engine what it holds. Both boxes carry it so the two halves of this
        # test run through the same mechanism.
        "servers": [
            ServerSpec(name="native", engine="native", single_model_mode=True,
                       engine_type="lmstudio"),
            ServerSpec(name="opaque", engine="opaque", single_model_mode=True),
        ],
        # One key for both boxes: the ruling is about what the router knows about the *machines*,
        # not about which caller is asking.
        "keys": [KeySpec(label="caller")],
        "settings": KNOBS,
    }


def _probes(engine, model: str | None = None) -> list[dict]:
    """The asks this box took from the router rather than from a client.

    The gate's probe is a 1-token generation — on an opaque engine it *is* the load (#103 Tier 2) —
    and the harness tags it: client turns carry the `chain|turn` marker, a probe carries none.
    Counting them together is how a rig hides a probe behind a served request, which is the exact
    self-deception `FakeEngine._is_agent_turn` was written to prevent.

    `model` matters as much as the tag. A box in this fleet also answers one chat ask that carries
    no model at all — discovery probing the chat floor — and a probe counter that ignores which
    model an ask was for is satisfied by that ask. Measured: the first version of this helper counted
    it, so the premise check below passed under a mutation that had removed the gate probe it was
    checking for. Pass the model id and the count is the gate's.
    """
    return [e for e in engine.timeline if not e["agent_turn"]
            and (model is None or e["model"] == model)]


async def _publish(engine) -> dict[str, str] | None:
    """Ask the box itself what it holds, over the surface only its family has."""
    async with httpx.AsyncClient(base_url=engine.base, timeout=5.0) as client:
        resp = await client.get("/api/v0/models")
        if resp.status_code != 200:
            return None
        return {str(row["id"]): str(row.get("state", "")) for row in resp.json()["data"]}


async def test_an_engines_own_loaded_answer_admits_while_silence_has_to_be_proven_again():
    """SPEC-E4: residency is what the facts agree on — and a fact that never arrived is not a fact.

    Both boxes serve their own model, both pay a gate probe to get it resident, and then this
    process's warm proof is allowed to expire while both engines still hold what they loaded. The
    re-ask is where the ruling bites: `native`'s engine answers `loaded`, so admission is carried by
    the engine's word and the box is asked once; `opaque` published nothing at any point, so the
    router has to pay the probe again. A box that answers nothing is the last choice, never a
    disqualified one (`SPEC-E2`), and never an already-started one either.
    """
    async with sim_fleet(**_fleet()) as fleet:
        native, opaque = fleet.engine("native"), fleet.engine("opaque")
        m2, m3, m1 = fleet.model("m2"), fleet.model("m3"), fleet.model("m1")

        # 1. Each box loads its own model, paying the gate to do it. Two models each are advertised
        #    and only one box serves m2 / m3, so the walk has no choice to make yet: this phase is
        #    about making residency real, not about steering it.
        for short, box in (("m2", native), ("m3", opaque)):
            for n in (1, 2):
                resp = await fleet.chat("caller", short, chain=f"{short}-conv", turn=n,
                                        history=True)
                assert resp.status_code == 200, resp.text
                assert resp.json()["served_by"] == box.spec.name, resp.text
        assert _probes(native, m2) and _probes(opaque, m3), (
            f"one of the boxes never paid a warm-gate probe to bring its own model up "
            f"(native: {len(_probes(native, m2))}, opaque: {len(_probes(opaque, m3))}); the gate "
            "this test is about never ran, so every number below would mean nothing")
        probes_after_load = (len(_probes(native, m2)), len(_probes(opaque, m3)))

        # 2. The premise, read off the boxes rather than declared by the rig. `native` says which
        #    model it is holding and which it is not; `opaque` has no such surface. The difference
        #    between the two boxes in this test is exactly this line and nothing else.
        states = await _publish(native)
        assert states is not None, "the publishing box did not publish: the rig is broken"
        assert states.get(m2) == "loaded", f"native does not claim m2 loaded: {states}"
        assert states.get(m1) == "not-loaded", f"native claims an m1 copy it never held: {states}"
        assert await _publish(opaque) is None, (
            "the silent box answered the native surface: the two halves of this test are the same "
            "box, and a green run would prove nothing about `unknown`")

        # 3. Let this process's copy of the fact die. The engines keep what they loaded — a
        #    FakeEngine's residency is the box's own, which is the point: the ruling is about a
        #    copy that outlived, or did not outlive, the fact it copied.
        await asyncio.sleep(KNOBS["warm_valid_s"] + 0.8)

        # 4. The engine's word is enough on the box that gave one.
        before_native = len(_probes(native, m2))
        resp = await fleet.chat("caller", "m2", chain="m2-conv", turn=3, history=True)
        assert resp.status_code == 200, resp.text
        assert resp.json()["served_by"] == "native", resp.text
        assert len(_probes(native, m2)) == before_native, (
            f"SPEC-E4: native answered `loaded` for {m2} and the router probed it again "
            f"({before_native} → {len(_probes(native, m2))} gate asks). The engine's own load-state "
            "answer is one of the three facts residency is made of; when it says the model is "
            "there, admission has to be carried by that answer instead of spending an engine a "
            "1-token generation to re-learn it.")

        # 5. Silence is not residency: the box that never answered is proven again.
        before_opaque = len(_probes(opaque, m3))
        resp = await fleet.chat("caller", "m3", chain="m3-conv", turn=3, history=True)
        assert resp.status_code == 200, resp.text
        assert resp.json()["served_by"] == "opaque", resp.text
        assert len(_probes(opaque, m3)) == before_opaque + 1, (
            f"SPEC-E4: opaque published no load state at all, yet its re-ask took "
            f"{len(_probes(opaque, m3)) - before_opaque} gate probe(s) instead of one. `unknown` is "
            "never folded into `loadable`: a machine nobody can ask is admitted by a probe, not by "
            "the assumption that an advertised model is resident somewhere.")

        # 6. The asymmetry, stated as the measurement. Same gate, same kind of box, same expiry of
        #    the router's own proof, and the only difference is whether the engine could answer —
        #    so the difference in cost below is the ruling's, not the rigs'.
        spent_native = len(_probes(native, m2)) - probes_after_load[0]
        spent_opaque = len(_probes(opaque, m3)) - probes_after_load[1]
        assert spent_native == 0 and spent_opaque == 1, (
            f"SPEC-E4: after the router's own warm proof expired, the publishing box cost "
            f"{spent_native} extra engine ask(s) and the silent box cost {spent_opaque}. The two "
            "boxes differ in no other respect, so a run where those two numbers match is a run "
            "where the router is not reading the engine's answer.")
