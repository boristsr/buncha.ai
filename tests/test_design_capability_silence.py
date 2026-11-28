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

Checked by mutation, six ways. Re-creating #519 — compute the tier in eligibility, ignore it in the
dispatch sort — reddens the ranking test; reading a flag nobody answered as though it were answered `true`
reddens it again; and keying the tier to *any* report a box made rather than to the flag this request needs
reddens its control, which is the test that keeps the ranking proof from being a preference for the box
that happened to speak up. Three controls run the other way and leave this file green: capability exclusion
neutered (nothing here denies a flag, so the file must not notice), the profile pool strategies' tier
neutered (no profile here), and the warm tier dropped from the same sort (both boxes are ready, so the
proof is not about warmth). A proof that survived any of those would be rewritten, not kept.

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


async def _turns_for(fleet, short_model: str, chains: Sequence[str], *, tools: bool) -> list[str]:
    """Ask for `short_model` once per chain, and report which box answered each one."""
    served: list[str] = []
    for chain in chains:
        extra = {"tools": TOOLS} if tools else None
        resp = await fleet.chat("caller", short_model, chain=chain, turn=1, extra=extra)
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
