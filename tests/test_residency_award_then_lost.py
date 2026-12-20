"""A residency hold the fleet award moves **twice** (#587 items 2 and 3).

`tests/test_residency_profile_rehome.py` proves the first half of #531's correction: a pool turn admitted
against one box is re-homed onto the residency box, re-asked there, requeued there, and served there.
`tests/test_design_residency_award_release.py` proves #572's release when the award moves a caller off the
box it was held at. What neither covers is the shape between them, which is the one the live fleet keeps
producing: **a caller wins a slot on the residency box, pays the hold that box asks of it, and is then
moved on again** by a third machine's freed slot.

Measured on `router.example` over the 24 h ending 2026-12-05 11:41 UTC (6,930 rows, the build after #572): of 208
rows that paid a residency hold, **75 of them (2,764 s, mean 36.8 s) were served on a machine other than
the one that asked them for it** — the award moved them onto `box-anon`, they paid there, and a
`box-anon` or 3090 slot then took them. That population is what #570's 20 s owner cap and #438's
pricing question are both about, and today nothing in the suite produces it.

The rig is three boxes and one pool, so the same request is moved twice on purpose:

* `gatey` — no residency, a long turn: the walk has to park here, because #314's startability door finds
  nothing idle to promote and the pool's own order puts this box first;
* `resid` — residency on, a short turn about to free: the box the award homes the caller onto, and the one
  whose re-ask makes it pay;
* `drift` — a turn that frees *inside* that hold: the box whose grant ends it. Whether `drift` runs
  residency is the difference between the file's two tests, because #531's re-ask budget is **one
  re-admission per request** and the second hop is what spends it.

`fleet_award_residency_unasked` is the residual of that budget: a hop with no ask left serves a
residency-enabled box without asking it. `docs/routing-spec.md` SPEC-H4 says the event exists, and
`tests/test_residency_profile_rehome.py` names it only to assert it did **not** happen, so nothing ever
produced it. This file's second test is its first positive witness — the log line is the only record that
population has, because a row moved twice carries one `residency_reask_server_id` and cannot name the box
it was never asked about.

Timings are engine-side and fixed, so the order of the two hops is set by turn lengths rather than by a
race: `resid` frees at ~1.2 s (award one), `drift` at ~3.0 s (award two), and `gatey` stays busy past both
so a freed slot there cannot decide the outcome instead.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

import httpx
import pytest
from sqlmodel import col, select

from buncha_ai.db import get_session_factory
from buncha_ai.models import RequestLog, ShareScope, User, VirtualProfile, VirtualStrategy
from buncha_ai.routing.residency import residency_planner
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

# Every test boots a router and two resident turns' worth of engine time (~7 s each), like the re-home
# file it is built beside.
pytestmark = pytest.mark.slow

ADMIN = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]

# `gatey` is deliberately the slowest box: its slot must still be occupied when `drift` frees, or the
# second award would be decided by a machine this rig is not about.
_ENGINE_GATEY = EngineSpec(name="gatey", models=("shared",), turn_ms=6000, cold_chain_ms=900)
_ENGINE_RESID = EngineSpec(name="resid", models=("shared",), turn_ms=1200, cold_chain_ms=900)
_ENGINE_DRIFT = EngineSpec(name="drift", models=("shared",), turn_ms=3000, cold_chain_ms=900)

KNOBS = {
    "conv_residency_enabled": True,
    "conv_shadow_enabled": True,
    # The floor is a fact about the resident's chain, and this file is about which machine pays and
    # which machine is asked, not about whether a prefix was big enough to defend.
    "conv_residency_floor_chars": 0,
    # The grace bounds the hold, and `drift`'s grant is what ends it early; measured at the 3.0 s this rig
    # first used, that grant landed 2,680 ms after the hold opened, which left the release ~300 ms inside
    # its own expiry — jitter's own width, enough for a loaded box to turn a correct build red. The figure
    # is now 6.0 s. Widening the ceiling does not move the release, because the release follows `drift`'s
    # turn, not the grace: the row still reads ~2.7 s of waiting, now with 3.3 s of headroom over it, and
    # the rig waits nothing out, so the run costs no more time (45 s either way).
    "conv_residency_grace_s": 6.0,
    "conv_residency_window_s": 30,
    "conv_residency_hold_cap_s": 10.0,
    "queue_wait_timeout_s": 20.0,
    "warm_probe_timeout_s": 2.0,
}

# The three lines a moved residency request can write. Read together so a rig that hopped instead of
# re-queued says which it did, rather than failing as "no events at all".
_MOVE_EVENTS = {
    "fleet_award_rehome",
    "fleet_award_residency_requeue",
    "fleet_award_residency_unasked",
    "fleet_award_unhomed",
    "residency_hold_released_for_award",
}


async def _seed_profile(owner: str, name: str, model_ids: list[str]) -> int:
    """A pool of the one model, shared to everyone. Insertion order is the pool's own ranking."""

    async def _go() -> int:
        async with get_session_factory()() as s:
            user = (await s.exec(select(User).where(User.username == owner))).one()
            profile = VirtualProfile(
                owner_id=user.id,
                name=name,
                strategy=VirtualStrategy.any,
                entries_json=json.dumps([{"model": m} for m in model_ids]),
                share_scope=ShareScope.all,
            )
            s.add(profile)
            await s.commit()
            await s.refresh(profile)
            return profile.id

    return await _go()


