"""Residency is asked of the machine the fleet award moves the turn onto (#531).

Written as the reproduction for the 2026-11-30 report on `router.example`: the one residency-enabled box in
that fleet (`box-anon`) spent 21:31–21:40 Sydney re-prefilling chains it had the model
resident for, with `residency_wait_ms` NULL on almost every row in the window — not `0`, which is
"asked and owed nothing", but NULL, which means the acting path was never consulted. The maintainer's
observation that sharpened it: **the same model answered properly when asked by its direct
`server/model` spelling, and badly through a virtual profile.**

The mechanism is the interaction of two rulings that are each correct alone:

* the acting residency gate (`proxy/router.py`'s #439 block) is asked **once per candidate, of the
  machine that candidate is** — so on a fleet where only one box is residency-enabled, it fires only
  when the walk happens to try that box first;
* SPEC-Q1 (#497) makes the queue fleet-wide: a waiter parked on machine A carries the candidate set
  eligibility built for it (`allowed_ids`), and a slot freed on machine B may be awarded to it, after
  which the walk re-homes (`fleet_award_rehome`) and rebuilds the forward body for B.

Downstream of the re-home the comment says the residency *note* describes the machine that really
served. That was the gap: the **note** ran, the **hold** did not. A request that eligibility first sent
to a non-residency box, and that the queue then handed to the residency box, spent that box's warm prefix
with no hold asked and no bound named — while the shadow, which ran on the non-residency box, recorded a
perfectly honest verdict about a pair nothing was defending. #531 asks the gate of the machine that
granted, gives back the slot when the ask owes a hold, and stands the caller in that machine's queue
while it pays it (#473's stand), bounded to one re-admission.

The direct spelling is the control because eligibility makes it one candidate
(`proxy/eligibility.py`: a `<server>/` prefix pins to that server), so the acting gate is necessarily
asked of the machine that serves. The ruling this file holds the two spellings against is the
maintainer's: *whether you are using a virtual pool or a full machine name and model, it shouldn't
matter. The residency hold should work as expected on both.*

Four tests, same contention, same landing machine — only the spelling, the pool's order, and which boxes
have residency enabled change:

* `test_a_profile_turn_the_queue_moves_onto_the_residency_box_is_asked_there` — the report's path, now
  ruled: asked of the box that serves, held for its pair, and the box never begins the moved turn while
  the resident's own turn is running.
* `test_the_same_ask_spelled_for_one_server_is_asked_and_held` — the control: asked, and held.
* `test_the_same_pool_lists_the_residency_box_first_and_the_hold_is_asked` — the discriminator: before
  #531 the pool's order decided which machine was ever asked, which is why the live NULLs were a property
  of a pool's order rather than evidence about the residency rule itself.
* `test_a_hold_paid_at_the_parking_box_is_recorded_against_that_box` — #532's record half, on the shape
  #531's fix does **not** remove: with residency on both boxes the walk's ask was correctly made about the
  wrong one, the caller paid a hold priced against the box it parked at, and the fleet award then handed it
  a slot elsewhere. The row now names both machines, so that wasted half is countable instead of invisible.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

import httpx
import pytest
from sqlmodel import col, select

from llm_router.db import get_session_factory
from llm_router.models import RequestLog, ShareScope, User, VirtualProfile, VirtualStrategy
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

# Every test here boots a simulated fleet and drives real HTTP through it (#354's long set). Measured on
# the 2026-12-01 run: 38 s for the file, 8.2–11.8 s per test — the cost is the two resident turns the rigs
# wait out (`turn_ms=2400` on the parking box, `queue_wait_timeout_s` on the re-ask), not the asserts.
pytestmark = pytest.mark.slow

ADMIN = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]

# The residency box is the *fast* one here on purpose: the report's box was the slower of the pair and
# still lost traffic it should have defended, so making speed irrelevant keeps the failure on the
# routing rule rather than on the engine's numbers.
#
# `gatey` (no residency) holds a long turn so the walk cannot start there; `resid` (residency on)
# holds a short one and frees first, which is what makes the fleet award hand the waiter to the box
# the walk never asked. `cold_chain_ms` is the conversation-cache miss the ruling exists to prevent.
_ENGINE_GATEY = EngineSpec(name="gatey", models=("shared",), turn_ms=2400, cold_chain_ms=900)
_ENGINE_RESID = EngineSpec(name="resid", models=("shared",), turn_ms=400, cold_chain_ms=900)

KNOBS = {
    "conv_residency_enabled": True,
    # The shadow runs beside the acting path and is what proves the pair *was* worth defending: on the
    # live rows the shadow said a hold was owed while the acting columns stayed NULL.
    "conv_shadow_enabled": True,
    # The floor is a fact about the resident's chain, and this rig is about which machine is asked,
    # not about whether a prefix was big enough to bother defending.
    "conv_residency_floor_chars": 0,
    # Long enough that a hold bounded by it is a measurement rather than a race: #531's re-ask happens
    # the instant the residency box frees the slot that granted the request, which is also the instant the
    # resident's turn is recorded as finished, so the grace is what the re-ask finds running.
    "conv_residency_grace_s": 0.3,
    "conv_residency_window_s": 5.0,
    "conv_residency_hold_cap_s": 5.0,
    "queue_wait_timeout_s": 10.0,
    "warm_probe_timeout_s": 2.0,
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


async def _ask(fleet, key_label: str, model: str, *, chain: str, turn: int, history: bool = False) -> httpx.Response:
    """One chat turn addressed with a *literal* model string.

    `SimFleet.chat` namespaces the short name, which is right for every other rig and wrong here:
    what is under test is the difference between the pool name and the `<server>/<model>` spelling, so
    the test has to send the exact strings a client sends.
    """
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
    """Every ledger row this fleet wrote, **including the ones asked through a pool name**.

    `SimFleet.rows` isolates a fleet by model-name prefix, which is exact for the rigs that ask a model
    directly and silently drops a request whose `model_requested` is a virtual profile's public id
    (`admin/pool-…`). This file is about that spelling, so it isolates on the `uid` wherever it appears
    in the string instead.
    """
    async with get_session_factory()() as s:
        rows = list((await s.exec(select(RequestLog).where(col(RequestLog.model_requested).contains(fleet.uid)))).all())
    return sorted(rows, key=lambda r: int(r.id or 0))


async def _wait_row(fleet, *, wanted: int, where, timeout: float = 25.0):  # noqa: ASYNC109
    """Poll the ledger until `wanted` rows satisfy `where`, and return the newest one.

    Rows land through the batched writer, so a test that reads them right after a response can see a
    neighbour's row and not its own; `SimFleet.wait_rows` counts, which is not enough when several
    requests are in flight at once. This filters as it counts.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        found = [r for r in await _fleet_rows(fleet) if where(r)]
        if len(found) >= wanted:
            return found[-1]
        if loop.time() > deadline:
            raise AssertionError(f"only {len(found)} of {wanted} expected rows appeared")
        await asyncio.sleep(0.05)


