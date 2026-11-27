"""**SPEC-E3** — an answer's source decides what it is worth to a machine.

Design test (#511): the ruling is the specification, and a red test here means the router does not do
what was asked, not that a test got stale.

Ruled in `docs/routing-principles.md`:

    An origin's own answer, or a shipped table measured at that version, may exclude a machine and skip
    a load. An inference read from an engine may cancel a probe and order, never exclude. An operator's
    declared word outranks a probe, and a live answer outranks a stored verdict.

**Decides:** proven-absent removes the machine from candidacy; a guess only reorders it. A route verdict
is one of three inputs — route, capability, load state. — #305, #317, #327, #330

The witnesses are careful about the **decision function** and silent about **candidacy**.
`tests/test_route_matrix.py` feeds the battery a recorded origin reply and asserts the word it stores;
`tests/test_route_knowledge.py` checks which version strings a shipped band covers;
`tests/test_route_gap_memory.py::test_answering_the_route_otherwise_is_positive_knowledge` asserts that a
memory entry appears. None of them asks what a live router **does** with a verdict that is sitting on a
live machine: which box a request is dispatched to, which box is spared the round trip, whether the
exclusion is a fact about one surface or a ban on the whole machine, and what happens when the machine's
own later answer contradicts what its earlier answer said. Those are fleet-level questions, and until
this file the rig could not ask any of them: every `FakeEngine` mounted the same surfaces, so every box
in the design corpus carried the identical answer for every route. A ladder with no rungs.

**The rig adds the shapes** (`EngineSpec.no_routes`, `EngineSpec.probe_blind_routes`, in
`tests/sim_fleet.py`), both spelled with the router's own route names:

* `absent` — answers its own `404` on `/v1/responses`, and its control path agrees. That agreeing pair is
  #310's proven negative, so the battery stores `unsupported` from `origin-answer` **because the box
  behaved that way**, not because a test wrote a row.
* `blind` — mounts the surface and answers a real ask, but refuses the battery's generation-free probe
  (a body that names a model and carries none of that surface's own field) with the same `404`. The
  stored word is identical to `absent`'s; only the engine's live behaviour differs. That is the shape the
  precedence half of the ruling is written against, and the shape #327's pinned-caller exception exists
  to let a router discover.
* `serves` — mounts it. Its verdict is `unmeasured` (`catch_all_200`: the box answers the probe with a
  200 rather than with the schema complaint a real engine would produce), which is what makes the third
  test's comparison a comparison of sources rather than of two engineered words.

Everything asserted below is read from an engine's own request log, because a router that excludes a host
never reaches it, and "never reached" has no ledger row: the row describes the caller's refusal, not the
machine that was spared. Checked by mutation in both directions: neutering
`eligibility.route_absent_servers` (always `{}`) reddens the first two tests — the spared box is asked,
and the refusal that names the source never happens; dropping the live-answer clause inside it reddens the
third, where the box's own answer should have reopened candidacy and does not.
"""
from __future__ import annotations

import httpx
import pytest
from sqlmodel import select

from llm_router.db import get_session_factory
from llm_router.models import RouteVerdict
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

pytestmark = pytest.mark.slow

TURN_MS = 60
# The one surface this file is about. It is in the battery's registry (so a verdict exists to act on),
# it is a surface the router routes traffic on, and it is the one `FakeEngine` already speaks — which is
# why the rig's two new shapes are cut into it rather than onto `/v1/embeddings`, which this rig has no
# handler for at all.
SURFACE = "/v1/responses"
ROUTE = "responses"


def _fleet(*, engines: list, servers: list) -> dict:
    return {
        "engines": engines,
        "servers": servers,
        # One key for the whole fleet: this ruling is about what the router knows about its **machines**,
        # not about which caller is asking. Priority and queue shape are fixed elsewhere.
        "keys": [KeySpec(label="caller")],
        "settings": {"queue_wait_timeout_s": 15.0},
    }


def _engines() -> list:
    """Three boxes, one model each with a different reason to be wanted.

    `m1` is hosted by all three, so a request for it is a choice. `m2` is hosted only by the box the
    verdict rules out, and `m3` only by the mis-read box: for those two the exclusion is total, which is
    the only way to see what an exclusion costs a machine that has nothing else to stand on.
    """
    return [
        EngineSpec(name="serves", models=("m1",), turn_ms=TURN_MS),
        EngineSpec(name="absent", models=("m1", "m2"), turn_ms=TURN_MS, no_routes=(ROUTE,)),
        EngineSpec(name="blind", models=("m1", "m3"), turn_ms=TURN_MS, probe_blind_routes=(ROUTE,)),
    ]


