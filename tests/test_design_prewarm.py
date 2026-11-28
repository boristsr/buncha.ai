"""**SPEC-M2** — a load is paid because a waiter is standing there.

Design test (#516): the ruling is the specification, and a red test here means the router does not do
what was asked, not that a test got stale.

Ruled in `docs/routing-principles.md`:

    Loads are paid to serve a request that is queued now. Warming ahead of demand is allowed only on a
    machine doing nothing else, targets the model the fleet actually used most, is priced from that pair's
    own history, and stays off until an operator asks.

**Decides:** idle-time warming is legitimate; speculative loading under queue pressure is not. — #313, #334

`tests/test_prewarm.py` is a careful file and it states its own limit in its header: **"No engine is
booted here: `warmth`'s probe client is replaced by a stub that records what was asked."** That is the
right instrument for what it claims — whether an engine was asked, and what the ledger says afterwards —
and it is silent about the two claims that are about the engine rather than about the decision:

* **Did the warming buy residency?** An idle-time load exists so that the *next real request* pays no
  warm gate. A stub engine never becomes resident, so no follow-up turn can be cheaper because of the
  act. The corpus has never measured a client turn reading an empty `warm_gate_ms` as the **consequence**
  of a pre-warm — which is the only reason #334 scope 7 ("take a free slot, run the gate, give the slot
  back") is worth a loop at all.
* **Was the machine genuinely idle?** Every suppression witness drives the scheduler's counters by hand
  (`sched.try_acquire(...)`). That is the right check for the counters, but the ruling is about a live
  machine serving someone else's turn, so the proof has to be that such a box takes **no** extra ask,
  read off its own request log.

So the boxes below are booted engines, and every claim is read from them or from the ledger. They are
opaque (`native_load_state=False`) and `single_model_mode`, which is the shape that makes the act
visible: a box that answers nothing has no way to become resident except the gate's 1-token probe, so an
idle-time load *is* an engine request with no client marker on it — #103's probe, asked by nobody.
Residency is lost the way a real machine loses it (the router's own warm proof ages out — `warm_valid_s`,
a shipped mechanism and exactly the state a pre-warm exists for), never by the test editing a row. And
every pair the pass may act on is priced by its own history: a served turn that paid a non-zero gate,
which is the same window `median_warm_gate_ms` reads.

`prewarm_interval_s` is raised to an hour so the fleet's own `prewarm_loop` never fires: every pass in
this file is the same `prewarm_once()` call the cadence makes, driven by the test at a known moment.

Checked by mutation: a pass that ignores `prewarm_enabled` reddens the off/on contrast; a pass that does
not write its row reddens the row claim; a pass that leaves the warmth it just bought unpublished reddens
the follow-up turn; a machine declared idle while it is mid-turn reddens the busy test; dropping the
backlog skip reddens the waiter test; folding an unpriced pair into "free" reddens the unpriced test. A
proof that stays green under those is deleted, not kept.
"""
from __future__ import annotations

import asyncio

import pytest

from llm_router.db import get_session_factory
from llm_router.models import PREWARM_LOAD, Server
from llm_router.routing import warmth
from llm_router.routing.prewarm import prewarm_once
from llm_router.routing.scheduler import scheduler_registry
from sim_fleet import (
    EngineSpec,
    KeySpec,
    ServerSpec,
    drop_waiters,
    patched_settings,
    sim_fleet,
    wait_until,
)

pytestmark = pytest.mark.slow

# The pass acts only on a pair it can price, and pricing reads non-zero `warm_gate_ms` off this
# server+model's own served rows. A cold opaque box pays exactly that on its first turn — the gate's
# probe *is* the load — and `swap_ms` makes that window a measurement rather than a rounding error.
# `LONG_TURN_MS` outlives the warm proof a turn earns, which is how the busy-machine proof gets a box
# that is genuinely working while the router believes it cold.
SWAP_MS, TURN_MS, LONG_TURN_MS = 400, 120, 2200

