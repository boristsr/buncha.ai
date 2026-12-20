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

Every residency wait below is read from #532's two columns, one per ask: `residency_wait_ms` is the hold the
machine this attempt queued against imposed, `residency_reask_wait_ms` the one the machine that granted the
slot imposed, each beside its own machine id. What the caller actually waited is their sum, and the split is
what makes the half spent on a box the request walked away from countable on its own — the measurement the
report above could only describe.

Seven tests, same contention, same landing machine — only the spelling, the pool's order, which models each
box serves, and which boxes have residency enabled change:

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
  a slot elsewhere. The row now names both machines and carries each ask's wait in its own column, so that
  wasted half is countable instead of invisible.
* `test_the_reask_names_the_pair_the_award_landed_on_not_the_one_it_parked_at` — the residency question is
  about a **(machine, model)** pair, and on a pool whose entries live on different boxes the walk's pair
  and the served pair are not the same thing. Asked about the wrong one, the re-ask answers "nothing
  resident" and the row reads as a legitimate zero.
* `test_the_parking_box_that_was_asked_and_owed_nothing_does_not_erase_the_awards_hold` — the one shape
  where the two asks disagree: the parking box is residency-enabled but cold on the model being asked
  about, so it writes `0` in its own column, and the warm box's real hold lands in the second column
  beside its own machine id — neither answer can reach the other's column.
* `test_a_hold_the_award_moves_off_its_box_ends_at_the_grant` — #572. The shape those columns made
  countable, with its cost now removed: residency on the parking box, **off** on the box that serves, so
  the caller is held where it parked, granted elsewhere, and never re-asked at all. The wait stops at the
  grant instead of running out, and the row names the reason (`residency_declined_by: award-elsewhere`).
  That is the population the 2026-12-04 read found on `router.example` — 37 rows, no second ask anywhere on them.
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
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

# Every test here boots a simulated fleet and drives real HTTP through it (#354's long set). Measured on
# the 2026-12-01 run: 53 s for six tests, 8.2-11.5 s each — the cost is the two resident turns the rigs
# wait out (`turn_ms=2400` on the parking box, `queue_wait_timeout_s` on the re-ask), not the asserts.
# The seventh (#572's witness) costs the same again: it holds the same 2.4 s resident turn, because the
# point of it is a caller that leaves that turn early.
pytestmark = pytest.mark.slow

ADMIN = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]

# The residency box is the *fast* one here on purpose: the report's box was the slower of the pair and
# still lost traffic it should have defended, so making speed irrelevant keeps the failure on the
# routing rule rather than on the engine's numbers.
#
# `gatey` (no residency) holds a long turn so the walk cannot start there; `resid` (residency on)
# holds a short one and frees first, which is what makes the fleet award hand the waiter to the box
# the walk never asked. `cold_chain_ms` is the conversation-cache miss the ruling exists to prevent.
_ENGINE_GATEY = EngineSpec(name="gatey", models=("shared",), turn_ms=2400, cold_chain_ms=900)
_ENGINE_RESID = EngineSpec(name="resid", models=("shared",), turn_ms=400, cold_chain_ms=900)
# The two rigs that ask *which pair* was asked about, not only which machine:
# `holdy` serves a model `resid` does not, so a request can park on one pair and be served on another;
# `gatey` serves both, so it can be busy on one pair while the pair it is asked about is cold.
_ENGINE_HOLDY = EngineSpec(name="holdy", models=("other",), turn_ms=2400, cold_chain_ms=900)
_ENGINE_GATEY_BOTH = EngineSpec(name="gatey", models=("shared", "other"), turn_ms=2400, cold_chain_ms=900)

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


def _pair_rig() -> dict:
    """Two boxes that serve **different models**, so a parked candidate and a served pair differ.

    `holdy` is the only box with `other`, `resid` the only one with `shared`. A pool listing both models
    therefore queues the caller against one pair (`holdy`/`other`) and, once the fleet award moves it,
    dispatches it on the other (`resid`/`shared`) — which is the pair the residency question has to be
    about. Residency is on `resid` only, so the parking box gives no answer at all.
    """
    return {
        "engines": [_ENGINE_HOLDY, _ENGINE_RESID],
        "servers": [
            ServerSpec(name="holdy", engine="holdy", max_concurrent=1),
            ServerSpec(name="resid", engine="resid", max_concurrent=1, residency_enabled=True),
        ],
        "keys": [KeySpec(label="agent")],
        "settings": KNOBS,
    }


