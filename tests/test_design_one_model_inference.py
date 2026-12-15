"""**SPEC-E5** — inference about a one-model machine only ever turns the flag on.

Design test (#521). Ruled in `docs/routing-principles.md`:

    What the router infers about a single-model engine may set `single_model_mode` true and never
    false; a value a person set wins forever.

**Decides:** an engine that stops reporting does not make a one-model box look multi-model, and a
human's override is permanent. — #255

`tests/test_single_model_inference.py` is exhaustive about the **column**: every family's verdict
wording, the cadence that re-runs it, the provenance columns, and the stamp each editing surface
leaves. None of those tests sends a request. The ruling's actual promise is therefore unmeasured — a
flag written correctly and then ignored by admission would pass all of them, and so would an inferred
`true` that a later cycle quietly lowers. #521 is that half. Each proof reads the **engine's own
clock**, because "one model at a time" is a claim about what the box was asked to hold at once: a
ledger row describes the caller, never the residency, and `single_model_mode` itself is a column the
test would otherwise be reading back to itself.

**What was measured before this file was written**, on a booted one-box fleet whose box publishes LM
Studio's `GET /api/v0/models` (`EngineSpec.native_load_state`, so discovery fingerprints the family
from the box's surface rather than from the rig naming it):

* at registration the box holds nothing, the verdict is the stated absence, and the fleet serves m1
  and m2 **at the same instant** — a verdict that turns nothing on must not bind traffic;
* after one served turn the same box publishes one model resident while two are advertised, and
  pressing *Refresh models* turns the flag on with one attributable audit row (`actor_id` NULL, source
  `engine_inference`); the same overlap is then a queue wait — m2 first reaches the box only after
  m1's turn ends, and is served rather than refused (#98 defers a swap, it does not reject it);
* an ordinary health cycle asked the same box in the same state, wrote nothing, and left the fleet
  open — the cadence clause measured as fleet shape, two cycle kinds on one engine answer;
* after the box stops reporting residency at all, a forced cycle leaves the flag on and appends #255's
  contradiction sentence, and the fleet still serialises: one-way is continuing behaviour, not a
  column that happens to hold its value;
* with `single_model_human_set_at` set, the identical one-resident evidence leaves the flag off,
  writes no inference row, and the fleet serves both models at once — the person's value is what
  traffic sees.

Checked by mutation, six ways (#521): #98's model gate dropped from the arrival door (the bound fleets
open, so every proof that claims serialisation goes red), inference allowed to lower the flag, the
human-stamp guard dropped, inference run on cached cycles, the contradiction sentence not appended, and
the inferred write made unattributable — each reddening exactly the proofs that claim that clause, and
two of the six rewritten because their first form broke a second clause as well. Four controls stay
green — #98's gate dropped from the shared-backlog pick, #400's quiet hold neutered (this rig turns the
lease off, so nothing here may depend on it), #381's shadow verdict column, and the `queue_full`
operator log line — because a proof that noticed one of those would be measuring that mechanism and
not this ruling.
"""
from __future__ import annotations

import asyncio

import pytest
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.models import EDIT_SOURCE_INFERENCE, Server, ServerEdit, utcnow
from buncha_ai.proxy.discovery import discover_server
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

pytestmark = pytest.mark.slow

# #400's idle release is off on purpose: that lease also defers a second model, and a proof leaning on
# it would be measuring the wrong rule. #98's model gate is the one under test, and it defers without
# a timer — which is why the deferred caller here waits and is served rather than refused.
#
# #499's swap guard is that trap again with a timer of its own: it keeps a just-pushed-out model out of
# service for `model_swap_cooldown_s`, whose default is minutes — here 60 s against the 5 s of patience
# two lines above. So the deferred caller reached its own ceiling and was answered 504 at 5001 ms, and
# the forced-cycle proof read as a failure of #98's gate while proving #333's guard instead. Off for the
# same reason the lease is off, and the same reason four other design suites zero it: a proof should
# measure the rule in its title (#894).
KNOBS = {"queue_wait_timeout_s": 5.0, "model_lease_idle_release_s": 0.0,
         "model_swap_cooldown_s": 0.0}