def _servers() -> list:
    return [ServerSpec(name=name, engine=name, max_concurrent=1)
            for name in ("serves", "absent", "blind")]


async def _verdict_rows(fleet) -> dict[tuple[str, str], tuple[str, str]]:
    """What the router has stored about each box, as `(server, route): (verdict, source)`.

    Read from the table rather than from a helper the router hands the UI, because the claim being tested
    is that the **stored** answer is what routing acts on — and, in the last test, that it stays stored
    even after routing has contradicted it.
    """
    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.exec(select(RouteVerdict))).all()
    return {
        (fleet.server_name_of(r.server_id), r.route): (r.verdict, r.source)
        for r in rows if r.server_id in set(fleet.server_ids.values())
    }


def _client_turns(engine) -> list[dict]:
    """The asks this box took from a routed request, on the surface under test.

    The battery's own probe shows up in the same log when the box answers it (`sim_fleet.FakeEngine._gap`
    records the refusal, because "the engine said no" is a fact a design test has to be able to see). The
    two are told apart by the turn marker a routed request carries, exactly as
    `tests/test_design_residency_facts.py` tells a warm-gate probe apart from a client turn.
    """
    return [e for e in engine.asked_on(SURFACE) if e["agent_turn"]]


async def _ask(fleet, short_model: str, *, pinned_to: str | None = None) -> httpx.Response:
    """One ask on the surface, either fleet-wide or pinned to a machine the caller named.

    The pin is spelled with the harness's own server name: `sim_fleet` registers every box as
    `uid-name`, so the prefix a caller has to type is the uid-prefixed one. Overriding `model` through
    `extra` is deliberate — `SimFleet.response` builds the bare uid-namespaced id, and this file is the
    one design test that needs the pinned shape.
    """
    model = fleet.model(short_model)
    extra = {"model": f"{fleet.uid}-{pinned_to}/{model}"} if pinned_to else None
    return await fleet.response("caller", short_model, chain="auth", turn=1, extra=extra)


async def _seed_scores(fleet) -> dict[str, tuple[float, float]]:
    """Make the ruled-out box the *better* machine, so the exclusion has to cost something.

    Without this the test would pass for the wrong reason: a cold fleet scores every box alike, so
    "the traffic went to `serves`" would only prove the tie-break. Giving `absent` the faster history
    (measured latency and throughput, in the router's own registry, as `tests/test_design_state.py`
    seeds them) turns the claim into the one the ruling is actually about — a host the origin proved
    cannot answer this surface is out of the running **even when it is the best host on every other
    measure**. Drop the exclusion and the faster box takes the traffic; the mutation check says so.
    """
    from llm_router.routing.metrics import metrics_registry

    metrics_registry.get(fleet.server_ids["absent"]).update(tps=400.0, latency_ms=60.0, ok=True)
    metrics_registry.get(fleet.server_ids["serves"]).update(tps=40.0, latency_ms=900.0, ok=True)
    return {
        name: (round(rt.ewma_latency_ms, 1), round(rt.ewma_tps, 1))
        if rt else (None, None)
        for name, rt in ((n, metrics_registry.peek(fleet.server_ids[n]))
                         for n in ("absent", "serves"))
    }


# --------------------------------------------------------------------------- the exclusion
async def test_a_route_its_own_engine_proved_absent_takes_that_machine_out_of_the_running_for_that_route():
    """SPEC-E3 / #327 with routing authority from #330: a proven-absent host is not a candidate.

    #311 used to let such a host stay in the candidate set and skip it only when dispatching would cost a
    load, so a resident model on a host with no such route was still dispatched and still answered the
    engine's own `404`. #327 moved the decision into candidacy. The measurement here is therefore negative
    and it is read on the spared box: not "the caller saw a 404 from it" but "its engine was never asked".
    """
    async with sim_fleet(**_fleet(engines=_engines(), servers=_servers())) as fleet:
        stored = await _verdict_rows(fleet)
        assert stored[("absent", ROUTE)] == ("unsupported", "origin-answer"), stored
        assert stored[("serves", ROUTE)][0] == "unmeasured", stored
        scored = await _seed_scores(fleet)

        answers = [await _ask(fleet, "m1") for _ in range(4)]
        assert all(r.status_code == 200 for r in answers), [r.status_code for r in answers]
        assert {r.json()["served_by"] for r in answers} == {"serves"}, (
            f"the traffic went to {[r.json()['served_by'] for r in answers]} although "
            f"`absent` was the faster box ({scored}); the verdict should have taken it out "
            f"of candidacy for {SURFACE}."
        )

        # The machine the verdict rules out is spared the round trip entirely: its log holds the battery's
        # probe and nothing else. Under the #311 shape it would hold four client turns and four 404s.
        for name in ("absent", "blind"):
            turns = _client_turns(fleet.engine(name))
            assert turns == [], f"{name} was dispatched {len(turns)} times on {SURFACE}"
        assert _client_turns(fleet.engine("serves")), "no box answered the surface at all"

        # And the exclusion is a fact about one surface, not a ban on the machine: the chat floor is not in
        # the battery's registry, so it has no verdicts and proves nothing (#327's own boundary). The box
        # that cannot take a `/v1/responses` ask still serves a chat turn on a model only it hosts.
        chat = await fleet.chat("caller", "m2", chain="chat", turn=1)
        assert chat.status_code == 200, chat.text
        assert chat.json()["served_by"] == "absent", chat.json()
        assert fleet.engine("absent").asked_on("/v1/chat/completions"), "the excluded box was never routable"