def _cold_pair_rig() -> dict:
    """Two residency boxes, where the parking box has nothing resident **on the model being asked about**.

    `gatey` serves both models but is busy on `other`, so its pair for `shared` has never dispatched:
    the acting gate is asked there and answers "nothing resident, nothing to protect", which the ledger
    writes as `0`, not NULL (#66). `resid` is the box whose `shared` pair is warm.
    """
    return {
        "engines": [_ENGINE_GATEY_BOTH, _ENGINE_RESID],
        "servers": [
            ServerSpec(name="gatey", engine="gatey", max_concurrent=1, residency_enabled=True),
            ServerSpec(name="resid", engine="resid", max_concurrent=1, residency_enabled=True),
        ],
        "keys": [KeySpec(label="agent")],
        "settings": KNOBS,
    }


async def test_a_profile_turn_the_queue_moves_onto_the_residency_box_is_asked_there(capfd):
    """The report's shape, ruled: served by the residency box, and asked there.

    Read the assertions as the ledger reads them:
    * `server_id` is the residency box — the request really did land there;
    * `queue_wait_ms > 0` — it got there through the fleet award, not by the walk choosing it;
    * `residency_reask_wait_ms` non-NULL and above zero, and `residency_wait_ms` NULL — the acting gate ran
      against **the box that serves** and made this caller pay for it, and #532's split puts that wait in
      the column beside the machine that priced it. Before #531 this figure was missing here altogether,
      which is not "owed nothing" (that is `0`) but never asked: the walk's box runs no residency, so its
      wait column stays NULL rather than borrowing the granting box's seconds;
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
        assert row.residency_wait_ms is None, (
            f"the first ask's wait column carries {row.residency_wait_ms} on a row whose walk queued on a "
            "box with residency off (#532): the column is the box this attempt asked, not whatever wait "
            "the request ended up paying"
        )
        assert row.residency_reask_wait_ms is not None, (
            "the acting gate was still not asked of the machine the fleet award served "
            f"(reask_wait={row.residency_reask_wait_ms}, declined_by={row.residency_declined_by}) — "
            "#531's re-ask is not running downstream of `fleet_award_rehome`"
        )
        assert row.residency_reask_wait_ms > 0, (
            "the box owed this pair a hold — its resident conversation had just finished and was inside "
            f"its think-gap — yet the re-ask imposed none (reask_wait={row.residency_reask_wait_ms}, "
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
        # #532's Q2 ruling on the same row: the counterfactual above was asked of a machine, and the row
        # has to say which one. It is not `server_id` here — the shadow is evaluated inside the candidate
        # walk, so on a dispatch the award later moves it is priced against the box the walk queued on,
        # while the acting hold further down is priced against the box that served. Without this column
        # the two halves of the row look like two verdicts about one machine.
        assert row.shadow_residency_server_id in fleet.server_ids.values(), (
            f"the residency shadow's machine is not on the row ({row.shadow_residency_server_id}), so the "
            "counterfactual cannot be told apart from one about the box that answered the request"
        )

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
        # #532's counterpart: no second ask means no second term, not a `0` that reads as a free hold the
        # granting box waved through. This is the control for the moved rows below, where the two terms are
        # both present and belong to different machines.
        assert row.residency_reask_wait_ms is None, (
            f"a single-ask dispatch carries a second wait ({row.residency_reask_wait_ms}) it never paid"
        )


async def test_the_reask_names_the_pair_the_award_landed_on_not_the_one_it_parked_at(capfd):
    """The second ask is about **(machine, model)**, not just the machine: a pool can park the caller on
    one pair and serve it on another.

    The first three tests move a request between two boxes that both serve `shared`, so the residency
    question's model half is the same on both ends and never gets tested. Here the pool lists two models
    on two different boxes — `other` lives only on `holdy`, `shared` only on `resid` — so the walk queues
    the caller against `holdy/other` while the pair the award hands it is `resid/shared`, the one whose
    resident conversation is live. If the re-ask reused the walk's candidate instead of `ch` after the
    re-home, it would ask `resid` about `other` — a pair `resid` has never dispatched — answer "nothing
    resident", and let the caller walk straight onto a warm prefix it was supposed to defend, with
    its wait column reading `0` rather than NULL. That reading is the reason this shape needs its own
    witness: a wrong model here looks exactly like a legitimate "nothing owed" answer. #532's split makes
    the same failure louder: the ask that should have paid belongs to `resid`, and `holdy` runs no
    residency, so a wrong pair leaves both wait columns reading as though nobody was held.
    """
    async with sim_fleet(**_pair_rig()) as fleet:
        profile = f"pool-{fleet.uid}"
        # Insertion order is the pool's own ranking, so the walk steps up to `holdy`/`other` first.
        await _seed_profile(ADMIN, profile, [fleet.model("other"), fleet.model("shared")])
        profile_model = f"{ADMIN}/{profile}"

        first = await _ask(fleet, "agent", fleet.direct_model("resid", "shared"), chain="owner", turn=1, history=True)
        assert first.status_code == 200
        assert (await fleet.wait_rows(1))[0].server_id == fleet.server_ids["resid"]

        capfd.readouterr()

        owner_turn = asyncio.create_task(
            _ask(fleet, "agent", fleet.direct_model("resid", "shared"), chain="owner", turn=2, history=True)
        )
        await _in_flight(fleet, "resid", "owner")
        # The parking box is busy on *its* model, which is not the model the caller will be served on.
        guest_turn = asyncio.create_task(
            _ask(fleet, "agent", fleet.direct_model("holdy", "other"), chain="guest", turn=1, history=True)
        )
        await _in_flight(fleet, "holdy", "guest")

        asked_before = sum(1 for r in await _fleet_rows(fleet) if r.model_requested == profile_model)
        resp = await _ask(fleet, "agent", profile_model, chain="victim", turn=1, history=True)
        row = await _wait_row(fleet, wanted=asked_before + 1, where=lambda r: r.model_requested == profile_model)
        await asyncio.gather(owner_turn, guest_turn)

        assert resp.status_code == 200, await resp.aread()
        assert row.server_id == fleet.server_ids["resid"], (
            "the award did not move this request onto the box that holds the warm pair, so the rig is "
            "not the shape under test"
        )
        assert (row.queue_wait_ms or 0) > 0, "the request reached `resid` through the walk, not the fleet award"
        assert row.residency_asked_server_id is None, (
            f"the walk's candidate `holdy`/`other` reported a residency answer ({row.residency_asked_server_id}) "
            "on a box with residency switched off"
        )
        assert row.residency_reask_server_id == fleet.server_ids["resid"], (
            "the re-ask is missing, so nothing on this row says which pair its hold was priced against "
            f"(asked={row.residency_asked_server_id}, reask={row.residency_reask_server_id})"
        )
        assert row.residency_reask_wait_ms is not None and row.residency_reask_wait_ms > 0, (
            "the re-ask owed nothing on a pair that had a live resident: it was asked about the walk's "
            f"candidate (`other`) rather than the model actually served (reask_wait={row.residency_reask_wait_ms}, "
            f"declined_by={row.residency_declined_by})"
        )
        assert row.residency_wait_ms is None, (
            f"the walk's box `holdy` runs no residency, yet its wait column carries "
            f"{row.residency_wait_ms}: the first ask's column is only written by an ask of that box"
        )
        assert row.residency_wait_bound == "grace", (
            f"the hold was bounded by {row.residency_wait_bound!r}; the resident `shared` turn had just "
            "completed, so its think-gap is what the re-ask should have found running"
        )

        events = _events(capfd, _REHOME_EVENTS)
        rehomed = [e for e in events if e["event"] == "fleet_award_rehome"]
        assert len(rehomed) == 1, [e["event"] for e in events]
        assert rehomed[0]["admitted_to"] == fleet.server_ids["holdy"]
        assert rehomed[0]["granted_server_id"] == fleet.server_ids["resid"]
        assert rehomed[0]["model"] == fleet.model("shared"), (
            f"the re-home logged {rehomed[0]['model']!r}, not the model the granted machine serves"
        )
        requeued = [e for e in events if e["event"] == "fleet_award_residency_requeue"]
        assert len(requeued) == 1, [e["event"] for e in events]
        assert requeued[0]["model"] == fleet.model("shared")


async def test_the_parking_box_that_was_asked_and_owed_nothing_does_not_erase_the_awards_hold():
    """Two asks that give opposite answers, each kept in the column of the box that answered it.

    Both boxes have residency switched on, but `gatey` is busy on `other` — so the pair the walk asks
    about, `gatey/shared`, has never dispatched and the gate answers honestly "nothing resident, nothing
    to protect". That is a `0`, not a NULL (#66), and #531's worry was that the re-ask on `resid`, where
    the same model *is* warm and does owe a hold, would write over that zero or be written over by it.
    #532's ruling settles it by construction rather than by a guard: the first ask's `0` stays in
    `residency_wait_ms` beside `residency_asked_server_id`, the second ask's hold goes in
    `residency_reask_wait_ms` beside `residency_reask_server_id`, and neither can reach the other's
    column. Read against `test_the_same_pool_lists_the_residency_box_first_and_the_hold_is_asked`, which
    has one ask and one machine, this is the row that shows why one column could not carry both answers.
    """
    async with sim_fleet(**_cold_pair_rig()) as fleet:
        profile = f"pool-{fleet.uid}"
        await _seed_profile(ADMIN, profile, [fleet.model("shared")])
        profile_model = f"{ADMIN}/{profile}"

        first = await _ask(fleet, "agent", fleet.direct_model("resid", "shared"), chain="owner", turn=1, history=True)
        assert first.status_code == 200

        # Occupy `gatey` on its other model: it cannot start the caller's turn, and its `shared` pair stays
        # cold, which is the whole point.
        guest_turn = asyncio.create_task(
            _ask(fleet, "agent", fleet.direct_model("gatey", "other"), chain="guest", turn=1, history=True)
        )
        await _in_flight(fleet, "gatey", "guest")
        owner_turn = asyncio.create_task(
            _ask(fleet, "agent", fleet.direct_model("resid", "shared"), chain="owner", turn=2, history=True)
        )
        await _in_flight(fleet, "resid", "owner")

        asked_before = sum(1 for r in await _fleet_rows(fleet) if r.model_requested == profile_model)
        resp = await _ask(fleet, "agent", profile_model, chain="victim", turn=1, history=True)
        row = await _wait_row(fleet, wanted=asked_before + 1, where=lambda r: r.model_requested == profile_model)
        await asyncio.gather(owner_turn, guest_turn)

        assert resp.status_code == 200, await resp.aread()
        assert row.server_id == fleet.server_ids["resid"]
        # #887 (ruled 2026-12-17): a floor, not a knife-edge. What this line claims is that the caller was
        # *moved* by the fleet award, and the only duration the rig states for that wait is `resid`'s
        # resident turn the award has to wait behind. Measured at these settings: 376-386 ms of slot wait
        # against the 400 ms turn, and 883 ms when the turn is lengthened to 900 ms — the wait scales with
        # the rig, which is what makes a fraction of the turn an honest bound and a millisecond allowance a
        # number that would drift. Half the turn keeps the margin this corpus states outright in
        # `tests/test_design_thrash_interleaving.py` — "keeps a 2x margin so it fails on a mechanism that
        # stops rationing rather than on measurement noise" — and still fails the mechanism failure #25953
        # measured: this same row reading `queue_wait_ms` 0 on a starved box.
        min_waited_ms = _ENGINE_RESID.turn_ms * 0.5
        assert (row.queue_wait_ms or 0) >= min_waited_ms, (
            f"the row shows a {row.queue_wait_ms} ms slot wait against a {min_waited_ms:.0f} ms floor — half "
            f"of `resid`'s {_ENGINE_RESID.turn_ms} ms resident turn, the duration the fleet award waits for. "
            "The fraction, not a zero-test, is #887's ruling for this family of timing proofs: a wait that "
            "registers 0 on a starved box was never the shape under test, and the row cannot report the "
            "wait the fleet award made it pay if it records no wait at all"
        )
        # The parking box *was* consulted about the model under discussion, and said nothing was owed.
        assert row.residency_asked_server_id == fleet.server_ids["gatey"], (
            "the cold `shared` pair on `gatey` did not record its answer, so a reader cannot tell it was "
            f"asked and waved the caller through (asked={row.residency_asked_server_id})"
        )
        assert row.residency_reask_server_id == fleet.server_ids["resid"], (
            "the warm box's ask is missing, so the row still cannot say which machine its wait was owed by"
        )
        assert row.residency_wait_ms == 0, (
            "the cold box's own answer is missing from its column: it was asked and waved the caller "
            f"through, which is `0` there, not NULL (wait={row.residency_wait_ms})"
        )
        assert row.residency_reask_wait_ms is not None and row.residency_reask_wait_ms > 0, (
            "the warm box's hold is missing from its own column — the row cannot report a hold the "
            f"granting box imposed (reask_wait={row.residency_reask_wait_ms}, "
            f"declined_by={row.residency_declined_by})"
        )
        assert row.residency_wait_bound == "grace", (
            f"the bound reads {row.residency_wait_bound!r}, which does not describe `resid`'s resident "
            "conversation — the bound must come from the last answer that imposed a wait"
        )
        assert row.residency_declined_by is None, (
            f"a hold was imposed and then declined on the same row ({row.residency_declined_by})"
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
        assert row.residency_reask_wait_ms is None, (
            "and a second wait it never paid (#532): the second column is written only by a second ask"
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
    #532's ruling gives each ask its own column, so `residency_wait_ms` is the seconds paid to `gatey` and
    `residency_reask_wait_ms` the ones paid to `resid`. The first term is the waste this ticket was opened
    to count — a hold bought for a box the request never entered — and it is now readable on its own,
    without subtracting the granting box's hold from a summed figure to get at it.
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
            f"no residency wait was imposed at the parking box (wait={row.residency_wait_ms}, "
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
            "the second ask is missing from the row, so its wait has no machine to read it against"
        )
        # #532's Q1 ruling: the second ask's seconds are in their own column, so `residency_wait_ms` on
        # this row is the parking box's hold and nothing else — the waste is readable without subtracting
        # the granting box's wait from a summed figure to get at it.
        assert row.residency_reask_wait_ms is not None, (
            f"the box that granted the slot was asked and its wait column reads {row.residency_reask_wait_ms}, "
            "so the first term cannot be separated from the second"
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


def _moved_off_box_rig() -> dict:
    """Residency on the box the caller parks at, **off** on the box that serves it: `router.example`'s shape.

    Every other rig in this file lands the request on the residency box, which is the case #531 was written
    for. On the live fleet the ratio runs the other way: `box-anon` is the only residency-enabled
    box, and the requests it holds are served by `box-anon` and the 3090, which run no residency at all.
    Over the 24 h of the new build (2026-12-04) that was 76 of 163 held rows and 4,562 s of 8,909 s of hold,
    37 rows of them never re-asked because there was no residency on the box that granted them. A row in
    this rig has to carry the whole story with one ask behind it.
    """
    return {
        "engines": [_ENGINE_GATEY, _ENGINE_RESID],
        "servers": [
            ServerSpec(name="gatey", engine="gatey", max_concurrent=1, residency_enabled=True),
            ServerSpec(name="resid", engine="resid", max_concurrent=1),
        ],
        "keys": [KeySpec(label="agent")],
        "settings": KNOBS,
    }


async def test_a_hold_the_award_moves_off_its_box_ends_at_the_grant(capfd):
    """#572 (SPEC-H4): a hold the award moves off its box ends at the grant, and the row says why.

    The shape, in the order it happens: the caller's pair is resident on `gatey`; `gatey` is busy with that
    resident's own 2.4 s turn; `resid` is busy with a 0.4 s turn that is about to free; the pool turn parks at
    `gatey`, is asked there, and is owed a hold bounded by the resident's turn; `resid`'s slot frees and
    SPEC-Q1's award hands it to this caller, mid-hold; the serving box runs no residency, so there is no
    second ask to be had.

    Before #572 the row read as a patient request: it paid the rest of `gatey`'s hold and then walked over to
    `resid`, whose slot had been occupied and idle while it did. Now `resid`'s dispatch names the instant the
    caller may leave, the hold-await returns there, and the row carries `residency_declined_by:
    award-elsewhere` beside the seconds actually spent. Nothing about the hold's *strength* moved — `gatey`'s
    claim still binds `gatey`, and the reservation disappears only because this waiter left the line.

    The wait bound the first ask named is the resident's turn, 2.4 s, so a wait well under half of it is the
    release rather than a shorter bound: the caller left while the pair it was defending was still generating.
    """
    async with sim_fleet(**_moved_off_box_rig()) as fleet:
        profile = f"pool-{fleet.uid}"
        await _seed_profile(ADMIN, profile, [fleet.model("shared")])
        profile_model = f"{ADMIN}/{profile}"

        first = await _ask(fleet, "agent", fleet.direct_model("gatey", "shared"),
                           chain="owner", turn=1, history=True)
        assert first.status_code == 200
        assert (await fleet.wait_rows(1))[0].server_id == fleet.server_ids["gatey"], (
            "the resident conversation did not land on the residency box, so no pair is resident there")

        owner = asyncio.create_task(
            _ask(fleet, "agent", fleet.direct_model("gatey", "shared"), chain="owner", turn=2, history=True))
        await _in_flight(fleet, "gatey", "owner")
        drifter = asyncio.create_task(
            _ask(fleet, "agent", fleet.direct_model("resid", "shared"), chain="drifter", turn=1, history=True))
        await _in_flight(fleet, "resid", "drifter")

        asked_before = sum(1 for r in await _fleet_rows(fleet) if r.model_requested == profile_model)
        resp = await _ask(fleet, "agent", profile_model, chain="victim", turn=1, history=True)
        row = await _wait_row(fleet, wanted=asked_before + 1, where=lambda r: r.model_requested == profile_model)
        await asyncio.gather(owner, drifter)

        assert resp.status_code == 200, await resp.aread()
        assert row.server_id == fleet.server_ids["resid"], (
            "the fleet award did not move this request, so this row is not the shape under test")
        assert row.residency_asked_server_id == fleet.server_ids["gatey"], (
            "the hold was not attributed to the box this caller parked at, so there is no moved hold here")
        assert row.residency_reask_server_id is None, (
            "the serving box runs no residency: this row must read 'never re-asked', which is the 37-row "
            "population the live measurement found")
        assert row.residency_reask_wait_ms is None, (
            "#532: the second wait column belongs to the granting box, and this row's granting box was "
            "never asked. Its whole hold is the first column, priced against the parking box")
        assert row.residency_wait_ms and row.residency_wait_ms > 0, (
            f"no hold was owed at the parking box (wait={row.residency_wait_ms}, "
            f"declined_by={row.residency_declined_by}), so there was nothing here to release")
        assert row.residency_declined_by == "award-elsewhere", (
            f"#572: a caller held by one box and served by another reads {row.residency_declined_by!r}, so "
            "the ledger still cannot tell a hold that bought a warm turn from one that bought nothing")
        # The bound the first ask named is the window (5 s in `KNOBS`) and the caller's own cap is the same
        # 5 s, so a wait near either is the caller paying the hold out. The grant is what cut it, and the
        # grant has a cost the rig states: `resid`'s turn is 400 ms plus the 900 ms cold-chain charged for a
        # new conversation, so the release lands near 1.3 s and the alternative is 5 s.
        paid_out_ms = int(KNOBS["conv_residency_window_s"] * 1000)
        granted_at_ms = _ENGINE_RESID.turn_ms + _ENGINE_RESID.cold_chain_ms
        assert row.residency_wait_ms < granted_at_ms + 400, (
            f"the caller waited {row.residency_wait_ms} ms against a {row.residency_wait_bound!r} bound, which "
            f"is not the {granted_at_ms} ms it took the other box to free the slot that granted it: the award "
            f"moved this request and it paid the {paid_out_ms} ms wait out anyway")
        # `queue_wait_ms` is measured from the instant the stand opened, and #572 sets that to the grant. The
        # bound is the caller's own poll slice (`_HOLD_POLL_MS`, 250 ms): a wait under it means the caller was
        # woken by the grant rather than discovered by the next slice.
        assert row.queue_wait_ms is not None and row.queue_wait_ms < 250, (
            f"the slot wait reads {row.queue_wait_ms}, which is not the instant the other box granted it")

        events = _events(capfd, {"residency_hold_released_for_award"})
        assert events, (
            "the release wrote no log line, so an operator watching a live fleet cannot see a hold ending "
            "for an award while it happens")
        released = events[-1]
        assert released["held_server_id"] == fleet.server_ids["gatey"], (
            f"the release line names server {released.get('held_server_id')}, not the residency box the caller "
            "was defending")
        assert released["model"] == fleet.model("shared"), (
            f"the release line names {released.get('model')!r}, not the pair that was being defended")
        assert released["residency_wait_ms"] == row.residency_wait_ms, (
            "the log and the row disagree about what the released hold cost")