async def _ask(fleet, key_label: str, model: str, *, chain: str, turn: int,
               history: bool = False) -> httpx.Response:
    """One chat turn addressed with a *literal* model string: the pool name or `<server>/<model>`."""
    messages = (
        [{"role": "user", "content": f"{chain}|{k}"} for k in range(1, turn + 1)]
        if history
        else [{"role": "user", "content": f"{chain}|{turn}"}]
    )
    async with httpx.AsyncClient(base_url=fleet.base, timeout=60.0) as client:
        return await client.post(
            "/v1/chat/completions",
            json={"model": model, "messages": messages},
            headers={"Authorization": f"Bearer {fleet.keys[key_label]}"},
        )


async def _fleet_rows(fleet) -> list:
    """Every ledger row this fleet wrote, including the ones asked through a pool name."""
    async with get_session_factory()() as s:
        rows = list((await s.exec(
            select(RequestLog).where(col(RequestLog.model_requested).contains(fleet.uid)))).all())
    return sorted(rows, key=lambda r: int(r.id or 0))


async def _wait_row(fleet, *, wanted: int, where, timeout: float = 25.0):  # noqa: ASYNC109
    """Poll the ledger until `wanted` rows satisfy `where`, and return the newest one."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        found = [r for r in await _fleet_rows(fleet) if where(r)]
        if len(found) >= wanted:
            return found[-1]
        if loop.time() > deadline:
            raise AssertionError(f"only {len(found)} of {wanted} expected rows appeared")
        await asyncio.sleep(0.05)


async def _in_flight(fleet, server_name: str, chain: str, timeout: float = 8.0) -> dict:  # noqa: ASYNC109
    """Block until `chain`'s latest turn has reached that box and is still generating."""
    engine = fleet.engine(server_name)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        entries = [e for e in engine.timeline if e["chain"] == chain and not e.get("gap")]
        if entries and entries[-1]["end"] is None:
            return entries[-1]
        if loop.time() > deadline:
            raise AssertionError(f"{chain!r} never got in flight on {server_name}: {entries}")
        await asyncio.sleep(0.005)


def _events(capfd, wanted: set[str]) -> list[dict]:
    """Structured lines this process wrote, filtered by event.

    `capfd` rather than `structlog.testing.capture_logs`, for the reason #247's file gives: the lifespan
    binds each logger's processor chain on first use, so a window opened later captures nothing.
    """
    sys.stdout.flush()
    out: list[dict] = []
    for line in capfd.readouterr().out.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("event") in wanted:
            out.append(entry)
    return out