KNOBS = {
    # The gate's probe is the mechanism that makes residency true here, so it has to be allowed to
    # finish rather than time out into `loading`.
    "warm_probe_timeout_s": 5.0,
    "warm_probe_wait_s": 5.0,
    "warm_wait_timeout_s": 5.0,
    # `max(1.0, warm_valid_s)` is the floor this process puts on its own warm proof. At the floor a box
    # that served a model and then did nothing stops being believed resident after one second: that is
    # the state a pre-warm exists for, and it keeps the file from waiting minutes. The shipped value is
    # pinned from the field default by `tests/test_docs_currency.py`.
    "warm_valid_s": 1.0,
    # The cadence must never fire on its own: every pass in this file is driven explicitly, so an
    # "asked / did not ask" assertion can name the one call that made the difference.
    "prewarm_interval_s": 3600.0,
    # #333's ping-pong axis and #400/#478's lease are minutes by default, and both *refuse* or *defer*
    # a swap. They belong to SPEC-M3/M4's measurements, not here: a load withheld by a cooldown would
    # read as this file's rule holding. #103's gate — the thing that earns residency — is left on.
    "model_swap_cooldown_s": 0.0,
    "model_lease_idle_release_s": 0.0,
    "queue_wait_timeout_s": 20.0,
}

# How long to wait for the warm proof to age out, at the `warm_valid_s` floor of 1.0 s.
COLD_S = 1.3


def _fleet(*, engines: tuple[EngineSpec, ...], servers: tuple[ServerSpec, ...]) -> dict:
    """A booted fleet with pre-warm off, so the only switch a test has is the one it patches."""
    return {
        "engines": list(engines),
        "servers": list(servers),
        "keys": [KeySpec(label="caller")],
        "settings": dict(KNOBS),
    }


def _box(name: str, models: tuple[str, ...], *, max_concurrent: int = 1,
         turn_ms: int = TURN_MS, **engine_kw) -> tuple[EngineSpec, ServerSpec]:
    """One opaque single-model engine, and the machine that stands for it.

    `native_load_state=False` is the whole point: a box with the flag on can answer "I hold this" and
    the router would believe it without ever asking, which would leave nothing for a pre-warm to prove.
    `turn_ms` is overridable because the busy-machine proof needs a turn that outlives the warm proof.
    """
    return (EngineSpec(name=name, models=models, turn_ms=turn_ms, swap_ms=SWAP_MS, **engine_kw),
            ServerSpec(name=name, engine=name, single_model_mode=True,
                       max_concurrent=max_concurrent))


def _asks(engine, model: str) -> list[dict]:
    """The router's own asks of this box for `model` — client turns and the model-less probe out.

    Same distinction `tests/test_design_residency_facts.py` draws: the gate's probe carries no turn
    marker, so an unmarked ask is exactly "the router asked, and no caller was waiting for it". Counting
    the timeline whole would let a caller's own load stand in for the pre-warm's.
    """
    return [e for e in engine.timeline if not e["agent_turn"] and e["model"] == model
            and not e.get("gap")]


def _inflight(engine, model: str) -> list[dict]:
    """Asks this box is *still* working on — logged, and not yet ended."""
    return [e for e in engine.timeline if e["model"] == model and e["end"] is None]


async def _server_row(server_id: int) -> Server:
    factory = get_session_factory()
    async with factory() as session:
        row = await session.get(Server, server_id)
    assert row is not None
    return row


async def _backlog() -> dict[str, int]:
    """What the router itself believes is queued, `{engine model: waiting}` — the reader the pass uses.

    Asserted on the router's own fact rather than on a client-visible status code, because "a waiter is
    standing there" is precisely what `prewarm_once` consults before it decides to load anything.
    """
    return {b.model: b.waiting for b in scheduler_registry.backlog_by_model() if b.model}


async def _prewarm_rows(fleet, short_model: str) -> list:
    rows = await fleet.rows(models=[short_model])
    return [r for r in rows if r.error_class == PREWARM_LOAD]


async def _flush(fleet, *short_models: str) -> list:
    """Push the batched log writer out to the database, and hand back the rows.

    The pass's first act is `most_used_models`, a query over the ledger. `enqueue_log` batches, so a
    pass run straight after a served turn can see no demand at all and return 0 at `no_demand` — green
    for every rule this file claims and for none of them. Every pass here is preceded by this.
    """
    return await fleet.rows(models=list(short_models) or None)