def _rig(*, publishes_state: bool = True) -> dict:
    """One machine advertising two models on two slots, one caller. `swap_ms` makes a swap cost enough
    to see, so a fleet that swapped instead of waiting would also show it in the engine's timings."""
    return {
        "engines": [
            EngineSpec(name="box", models=("m1", "m2"), turn_ms=700, swap_ms=100, native_load_state=publishes_state)
        ],
        "servers": [ServerSpec(name="box", engine="box", max_concurrent=2)],
        "keys": [KeySpec(label="caller")],
        "settings": KNOBS,
    }


async def _server(sid: int) -> Server:
    async with get_session_factory()() as session:
        server = await session.get(Server, sid)
        assert server is not None
        return server


async def _audit(sid: int) -> list[ServerEdit]:
    """The edits trail, oldest first: who moved this machine's admission shape, and when."""
    async with get_session_factory()() as session:
        rows = list((await session.exec(select(ServerEdit).where(ServerEdit.server_id == sid))).all())
    return sorted(rows, key=lambda e: int(e.id or 0))


async def _refresh(sid: int, *, forced: bool) -> Server:
    """One discovery cycle on this box.

    `forced` is the operator pressing *Refresh models* — the only act that re-fingerprints a known
    engine, and therefore the only cycle #255's inference runs on. `forced=False` is what the health
    loop does on a timer: same engine, same native read, no fingerprint.
    """
    await discover_server(sid, force_reprobe=forced)
    return await _server(sid)


async def _stamp(sid: int) -> None:
    """The marker every editing surface leaves when a person names this field (#255).

    Which surfaces stamp it is what `tests/test_single_model_inference.py` guards; here the marker is
    planted so the proof is about what inference does with it, and nothing else about the row moves.
    """
    async with get_session_factory()() as session:
        server = await session.get(Server, sid)
        assert server is not None
        server.single_model_human_set_at = utcnow()
        session.add(server)
        await session.commit()


def _asks(fleet, server_name: str = "box") -> list[dict]:
    """What the box was asked to hold, on its own clock, oldest first, times relative to its first ask.

    Router probes are included as well as client turns: SPEC-E5's claim is about residency — was this
    box ever asked to hold two models at once — and #103's warm-up probe spends a load exactly as a
    request does. Filtering to agent turns alone would hide a swap the router caused for a caller it
    never served.
    """
    entries = fleet.engine(server_name).asked_on("/v1/chat/completions")
    base = min(e["asked_at"] for e in entries)
    return [
        {
            "model": e["model"],
            "chain": e["chain"],
            "agent": e["agent_turn"],
            "start": e["asked_at"] - base,
            "end": e["end"] - base,
        }
        for e in entries
    ]


def _window(asks: list[dict], chain: str) -> tuple[float, float]:
    """The box's own window for one conversation's turn: when it was asked, when it answered."""
    found = [a for a in asks if a["chain"] == chain]
    assert found, f"the box was never asked about {chain!r}: {[a['chain'] for a in asks]}"
    return found[0]["start"], found[0]["end"]


def _first_ask_after(asks: list[dict], model: str, since: float) -> float:
    """The first time this box was asked for `model` at or after `since`, on its own clock.

    Whichever surface asked it — a client turn or #103's warm-up probe. The `since` bound is what
    makes this a per-overlap measurement: the same box has been asked for this model in earlier phases
    of the same fleet, and reading the earliest ask in the whole timeline would compare this phase's
    window against another phase's traffic.
    """
    found = [a["start"] for a in asks if a["model"] == model and a["start"] >= since]
    assert found, f"the box was never asked for {model} after {since:.3f}s: {[(a['model'], a['chain']) for a in asks]}"
    return min(found)


async def _second_model_while_one_is_running(
    fleet, *, busy: str, other: str, chains: tuple[str, str]
) -> tuple[int, int | None]:
    """Ask for `other` while a turn is generating on `busy`, and report what that caller got.

    Returns `(status, queue_wait_ms)`. The busy turn is awaited after the other one resolves, so both
    windows are closed by the time a proof reads the box's clock.
    """
    busy_chain, other_chain = chains
    running = asyncio.create_task(fleet.chat("caller", busy, chain=busy_chain))
    await asyncio.sleep(0.15)  # the first turn is generating on the engine by now
    second = await fleet.chat("caller", other, chain=other_chain)
    first = await running
    assert first.status_code == 200, f"the turn that holds the box must be served: {first.text}"
    return second.status_code, await _latest_wait_of(fleet, other)


