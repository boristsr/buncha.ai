"""**SPEC-E2** — absence of evidence is not evidence of absence.

Design test (#518, and the half #519 had to build first): the ruling is the specification, and a
red test here means the router does not do what was asked, not that a test got stale.

Ruled in `docs/routing-principles.md`:

    A capability that answers `false` excludes a machine; a capability nobody answered keeps it.
    `unmeasured` never reads as unsupported.

**Decides:** a silent engine is the last choice, never a disqualified one, and dropping a row nobody
could read must not end up refusing every model on an engine that reports nothing. — #64, #239

The two entries `docs/routing-spec.md` used to cite for this never send a request.
`test_route_matrix.py::test_a_door_that_was_not_probed_leaves_its_routes_unmeasured` asserts a stored
verdict *word* and its signal name; `test_thrash_analytics.py::test_a_server_neither_path_can_read_is_unmeasured`
is about a different `unmeasured` altogether — a thrash-regime label on seeded rows.
`tests/test_capability_routing.py` is the careful file on the capability axis and it states the policy
correctly, but its exclusion and ranking cases read the list `candidates_for_model` returns, with the
answers written onto the row by the test, and its two traffic cases each have **one** machine. So what the
ruling promises about *dispatch* — which machine is asked, and which one is left alone — had never been
watched. #518 is that half of the file; what follows is the ranking clause, which needed a fix first.

**The ranking clause, and the fix #519 had to land first.** A silent engine is supposed to be the *last*
choice, which is only a measurement if the silent box would otherwise win. It was not a choice at all:
`proxy/eligibility.py` sorts candidates by §6.9's `(capability penalty, warmth, server id)` and then hands
the list to `routing/scoring.py`, which sorted it again by `(warmth, score, active, server id)` with no
capability term. The last sort is the order the walk dispatches in, so the ruled tier was discarded before
any machine was asked. Measured before the fix: two boxes advertising one model, one answering `tools: true`
on its own `/v1/models` entry and one answering nothing, gave every tools turn to whichever row had the
lower id — and flipping only their creation order flipped the traffic. The pair below is that measurement:
the same fleet built in both orders, and the answer has to be the same machine both times.

Checked by mutation, nine ways: six that must redden a named proof, three that must leave this file green.
Reading an unanswered flag as a denial reddens the all-silent proof (that mutation refuses the fleet the
rule exists to serve); an answered `false` that no longer excludes reddens the never-asked proof; a router
that never answers its own capability refusal reddens the all-denying proof, which is the pair that keeps
"nobody said" from just meaning "the fleet is broken"; and taking the requirement from the machine instead
of from the request reddens the per-request control, where the same denying box must still take the plain
turns. Re-creating #519 — compute the tier in eligibility, ignore it in the dispatch sort — reddens the
ranking proof, and reading silence as `true` reddens it again. The controls: SPEC-E3's route-verdict
exclusion neutered (a neighbouring axis, nothing here may depend on it), the profile pool strategies' tier
neutered (no profile in this file), and the warm tier dropped from the dispatch sort (every box here is
ready, so the proof is not about warmth). A proof that survived any of those would be rewritten, not kept.

Every capability answer in this file is the engine's own, read off the box's `/v1/models` entry through
discovery (`EngineSpec.reports` / `EngineSpec.denies`), the same path an oMLX or llama.cpp box really
answers on. No overlay is written onto a row here: a test that seeded the fact it then checked the router
for would be asserting the policy against the rig's own handwriting.
"""
from __future__ import annotations

from collections.abc import Sequence

import pytest

from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

pytestmark = pytest.mark.slow

# The requirement the requests declare, and the flag it asks about. A tools body is the cheapest way
# to make a request care about a capability: `requirements_for` reads `tools` from the body alone, and
# nothing else in the fleet has to know about it.
TOOLS = [{"type": "function", "function": {"name": "get_weather", "description": "x"}}]
FLAG = "tools"


def _fleet(*engines: EngineSpec):
    """One fleet from these boxes: a server per box, and one caller key."""
    servers = [ServerSpec(name=e.name, engine=e.name) for e in engines]
    return sim_fleet(engines=list(engines), servers=servers, keys=[KeySpec(label="caller")])


