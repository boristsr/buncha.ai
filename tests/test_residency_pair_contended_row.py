"""**`pair-contended` reaches a ledger row** (#587 item 6, #446's queue boundary).

The slice rule bounds a conversation's run in two units — `conv_residency_window_s` and
`conv_residency_slice_replies`, never before `conv_residency_slice_floor_replies` (#441, #480). #446 added a
third boundary that is not a number in a setting: **another conversation standing for this pair**. While one
is standing, the owner's claim ends at the floor or its grace, whichever comes first, because a warm prefix
is worth defending against one caller patient enough to wait for it and not against a queue. That verdict had
a planner-level witness (`tests/test_residency_enforcement.py`) and no request-level one, and it is the only
one of the decline reasons whose input is *other traffic* — so the witness has to be a fleet, not a call.

On `router.example` over the pinned 24 h read it is the fourth most common reason (6 rows), and #446's own reason for
instrumenting it was that a reader could not tell "this machine's slice was too long" from "this machine's
slice was too generous for the traffic standing behind it". `window-elapsed` and `pair-contended` are those
two readings, and `residency_pair_waiters` beside them is what tells them apart.

The rig is one residency-enabled 1-slot box and three conversations. The owner takes the box and keeps it:
three served turns (its run reaches the ruled floor of 3 replies) and a fourth still generating. Then the
**first** arrival walks: nobody else is standing, so it is held, and its row is the control that proves the
gate engages on this pair at all. Then the **second** arrival walks, and at its residency ask the queue
already holds a waiter for that machine and model — the rig reads the live scheduler to prove it rather than
assuming it. That arrival pays no hold and its row names `pair-contended`.

The pair turns `conv_residency_slice_floor_replies` and nothing else: 3, the ruled value, which this run has
reached, so contention ends the claim; and 6, above the run, so the same queue is a count on the row instead
of a verdict and the arrival pays one measured owner turn. #446 is explicit that contention "does not make a
run yield *below* the floor", and the second leg is that sentence as a row.

The margins are stated so the rig cannot quietly become a different rule's witness: four turns of 2 s against
a 15 s window and a slice of 8 replies means neither the clock half nor the reply half has fired when the
arrivals walk, and the hold cap (20 s) sits above both. Contention is the only boundary in front of them.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.models import KeyPriority, RequestLog
from buncha_ai.routing.residency import HOLD_DECLINED_CONTENDED
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet, wait_scheduler

# Each leg stands up a fleet and drives a four-turn conversation on a 2 s box: about 12 s of traffic, so both
# request-level legs are in the long set. The premise checks beside them are arithmetic.
_SLOW = pytest.mark.slow

# One engine turn, and therefore one owner turn: three of them complete (the run reaches the ruled floor) and
# the fourth is the window the two arrivals have to walk in. It is long enough that both reach the residency
# gate while the owner is still generating, which is the state this rule is about.
_TURN_MS = 2_000

# The run this rig builds, in the units the slice rule counts: 4 turns (3 completed, 1 in flight) taking at
# most 8 s of unbroken ownership. Both are comfortably inside the rig's `conv_residency_window_s` (15) and
# `conv_residency_slice_replies` (8), which is what leaves contention as the only boundary that can fire.
_RUN_REPLIES = 4
_RUN_SECONDS = _RUN_REPLIES * _TURN_MS / 1000.0

# `conv_residency_slice_floor_replies` is the only value the two legs do not share. 3 is today's ruled floor
# (#480) and this run reaches it, so a queue ends the claim. 6 is above the run, so the same queue cannot.
FLOOR_AT_RUN = 3
FLOOR_ABOVE_RUN = 6

_WINDOW_S = 15.0
_CAP_S = 20.0
_GRACE_S = 1.0

# The owner's own conversation, and two strangers with chains of their own: conversation identity is a chain
# fingerprint, so an arrival that replayed the owner's messages would be a *continuation* of it and the
# planner would answer "nothing interrupted" — a third reason for a zero wait, and the wrong one.
_OWNER = "contended-owner"
_HELD = "arrival-one"
_DECLINED = "arrival-two"

_BASE = {
    "conv_residency_enabled": True,
    "conv_shadow_enabled": True,
    # 0 keeps #465's `resident-below-floor` out of the running: the rule sits above the contention rule in
    # the planner, and a rig with a floor up would have two candidate reasons for one decline. The enforce
    # ratio stays at its 0 default for the same reason — `price` is another witness (#587).
    "conv_residency_floor_chars": 0,
    "conv_residency_window_s": _WINDOW_S,
    "conv_residency_slice_replies": 8,
    "conv_residency_grace_s": _GRACE_S,
    "conv_residency_hold_cap_s": _CAP_S,
    "conv_residency_enforce_ratio": 0.0,
    "queue_wait_timeout_s": 45.0,
    "warm_probe_timeout_s": 2.0,
}


def _rig(*, floor_replies: int) -> dict:
    return {
        "engines": [EngineSpec(name="resid", models=("shared",), turn_ms=_TURN_MS, cold_chain_ms=0)],
        "servers": [ServerSpec(name="resid", engine="resid", max_concurrent=1, residency_enabled=True)],
        # Three accounts, so each conversation's row can be found by who sent it: one ledger of interleaved
        # traffic from one key cannot tell the owner's turns from either arrival's.
        "keys": [KeySpec(label="owner_conv", user="resident_acct", priority=KeyPriority.medium),
                 KeySpec(label="held_arrival", user="held_acct", priority=KeyPriority.high),
                 KeySpec(label="contended_arrival", user="contended_acct", priority=KeyPriority.high)],
        "settings": {**_BASE, "conv_residency_slice_floor_replies": floor_replies},
    }


def _owner_turns(turn: int) -> list[dict]:
    """Turn `turn` of the owner's conversation, sent the way a client sends a chain (the whole exchange)."""
    return [{"role": "user", "content": f"{_OWNER}|{k}"} for k in range(1, turn + 1)]