async def _latest_wait_of(fleet, short_model: str) -> int | None:
    """The queue wait the ledger recorded for the newest request for this model.

    The chain is hashed into `conversation_id` rather than stored as sent, so the model is the handle
    a test has: each proof asks this model once per phase, and the newest row is that phase's.
    """
    asked = [r for r in await fleet.rows() if r.model_requested == fleet.model(short_model)]
    assert asked, f"no ledger row for {short_model}"
    return asked[-1].queue_wait_ms


# ------------------------------------------------------------- what a verdict does to a fleet
async def test_a_verdict_that_turns_nothing_on_leaves_the_fleet_open() -> None:
    """A stated absence is not permission to serialise: at registration nothing holds anything.

    The box advertises two models and publishes `not-loaded` for both, so #255's verdict is
    "residency cannot be read from that" and the flag stays off. The proof is that the fleet *looks*
    like an off flag: m2 reaches the box **inside** m1's turn window, on the second slot, with no
    queue wait. On the column alone this would be vacuous — an off flag binds nothing whatever its
    evidence says — so what is measured is the engine holding two models at once.
    """
    async with sim_fleet(**_rig()) as fleet:
        sid = fleet.server_ids["box"]
        row = await _server(sid)
        assert row.single_model_mode is False, (
            f"nothing was resident at registration, so inference must have turned nothing on: "
            f"{row.single_model_evidence!r}"
        )
        assert "no settled resident model" in (row.single_model_evidence or ""), (
            f"the absence has to be stated, not left to look like a failed inference: {row.single_model_evidence!r}"
        )

        status, wait = await _second_model_while_one_is_running(
            fleet, busy="m1", other="m2", chains=("open-1", "open-2")
        )
        assert status == 200, f"two free slots and no gate should serve m2, not {status}"

        asks = _asks(fleet)
        busy_start, busy_end = _window(asks, "open-1")
        reached = _first_ask_after(asks, fleet.model("m2"), busy_start)
        assert reached < busy_end, (
            f"SPEC-E5: the unbound fleet serialised anyway — m2 reached the box at {reached:.3f}s "
            f"while m1's turn ran {busy_start:.3f}s to {busy_end:.3f}s. A verdict that turns nothing "
            f"on must leave both models in flight: {[(a['model'], a['chain']) for a in asks]}"
        )
        assert not wait, f"a machine with a free slot and no gate owes this caller no queue wait: {wait} ms"


async def test_the_flag_the_engine_published_serialises_the_fleet() -> None:
    """SPEC-E5's purpose: an inferred `true` binds admission, and the box's clock proves it.

    One served turn makes the box's own publish say one model resident while two are advertised;
    pressing *Refresh models* re-asks it, and inference turns the flag on. The overlap that was free a
    moment ago is now a queue wait: m2 first reaches the box after m1's turn has ended, so the box is
    never asked to hold two models at once, and m2 is served rather than refused — #98 defers a swap,
    it does not reject the caller. The write is also attributable, because an inferred change to how
    traffic is admitted is exactly what the edits trail exists to name: one row, `actor_id` NULL,
    source `engine_inference`, nobody acting on it.
    """
    async with sim_fleet(**_rig()) as fleet:
        sid = fleet.server_ids["box"]
        assert (await fleet.chat("caller", "m1", chain="resident")).status_code == 200

        row = await _refresh(sid, forced=True)
        assert row.single_model_mode is True, (
            f"the box published one resident model of two advertised and the flag stayed off: "
            f"{row.single_model_evidence!r}"
        )
        evidence = row.single_model_evidence or ""
        assert "one model resident" in evidence and "2 are advertised" in evidence, (
            f"the evidence sentence has to name what the engine answered: {evidence!r}"
        )
        written = [e for e in await _audit(sid) if e.source == EDIT_SOURCE_INFERENCE]
        assert len(written) == 1 and written[0].actor_id is None, (
            f"an inferred write names nobody acting — actor_id NULL and exactly one row: "
            f"{[(e.actor_name, e.actor_id, e.source) for e in await _audit(sid)]}"
        )
        assert "turned single-model mode on" in (written[0].changes_json or ""), (
            f"the row says what moved and why: {written[0].changes_json!r}"
        )

        status, wait = await _second_model_while_one_is_running(
            fleet, busy="m1", other="m2", chains=("bound-1", "bound-2")
        )
        assert status == 200, f"the gate defers a swap rather than refusing it (#98): m2 got {status}"
        assert wait, f"m2 should have waited for m1's turn to drain, and the ledger should say so: queue_wait_ms {wait}"

        asks = _asks(fleet)
        busy_start, busy_end = _window(asks, "bound-1")
        reached = _first_ask_after(asks, fleet.model("m2"), busy_start)
        assert reached >= busy_end, (
            f"SPEC-E5: the inferred flag did not bind admission — the box was asked for m2 at "
            f"{reached:.3f}s while m1's turn ran {busy_start:.3f}s to {busy_end:.3f}s, i.e. it was "
            f"holding both. That is the shape the flag exists to prevent: "
            f"{[(a['model'], a['chain'], round(a['start'], 3)) for a in asks]}"
        )