async def test_an_idle_machine_pays_the_load_the_next_caller_otherwise_pays():
    """The two halves of #334's promise on one booted box, separated only by the switch.

    The first turn on m1 pays the load, and prices the pair. Letting the warm proof age out puts the
    machine in the state a pre-warm exists for — idle, priced, believed cold. With `prewarm_enabled` off
    a pass asks nothing and the next caller still pays the gate; with it on, the pass pays that same
    gate **with no client turn in flight**, records it as its own act, and the caller that arrives next
    rides it. Nothing else about the fleet differs between the two runs, so the difference is the
    setting — which is also the assertion that catches a pass that ignores `prewarm_enabled`.
    """
    engine_spec, server_spec = _box("box", ("m1", "m2"))
    async with sim_fleet(**_fleet(engines=(engine_spec,), servers=(server_spec,))) as fleet:
        box = fleet.engine("box")
        m1, m2 = fleet.model("m1"), fleet.model("m2")
        sid = fleet.server_ids["box"]

        # 1. Earn residency and price the pair. This is the cost the pass is later asked to spend
        #    instead of a caller.
        first = await fleet.chat("caller", "m1", chain="cold", turn=1, history=True)
        assert first.status_code == 200, first.text
        paid = [r.warm_gate_ms for r in await fleet.rows(models=["m1"]) if r.warm_gate_ms]
        assert paid, (
            f"the first turn on m1 paid no warm-gate window ({paid}): an opaque single-model box must "
            "load through the gate, and without that window the pair is *unpriced* — a refusal under "
            "#334, so this rig would prove nothing")
        assert warmth.resident(sid, m1), "the served box is not believed resident: the gate is not running"

        # 2. Two more turns make m1 the model this fleet used most, and a turn on m2 leaves the engine
        #    physically holding something else, so the load the pass buys is a real model change.
        for n in (2, 3):
            resp = await fleet.chat("caller", "m1", chain="popular", turn=n, history=True)
            assert resp.status_code == 200, resp.text
        moved = await fleet.chat("caller", "m2", chain="other", turn=1, history=True)
        assert moved.status_code == 200, moved.text
        assert _asks(box, m2), "the m2 turn never reached the engine as a load"

        await asyncio.sleep(COLD_S)
        assert not warmth.resident(sid, m1) and not warmth.resident(sid, m2), (
            "the warm proofs did not age out, so every later pass would skip both models as resident "
            "and the recording half below would pass for the wrong reason")

        # 3. Off: the shipped default. A pass must ask nothing and record nothing.
        await _flush(fleet, "m1", "m2")
        asked_before = len(_asks(box, m1))
        with patched_settings(prewarm_enabled=False):
            assert await prewarm_once() == 0, (
                "a pass with the switch off attempted a load: #334 scope 5 says this stays off until "
                "an operator asks, and a mutation that ignores the flag reproduces exactly this")
        assert len(_asks(box, m1)) == asked_before, "the off pass asked the engine anyway"
        assert await _prewarm_rows(fleet, "m1") == []
        after_off = await fleet.chat("caller", "m1", chain="off-side", turn=1, history=True)
        assert after_off.status_code == 200, after_off.text
        still_cold = [r for r in await fleet.rows(models=["m1"])
                      if r.error_class is None and r.warm_gate_ms]
        assert still_cold, (
            "the caller after an off pass paid no gate: the box was believed resident all along, so "
            "the recording half below has nothing to be better than")

        # 4. On: the same box in the same state, the setting the only difference.
        await asyncio.sleep(COLD_S)
        assert not warmth.resident(sid, m1)
        asked_before = len(_asks(box, m1))
        m2_asks_before = len(_asks(box, m2))
        turns_before = box.agent_turn_count()
        with patched_settings(prewarm_enabled=True):
            acts = await prewarm_once()
        assert acts == 1, (
            f"the pass attempted {acts} loads on an idle, priced, most-used pair")

        bought = _asks(box, m1)[asked_before:]
        assert len(bought) == 1, f"the pass asked for m1 {len(bought)} times; exactly one load was owed"
        assert not _asks(box, m2)[m2_asks_before:], (
            "the pass warmed m2 as well: m1 was served three times against m2 once, and scope 3 says "
            "the warming targets the model the fleet actually used most")

        # The act is the router's and not a caller's: no client turn entered the engine's log during
        # the pass, and the ledger row names no key and no account, because there was no one to name.
        assert box.agent_turn_count() == turns_before, (
            "a client turn ran during the pass, which would let a caller's own load masquerade as the "
            "pre-warm's")
        rows = await _prewarm_rows(fleet, "m1")
        assert len(rows) == 1, f"expected one prewarm_load row, found {len(rows)}"
        row = rows[0]
        assert (row.server_id, row.key_id, row.user_id, row.client_ip) == (sid, None, None, None), (
            f"the pre-warm row carries a caller's identity (key {row.key_id}, user {row.user_id}) or "
            "names no machine: scope 6 says this row is the router's own act")
        assert row.warm_gate_ms and row.warm_gate_ms > 0, (
            f"the row reports a gate window of {row.warm_gate_ms} ms: it claims the engine was asked "
            "but records no time spent asking it")
        assert row.queue_wait_ms == 0, "a pre-warm never queued, and its row must say so"
        assert row.status == 200 and str(row.model_status) == "ready", (
            f"the row does not record the verdict the attempt established: {row.status}/"
            f"{row.model_status}")

        # 5. The point of the whole ticket: the caller that arrives next does not pay it again.
        rides = await fleet.chat("caller", "m1", chain="rides", turn=1, history=True)
        assert rides.status_code == 200, rides.text
        assert len(_asks(box, m1)) == asked_before + 1, (
            "the caller after the pass paid the gate the pass had just paid: the warming did not buy "
            "residency, which is the only thing an idle-time load is for")
        ridden = [r for r in await fleet.rows(models=["m1"]) if r.error_class is None][-1]
        assert not ridden.warm_gate_ms, (
            f"the follow-up turn's row reports a {ridden.warm_gate_ms} ms gate window after the pass "
            "loaded the model: the row and the engine log disagree about who paid")