async def _ask(fleet, key_label: str, *, messages: list[dict]) -> httpx.Response:
    async with httpx.AsyncClient(base_url=fleet.base, timeout=90.0) as client:
        return await client.post(
            "/v1/chat/completions",
            json={"model": fleet.direct_model("resid", "shared"), "messages": messages},
            headers={"Authorization": f"Bearer {fleet.keys[key_label]}"},
        )


async def _in_flight(fleet, chain: str, timeout: float = 12.0) -> None:  # noqa: ASYNC109
    """Block until `chain`'s latest turn has reached the box and is still generating."""
    engine = fleet.engine("resid")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        entries = [e for e in engine.timeline if e["chain"] == chain and not e.get("gap")]
        if entries and entries[-1]["end"] is None:
            return
        if loop.time() > deadline:
            raise AssertionError(f"{chain!r} never got in flight on `resid`: {entries}")
        await asyncio.sleep(0.005)


async def _pair_waiter(fleet, wanted: int = 1) -> None:
    """Block until the live queue holds `wanted` waiters for **this machine and this model**.

    This is the rig's proof of contention. `pair_waiters` is the input the rule decides on, and it is the
    scheduler's fact, so the rig reads it from the scheduler rather than inferring it from a sleep it hopes
    won (the same reason `tests/sim_fleet.py::wait_scheduler` exists for every other queue witness). At
    the point this is awaited only the first arrival has walked, so a count of 1 is *it*: the exclusion
    `proxy/router.py::_pair_waiters` applies (the caller and the pair's owner) is what the planner-side
    exclusion cannot remove, and the second arrival has not arrived yet.
    """
    # The engine's own model id, not the `<server>/<model>` spelling the request asked with: the queue parks
    # `Choice.model`, which is what `pair_waiters` compares against.
    model = fleet.model("shared")
    sid = fleet.server_ids["resid"]

    def _standing(sched) -> bool:
        return len([e for e in sched.wait_queue.waiting(sid) if e.model == model]) >= wanted

    await wait_scheduler(sid, _standing, timeout=12.0, message=f"{wanted} queue waiter(s) for `resid`/{model}")