def _rig(*, drift_residency: bool) -> dict:
    return {
        "engines": [_ENGINE_GATEY, _ENGINE_RESID, _ENGINE_DRIFT],
        "servers": [
            ServerSpec(name="gatey", engine="gatey", max_concurrent=1),
            ServerSpec(name="resid", engine="resid", max_concurrent=1, residency_enabled=True),
            ServerSpec(name="drift", engine="drift", max_concurrent=1,
                       residency_enabled=drift_residency),
        ],
        "keys": [KeySpec(label="agent")],
        "settings": KNOBS,
    }


async def _move_twice(fleet, *, profile_model: str) -> tuple[httpx.Response, object]:
    """Drive one pool turn through the two-hop shape and hand back its response and row.

    The resident conversation on `resid` is the pair the caller will be made to defend; `guest` and
    `drifter` are turns of their own on the other two boxes, so neither can be mistaken for a
    continuation of the caller, and each box is busy when the walk arrives.
    """
    first = await _ask(fleet, "agent", fleet.direct_model("resid", "shared"),
                       chain="owner", turn=1, history=True)
    assert first.status_code == 200
    assert (await fleet.wait_rows(1))[0].server_id == fleet.server_ids["resid"], (
        "the resident conversation did not land on the residency box, so no pair is resident there")

    guest = asyncio.create_task(
        _ask(fleet, "agent", fleet.direct_model("gatey", "shared"), chain="guest", turn=1, history=True))
    await _in_flight(fleet, "gatey", "guest")
    drifter = asyncio.create_task(
        _ask(fleet, "agent", fleet.direct_model("drift", "shared"), chain="drifter", turn=1, history=True))
    await _in_flight(fleet, "drift", "drifter")
    owner = asyncio.create_task(
        _ask(fleet, "agent", fleet.direct_model("resid", "shared"), chain="owner", turn=2, history=True))
    await _in_flight(fleet, "resid", "owner")

    asked_before = sum(1 for r in await _fleet_rows(fleet) if r.model_requested == profile_model)
    resp = await _ask(fleet, "agent", profile_model, chain="victim", turn=1, history=True)
    row = await _wait_row(fleet, wanted=asked_before + 1,
                          where=lambda r: r.model_requested == profile_model)
    await asyncio.gather(guest, drifter, owner)
    return resp, row