async def test_an_ordinary_health_cycle_leaves_the_fleet_a_refresh_closes() -> None:
    """The cadence clause as fleet shape: inference runs on fingerprint cycles, not on a timer.

    After one served turn the box reports one resident of two — the exact evidence that bound the
    machine in the proof above — but this cycle is the health loop's ordinary one, and the fleet has
    to stay open. A forced cycle on the same box, with the same engine answer, then closes it. Two
    cycle kinds, one engine, opposite fleets: that is the difference between "a steady server is
    re-asked on a timer" and "the operator pressed Refresh models", and no column read tells them
    apart while traffic still flows.
    """
    async with sim_fleet(**_rig()) as fleet:
        sid = fleet.server_ids["box"]
        assert (await fleet.chat("caller", "m1", chain="resident")).status_code == 200

        row = await _refresh(sid, forced=False)
        assert row.single_model_mode is False, (
            f"an ordinary health cycle re-ran the inference: {row.single_model_evidence!r}"
        )
        assert not [e for e in await _audit(sid) if e.source == EDIT_SOURCE_INFERENCE], (
            "no fingerprint cycle ran, so nothing may be written to the edits trail"
        )

        status, wait = await _second_model_while_one_is_running(
            fleet, busy="m1", other="m2", chains=("ordinary-1", "ordinary-2")
        )
        assert status == 200 and not wait, (
            f"an uninferred flag has to leave both slots usable: status {status}, wait {wait} ms"
        )
        asks = _asks(fleet)
        busy_start, busy_end = _window(asks, "ordinary-1")
        assert _first_ask_after(asks, fleet.model("m2"), busy_start) < busy_end, (
            "the ordinary cycle bound the fleet: m2 waited behind m1 instead of running on the second slot"
        )

        forced = await _refresh(sid, forced=True)
        assert forced.single_model_mode is True, (
            f"the same evidence on a forced cycle must turn the flag on: {forced.single_model_evidence!r}"
        )
        status, wait = await _second_model_while_one_is_running(
            fleet, busy="m1", other="m2", chains=("forced-1", "forced-2")
        )
        assert status == 200 and wait, f"after the forced cycle the machine serialises: status {status}, wait {wait} ms"
        asks = _asks(fleet)
        forced_start, forced_end = _window(asks, "forced-1")
        assert _first_ask_after(asks, fleet.model("m2"), forced_start) >= forced_end, (
            "the forced cycle wrote the flag but admission did not obey it — #98's gate is re-read "
            "on every admission, and a flag nobody acts on is not an inferred behaviour"
        )