async def _row_for(fleet, user_id: int, *, timeout: float = 30.0) -> RequestLog:  # noqa: ASYNC109
    """This fleet's only ledger row for `user_id`, polled through the batched writer."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        async with get_session_factory()() as s:
            rows = list((await s.exec(select(RequestLog).where(
                RequestLog.model_requested.contains(fleet.uid),  # type: ignore[arg-type]
                RequestLog.user_id == user_id))).all())
        if len(rows) >= 1:
            return sorted(rows, key=lambda r: int(r.id or 0))[-1]
        if loop.time() > deadline:
            raise AssertionError(f"no row for account {user_id} appeared")
        await asyncio.sleep(0.05)


async def _drive_arrivals(fleet) -> tuple[RequestLog, RequestLog]:
    """Owner keeps the box, first arrival is held behind it, second arrival walks into a queue.

    Returns `(held_row, contended_row)`: the row of the arrival that asked while nobody else was standing,
    and the row of the one that asked while somebody was. Both legs need the first: it is what shows a hold
    is achievable on this pair at all, so the second row's zero wait cannot be read as a gate that never
    engages.
    """
    for turn in (1, 2, 3):
        resp = await _ask(fleet, "owner_conv", messages=_owner_turns(turn))
        assert resp.status_code == 200, await resp.aread()

    # Turn 4 is the one in flight when both arrivals walk: a resident left idle would be declined by the
    # grace rule instead (`grace-elapsed`, #587's other witness), and the two endings mean different things.
    owner_turn = asyncio.create_task(_ask(fleet, "owner_conv", messages=_owner_turns(4)))
    await _in_flight(fleet, _OWNER)

    held_task = asyncio.create_task(_ask(fleet, "held_arrival", messages=[{"role": "user", "content": _HELD}]))
    await _pair_waiter(fleet)
    contended_task = asyncio.create_task(
        _ask(fleet, "contended_arrival", messages=[{"role": "user", "content": _DECLINED}]))

    held_resp, contended_resp = await asyncio.gather(held_task, contended_task)
    assert held_resp.status_code == 200, await held_resp.aread()
    assert contended_resp.status_code == 200, await contended_resp.aread()
    await asyncio.gather(owner_turn)

    return (await _row_for(fleet, fleet.users["held_acct"]),
            await _row_for(fleet, fleet.users["contended_acct"]))


def test_the_rigs_are_one_setting_apart() -> None:
    """Everything the two legs share, and the one thing they do not: how many turns a run must be given."""
    yielded, held = _rig(floor_replies=FLOOR_AT_RUN), _rig(floor_replies=FLOOR_ABOVE_RUN)
    assert yielded["settings"] != held["settings"]
    assert {k for k in yielded["settings"] if yielded["settings"][k] != held["settings"][k]} == {
        "conv_residency_slice_floor_replies"}
    assert yielded["engines"] == held["engines"]
    assert yielded["servers"] == held["servers"]
    assert yielded["keys"] == held["keys"]


def test_the_run_sits_on_opposite_sides_of_the_two_floors() -> None:
    """The rig's premise, in the slice rule's own units.

    Not the claim this file makes — the reason the claim below could come out either way. The run has to be
    *at* the floor in one leg and *under* it in the other, or the two legs are two descriptions of one
    situation. It also has to be inside both halves of the slice, or the reason on the row would be
    `window-elapsed` or `turns-elapsed` and `pair-contended` would never be reached: #446 put contention **last** in
    `routing/residency.py::_slice_state` precisely so a run that was on its way out anyway is recorded as
    leaving, not as pushed.
    """
    assert FLOOR_AT_RUN <= _RUN_REPLIES - 1 < FLOOR_ABOVE_RUN, (
        f"the run completes {_RUN_REPLIES - 1} turns before the arrival walks; the floor that yields at "
        f"contention is {FLOOR_AT_RUN} and the one that refuses to is {FLOOR_ABOVE_RUN}, so one of the two "
        "legs is not the situation #446 ruled about")
    assert _RUN_SECONDS < _WINDOW_S, (
        f"the whole run is {_RUN_SECONDS:.1f} s against a {_WINDOW_S:.1f} s window: the clock half would "
        "fire first and the row would read `window-elapsed`")
    assert _RUN_REPLIES < 8, (
        f"the run is {_RUN_REPLIES} replies against a slice of 8: the reply half would fire first, and "
        "`turns-elapsed` would be the ending again")
    assert _RUN_SECONDS < _CAP_S, (
        f"the run outlasts the {_CAP_S:.1f} s hold cap, so `cap-spent` — a resident whose turn already cost "
        "the fleet the ceiling — becomes the reason instead")


def test_the_two_arrivals_cannot_be_told_apart_by_anything_but_the_queue() -> None:
    """The pair's own premise: the held arrival and the declined one are the same request.

    Same box, same model, same priority, chains of the same shape and one message long. The only difference
    between the row that pays a hold and the row that does not is **when it walked** — before or after
    somebody else joined the line. If a future edit gave them different keys, different chains, or different
    priorities, `pair-contended` would stop being the thing the two rows disagree about.
    """
    rig = _rig(floor_replies=FLOOR_AT_RUN)
    held_key, contended_key = rig["keys"][1], rig["keys"][2]
    assert held_key.priority == contended_key.priority
    assert len(_HELD) == len(_DECLINED)
    assert _HELD != _DECLINED and not _DECLINED.startswith(_HELD)


@_SLOW
async def test_an_arrival_behind_a_waiting_pair_is_named_pair_contended() -> None:
    """The second arrival pays nothing, and its row says **why**: `pair-contended`.

    `residency_pair_waiters == 1` is the half that makes this a `pair-contended` row rather than a
    `window-elapsed` one: the same zero wait with 0 beside it is the clock or the reply count ending a claim,
    and #446 ruled those two endings must not be conflated. `residency_wait_ms` is 0 and not NULL — #66's
    discipline that "asked and owed nothing" is a different fact from "never asked" — and the row's asked id
    names the box the verdict is about.
    """
    async with sim_fleet(**_rig(floor_replies=FLOOR_AT_RUN)) as fleet:
        resid = fleet.server_ids["resid"]
        held_row, row = await _drive_arrivals(fleet)

        assert held_row.residency_declined_by is None and (held_row.residency_wait_ms or 0) > 0, (
            f"the first arrival read declined_by={held_row.residency_declined_by!r} with "
            f"{held_row.residency_wait_ms!r} ms: a hold is not achievable behind this resident, so the "
            "zero wait on the second arrival is measuring a gate that never engages, not a queue")
        assert held_row.residency_pair_waiters == 0, (
            f"{held_row.residency_pair_waiters!r} others were standing when the first arrival asked, which "
            "means it walked into a queue too and this rig has no uncontested arrival in it")

        assert row.residency_asked_server_id == resid, (
            "the residency gate was never asked of the box the arrival queued at, so the row cannot "
            f"name what it decided; read {row.residency_asked_server_id!r}")
        assert row.residency_declined_by == HOLD_DECLINED_CONTENDED, (
            f"the row reads {row.residency_declined_by!r}; the decline that should be recorded here is "
            f"{HOLD_DECLINED_CONTENDED!r} — the owner had its floor ({FLOOR_AT_RUN} replies) and another "
            "conversation was standing for the pair. NULL means the count never reached the planner, and "
            "`window-elapsed` means the queue boundary is being recorded as the clock's")
        assert row.residency_pair_waiters == 1, (
            f"the row says {row.residency_pair_waiters!r} requests were standing for this pair besides the "
            "caller and the owner; the rig parked exactly one (the held arrival, proved through the live "
            "queue), and a 0 here is #446's instrument blind — a reader could not tell this row from one "
            "the clock ended")
        assert row.residency_wait_ms == 0, (
            f"the arrival paid {row.residency_wait_ms!r} ms defending a claim a queue had already spent; "
            "the contention rule is the one that lets it through to the scheduler, not the one that makes "
            "it wait for the owner first")
        assert row.residency_wait_bound is None, (
            "a hold that was never imposed has no bound, and a bound here would price a wait the caller "
            f"did not pay; read {row.residency_wait_bound!r}")
        assert row.server_id == resid, (
            "the arrival should still have been served by the box it queued at — declining the hold is "
            "not moving the request, and it still waits for the slot behind the turn in flight")


@_SLOW
async def test_the_same_queue_below_the_floor_is_a_count_and_not_a_verdict() -> None:
    """The control: `conv_residency_slice_floor_replies: 6`, one setting from the rig above, and now the
    arrival pays.

    The traffic, keys, box and every other setting are identical — the same owner run, the same first
    arrival, the same second arrival walking into the same queue. #446's sentence is that contention "does
    not make a run yield *below* the floor", so the queue changes nothing about the verdict: both arrivals
    are held, and what bounds the second one's wait is a measured owner turn (#480's floor half, which
    prices a floor-held run at one turn of the conversation holding the pair) and then the grace that
    follows the owner's last reply. A row here that still read no wait would mean the first test's decline
    came from something other than the floor.

    The count is the one column that does move, and it moves for a reason worth reading: #531 makes the
    descriptive columns describe the **last** answer, and a hold the floor keeps open past the line in front
    of it is re-asked after that line has been served. So this row's `residency_pair_waiters` depends on
    which re-ask was last — 1 while the other arrival stood, 0 once it had been served. What it may never
    read is NULL (#446 writes the count on every answer, held ones included) or a queue bigger than the one
    this rig parked.
    """
    async with sim_fleet(**_rig(floor_replies=FLOOR_ABOVE_RUN)) as fleet:
        resid = fleet.server_ids["resid"]
        held_row, row = await _drive_arrivals(fleet)

        # Both arrivals pay here, which is the pair's contrast: the same queue that produced a named decline
        # in the other leg produces a wait in this one.
        assert held_row.residency_declined_by is None and (held_row.residency_wait_ms or 0) > 0, (
            f"the first arrival read declined_by={held_row.residency_declined_by!r} with "
            f"{held_row.residency_wait_ms!r} ms, so the floor did not keep this pair for its run either")

        assert row.residency_asked_server_id == resid
        assert row.residency_declined_by is None, (
            f"with the run below its floor the arrival was declined anyway ({row.residency_declined_by!r}), "
            "which means the reason in the first test was not the floor's — and `hold-cap-reached` here "
            f"would mean the wait ran out the rig's {_CAP_S:.0f} s ceiling instead")
        assert (row.residency_wait_ms or 0) > 0, (
            f"the arrival paid {row.residency_wait_ms!r} with a queue standing behind a run that had not "
            "reached its floor: nothing here shows the floor holding a claim, so the two legs are the same "
            "situation and `pair-contended` is not what the other row's zero wait measured")
        assert row.residency_wait_bound in {"turn", "grace"}, (
            f"the wait was bounded by {row.residency_wait_bound!r}. A run held open by the floor is priced "
            f"at one measured turn of the owner ({_TURN_MS} ms of EMA) and then by the {_GRACE_S} s grace "
            "that follows its last reply; `window` here would mean the clock half fired, and `hold-cap` "
            "would mean nothing measured bounded the wait")
        assert row.residency_pair_waiters in (0, 1), (
            f"the row says {row.residency_pair_waiters!r} others were standing. NULL here would be #446's "
            "instrument missing from a held row — the count is written on every answer, not only on a "
            "decline — and anything above 1 is a queue this rig did not build, which would mean the "
            "first test's count came from traffic it never sent")
        assert row.server_id == resid