async def test_a_hold_won_at_the_residency_box_and_then_lost_names_the_box_that_asked_it(capfd):
    """The live 75-row shape: paid at the residency box, served by a third machine, and the row says so.

    The order the request travels: parked at `gatey` (no residency, so nothing is asked there), granted the
    slot `resid` frees — SPEC-H4 makes that a re-ask, which owes a hold bounded by `owner`'s think-gap; the
    slot is given back and the caller stands at `resid` paying it; `drift`'s turn then completes, and
    SPEC-Q1's fleet award hands this caller that slot while the hold is still owed. #572 is what lets the
    caller *take* it, so the wait recorded is what was actually spent, not the whole grace.

    What this pins that the existing witnesses do not: `residency_asked_server_id` is NULL on this row
    because the walk's box ran no residency at all, `residency_reask_server_id` names `resid` — the box the
    seconds were spent on and *not* the box that served — and #532 files those seconds in
    `residency_reask_wait_ms`, beside that id. `scripts/queue_guard.py` counts exactly this pair of ids as
    waste (`holds_served_a_different_machine`), so a row that lost either id would make the guard's headline
    number — 49 % of one day's hold seconds on `router.example` — unreadable.
    """
    async with sim_fleet(**_rig(drift_residency=False)) as fleet:
        profile = f"pool-{fleet.uid}"
        await _seed_profile(ADMIN, profile, [fleet.model("shared")])
        profile_model = f"{ADMIN}/{profile}"

        capfd.readouterr()
        resp, row = await _move_twice(fleet, profile_model=profile_model)

        assert resp.status_code == 200, await resp.aread()
        assert row.server_id == fleet.server_ids["drift"], (
            "the second award did not move this caller off the residency box, so the row is not the "
            "shape under test")
        assert row.residency_asked_server_id is None, (
            "the parking box runs no residency, so the walk's ask must stay unrecorded rather than "
            f"claim an answer about server {row.residency_asked_server_id}")
        assert row.residency_reask_server_id == fleet.server_ids["resid"], (
            "the hold this row paid is not attributed to the box that asked for it, which is the fact "
            "#532's second column exists to carry")
        assert row.residency_reask_server_id != row.server_id, (
            "a hold paid on a box the request never served reads like a hold that defended the serving "
            f"box (reask={row.residency_reask_server_id}, served={row.server_id})")
        assert row.residency_wait_ms is None, (
            "#532: the first wait column belongs to the box the walk queued against, and that box runs no "
            f"residency here, so it must stay NULL rather than carry {row.residency_wait_ms} of the hold "
            "paid at `resid`")
        assert row.residency_reask_wait_ms and row.residency_reask_wait_ms > 0, (
            f"nothing was paid at the residency box (reask_wait={row.residency_reask_wait_ms}, "
            f"declined_by={row.residency_declined_by}), so there is no moved hold here to measure")
        # A second net under the two facts below — the row reads `award-elsewhere`, and
        # `residency_hold_released_for_award` fires with the row's own wait figure — which is where a world
        # without #572 is caught. This bound catches the other failure: a caller that keeps paying a hold
        # out for a slot it was already granted. It is discriminating because the grace is now twice the
        # release's measured distance (see `conv_residency_grace_s` in `KNOBS`): a released hold costs a
        # few seconds, a hold paid out costs the whole 6,000 ms. No tighter — the release's distance is
        # engine-clock driven, and the rig's own spread is the floor for any fraction here.
        assert row.residency_reask_wait_ms < int(KNOBS["conv_residency_grace_s"] * 1000), (
            f"the caller paid {row.residency_reask_wait_ms} ms of a {KNOBS['conv_residency_grace_s']} s grace "
            "for a slot another box had already granted it: it is paying a hold out, not being released")
        assert row.residency_declined_by == "award-elsewhere", (
            f"the row reads {row.residency_declined_by!r}, so the ledger cannot tell this hold from one "
            "that bought the warm turn it was waiting for")
        assert row.residency_pair_waiters == 0, (
            "nobody else was standing for the pair, and the row should say that rather than leave the "
            "count invented")

        events = _events(capfd, _MOVE_EVENTS)
        rehomed = [e for e in events if e["event"] == "fleet_award_rehome"]
        assert [e["granted_server_id"] for e in rehomed] == [
            fleet.server_ids["resid"], fleet.server_ids["drift"]], (
            "the two hops are not both recorded: a caller moved once is the shape the other file covers")
        assert rehomed[0]["admitted_to"] == fleet.server_ids["gatey"]
        assert rehomed[1]["admitted_to"] == fleet.server_ids["resid"], (
            "the second hop does not name the box the caller was standing in when it left")
        requeued = [e for e in events if e["event"] == "fleet_award_residency_requeue"]
        assert len(requeued) == 1 and requeued[0]["granted_server_id"] == fleet.server_ids["resid"], (
            [e["event"] for e in events])
        released = [e for e in events if e["event"] == "residency_hold_released_for_award"]
        assert len(released) == 1, [e["event"] for e in events]
        assert released[0]["held_server_id"] == fleet.server_ids["resid"], (
            "the release line names a box other than the one this caller paid its hold on")
        # The release line reports the wait of the hold it ended, which is this row's second-ask figure:
        # the hold was asked of `resid`, and #532 files a wait under the box that priced it.
        assert released[0]["residency_wait_ms"] == row.residency_reask_wait_ms, (
            "the log and the row disagree about what the released hold cost")
        # `drift` runs no residency, so the second hop had nothing to withhold: this is the control on the
        # next test, and it keeps that test's event from being this rig's ordinary behaviour.
        assert not [e for e in events if e["event"] == "fleet_award_residency_unasked"], (
            "a hop onto a box with residency off logged the budget as spent")