async def test_a_box_that_stops_saying_what_it_holds_is_still_one_model_at_a_time() -> None:
    """The Decides half: an engine that stops reporting does not make a one-model box multi-model.

    The flag is on from an earlier verdict. The box then reports nothing resident — its worker
    restarted, or an operator unloaded the model — so this cycle's evidence argues *against* the flag,
    and #255's one-way rule says inference never lowers it: the evidence must say so plainly, and the
    fleet must keep serialising. Measured as continuing behaviour rather than as a column that happens
    to hold its value: if inference lowered the flag, or if admission ignored what inference wrote,
    m2 would run inside m1's turn window here.
    """
    async with sim_fleet(**_rig()) as fleet:
        sid = fleet.server_ids["box"]
        assert (await fleet.chat("caller", "m1", chain="resident")).status_code == 200
        assert (await _refresh(sid, forced=True)).single_model_mode is True

        fleet.engine("box").unload_all()
        row = await _refresh(sid, forced=True)
        assert row.single_model_mode is True, (
            f"SPEC-E5: inference lowered a flag it had turned on because the engine stopped "
            f"reporting residency — a wrong off spends the swap window with nobody asked: "
            f"{row.single_model_evidence!r}"
        )
        assert "inference never turns it off" in (row.single_model_evidence or ""), (
            f"the contradiction has to be stated, not stored as a sentence that reads 'stays off' "
            f"beside a flag that is on: {row.single_model_evidence!r}"
        )
        assert len([e for e in await _audit(sid) if e.source == EDIT_SOURCE_INFERENCE]) == 1, (
            "nothing turned on this cycle, so no second inferred row may exist"
        )

        status, wait = await _second_model_while_one_is_running(
            fleet, busy="m1", other="m2", chains=("unloaded-1", "unloaded-2")
        )
        assert status == 200 and wait, (
            f"the flag is still on, so the machine must still serialise: status {status}, wait {wait} ms"
        )
        asks = _asks(fleet)
        busy_start, busy_end = _window(asks, "unloaded-1")
        reached = _first_ask_after(asks, fleet.model("m2"), busy_start)
        assert reached >= busy_end, (
            f"SPEC-E5: with residency no longer reported, the box was asked for m2 at {reached:.3f}s "
            f"during m1's turn ({busy_start:.3f}s to {busy_end:.3f}s) — the fleet read the engine's "
            f"silence as permission: {[(a['model'], a['chain'], round(a['start'], 3)) for a in asks]}"
        )


async def test_a_value_a_person_set_is_the_shape_of_the_fleet() -> None:
    """The ruling's other half: a stamped value wins forever, and the fleet shows it.

    The identical evidence that bound the machine above — one model resident while two are advertised,
    a forced re-fingerprint — meets `single_model_human_set_at` and does not run: no flag change, no
    inferred audit row, and m2 running **inside** m1's turn window on the second slot. A person said
    "this machine serves two models at once"; the router's evidence says otherwise; the person's shape
    is what traffic sees. On the column that is the assertion the witnesses already make — here it is
    the fleet's concurrency, which only a booted router can show.
    """
    async with sim_fleet(**_rig()) as fleet:
        sid = fleet.server_ids["box"]
        await _stamp(sid)
        assert (await fleet.chat("caller", "m1", chain="resident")).status_code == 200

        row = await _refresh(sid, forced=True)
        assert row.single_model_mode is False, (
            f"SPEC-E5: inference overrode a value a person set: {row.single_model_evidence!r}"
        )
        assert not [e for e in await _audit(sid) if e.source == EDIT_SOURCE_INFERENCE], (
            f"a stamped field is nobody's inferred change; the edits trail must stay empty of one: "
            f"{[(e.actor_name, e.source) for e in await _audit(sid)]}"
        )

        status, wait = await _second_model_while_one_is_running(
            fleet, busy="m1", other="m2", chains=("human-1", "human-2")
        )
        assert status == 200 and not wait, (
            f"the person's value should keep both slots usable: status {status}, wait {wait} ms"
        )
        asks = _asks(fleet)
        busy_start, busy_end = _window(asks, "human-1")
        reached = _first_ask_after(asks, fleet.model("m2"), busy_start)
        assert reached < busy_end, (
            f"SPEC-E5: the stamped fleet serialised — m2 reached the box at {reached:.3f}s while "
            f"m1's turn ran to {busy_end:.3f}s. An override admission ignores is not permanent: "
            f"{[(a['model'], a['chain'], round(a['start'], 3)) for a in asks]}"
        )