async def test_a_machine_answering_someone_elses_turn_is_not_asked_to_load_anything():
    """Scope 1 on traffic: "idle" is the machine's own state at the moment of the decision.

    The rig has to leave the idle read as the *only* thing refusing the load, or this proof measures
    some other rule and a mutation of `_machine_is_idle` changes nothing — which is exactly what
    happened to the first version of it. A single-model box busy on **another** model is refused twice
    over, because #98's model gate closes the grab as well, so the turn given to this box is on m1
    itself, the very model the pass wants: #98 is then open, the pair is priced, a slot is free
    (`max_concurrent=2`), nobody is queued, and the turn outlives the warm proof it earns, so the
    router believes the box cold while a caller is inside it. Every gate the pass walks is open. Only
    "this machine is working" is left.

    Then the same pass runs again, minutes of the fleet's time later, with nothing changed except that
    the machine is idle — and that one must act. Without the contrast, "the pass asked nothing" is also
    what a pass that never reached the rule looks like.
    """
    engine_spec, server_spec = _box("worker", ("m1",), max_concurrent=2, turn_ms=LONG_TURN_MS)
    async with sim_fleet(**_fleet(engines=(engine_spec,), servers=(server_spec,))) as fleet:
        worker = fleet.engine("worker")
        m1 = fleet.model("m1")
        sid = fleet.server_ids["worker"]

        served = await fleet.chat("caller", "m1", chain="price", turn=1, history=True)
        assert served.status_code == 200, served.text
        # `rows()` flushes the batched log writer. Skipping it makes the pass see no demand at all and
        # decline at `no_demand` — a refusal that says nothing about this rule, and how this proof first
        # ran green for the wrong reason.
        assert any(r.warm_gate_ms for r in await fleet.rows(models=["m1"])), (
            "the pair was never priced, so the pass would decline as unpriced and this test would "
            "measure #334's pricing rule instead of its idle rule")

        await asyncio.sleep(COLD_S)
        assert not warmth.resident(sid, m1), "the warm proof did not age out: no load was owed here"

        # A second, long turn on the *same* model. Same model is the point: #98's single-model gate
        # closes the machine to other models only, so warming m1 while m1 is in flight is not refused by
        # that rule. And the turn outlives the warm proof it earns, so by the time the pass runs the
        # router believes the box cold, the machine is priced and has a free slot, nobody is queued for
        # m1 — and the only thing left between the pass and a second cold load is that the box is
        # working.
        busy = asyncio.create_task(
            fleet.chat("caller", "m1", chain="busy", turn=2, history=True))
        await wait_until(lambda: warmth.resident(sid, m1), timeout=8.0,
                         message="the busy turn's own probe to re-earn residency")
        await asyncio.sleep(COLD_S)
        assert not warmth.resident(sid, m1), "the proof did not expire mid-turn: no load was owed here"
        assert _inflight(worker, m1), "the busy turn had already left the engine"
        assert len(_asks(worker, m1)) == 2, (
            "the busy turn paid no load of its own, so the pass below has no second load to withhold")

        asked_before = len(_asks(worker, m1))
        with patched_settings(prewarm_enabled=True):
            acts = await prewarm_once()
        assert acts == 0, (
            "the pass attempted a load on a machine that was mid-turn: SPEC-M2 allows warming ahead of "
            "demand only on a machine doing nothing else")
        assert len(_asks(worker, m1)) == asked_before, (
            f"the busy box was asked to load m1 a second time while a caller's turn was inside it "
            f"({_asks(worker, m1)[asked_before:]}): this is the speculative load under queue pressure "
            "the ruling forbids")
        done = await busy
        assert done.status_code == 200, done.text

        # Contrast, same fleet and same pair: the machine now idle. If this pass declines too, the
        # refusal above was some other gate and this proof measured nothing.
        await asyncio.sleep(COLD_S)
        assert not warmth.resident(sid, m1)
        with patched_settings(prewarm_enabled=True):
            acts = await prewarm_once()
        assert acts == 1, (
            f"the same pass attempted {acts} loads once the machine went idle, so the busy refusal "
            "above was not the idle rule")
        assert len(_asks(worker, m1)) == asked_before + 1