async def _in_flight(
    fleet,
    server_name: str,
    chain: str,
    timeout: float = 5.0,  # noqa: ASYNC109
) -> dict:
    """Block until `chain`'s latest turn has reached that box and is still generating.

    Polled from the engine rather than slept: both tests' premise is "the arrival came while the
    resident's turn was running", so the rig has to know it did.
    """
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


# The four lines the re-ask can write, read together so a rig that hopped instead of re-queued says so
# rather than failing as "no events at all".
_REHOME_EVENTS = {
    "fleet_award_rehome",
    "fleet_award_residency_requeue",
    "fleet_award_residency_unasked",
    "fleet_award_unhomed",
}


def _events(capfd, wanted: set[str]) -> list[dict]:
    """Structured lines this process wrote, filtered by event, read from the captured descriptor.

    Not `structlog.testing.capture_logs`, for the reason #247's own file spells out: the lifespan's
    `configure_logging()` sets `cache_logger_on_first_use=True`, so a module-level logger binds its
    processor chain on its **first use** — inside a full-suite run that is thousands of tests before
    this one, and a `capture_logs()` window opened afterwards captures nothing while the lines keep
    printing. `test_engine_key_failures.py` reads the descriptor for the same reason, and the JSON
    lines are what an operator greps for anyway.

    Flushed first because the JSON writer buffers; a `capfd` read also drains what it returns, which is
    what lets a test start its window with an empty read.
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


async def _profile_turn(fleet, *, profile_model: str, chain: str):
    """Send one turn through the pool while both boxes are busy, and return (response, row).

    Both boxes are saturated first — `gatey` by a long turn it cannot start for this caller, `resid`
    by the resident conversation whose pair is at stake — so `_prefer_startable` (#314) has no idle
    machine to promote and the walk keeps the pool's own order: `gatey` first.
    """
    owner_turn = asyncio.create_task(
        _ask(fleet, "agent", fleet.direct_model("resid", "shared"), chain="owner", turn=2, history=True)
    )
    await _in_flight(fleet, "resid", "owner")
    guest_turn = asyncio.create_task(
        _ask(fleet, "agent", fleet.direct_model("gatey", "shared"), chain="guest", turn=1, history=True)
    )
    await _in_flight(fleet, "gatey", "guest")

    asked_before = sum(1 for r in await _fleet_rows(fleet) if r.model_requested == profile_model)
    resp = await _ask(fleet, "agent", profile_model, chain=chain, turn=1, history=True)
    row = await _wait_row(fleet, wanted=asked_before + 1, where=lambda r: r.model_requested == profile_model)
    await asyncio.gather(owner_turn, guest_turn)
    return resp, row


def _rig(servers_first: str = "gatey", gatey_residency: bool = False) -> dict:
    specs = {
        "gatey": ServerSpec(name="gatey", engine="gatey", max_concurrent=1, residency_enabled=gatey_residency),
        "resid": ServerSpec(name="resid", engine="resid", max_concurrent=1, residency_enabled=True),
    }
    order = [specs["gatey"], specs["resid"]] if servers_first == "gatey" else [specs["resid"], specs["gatey"]]
    return {
        "engines": [_ENGINE_GATEY, _ENGINE_RESID],
        "servers": order,
        "keys": [KeySpec(label="agent")],
        "settings": KNOBS,
    }


async def test_a_profile_turn_the_queue_moves_onto_the_residency_box_is_asked_there(capfd):
    """The report's shape, ruled: served by the residency box, and asked there.

    Read the assertions as the ledger reads them:
    * `server_id` is the residency box — the request really did land there;
    * `queue_wait_ms > 0` — it got there through the fleet award, not by the walk choosing it;
    * `residency_wait_ms` non-NULL and above zero — the acting gate ran against **the box that serves**,
      found its pair worth defending, and made this caller pay for it. Before #531 this column was NULL
      here, which is not "owed nothing" (that is `0`) but never asked;
    * `residency_declined_by` NULL and `residency_wait_bound` `grace` — an answer, bounded by the rule
      that says so: the resident's turn had just completed, so what the re-ask found running was its
      think-gap (#441);
    * the box's own timeline — its resident turn had finished before the moved request's turn began.
      That ordering is what the hold buys: the pair is not entered while the claim is live.
    """
    async with sim_fleet(**_rig()) as fleet:
        profile = f"pool-{fleet.uid}"
        await _seed_profile(ADMIN, profile, [fleet.model("shared")])
        profile_model = f"{ADMIN}/{profile}"

        # Turn 1 lands on the residency box and becomes that pair's resident conversation.
        first = await _ask(fleet, "agent", fleet.direct_model("resid", "shared"), chain="owner", turn=1, history=True)
        assert first.status_code == 200
        assert (await fleet.wait_rows(1))[0].server_id == fleet.server_ids["resid"]

        # Start the log window at this request: a `capfd` read returns everything since the last one,
        # and the fleet's own startup lines are older than it.
        capfd.readouterr()
        resp, row = await _profile_turn(fleet, profile_model=profile_model, chain="victim")

        assert resp.status_code == 200, await resp.aread()
        assert row.server_id == fleet.server_ids["resid"], (
            "the fleet award did not move this request onto the residency box, so the rig does not "
            "reproduce the report's path"
        )
        assert (row.queue_wait_ms or 0) > 0, (
            "the request did not reach the residency box through the queue: without a queue wait the "
            "walk chose it directly, and the acting gate would have run"
        )
        assert row.residency_wait_ms is not None, (
            "the acting gate was still not asked of the machine the fleet award served "
            f"(wait={row.residency_wait_ms}, declined_by={row.residency_declined_by}) — #531's re-ask is "
            "not running downstream of `fleet_award_rehome`"
        )
        assert row.residency_wait_ms > 0, (
            "the box owed this pair a hold — its resident conversation had just finished and was inside "
            f"its think-gap — yet the re-ask imposed none (wait={row.residency_wait_ms}, "
            f"declined_by={row.residency_declined_by})"
        )
        assert row.residency_declined_by is None, (
            f"the re-ask declined the hold it had just imposed: {row.residency_declined_by}"
        )
        assert row.residency_wait_bound == "grace", (
            f"the hold was bounded by {row.residency_wait_bound!r}, not the resident's think-gap: the "
            "re-ask is being answered by something other than the pair's live claim"
        )
        assert row.residency_pair_waiters is not None, (
            "#446's count is missing from the moved dispatch's answer, so the bound on this wait has "
            "no contention figure beside it"
        )
        # #532's two ids, on the row #531 moved. `gatey` was never asked — residency is off there, so the
        # walk's queue produced no residency answer at all and the column stays NULL rather than naming a
        # machine that was consulted (#66). The re-ask's machine is the residency box, and it is the same
        # box `server_id` names: after #531 the hold on this row is priced against the box that served it.
        assert row.residency_asked_server_id is None, (
            f"the row names {row.residency_asked_server_id} as a machine its residency verdict is about, "
            "but the walk queued on a box with residency off, where no question was asked"
        )
        assert row.residency_reask_server_id == fleet.server_ids["resid"], (
            "the re-ask's machine is not on the row, so a moved dispatch still cannot say which box its "
            f"hold was priced against (asked={row.residency_asked_server_id}, "
            f"reask={row.residency_reask_server_id}, served={row.server_id})"
        )
        assert row.shadow_conv_eligible is True, (
            "the shadow did not say this caller owed a hold, so there is nothing here to compare the "
            "acting verdict against"
        )
        assert (row.shadow_hold_ms or 0) > 0

        # And the box kept its claim: the resident's turn ran to its end before the moved request's turn
        # began, which is the ordering #439's hold exists to hold. `victim` is still a new chain, so its
        # own prefill is cold either way — what the hold defends is the pair, not the arrival.
        cold = [e for e in fleet.engine("resid").timeline if e["chain"] == "victim"]
        resident = [e for e in fleet.engine("resid").timeline if e["chain"] == "owner"]
        assert cold and resident, f"the rig did not put both chains on the residency box: {cold}"
        assert resident[-1]["end"] is not None and cold[0]["asked_at"] >= resident[-1]["end"], (
            f"the residency box began the moved turn while its resident conversation still held the "
            f"pair: resident ended {resident[-1]['end']}, arrival asked at {cold[0]['asked_at']}"
        )

    # The route the request took, in the router's own words: parked on the machine the pool put first,
    # granted the slot the residency box freed, then sent back into that box's queue to pay the hold the
    # box was owed. Read after the rig closed, and all four events together, so a run that hopped (#314)
    # or spent its one ask says which it did instead of reading as "the router logged nothing".
    events = _events(capfd, _REHOME_EVENTS)
    rehomed = [e for e in events if e["event"] == "fleet_award_rehome"]
    assert len(rehomed) == 1, [e["event"] for e in events]
    assert rehomed[0]["admitted_to"] == fleet.server_ids["gatey"]
    assert rehomed[0]["granted_server_id"] == fleet.server_ids["resid"]
    requeued = [e for e in events if e["event"] == "fleet_award_residency_requeue"]
    assert len(requeued) == 1, [e["event"] for e in events]
    assert requeued[0]["granted_server_id"] == fleet.server_ids["resid"]
    given_up = [e for e in events if e["event"] in {"fleet_award_residency_unasked", "fleet_award_unhomed"}]
    assert not given_up, f"the correction gave up on this request instead of standing it in the queue: {given_up}"


async def test_the_same_ask_spelled_for_one_server_is_asked_and_held():
    """The maintainer's control: the same contention, the same box, the direct spelling.

    A `<server>/` prefix yields one candidate, so the acting gate is necessarily asked of the machine
    that serves. It is asked, it owes something (the resident's turn is in flight), and the caller
    waits for it before taking the slot — which is why the direct path *feels* like it is working and
    the pool path feels like it is not.
    """
    async with sim_fleet(**_rig()) as fleet:
        first = await _ask(fleet, "agent", fleet.direct_model("resid", "shared"), chain="owner", turn=1, history=True)
        assert first.status_code == 200

        owner_turn = asyncio.create_task(
            _ask(fleet, "agent", fleet.direct_model("resid", "shared"), chain="owner", turn=2, history=True)
        )
        await _in_flight(fleet, "resid", "owner")
        guest_turn = asyncio.create_task(
            _ask(fleet, "agent", fleet.direct_model("gatey", "shared"), chain="guest", turn=1, history=True)
        )
        await _in_flight(fleet, "gatey", "guest")

        resp = await _ask(fleet, "agent", fleet.direct_model("resid", "shared"), chain="victim", turn=1, history=True)
        assert resp.status_code == 200, await resp.aread()
        await asyncio.gather(owner_turn, guest_turn)

        row = await _wait_row(
            fleet, wanted=3, where=lambda r: r.model_requested == fleet.direct_model("resid", "shared")
        )
        assert row.residency_wait_ms is not None, (
            "the direct spelling was not asked either — the acting gate is not being reached at all"
        )
        assert row.residency_wait_ms > 0, (
            f"residency was asked and owed nothing (wait={row.residency_wait_ms}, "
            f"declined_by={row.residency_declined_by}): the resident's turn was not in flight, so the "
            "rig is not holding the pair it claims to"
        )
        # The direct spelling queues on the box it is served by, so one id is enough and the second never
        # appears: this is the shape every residency row should have, and what the moved row above shows is
        # a deviation from it, not a different rule.
        assert row.residency_asked_server_id == fleet.server_ids["resid"], (
            "the direct spelling's hold is not attributed to the machine it queued against "
            f"(asked={row.residency_asked_server_id}, served={row.server_id})"
        )
        assert row.residency_reask_server_id is None, (
            "a request the fleet award never moved reports a second residency machine it was never asked about"
        )


async def test_the_same_pool_lists_the_residency_box_first_and_the_hold_is_asked():
    """The discriminator is which box the caller was admitted against, not that a pool was used.

    Same fleet, same contention, same traffic: only the pool's order changes, and with it the machine
    the walk queues against — which is the only machine the acting gate is ever asked about. A pool can
    therefore be written to dodge the gap, which is why the live NULLs were a property of the pool's
    order rather than evidence about the residency rule itself.
    """
    async with sim_fleet(**_rig(servers_first="resid")) as fleet:
        profile = f"pool-{fleet.uid}"
        await _seed_profile(ADMIN, profile, [fleet.model("shared")])
        profile_model = f"{ADMIN}/{profile}"

        first = await _ask(fleet, "agent", fleet.direct_model("resid", "shared"), chain="owner", turn=1, history=True)
        assert first.status_code == 200

        resp, row = await _profile_turn(fleet, profile_model=profile_model, chain="victim")
        assert resp.status_code == 200, await resp.aread()
        assert row.server_id == fleet.server_ids["resid"]
        assert row.residency_wait_ms is not None, (
            "the acting gate was skipped even with the residency box listed first, so the defect is "
            "not the pool order and this file's diagnosis is wrong"
        )
        # The pool lists the residency box first, so the walk's own ask is about the box that serves and
        # one id covers the row: no second machine was ever consulted (#532).
        assert row.residency_asked_server_id == fleet.server_ids["resid"], (
            f"the hold on this row is attributed to {row.residency_asked_server_id}, not to the box the "
            "pool put first and the request was served by"
        )
        assert row.residency_reask_server_id is None, (
            "a dispatch the fleet award never moved reports a second residency machine"
        )


async def test_a_hold_paid_at_the_parking_box_is_recorded_against_that_box():
    """#532's record: a row whose wait was priced against a box it did not serve now says so.

    This is the shape the two columns exist to make countable, and it is *not* #531's bug: residency is
    enabled on **both** boxes here, so the walk's ask was correctly made, of the machine that candidate
    was. It happened to be the wrong machine. The caller queued at `gatey`, paid a hold priced against
    `gatey`'s resident conversation, and was then granted the slot `resid` freed — SPEC-Q1 makes the
    award fleet-wide and `scheduler.py`'s `_stand_owed` binds a stand to the machine it was priced
    against, so a stand owed to `gatey` does not stop `resid` awarding that waiter mid-hold.

    Before #532 a row like this read exactly like a well-behaved one: `residency_wait_ms` above zero, a
    bound named, the serving box named by `server_id`. What it was actually reporting was seconds spent
    predicting a machine the request then walked away from, and nothing in the row could tell the two
    apart. `residency_asked_server_id` is the difference: it names the parking box, and this row is the
    count #532 was opened to allow (`asked != server_id`).

    The pre-ask's wait is *not* removed by #531's correction and this test does not pretend otherwise:
    `residency_wait_ms` is the sum of both asks by that ruling, so the row reports what the caller really
    waited and the two ids say what was summed. Whether the sum should become two columns is the half of
    #532 still open.
    """
    async with sim_fleet(**_rig(gatey_residency=True)) as fleet:
        profile = f"pool-{fleet.uid}"
        await _seed_profile(ADMIN, profile, [fleet.model("shared")])
        profile_model = f"{ADMIN}/{profile}"

        first = await _ask(fleet, "agent", fleet.direct_model("resid", "shared"), chain="owner", turn=1, history=True)
        assert first.status_code == 200
        assert (await fleet.wait_rows(1))[0].server_id == fleet.server_ids["resid"]

        resp, row = await _profile_turn(fleet, profile_model=profile_model, chain="victim")

        assert resp.status_code == 200, await resp.aread()
        assert row.server_id == fleet.server_ids["resid"], (
            "the fleet award did not move this request, so the row is not the shape under test"
        )
        assert row.residency_wait_ms is not None and row.residency_wait_ms > 0, (
            f"no residency wait was imposed on either ask (wait={row.residency_wait_ms}, "
            f"declined_by={row.residency_declined_by}), so there is nothing here to attribute"
        )
        # The whole point of the column: the wait this caller paid was priced against the box it parked
        # at, and that is not the box that answered it.
        assert row.residency_asked_server_id == fleet.server_ids["gatey"], (
            "the pre-queue ask is not attributed to the machine this request queued against "
            f"(asked={row.residency_asked_server_id}, served={row.server_id})"
        )
        assert row.residency_asked_server_id != row.server_id, (
            "a hold priced against a machine the request never served is still indistinguishable from a "
            f"hold that defended the serving box (asked={row.residency_asked_server_id}, "
            f"served={row.server_id}) — #532's record is not being written"
        )
        # #531's correction ran afterwards, so the serving box was asked too and names itself as such.
        assert row.residency_reask_server_id == fleet.server_ids["resid"], (
            "the second ask is missing from the row, so the sum in `residency_wait_ms` still has no "
            "second term to read it against"
        )
        # `queue_wait_ms` reads 0 on this row and that is not a contradiction: #211's windows are windows on a
        # *slot*, and the wait this caller paid was a residency hold, already booked in `residency_wait_ms`.
        # With residency on both boxes the caller kept its place in the line through the hold, so it met the
        # granted slot with no slot wait left. The residency column is what carries the cost here — which is
        # exactly why the machine those seconds were spent on has to be on the row.
        assert row.residency_wait_bound in {"turn", "window", "grace", "hold-cap"}, (
            f"the wait was bounded by {row.residency_wait_bound!r}, which is not one of #446's four rules"
        )
        assert row.residency_pair_waiters is not None, (
            "the answer's contention count is missing, so the row cannot say whether anybody was waiting "
            "behind the pair this caller was made to defend"
        )