async def test_a_surface_every_host_is_ruled_out_of_is_refused_by_naming_who_ruled_them_out():
    """SPEC-E3 / #330 scope 7: the exclusion is allowed to refuse, and the refusal names its source.

    Same ruling, the other failure shape. When every machine hosting the model is ruled out, the honest
    answer is a `404 endpoint_not_supported` that says *which* verdict said no and what would replace it —
    not a transport failure, and not a dispatch that spends a slot collecting an engine `404`. m3 is the
    case that makes the exclusion total: its only host is the box the battery proved cannot answer.
    """
    async with sim_fleet(**_fleet(engines=_engines(), servers=_servers())) as fleet:
        resp = await _ask(fleet, "m3")
        assert resp.status_code == 404, resp.text
        body = resp.json()["error"]
        assert body["code"] == "endpoint_not_supported", body
        assert "blind" in body["message"], body
        # The sentence has to say who decided, because the fix differs: a probe finding is an engine
        # question, a shipped claim is a router question. Both readings name *Refresh models*.
        assert "Refresh models" in body["message"], body
        assert _client_turns(fleet.engine("blind")) == [], "the refusal dispatched to the ruled-out box anyway"

        # No ledger row, and that is the honest half: this refusal is a fact about candidacy, not an
        # attempt. #133's null-server row exists for refusals that happened *while* admitting
        # (queue_full, queue_timeout, capacity), and inventing a row here would put a phantom request in
        # the analytics for a dispatch the router deliberately never ran.
        rows = await fleet.rows(models=["m3"])
        assert rows == [], [(r.status, r.error_class, r.server_id) for r in rows]


# --------------------------------------------------------------------------- the precedence
async def test_the_engines_own_live_answer_outranks_the_stored_verdict_that_ruled_it_out():
    """SPEC-E3's precedence half (#233's memory over #327's exclusion), measured as traffic.

    `blind` is stored as `unsupported` from `origin-answer` — the identical claim the previous two tests
    acted on — but it is a mis-read box: it mounts the surface and answers it, and only the battery's
    generation-free probe ever told it otherwise. A witness can assert that a memory entry exists; what
    the ruling has to survive in a fleet is that the stored claim stops costing this machine its traffic
    as soon as the machine has answered for itself. The pinned ask is not a shortcut around the rule:
    #327's pinned-caller exception is the router's only way to meet a host its own verdict excluded, so
    "a caller named the machine, and the machine answered" is exactly the evidence the ruling ranks above
    a stored word.
    """
    async with sim_fleet(**_fleet(engines=_engines(), servers=_servers())) as fleet:
        stored = await _verdict_rows(fleet)
        assert stored[("blind", ROUTE)] == ("unsupported", "origin-answer"), stored

        before = await _ask(fleet, "m3")
        assert before.status_code == 404, before.text
        assert _client_turns(fleet.engine("blind")) == []

        pinned = await _ask(fleet, "m3", pinned_to="blind")
        assert pinned.status_code == 200, pinned.text
        assert pinned.json()["served_by"] == "blind"
        assert len(_client_turns(fleet.engine("blind"))) == 1

        after = await _ask(fleet, "m3")
        assert after.status_code == 200, after.text
        assert after.json()["served_by"] == "blind"
        assert len(_client_turns(fleet.engine("blind"))) == 2, "the reopened candidacy never took a request"

        # Outranked, not rewritten. Dispatch is not a writer of verdicts (#239's rule, guarded as a grep in
        # `tests/test_route_matrix.py`), so the row the UI still shows is the one the probe produced — this
        # test is the other half of that guard: the stored word survived, and it stopped being obeyed.
        again = await _verdict_rows(fleet)
        assert again[("blind", ROUTE)] == ("unsupported", "origin-answer"), again