async def test_a_model_somebody_is_waiting_for_is_not_warmed_on_an_idle_machine():
    """The headline read as a refusal: a waiter's load is #312's path, not a pre-warm's.

    Two boxes offer m1. One has a waiter standing in its queue; the other is idle, priced and believed
    cold — a perfectly good warm target. The pass must leave the idle machine alone: someone is already
    waiting for that model, and that load will be paid *because they are standing there*.

    The waiters are parked through `acquire_slot` (the request path's own entry point) rather than as
    live HTTP turns: with #314's startability door open, a cold idle candidate tends to *take* a request
    rather than let it park, which is the right behaviour and would erase the premise. What the pass
    reads is `scheduler_registry.backlog_by_model()`, and parking through `acquire_slot` makes that
    backlog the real thing.
    """
    idle_spec = _box("idle_box", ("m1",))
    queue_spec = _box("queue_box", ("m1",))
    async with sim_fleet(
            **_fleet(engines=(idle_spec[0], queue_spec[0]),
                     servers=(idle_spec[1], queue_spec[1]))) as fleet:
        idle_box = fleet.engine("idle_box")
        m1 = fleet.model("m1")
        idle_sid, queue_sid = fleet.server_ids["idle_box"], fleet.server_ids["queue_box"]

        priced = await fleet.chat("caller", "m1", chain="price", turn=1, history=True)
        assert priced.status_code == 200, priced.text
        assert priced.json()["served_by"] == "idle_box", (
            f"the pricing turn went to {priced.json()['served_by']!r}; the idle machine has to be the "
            "one with history or the pass below would decline as unpriced")

        await asyncio.sleep(COLD_S)
        assert not warmth.resident(idle_sid, m1), "the idle box is still believed resident"

        # One waiter is granted the single slot; the second stands in the queue behind it.
        from sim_fleet import park_waiter

        row = await _server_row(queue_sid)
        holder = await park_waiter(row, user_id=fleet.admin_id, rank=5, model=m1, tag="holder")
        waiter = await park_waiter(row, user_id=fleet.admin_id, rank=5, model=m1, tag="waiter")
        backlogged = await _backlog()
        assert backlogged.get(m1, 0) >= 1, (
            f"the parked waiter is not in the router's own backlog ({backlogged}), so the pass below "
            "had no reason to decline and a green run would mean nothing")

        await _flush(fleet, "m1")
        asked_before = len(_asks(idle_box, m1))
        with patched_settings(prewarm_enabled=True):
            acts = await prewarm_once()
        assert acts == 0, (
            f"the pass warmed m1 on an idle machine while {backlogged.get(m1, 0)} waiter(s) were "
            "already waiting for it: a load for a model with waiters happens because they are there")
        assert len(_asks(idle_box, m1)) == asked_before, (
            "the idle box was asked to load a model somebody is waiting for")

        await drop_waiters(holder, waiter)

        # Contrast: nobody is waiting any more, the same machine is otherwise untouched, and the same
        # pass now has to act. A refusal with no such contrast is also what `no_demand` looks like.
        assert (await _backlog()).get(m1, 0) == 0
        await asyncio.sleep(COLD_S)
        assert not warmth.resident(idle_sid, m1)
        with patched_settings(prewarm_enabled=True):
            acts = await prewarm_once()
        assert acts == 1, (
            f"the same pass attempted {acts} loads once the backlog cleared, so the refusal above was "
            "not the backlog rule")
        assert len(_asks(idle_box, m1)) == asked_before + 1


