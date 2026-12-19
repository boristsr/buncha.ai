"""**SPEC-Q2** — the start-now door, measured on machines that actually boot.

Design test (#522): the ruling is the specification, and a red test here means the router does not do
what was asked, not that a test got stale.

Ruled in `docs/routing-principles.md`:

    A request is queued only where no eligible candidate can begin it this instant; a full queue at one
    candidate falls through to the next rather than becoming the answer.

**Decides:** fullness at the first-choice machine is not a refusal, and a busy candidate stays a
fallback — the walk reorders, it never drops a machine a flaky peer would have cost the caller. It
answers "may this be parked", not "should this start cold rather than wait for the warm one": that
trade is #475. — #314

What already exists is careful, and it is not this. `tests/test_start_now_admission.py` measures the
predicate (`_can_start_now` on hand-written `ServerModel` rows) and the sort (`_prefer_startable` on
`Choice` objects the test built); `tests/test_startability.py` measures the seven-state read;
`tests/test_warm_wait_shadow.py` and `tests/test_shared_backlog_shadow.py` measure what the order
would have *cost*. None of them boots a machine that holds a model, so none can answer the three
questions the rule is about:

* **Which box was asked?** A sort returning `[b, c, a]` is a statement about a list. An engine's own
  timeline is a statement about the fleet: this box received this conversation, that one never did.
* **Was anything parked?** `queue_wait_ms` on the ledger row is the router's own answer to "was this
  request queued", and it is the only read that separates *hopped* from *parked* — the two outcomes the
  rule distinguishes and a comparator test cannot see at all.
* **Was a load paid?** A candidate passed over before the slot is grabbed pays nothing; a candidate
  reached pays whatever its engine charges. `tests/test_design_prewarm.py` already found the same
  trap in its own rig ("with #314's startability door open, a cold idle candidate tends to *take* a
  request rather than let it park, which is the right behaviour and would erase the premise") and
  resolved it by parking waiters below HTTP. This file goes the other way: it puts the door in charge
  on purpose and measures what it does.

**The rig adds one thing**: `EngineSpec.loaded`. Residency here is a state the *engine* states — a box
that booted holding `m1` answers `loaded` for it on `/api/v0/models`, and the router reaches
`ModelStatus.ready` by reading that answer. The existing witnesses write the premise
(`_set_status(server_b, model_b, ModelStatus.unloaded)`, `sched.active = 1`) and then test against it;
a door whose warm side was declared by the test is a door tested against the test.

**The five claims**, each measured on traffic, and the mutation that reddens that claim and only that
claim (each was run against the shipped code before it was written down):

1. A busy first choice does not park the request: it is served on the box the score ranks *behind*,
   with `queue_wait_ms == 0`. Mutation: make `_prefer_startable` return the list untouched.
2. The startable group keeps its own ranked order — the best-ranked machine that can start is served
   first, then the next. Mutation: reverse the order inside the startable group.
3. The reordering never drops a machine: when nothing can start, the busy machines are still walked
   and the caller is parked and served, not refused. Mutation: make the door *filter* rather than
   reorder.
4. A box that would have to load the model cannot begin this request, so the busy warm machine keeps
   it and the cold idle one pays nothing. Mutation: drop the residency clause from `_can_start_now`.
5. (#876) An order that goes stale *mid-walk* is re-read at the park point: a machine the order still names
   first, once it can no longer take the request, is stepped past and the caller is *started* on the next
   box with `queue_wait_ms == 0`, with the stepped-past machine recorded on the row as a hop. Mutation:
   never decline the park (`routing/scheduler.py::acquire_slot` ignores `startable_elsewhere`). Its four
   clauses — the forward-only read, the headroom read, the residency hold-back, and which callers are asked
   at all — are pinned clause by clause in `tests/test_start_now_spread.py`, and claim 5 explains why this
   file hands the stale order over rather than racing two arrivals to produce it (#226).

The ruled sentence's other half — *a full queue falls through rather than becoming the answer* — is claimed
here only for the park point (claim 5). The **refusal** half is not, and saying why is part of this file's
job. #393's SPEC-R1 retired the per-machine waiting cap (`ServerScheduler.queue_full`, gone since
2026-11-27), so `queue_full` is now raised only by the **fleet's** line
(`scheduler_registry.global_queued()`) or one credential's share of it (#342's `key_waiting`), and
`acquire_slot` checks that bound only when it has to *park*: a candidate with a free slot grabs it first.
Under those rules a refusal at one candidate is a refusal at every candidate that must queue, which is what
`test_start_now_admission.py::test_every_full_candidate_answers_queue_full_after_the_fleet_was_tried`
and `test_design_queue_shape.py::test_a_caller_is_turned_away_only_when_the_fleet_bound_is_reached`
already measure. A rig could not give that clause a mutation of its own without also disabling the door, so
it is guarded as behaviour — and #876 changed none of it: the spread it adds happens before the depth
bounds are read, because a request that is about to start somewhere is not waiting for a place.

What #475 ruled stays out: `routing/warm_wait.py` and `tests/test_warm_wait_shadow.py` record both
sides of a start-now/wait-for-warm admission, and the *balance* between them is an open decision
ticket. Nothing here prices a wait against a re-prefill. See `tests/sim_fleet.py`.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.models import ModelStatus, Server, ServerModel
from buncha_ai.routing.log_writer import flush_logs
from buncha_ai.routing.metrics import metrics_registry
from buncha_ai.routing.scheduler import scheduler_registry
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet, wait_until

pytestmark = pytest.mark.slow

# The three boxes are the same model on three machines whose measured speeds differ by 4x, so the
# score has an opinion and the door has to beat it. `fast` is deliberately the busiest one in every
# rig below: the failure #314 was written against is the good machine being the busy one.
FAST_MS, MID_MS, SLOW_MS = 250, 1000, 1500

KNOBS = {
    # Residency is stated by the engine here (`EngineSpec.loaded`), so the gate should not need to
    # probe — but a probe that timed out into `loading` would quietly make these boxes unstartable
    # and turn every test below into a proof of #103.
    "warm_probe_timeout_s": 5.0,
    "warm_probe_wait_s": 5.0,
    "warm_wait_timeout_s": 5.0,
    # Where a request *is* parked, it has to be served. Generous so a `504` can only mean the queue
    # was not served, never that the rig was impatient.
    "queue_wait_timeout_s": 20.0,
    # Every rig below parks several holder turns on a box on purpose, and all of them share one
    # credential. #342's per-key waiting bound (default 8) is not what any test here is about, and a
    # refusal from it would read as a SPEC-Q2 failure.
    "queue_per_key_depth": 32,
}


def _fleet(*, speeds: tuple[int, int, int] = (FAST_MS, MID_MS, SLOW_MS), **overrides) -> dict:
    """One model, three machines that all boot holding it, each a family that publishes load state."""
    settings = dict(KNOBS)
    settings.update(overrides)
    return {
        "engines": [
            EngineSpec(name=name, models=("m1",), turn_ms=turn_ms, swap_ms=0, loaded="m1", native_load_state=True)
            for name, turn_ms in zip(("fast", "mid", "slow"), speeds, strict=True)
        ],
        # `single_model_mode` and `engine_type` together are what put a box in front of #103's gate and
        # let discovery read its own load-state answer; both are the shape `SPEC-E1`'s rig uses.
        "servers": [
            ServerSpec(name=name, engine=name, max_concurrent=1, single_model_mode=True, engine_type="lmstudio")
            for name in ("fast", "mid", "slow")
        ],
        "keys": [KeySpec(label="caller")],
        "settings": settings,
    }


def _named(fleet, box: str, short_model: str) -> str:
    """The caller-naming form `<server>/<model>` (§6.8), which resolves to exactly one candidate.

    Used to load one named machine deliberately: a hard route is one candidate, so the door is not what
    admits these turns — they queue where the caller put them, which is how a rig holds a box busy
    *without* asking the door to keep it busy. Every measured request below names nothing, so it is an
    ordinary three-candidate request whose order the door is free to change.
    """
    # `sim_fleet` writes every row name `uid`-namespaced, so this is the name the router matches the
    # prefix against (`eligibility` compares `s.name == prefix`), not the rig's short label.
    return f"{fleet.uid}-{box}/{fleet.model(short_model)}"


async def _warm_the_fleet(
    fleet, boxes: tuple[str, ...] = ("fast", "mid", "slow"), *, ranked: tuple[str, ...] | None = None
) -> dict[str, tuple[float, float]]:
    """Give every box a measured history, earned rather than written.

    Each turn names its machine, so the fleet *earns* its numbers instead of a rig declaring them:
    `rank_candidates` then ranks these boxes on latency and throughput the router measured itself.
    Returns the figures read back afterwards, so each test states its premise as the router's own
    numbers rather than as `FAST_MS`.

    `ranked` is the order the test needs the score to hold. Naming the machine is what makes it
    earnable in that order: an unnamed warm-up would be the door's to route, and the premise would be
    whatever the mechanism under test happened to do. Pass `ranked=None` for a rig whose boxes are
    deliberately identical.
    """
    out: dict[str, tuple[float, float]] = {}
    for box in boxes:
        resp = await fleet.chat("caller", "m1", chain=f"warm-{box}", turn=1, extra={"model": _named(fleet, box, "m1")})
        assert resp.status_code == 200, resp.text
    for box in boxes:
        rt = metrics_registry.peek(fleet.server_ids[box])
        assert rt is not None and rt.ewma_latency_ms is not None and rt.ewma_tps is not None, (
            f"{box} has no measured history after a served turn: the score below has nothing to rank"
        )
        out[box] = (round(rt.ewma_latency_ms, 1), round(rt.ewma_tps, 1))
    if ranked:
        lats = [out[b][0] for b in ranked]
        assert lats == sorted(lats) and len(set(lats)) == len(lats), (
            f"the measured latencies are not the order this rig needs for {ranked}: {out}"
        )
    return out


async def _hold_box_busy(fleet, box: str, *, turns: int, chain: str) -> list[asyncio.Task]:
    """Put `turns` turns on one named box and return once its engine is actually mid-turn.

    The wait is not cosmetic: `_can_start_now` reads the scheduler's live counters, so asking before
    the holder is admitted would leave the box startable and make the premise untestable. Every turn
    here is a hard route, so they queue on this box and nowhere else.
    """
    tasks = [
        asyncio.create_task(
            fleet.chat("caller", "m1", chain=f"{chain}{n}", turn=1, extra={"model": _named(fleet, box, "m1")})
        )
        for n in range(1, turns + 1)
    ]
    await wait_until(
        lambda: any(e["agent_turn"] and e["end"] is None for e in fleet.engine(box).timeline),
        timeout=10.0,
        message=f"{box}: no turn reached its engine",
    )
    return tasks


def _chains_served(engine, chain: str) -> int:
    """How many times this box's own engine was asked for `chain` — the fleet-side read.

    Counted from the engine's timeline rather than from a response body, because the claim is about a
    box the caller never reached: a candidate the walk passed over before the slot is grabbed leaves no
    row, no attempt, and no ask anywhere in the fleet.
    """
    return sum(1 for e in engine.timeline if e["chain"] == chain and e["agent_turn"])


async def _plain_rows(fleet, *, short_model: str = "m1") -> list:
    """This fleet's ledger rows for requests that named no machine, oldest first.

    `model_requested` is the model id the caller itself sent, so the named turns used to load a box
    deliberately (`<server>/<model>`) are a different id and drop out. What is left is exactly the
    ordinary multi-candidate requests the tests below measure, and `queue_wait_ms` on those rows is the
    router's own answer to "was this request parked" — the read that separates a hop from a park.
    """
    await flush_logs()
    return [r for r in await fleet.rows(models=[short_model]) if str(r.model_requested) == fleet.model(short_model)]


async def _verdicts(fleet) -> dict[str, dict[str, ModelStatus]]:
    """What the router has *stored* about each box: `{server: {model: status}}`.

    Read from the table, not from the rig: the premise of every test below is residency the router
    reached by reading an engine's own answer, and a premise the test wrote would be the same
    fabrication the function-level witnesses are guilty of.
    """
    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.exec(select(ServerModel))).all()
    out: dict[str, dict[str, ModelStatus]] = {}
    for row in rows:
        if row.server_id in set(fleet.server_ids.values()):
            out.setdefault(fleet.server_name_of(row.server_id), {})[row.model_id] = row.status
    return out


async def _single_model_flags(fleet) -> dict[str, bool]:
    """Which boxes the router has put in single-model mode, read from its own rows.

    #255 lets discovery turn that flag on by itself, and when it does, #98's model gate refuses a
    cold box at the dispatch and #400's lease holds its resident model. A rig that did not check the
    flag would then be proving those rules while its docstring said it was proving the door.
    """
    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.exec(select(Server))).all()
    return {
        fleet.server_name_of(r.id): bool(r.single_model_mode) for r in rows if r.id in set(fleet.server_ids.values())
    }


async def _drain(*tasks: asyncio.Task) -> None:
    """Await the holder turns, and fail if any of them did not actually complete."""
    responses = await asyncio.gather(*tasks)
    bad = [r.status_code for r in responses if r.status_code != 200]
    assert not bad, f"the turns holding a box busy did not all complete: {bad}"


# --------------------------------------------------------------------------- the four claims
async def test_a_busy_first_choice_serves_on_the_next_box_that_can_begin_it():
    """A full machine is not a refusal, and the request is not parked: it is *started* elsewhere.

    `fast` is the machine the score prefers — it earns the best latency and throughput of the three —
    and it is also the machine that is mid-turn with another caller queued behind it. With #314's door
    in the walk the request goes to `mid`, which can begin it this instant, and pays no queue at all.
    With the door made a no-op the walk keeps the scored order, finds no slot at `fast`, and parks the
    caller there: the mutation reddens this test on both of its reads at once — the box, and the wait.
    """
    async with sim_fleet(**_fleet()) as fleet:
        earned = await _warm_the_fleet(fleet, ranked=("fast", "mid", "slow"))
        stored = await _verdicts(fleet)
        m1 = fleet.model("m1")
        assert all(stored[b][m1] is ModelStatus.ready for b in ("fast", "mid", "slow")), (
            f"a box is not stored resident, so the door below is deciding on something other than a "
            f"booted engine saying `loaded`: {stored}"
        )

        holders = await _hold_box_busy(fleet, "fast", turns=4, chain="hold")
        try:
            resp = await fleet.chat("caller", "m1", chain="measured", turn=1, history=True)
            assert resp.status_code == 200, resp.text
            served = resp.json()["served_by"]

            assert served != "fast", (
                f"the request went to the box that could not begin it ({served!r}); the fleet's own "
                f"numbers rank it first ({earned}) and it had no slot, which is exactly the case "
                "_prefer_startable exists to reorder"
            )
            assert _chains_served(fleet.engine(served), "measured") == 1, (
                f"the response says {served!r} but that box's engine never saw the chain"
            )
            assert _chains_served(fleet.engine("fast"), "measured") == 0, (
                "the busy box was asked for the measured chain: the walk reached a machine that "
                "could not begin the request before it reached one that could"
            )

            rows = await _plain_rows(fleet)
            assert len(rows) == 1, [(r.status, r.model_requested, r.server_id, r.queue_wait_ms) for r in rows]
            row = rows[0]
            assert not row.queue_wait_ms, (
                f"the row says this request waited {row.queue_wait_ms} ms for a slot: it was parked, "
                "and the ruled sentence is that a request is queued only where no candidate can begin "
                "it this instant"
            )
            assert row.server_id == fleet.server_ids[served], (
                f"the ledger credits the request to server {row.server_id} while the engine read says "
                f"{served!r} ({fleet.server_ids})"
            )
        finally:
            await _drain(*holders)


async def test_the_startable_boxes_are_walked_in_ranked_order_best_first():
    """Reordering is not a shuffle: inside the startable group the score's order still decides.

    The door moves a group, not a winner. With `fast` held busy the startable group is `mid` then
    `slow`, in the order the router's own measurements put them; two arrivals are therefore served in
    that order, best-ranked first, each taking a free slot. Reversing the group inside
    `_prefer_startable` — which keeps every machine and keeps the busy one last — reddens this test
    and nothing else about the premise.
    """
    async with sim_fleet(**_fleet()) as fleet:
        earned = await _warm_the_fleet(fleet, ranked=("fast", "mid", "slow"))
        assert earned["mid"][0] < earned["slow"][0], (
            f"mid is not the better-measured machine of the two startable ones: {earned}"
        )

        holders = await _hold_box_busy(fleet, "fast", turns=5, chain="hold")
        try:
            # The first arrival is not awaited: its whole point is that it is still in flight on `mid`
            # when the second one is admitted, which is the only moment `mid` is unstartable too.
            first = asyncio.create_task(fleet.chat("caller", "m1", chain="order-a", turn=1, history=True))
            await wait_until(
                lambda: any(
                    e["agent_turn"] and e["end"] is None and e["chain"] == "order-a"
                    for e in fleet.engine("mid").timeline
                ),
                timeout=10.0,
                message="mid never held the first arrival mid-turn",
            )

            second = await fleet.chat("caller", "m1", chain="order-b", turn=1, history=True)
            assert second.status_code == 200, second.text
            assert second.json()["served_by"] == "slow", (
                f"the second arrival went to {second.json()['served_by']!r} with `fast` holding a "
                "queue and `mid` mid-turn: only `slow` could begin it, so the startable group's order "
                "is not what admitted these two"
            )

            resp_first = await first
            assert resp_first.status_code == 200, resp_first.text
            assert resp_first.json()["served_by"] == "mid", (
                f"the first arrival went to {resp_first.json()['served_by']!r} while `mid` was idle, "
                f"resident and better measured than `slow` ({earned}): the group is not being kept in "
                "its scored order"
            )

            rows = await _plain_rows(fleet)
            assert len(rows) == 2, [(r.status, r.server_id, r.queue_wait_ms) for r in rows]
            assert all(not r.queue_wait_ms for r in rows), (
                f"a request that could have been started on a free slot waited instead: "
                f"{[r.queue_wait_ms for r in rows]}"
            )
            assert _chains_served(fleet.engine("slow"), "order-a") == 0
            assert _chains_served(fleet.engine("mid"), "order-b") == 0
        finally:
            await _drain(*holders)


async def test_a_caller_waits_on_a_busy_machine_rather_than_being_dropped_with_it():
    """Where nothing can start, the door stands aside — and every machine is still walked.

    The ruled sentence's second half is that a busy candidate *stays a fallback*: "the walk reorders,
    it never drops a machine a flaky peer would have cost the caller." Here all three boxes are mid-turn
    with a further caller queued behind them, so no candidate can begin the request and
    `_prefer_startable`'s no-op branch is taken. The request is then an ordinary parked one: it waits,
    it is served, and it is not refused. Making the door a *filter* — keep the startable candidates,
    drop the rest — leaves this rig with no candidates at all, and the caller is turned away instead of
    served: the failure #314's own wording forbids.
    """
    async with sim_fleet(**_fleet(speeds=(1400, 1400, 1400))) as fleet:
        await _warm_the_fleet(fleet)

        holders = []
        for box in ("fast", "mid", "slow"):
            holders.extend(await _hold_box_busy(fleet, box, turns=2, chain=f"hold-{box}"))
        try:
            resp = await fleet.chat("caller", "m1", chain="measured", turn=1, history=True)
            assert resp.status_code == 200, (
                f"the caller was refused ({resp.status_code}) by a fleet whose every machine was "
                "mid-turn: SPEC-Q2 keeps those machines in the walk as fallbacks, it does not remove "
                "them because they cannot start this instant"
            )

            served = resp.json()["served_by"]
            assert served in ("fast", "mid", "slow"), resp.text
            assert _chains_served(fleet.engine(served), "measured") == 1

            rows = await _plain_rows(fleet)
            assert len(rows) == 1, [(r.status, r.error_class, r.queue_wait_ms) for r in rows]
            row = rows[0]
            assert row.status == 200 and row.error_class is None, (
                f"the measured request logged {row.status}/{row.error_class}"
            )
            assert row.queue_wait_ms and row.queue_wait_ms > 0, (
                f"the row says {row.queue_wait_ms} ms waited where every machine was busy: this "
                "request took a slot that was already free, so the premise is not the one claimed"
            )

            asked = sum(_chains_served(fleet.engine(b), "measured") for b in ("fast", "mid", "slow"))
            assert asked == 1, f"the measured chain reached {asked} engines' timelines, not one"
        finally:
            await _drain(*holders)


async def test_a_box_that_would_have_to_load_the_model_cannot_begin_the_request():
    """`loadable` is not `able to start now`: the alternative to waiting is a load, and #314 refuses it.

    `warm` boots holding m1 and `cold` boots holding **nothing** while advertising both models, so the
    router learns from each engine's own `/api/v0/models` answer which one can begin m1 — a residency
    fact neither the test nor the router wrote. `cold` is given the better history (a 6× faster turn)
    and `warm` is held mid-turn. The request for m1 waits on the warm machine and is served there, and
    the cold machine pays nothing at all: no ask, no model load, no re-prefill. Drop the residency
    clause from `_can_start_now` and `cold` becomes startable, takes the request, and pays the load —
    which is what this rig's assertions catch.

    The rig has to be built so that the door is the thing doing the refusing. A cold box that boots
    *holding m2* is stopped by other rules before the door ever matters: #255 infers single-model mode
    from "one resident of two advertised", #98's model gate then refuses it, and #400's lease holds its
    resident model — the request lands on the warm machine for reasons this file does not name, and the
    test would pass while proving something else. A box with nothing resident earns no such verdict
    (`single_model_verdict` reports "no settled resident model" and leaves the flag off), has no lease
    to hold, and is refused by one clause only. `cold`'s better history is seeded rather than earned for
    the same reason: earning it would mean routing a turn to the machine whose refusal is under test,
    as `tests/test_design_warmth.py` explains of its own cold box.

    The cost question this leaves open is #475's, not this test's: the wait here is measured, never
    priced against the load the cold box was not made to pay.
    """
    rig = {
        "engines": [
            EngineSpec(
                name="warm", models=("m1", "m2"), turn_ms=1500, swap_ms=500, loaded="m1", native_load_state=True
            ),
            EngineSpec(name="cold", models=("m1", "m2"), turn_ms=250, swap_ms=500, native_load_state=True),
        ],
        "servers": [
            ServerSpec(name=name, engine=name, max_concurrent=1, engine_type="lmstudio") for name in ("warm", "cold")
        ],
        "keys": [KeySpec(label="caller")],
        "settings": dict(KNOBS),
    }
    async with sim_fleet(**rig) as fleet:
        warm, cold = fleet.engine("warm"), fleet.engine("cold")
        m1 = fleet.model("m1")

        # `warm` earns its numbers on the model it already holds; `cold`'s are written into the
        # router's own registry so the score prefers the box that cannot begin the request.
        resp = await fleet.chat("caller", "m1", chain="earn-warm", turn=1, extra={"model": _named(fleet, "warm", "m1")})
        assert resp.status_code == 200, resp.text
        metrics_registry.get(fleet.server_ids["cold"]).update(tps=40.0, latency_ms=250.0, ok=True)
        earned = {
            b: (
                round(metrics_registry.peek(fleet.server_ids[b]).ewma_latency_ms, 1),
                round(metrics_registry.peek(fleet.server_ids[b]).ewma_tps, 1),
            )
            for b in ("warm", "cold")
        }
        assert earned["cold"][0] < earned["warm"][0], (
            f"the cold box is not the better-measured machine on latency: {earned}. The score is what "
            "makes this a test of the door rather than of the score"
        )

        stored = await _verdicts(fleet)
        assert stored["warm"][m1] is ModelStatus.ready, f"the warm box is not stored resident: {stored}"
        assert stored["cold"][m1] is ModelStatus.unloaded, (
            f"the cold box is not stored cold for m1: {stored}. Its engine answers `not-loaded` for a "
            "model it is not holding, so §6.9's best-effort `ready` default must not be in this rig"
        )
        # The only asks this box may carry yet are the route matrix's control probes. An agent turn
        # here would mean the cold box was already given work it should not have been given.
        assert cold.agent_turn_count() == 0, (
            f"the cold box served a generation before the measured request: "
            f"{[(e['model'], e['chain']) for e in cold.timeline if e['agent_turn']]}"
        )
        assert not (await _single_model_flags(fleet))["cold"], (
            "the cold box became single-model before the measured request, so #98's model gate would "
            "refuse it at the dispatch and the door would not be what this test is proving"
        )
        assert warm.load_count() == 0 and cold.load_count() == 0, (
            "a box changed resident model during the warm-up phase: the cold box would no longer be "
            "one that has to load anything"
        )

        before = len(cold.timeline)
        holders = await _hold_box_busy(fleet, "warm", turns=3, chain="hold")
        try:
            resp = await fleet.chat("caller", "m1", chain="measured", turn=1, history=True)
            assert resp.status_code == 200, resp.text
            assert resp.json()["served_by"] == "warm", (
                f"the request for m1 went to {resp.json()['served_by']!r}, a box that does not hold m1 "
                f"and would have had to load it ({stored}). The measured speeds ({earned}) are what a "
                "door that read `loadable` as `startable` would chase"
            )

            rows = await _plain_rows(fleet)
            assert len(rows) == 1, [(r.status, r.queue_wait_ms) for r in rows]
            assert rows[0].queue_wait_ms and rows[0].queue_wait_ms > 0, (
                f"the row says {rows[0].queue_wait_ms} ms waited: the request was started on a free "
                "slot, which means something the rig believes is cold was treated as able to begin it"
            )

            # The cold side of the ruling, which only a rig with an engine on it can state: a candidate
            # the door passed over pays nothing, not even an ask. The engine's own timeline is the read,
            # and it is counted as a delta so the earned history above is not mistaken for expenditure.
            assert len(cold.timeline) == before, (
                f"the cold box took {len(cold.timeline) - before} further engine ask(s) for a request it "
                f"never served: {[e['model'] for e in cold.timeline[before:]]}"
            )
            assert _chains_served(cold, "measured") == 0, "the cold box was asked for the measured chain"
            assert not any(e["model"] == m1 for e in cold.timeline), (
                f"the cold box was reached for m1 at all: {cold.served_models()}"
            )
            assert cold.load_count() == 0, (
                f"the cold box changed resident model {cold.load_count()} time(s) to serve a request it "
                "was never given: the load #314 refuses is the whole point of the clause"
            )
        finally:
            await _drain(*holders)


# --------------------------------------------------------------------------- claim 5 (#876)
async def test_a_machine_that_filled_after_the_order_was_built_is_stepped_past():
    """#876: the order is re-read at the park point, because between the two it can go stale.

    Claims 1–4 all have a walk obeying an order that was true when it was built. #870 measured the case
    where it stops being true mid-walk: two arrivals scored in the same instant both see the same free slot
    on the same machine, one takes it, and the other joins that machine's queue — 903 ms paid for a slot the
    fleet did not need to spend — while the idle machine keeps its scheduler. #314's reordering cannot help,
    because the reorder already happened. #876 takes the same read a second time, at the instant the request
    would join the line: this box cannot begin the request, a candidate still ahead can, so step past
    (`proxy/router.py::_park_is_owed_elsewhere`, `routing/scheduler.py::acquire_slot` raising
    `StartableElsewhere`).

    Ruled 2026-12-19 (option A, #876 comment 27090): *"if theres a free machine, a new request should hit
    it, unless theres some residency pinning"*, and *"unless theres some kind of compelling reason to hold
    it for a server, then it makes no sense to wait"*. This request shares no conversation with anything and
    no residency is in the rig, so what is measured is the ruling's default, which is the spread; the
    "unless" and the boundaries of "can begin now" are pinned clause by clause — each with its own mutation
    — in `tests/test_start_now_spread.py`.

    **The rig supplies the staleness; it does not race for it.** #226 forbids a design test from sleeping
    its way into a premise about one event loop, and an earlier draft of this test tried exactly that (six
    simultaneous arrivals, counted stacks). It is deleted here rather than kept, and what it measured is
    reported: five runs with #876 reverted, **five green** — this machine admits each arrival's ranking and
    grab without yielding to the next, so the stacked order #870 saw in six rounds of forty-four does not
    occur on this fleet at this size. A test that cannot fail when the rule is removed is decoration. So
    the premise is handed over directly: `fast`'s non-blocking grab is made to fail while its own counters
    still advertise a free slot. That is not a fabrication of what any rule decides — `try_acquire` is the
    scheduler's public "can I have it *now*" door, and the state injected is precisely the one the ruling is
    about: the order says this machine, the machine says no. What the test then reads is entirely the
    router's and the engines': which box was asked, whether the caller waited, and what the row recorded.

    Four reads, and the mutation that reverts #876 reddens all four at once (measured 5 runs, 5 red):

    * `fast`'s own engine was never asked for the measured chain — the walk stepped past it;
    * the row credits `mid`, and its `queue_wait_ms` is 0: the request was **started**, not parked, which
      is the half no comparator test can see (`docs/routing.md` §5 calls the same distinction the reason
      this file exists);
    * the row carries `fast` in #609's `queue_full_skipped_ids`, so the machine stepped past is countable
      on the row the spread produced, and `mid` is not;
    * `mid` served it, so no machine was dropped: SPEC-Q2's *"the walk reorders, it never drops"* still
      holds after a fall-through.
    """
    async with sim_fleet(**_fleet()) as fleet:
        earned = await _warm_the_fleet(fleet, ranked=("fast", "mid", "slow"))
        stored = await _verdicts(fleet)
        m1 = fleet.model("m1")
        assert all(stored[b][m1] is ModelStatus.ready for b in ("fast", "mid", "slow")), stored

        fast_id = fleet.server_ids["fast"]
        fast_sched = scheduler_registry.peek(fast_id)
        assert fast_sched is not None, "the box the order prefers has no scheduler to make stale"
        real_try_acquire = fast_sched.try_acquire
        # The injection, and the state it stands for: `fast` was startable when §5 built the order — its
        # counters still say so, which is why the order still names it first — but the slot is gone by the
        # time the walk reaches for it, exactly as it was for the second of #870's two simultaneous
        # arrivals. Nothing here tells the walk that `mid` exists or where to go.
        fast_sched.try_acquire = lambda *a, **kw: False  # type: ignore[method-assign]
        try:
            resp = await fleet.chat("caller", "m1", chain="measured", turn=1, history=True)
            assert resp.status_code == 200, (
                f"the request a machine could not take was refused ({resp.status_code}) rather than "
                f"walked on: {resp.text}. A spread is a hop, and a hop ends the walk only when the "
                "candidate list does"
            )
            served = resp.json()["served_by"]
            assert served != "fast", (
                f"the spread was addressed to {served!r}, the machine that could not take the request, "
                f"even though the walk had {earned} to rank on and {served!r} had a free slot"
            )
            assert _chains_served(fleet.engine("fast"), "measured") == 0, (
                "the machine the walk stepped past was asked for the chain anyway: a spread that spends "
                "an engine attempt is a retry, and a retry is what #876 exists to avoid"
            )
            assert _chains_served(fleet.engine(served), "measured") == 1

            rows = await _plain_rows(fleet)
            assert len(rows) == 1, [(r.status, r.queue_wait_ms, r.server_id) for r in rows]
            row = rows[0]
            assert row.server_id == fleet.server_ids[served], (
                f"the ledger credits the request to server {row.server_id}, not to {served!r} "
                f"({fleet.server_ids})"
            )
            assert not row.queue_wait_ms, (
                f"the row says this request waited {row.queue_wait_ms} ms for a slot while {served!r} "
                "had one free: that is the 903 ms #870 measured, and the ruling is that it is not what "
                "a free machine is for"
            )
            hops = (row.queue_full_skipped_ids or "").split()
            assert str(fast_id) in hops, (
                f"#609's hop record does not name the machine that was stepped past: "
                f"{row.queue_full_skipped_ids!r}. Without it a spread is invisible on the row it produced, "
                "which is the gap #609 was opened for"
            )
            assert str(fleet.server_ids[served]) not in hops, (
                f"the row blames {served!r} for its own hop: {row.queue_full_skipped_ids!r}. "
                "`queue_guard.py`'s SPEC-Q2 pass reports a row that does this as a broken record"
            )
        finally:
            fast_sched.try_acquire = real_try_acquire  # type: ignore[method-assign]