def _asks(fleet, server_name: str) -> list[str]:
    """The conversations this box was actually asked about, in its own log.

    A box the router never reaches leaves no entry anywhere: the caller's row describes the refusal, not
    the machine that was spared, and an excluded candidate dispatches nothing. So "not asked" is only
    visible on the box — which is why the exclusion proofs here read engines, not the ledger.
    """
    return [e["chain"] for e in fleet.engine(server_name).asked_on("/v1/chat/completions")
            if e.get("agent_turn")]


async def _ask(fleet, short_model: str, chain: str, *, tools: bool):
    """One turn on one chain, with the caller's requirement on it. Returns the response."""
    extra = {"tools": TOOLS} if tools else None
    return await fleet.chat("caller", short_model, chain=chain, turn=1, extra=extra)


async def _turns_for(fleet, short_model: str, chains: Sequence[str], *, tools: bool) -> list[str]:
    """Ask for `short_model` once per chain, and report which box answered each one."""
    served: list[str] = []
    for chain in chains:
        resp = await _ask(fleet, short_model, chain, tools=tools)
        assert resp.status_code == 200, (chain, resp.text)
        served.append(resp.json()["served_by"])
    return served


# ---------------------------------------------------------------- SPEC-E2 / #519: the last choice


async def test_the_box_that_answered_the_capability_is_the_one_asked_in_both_orders() -> None:
    """SPEC-E2's ranking half, and #519's regression.

    Two boxes advertise one model. One answers `tools: true` on its own `/v1/models` entry; the other
    answers nothing, so its verdict is *nobody said*. §6.9's order is capability, then warmth, then
    server id, so the answering box must take the tools turns — and the only way to measure that tier
    rather than the id tie-break is to build the fleet both ways round. Before #519 the silent box won
    whenever its row had the lower id; the tier existed in eligibility and never reached the walk.
    """
    for order in ("silent-first", "capable-first"):
        silent = EngineSpec(name="silent", models=("m1",), turn_ms=40)
        capable = EngineSpec(name="capable", models=("m1",), turn_ms=40, reports=(FLAG,))
        engines = (silent, capable) if order == "silent-first" else (capable, silent)
        async with _fleet(*engines) as fleet:
            chains = [f"tools-{order}-{i}" for i in range(4)]
            served = await _turns_for(fleet, "m1", chains, tools=True)

            assert set(served) == {"capable"}, (
                "SPEC-E2 / #519: a tools request went to a box that stayed silent on `tools` while a "
                f"box advertising it was available. Order {order} served {served}. §6.9 puts the engine "
                "that answered the flag ahead of warmth and ahead of the server-id tie-break, and the "
                "order the candidates were created in is not part of the ruling."
            )
            assert sorted(_asks(fleet, "capable")) == sorted(chains), (
                f"The answering box was not asked about every turn it served (order {order}): "
                f"{_asks(fleet, 'capable')}"
            )
            assert _asks(fleet, "silent") == [], (
                "SPEC-E2 / #519: the silent box was asked about "
                f"{_asks(fleet, 'silent')} on order {order}, so a machine nobody reported was dispatched "
                "ahead of, or alongside, one its own engine vouched for."
            )


async def test_a_flag_the_request_never_asked_about_ranks_nobody() -> None:
    """The control on the proof above, and the half that keeps it honest.

    Same two boxes, same two orders, same four turns — except the reporting box answers `vision` instead
    of `tools`, so on a tools request *nobody* answered the flag and the capability tier is 1 for both.
    §6.9 then has nothing to say, and the order falls to the server id: the box created first takes the
    traffic, in both orders. That is the shape #519 measured before the fix, which is the point — this
    file's ranking proof is about a tier keyed to the flag the request declared, not about a preference
    for a box that happened to report something. A rig knob that quietly favoured the reporting box on
    every request would pass the previous test and fail this one.
    """
    for order in ("silent-first", "reporter-second"):
        other = EngineSpec(name="other", models=("m1",), turn_ms=40)
        vision_only = EngineSpec(name="reporter", models=("m1",), turn_ms=40, reports=("vision",))
        engines = (other, vision_only) if order == "silent-first" else (vision_only, other)
        first_created = engines[0].name
        async with _fleet(*engines) as fleet:
            chains = [f"vision-{order}-{i}" for i in range(4)]
            served = await _turns_for(fleet, "m1", chains, tools=True)

            assert set(served) == {first_created}, (
                f"SPEC-E2: on a tools request where neither box answered `tools`, the turns went to "
                f"{sorted(set(served))} instead of the one §6.9's tie-break names ({first_created}, "
                f"order {order}): {served}. A box that reported a different flag outranked a box that "
                "reported nothing, so the tier is not keyed to the requirement the request declared."
            )
            assert _asks(fleet, "reporter") == (
                chains if first_created == "reporter" else []
            ), (
                f"The box that answered `vision` was asked about {_asks(fleet, 'reporter')} on order "
                f"{order}, where it should have been {'asked about all four' if first_created == 'reporter' else 'not asked at all'}. "
                "It was neither preferred for reporting an unrelated flag nor excluded for staying silent "
                "on this one."
            )