async def test_a_pair_the_router_has_never_loaded_is_not_a_warm_target():
    """#66's discipline on this path: an unpriced pair is unknown, not free.

    Both boxes advertise m1, but only one has ever served it. The served box is believed resident (so it
    is not the target) and the other is idle, cold and **unpriced**. The pass must ask nothing of the
    second box: it has no idea what loading m1 there costs, and #334's cap is a cap on a *measured*
    cost, so a cost that was never measured cannot be inside it.

    The proof turns the same box from unpriced to priced by the only route that exists — a served turn
    that paid a gate for it — and re-runs the identical pass, which now must act. That contrast is what
    separates "declined as unpriced" from "declined because the rig never reached the rule", which is
    how the first version of this proof ran green while a mutation folded unpriced into free.
    """
    served_spec = _box("served", ("m1",))
    never_spec = _box("never", ("m1",))
    async with sim_fleet(
            **_fleet(engines=(served_spec[0], never_spec[0]),
                     servers=(served_spec[1], never_spec[1]))) as fleet:
        never_box = fleet.engine("never")
        m1 = fleet.model("m1")
        served_sid, never_sid = fleet.server_ids["served"], fleet.server_ids["never"]

        first = await fleet.chat("caller", "m1", chain="price", turn=1, history=True)
        assert first.status_code == 200, first.text
        rows = await fleet.rows(models=["m1"])
        assert {r.server_id for r in rows if r.error_class is None} == {served_sid}, (
            f"the pricing turn did not leave exactly one machine with history "
            f"({[(r.server_id, r.warm_gate_ms) for r in rows]}): the rig needs one priced pair and one "
            "unpriced pair, or it is not testing this rule")
        assert warmth.resident(served_sid, m1), "the served box is not believed resident"

        await _flush(fleet, "m1")
        asked_before = len(_asks(never_box, m1))
        with patched_settings(prewarm_enabled=True):
            acts = await prewarm_once()
        assert acts == 0, (
            "the pass loaded m1 on a box it has never loaded m1 on for a real request: an unpriced "
            "pair is not a cheap one")
        assert len(_asks(never_box, m1)) == asked_before, (
            f"the never-served box was asked for m1 anyway: {_asks(never_box, m1)[asked_before:]}")

        # Now the same machine earns a price: shut the box that already holds m1, so the next turn has
        # to go to `never` and load it for a real caller.
        await fleet.bring_down("served")
        moved = await fleet.chat("caller", "m1", chain="priced-at-last", turn=1, history=True)
        assert moved.status_code == 200, moved.text
        assert moved.json()["served_by"] == "never", (
            f"the turn that was meant to price the second box went to "
            f"{moved.json()['served_by']!r}")
        assert any(r.server_id == never_sid and r.warm_gate_ms
                   for r in await fleet.rows(models=["m1"])), (
            "the second box served m1 and paid no gate, so it is still unpriced and the contrast below "
            "proves nothing")
        await asyncio.sleep(COLD_S)
        assert not warmth.resident(never_sid, m1)

        await _flush(fleet, "m1")
        with patched_settings(prewarm_enabled=True):
            acts = await prewarm_once()
        assert acts == 1, (
            f"the same pass attempted {acts} loads once the pair had a price, so the refusal above was "
            "not the pricing rule")
        assert len(_asks(never_box, m1)) == asked_before + 1