async def test_the_second_hop_with_no_reask_left_serves_the_residency_box_unasked_and_says_so(capfd):
    """`fleet_award_residency_unasked` has a producer: `rehome_asks` is one per request (#531's ruling).

    Same shape as the test above, with residency switched on at the third box. The budget was spent on the
    hop onto `resid`, so the hop onto `drift` cannot ask it — and `drift` *has* a resident conversation
    (`drifter`, whose turn just completed), so a residency question here would have owed another hold.
    Serving without asking is the ruling: one re-admission per request, so the second hop goes through
    unasked rather than recursing.

    Before this test the event existed only in `docs/routing-spec.md` and in an assertion that it did not
    happen. That left the one path #531 knowingly left open unmeasured from both sides — no row column
    names a box that was never asked, and no simulated fleet ever wrote the line. The live read of the
    same claim (#541, comment 16309) found 1,992 rows on the fleet's only residency-enabled machine and
    **zero** of this shape, which is why the witness matters more than the measurement: on a fleet that
    produces it, this is the only thing that says so.
    """
    async with sim_fleet(**_rig(drift_residency=True)) as fleet:
        profile = f"pool-{fleet.uid}"
        await _seed_profile(ADMIN, profile, [fleet.model("shared")])
        profile_model = f"{ADMIN}/{profile}"

        capfd.readouterr()
        resp, row = await _move_twice(fleet, profile_model=profile_model)

        assert resp.status_code == 200, await resp.aread()
        assert row.server_id == fleet.server_ids["drift"]
        assert row.residency_reask_server_id == fleet.server_ids["resid"], (
            "the one re-ask this request had is missing, so nothing on the row says where its hold was "
            "priced")
        # The box it landed on was never asked, so it is neither of the row's two ids. That asymmetry is
        # the whole point of the log line: the ledger cannot express "asked about nothing".
        assert row.residency_asked_server_id is None
        assert row.residency_wait_ms is None, (
            "#532: nothing was asked of the walk's box, so the first wait column is NULL rather than "
            "holding the re-ask's seconds")
        assert row.residency_reask_wait_ms and row.residency_reask_wait_ms > 0, (
            "no hold was paid at all, so this row did not travel the shape under test")

        resident = residency_planner.resident_conv(fleet.server_ids["drift"], fleet.model("shared"))
        assert resident is not None, (
            "the premise is gone: the box the second hop landed on has no resident conversation, so "
            "there was no residency question for the spent budget to skip")

        events = _events(capfd, _MOVE_EVENTS)
        unasked = [e for e in events if e["event"] == "fleet_award_residency_unasked"]
        assert len(unasked) == 1, [e["event"] for e in events]
        assert unasked[0]["granted_server_id"] == fleet.server_ids["drift"], (
            "the unasked hop names a machine other than the residency box it served")
        assert unasked[0]["model"] == fleet.model("shared"), (
            f"the line names {unasked[0].get('model')!r}, so an operator cannot tell which pair went "
            "unasked")
        assert unasked[0]["reason"] == "reask-spent", (
            f"the reason is {unasked[0].get('reason')!r}; #531's residual has to be distinguishable from "
            "'there was no residency here to ask about'")
        assert not [e for e in events if e["event"] == "fleet_award_unhomed"], (
            "a grant the walk could not address is a different failure and must not read as this one")