# ------------------------------------------------------------------ SPEC-E2: a `false` excludes


async def test_the_machine_whose_engine_answered_false_is_never_asked_for_that_request() -> None:
    """SPEC-E2's exclusion clause, read on the machine that was spared.

    Two boxes advertise one model: one answers `tools: false` on its own `/v1/models` entry, the other
    answers nothing. A tools request must never reach the first. That has always been asserted as a
    missing id in the list `candidates_for_model` returns; the claim the ruling makes is about the
    machine — *it is not asked* — and an excluded candidate leaves no ledger row, no dispatch, nothing
    caller-side to see. The box's own log is the only place the claim can be read, which is why this
    fleet reads engines and not the request log.
    """
    denier = EngineSpec(name="denier", models=("m1",), turn_ms=40, denies=(FLAG,))
    silent = EngineSpec(name="silent", models=("m1",), turn_ms=400)
    async with _fleet(denier, silent) as fleet:
        # The denying box is the faster one, so a router that ignored the `false` would pick it on the
        # numbers alone and the proof would not be about a coincidence of ordering.
        chains = [f"denied-{i}" for i in range(4)]
        served = await _turns_for(fleet, "m1", chains, tools=True)

        assert set(served) == {"silent"}, (
            f"SPEC-E2: a tools request reached a box whose own engine answered `tools: false` "
            f"(served {served}). The denial was read as a preference, not a disqualification."
        )
        assert _asks(fleet, "denier") == [], (
            f"SPEC-E2: the machine that answered `tools: false` was asked about {_asks(fleet, 'denier')}. "
            "The exclusion never reached it, so the caller's 200 is hiding an attempt the ruling forbids."
        )
        assert sorted(_asks(fleet, "silent")) == sorted(chains), (
            f"The box that stayed silent was asked about {_asks(fleet, 'silent')} instead of all four "
            f"denied turns ({chains}) — the fleet had nowhere else to go and did not go there."
        )


async def test_a_machine_ruled_out_for_one_request_is_not_ruled_out_of_the_fleet() -> None:
    """The control on the proof above, in the same fleet.

    The same two boxes, asked the same number of plain turns — no `tools` in the body, so nothing was
    declared and the denial has nothing to say about the request. The denying box must take this traffic
    (it is the faster one, and now nothing rules it out). Without this, the empty log in the proof above
    would only show a box that never gets traffic at all: an excluded candidate and a dead one look
    identical from the outside, and the ruling is specifically that `false` costs candidacy *for this
    request*, not the machine's place in the fleet.
    """
    denier = EngineSpec(name="denier", models=("m1",), turn_ms=40, denies=(FLAG,))
    silent = EngineSpec(name="silent", models=("m1",), turn_ms=400)
    async with _fleet(denier, silent) as fleet:
        chains = [f"plain-{i}" for i in range(4)]
        served = await _turns_for(fleet, "m1", chains, tools=False)

        assert set(served) == {"denier"}, (
            f"SPEC-E2: with no requirement declared, the plain turns went to {sorted(set(served))} "
            "instead of the box that answered `tools: false` — the faster box. Its denial is a fact "
            "about tools requests; if it now costs the machine every request, that is a different rule "
            "from the one #64 ruled."
        )
        assert sorted(_asks(fleet, "denier")) == sorted(chains), (
            f"The box that answered `tools: false` was asked about {_asks(fleet, 'denier')} of the "
            f"four plain turns ({chains}) — the disqualification leaked into requests that declared nothing."
        )


# -------------------------------------------------- SPEC-E2: silence keeps, and is not the same as no


async def test_a_fleet_where_nobody_answered_the_capability_is_served_rather_than_refused() -> None:
    """SPEC-E2's reason for existing, measured on the fleet #64 was written for.

    Both boxes advertise one model and neither answers anything on `tools` — which is oMLX's actual
    shape, an engine that publishes no capability surface at all. The asymmetry is the whole rule: if a
    flag nobody answered excluded like an answered `false`, *every* host of this model would be out and
    the caller would get a refusal from a fleet that can serve the request perfectly well. So this is
    the proof that a fleet reporting nothing is a fleet that still answers, read as four served turns
    and a request log with no refusal in it.
    """
    a = EngineSpec(name="opaque-a", models=("m1",), turn_ms=40)
    b = EngineSpec(name="opaque-b", models=("m1",), turn_ms=40)
    async with _fleet(a, b) as fleet:
        chains = [f"blind-{i}" for i in range(4)]
        served = await _turns_for(fleet, "m1", chains, tools=True)

        assert len(served) == 4 and all(s in {"opaque-a", "opaque-b"} for s in served), (
            f"SPEC-E2: a tools request against a fleet that answers nothing on `tools` did not reach a "
            f"box that could serve it: {served}"
        )
        refused = [r for r in await fleet.rows(models=["m1"]) if r.status >= 400]
        assert refused == [], (
            f"SPEC-E2: a fleet that answered nothing on `tools` refused the request: "
            f"{[(r.status, r.error_class) for r in refused]}. Dropping candidates nobody could read is "
            "exactly what would 400 every model on an engine that reports nothing."
        )
        asked = {name: _asks(fleet, name) for name in ("opaque-a", "opaque-b")}
        assert sum(len(v) for v in asked.values()) == len(chains), (
            f"The silent boxes were asked about {asked} instead of the four turns they served — the "
            "traffic that was served did not come from the machines this fleet was about."
        )


async def test_a_fleet_where_every_engine_answered_false_is_refused_without_asking_anyone() -> None:
    """The boundary that makes the proof above a measurement rather than an accident.

    The same rig, one field flipped: both boxes now answer `tools: false`. The refusal the previous proof
    forbids is now the *required* answer — the router's own `400 capability_not_supported`, booked with no
    `server_id` because it is the router's decision and no engine failed — and neither box is asked. That
    pair is what pins the two states apart: a fleet that answered `false` is refused and silent, a fleet
    that answered nothing is served, and the difference between them is the evidence, not the arithmetic.
    """
    a = EngineSpec(name="denied-a", models=("m1",), turn_ms=40, denies=(FLAG,))
    b = EngineSpec(name="denied-b", models=("m1",), turn_ms=40, denies=(FLAG,))
    async with _fleet(a, b) as fleet:
        resp = await _ask(fleet, "m1", "all-denied", tools=True)

        assert resp.status_code == 400, (
            f"SPEC-E2: a fleet where every host answered `tools: false` answered {resp.status_code} "
            f"instead of the router's own refusal: {resp.text}"
        )
        body = resp.json()["error"]
        assert body["code"] == "capability_not_supported", body
        assert FLAG in body["message"], (
            f"The refusal must name the capability the request needed, and it said {body['message']!r}"
        )

        rows = await fleet.rows(models=["m1"])
        assert [(r.status, r.error_class, r.server_id) for r in rows] == [
            (400, "capability_not_supported", None)
        ], (
            f"SPEC-E2: the all-denying fleet's ledger is "
            f"{[(r.status, r.error_class, r.server_id) for r in rows]}; the ruling asks for one null-server "
            "row, because the refusal is the router's decision and no engine failed (#133)."
        )
        for name in ("denied-a", "denied-b"):
            assert _asks(fleet, name) == [], (
                f"SPEC-E2: {name} was asked about {_asks(fleet, name)} although every host had answered "
                "`tools: false` and the router owed the caller its own answer."
            )
