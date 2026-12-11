"""**The clock, not the queue, ends a residency claim — at the row** (#587 item 6, as ruled by #664).

The yield rule (#441, #480's floor, and since #664 an AND of the two) bounds a conversation's run in two
units: `conv_residency_window_s` of unbroken ownership **and** `conv_residency_slice_floor_replies`
replies. Before #664 there was a third boundary that is not a number in a setting — **another conversation
standing for this pair** (#446): while one was standing, the owner's claim ended at its floor, and the
arrival was waved through with `pair-contended` on its row. The maintainer's answer on #664 removed it:
*"regardless of waiters, a residency should end when 60 seconds AND 3 replies have been met."* So the only
thing that ends a claim between the two ends of the fleet's patience is the window, and the wait a caller
pays is bounded by that window plus the turn already running.

This file is the request-level witness, because the removed rule's input was *other traffic*: a planner
call can show what `pair_waiters` does to an answer, but only a fleet can show that a second arrival
walking into a live queue **still pays**, and that the row that does get waved through blames the clock
and not the line behind it. `residency_pair_waiters` is what keeps the two readable — #664 made the count
descriptive, so it must still be there.

Two legs, one setting apart (`conv_residency_window_s`), same box, same run, same two arrivals:

* **Window 15 s.** The owner's run — 3 served turns and a 4th generating, about 8 s — is *inside* its
  window. Neither arrival gets a pass. The one that walked before anybody else is held; the one that
  walked into a queue is held too. That second row is the reversal: under #446 it read `pair-contended`
  with a zero wait.
* **Window 5 s.** The same run is *past* its window when both arrivals walk, so both are waved through —
  and the reason on both rows is `window-elapsed`, whether or not a queue was standing.

The margins are stated so the rig cannot quietly become a different rule's witness: the floor (3 replies)
is reached by the run in **both** legs, so the floor is never the difference between them; the hold cap
(20 s) sits above both windows, so `cap-spent` cannot be the reason either; and the grace (1 s) is short
enough that a resident left idle would end its own claim, which is why the owner's 4th turn is in flight
when the arrivals walk.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.models import KeyPriority, RequestLog
from buncha_ai.routing.residency import (
    DECLINED_BY_LEGACY,
    HOLD_DECLINED_CONTENDED,
    HOLD_DECLINED_WINDOW,
)
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet, wait_scheduler

# Each leg stands up a fleet and drives a four-turn conversation on a 2 s box: about 12 s of traffic, so both
# request-level legs are in the long set. The premise checks beside them are arithmetic.
_SLOW = pytest.mark.slow

# One engine turn, and therefore one owner turn: three of them complete (the run reaches the ruled floor) and
# the fourth is the window the two arrivals have to walk in. It is long enough that both reach the residency
# gate while the owner is still generating, which is the state this rule is about.
_TURN_MS = 2_000

# The run this rig builds: 4 turns (3 completed, 1 in flight) of 2 s each, so about 8 s of unbroken
# ownership when the arrivals walk. The two legs differ only in whether that is inside the window or past
# it — which since #664 is the only question the router asks about a run.
_RUN_REPLIES = 4
_RUN_SECONDS = _RUN_REPLIES * _TURN_MS / 1000.0

# 3 is the ruled floor (#480) and the run reaches it in both legs. Pinned rather than inherited so the
# arithmetic below can say the floor is not what the two legs disagree about.
_FLOOR_REPLIES = 3

_WINDOW_HOLDING = 15.0  # > _RUN_SECONDS: the run is live when both arrivals walk
_WINDOW_SPENT = 5.0  # < _RUN_SECONDS: the run is past its window when both walk
_CAP_S = 20.0
_GRACE_S = 1.0

# The owner's own conversation, and two strangers with chains of their own: conversation identity is a chain
# fingerprint, so an arrival that replayed the owner's messages would be a *continuation* of it and the
# planner would answer "nothing interrupted" — a third reason for a zero wait, and the wrong one.
_OWNER = "contended-owner"
_FIRST = "arrival-one"
_SECOND = "arrival-two"

_BASE = {
    "conv_residency_enabled": True,
    "conv_shadow_enabled": True,
    # 0 keeps #465's `resident-below-floor` out of the running: the rule sits above the yield rule in the
    # planner, and a rig with a floor up would have two candidate reasons for one decline. The enforce
    # ratio stays at its 0 default for the same reason — `price` is another witness (#587).
    "conv_residency_floor_chars": 0,
    "conv_residency_slice_floor_replies": _FLOOR_REPLIES,
    "conv_residency_grace_s": _GRACE_S,
    "conv_residency_hold_cap_s": _CAP_S,
    "conv_residency_enforce_ratio": 0.0,
    "queue_wait_timeout_s": 45.0,
    "warm_probe_timeout_s": 2.0,
}


def _rig(*, window_s: float) -> dict:
    return {
        "engines": [EngineSpec(name="resid", models=("shared",), turn_ms=_TURN_MS, cold_chain_ms=0)],
        "servers": [ServerSpec(name="resid", engine="resid", max_concurrent=1, residency_enabled=True)],
        # Three accounts, so each conversation's row can be found by who sent it: one ledger of interleaved
        # traffic from one key cannot tell the owner's turns from either arrival's.
        "keys": [KeySpec(label="owner_conv", user="resident_acct", priority=KeyPriority.medium),
                 KeySpec(label="first_arrival", user="held_acct", priority=KeyPriority.high),
                 KeySpec(label="second_arrival", user="contended_acct", priority=KeyPriority.high)],
        "settings": {**_BASE, "conv_residency_window_s": window_s},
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

    This is the rig's proof that the second arrival really is standing behind somebody. The count the rule
    used to act on is the scheduler's fact, so the rig reads it from the scheduler rather than inferring it
    from a sleep it hopes won (the same reason `tests/sim_fleet.py::wait_scheduler` exists for every other
    queue witness). At the point this is awaited only the first arrival has walked.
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
    """Owner keeps the box, then two arrivals walk: one alone, one behind a queue.

    Returns `(first_row, second_row)`. The first is the control that shows the residency gate engages on
    this pair at all; the second is the one that walks into a live queue, which is the row #446 used to
    wave through and #664 says pays like the first.
    """
    for turn in (1, 2, 3):
        resp = await _ask(fleet, "owner_conv", messages=_owner_turns(turn))
        assert resp.status_code == 200, await resp.aread()

    # Turn 4 is the one in flight when both arrivals walk: a resident left idle would be declined by the
    # grace rule instead (`grace-elapsed`, #587's other witness), and the two endings mean different things.
    owner_turn = asyncio.create_task(_ask(fleet, "owner_conv", messages=_owner_turns(4)))
    await _in_flight(fleet, _OWNER)

    first_task = asyncio.create_task(
        _ask(fleet, "first_arrival", messages=[{"role": "user", "content": _FIRST}]))
    await _pair_waiter(fleet)
    second_task = asyncio.create_task(
        _ask(fleet, "second_arrival", messages=[{"role": "user", "content": _SECOND}]))

    first_resp, second_resp = await asyncio.gather(first_task, second_task)
    assert first_resp.status_code == 200, await first_resp.aread()
    assert second_resp.status_code == 200, await second_resp.aread()
    await asyncio.gather(owner_turn)

    return (await _row_for(fleet, fleet.users["held_acct"]),
            await _row_for(fleet, fleet.users["contended_acct"]))


def test_the_rigs_are_one_setting_apart() -> None:
    """Everything the two legs share, and the one thing they do not: how long a run may keep its pair."""
    holding, spent = _rig(window_s=_WINDOW_HOLDING), _rig(window_s=_WINDOW_SPENT)
    assert holding["settings"] != spent["settings"]
    assert {k for k in holding["settings"] if holding["settings"][k] != spent["settings"][k]} == {
        "conv_residency_window_s"}
    assert holding["engines"] == spent["engines"]
    assert holding["servers"] == spent["servers"]
    assert holding["keys"] == spent["keys"]


def test_the_run_sits_on_opposite_sides_of_the_two_windows() -> None:
    """The rig's premise, in the yield rule's own units.

    Not the claim this file makes — the reason the claims below could come out either way. The run has to
    be *inside* its window in one leg and *past* it in the other, or the two legs are two descriptions of
    one situation. Two other readings have to be closed off as well: the floor is reached in **both** legs,
    so a floor-held run is not what distinguishes them, and the hold cap sits above both windows, so a
    claim that had already cost the fleet the ceiling is not what ends either.
    """
    assert _FLOOR_REPLIES <= _RUN_REPLIES - 1, (
        f"the run completes only {_RUN_REPLIES - 1} turns before the arrivals walk and the floor is "
        f"{_FLOOR_REPLIES}: both legs would be a run held open by the floor, and neither row would show the "
        "window doing anything")
    assert _RUN_SECONDS < _WINDOW_HOLDING, (
        f"the whole run is {_RUN_SECONDS:.1f} s against a {_WINDOW_HOLDING:.1f} s window: the clock would "
        "have fired in the leg that is supposed to show a live claim")
    assert _RUN_SECONDS > _WINDOW_SPENT, (
        f"the run is {_RUN_SECONDS:.1f} s against a {_WINDOW_SPENT:.1f} s window: the clock would not have "
        "fired in the leg that is supposed to show an ended claim, and its rows would read a wait")
    assert _WINDOW_SPENT < _WINDOW_HOLDING < _CAP_S, (
        f"one of the two windows reaches the {_CAP_S:.1f} s hold cap, so `cap-spent` — not the run's own "
        "boundary — becomes the reason a caller is let through")


def test_the_two_arrivals_cannot_be_told_apart_by_anything_but_when_they_walked() -> None:
    """The pair's own premise: the first arrival and the second are the same request.

    Same box, same model, same priority, chains of the same shape and one message long. The only difference
    between the row that walks into an empty line and the row that walks into somebody else is **when**.
    Under #446 that difference changed the verdict; since #664 it changes the count on the row and nothing
    else, and the two tests below say which.
    """
    rig = _rig(window_s=_WINDOW_HOLDING)
    first_key, second_key = rig["keys"][1], rig["keys"][2]
    assert first_key.priority == second_key.priority
    assert len(_FIRST) == len(_SECOND)
    assert _FIRST != _SECOND and not _SECOND.startswith(_FIRST)


@_SLOW
async def test_a_queue_does_not_let_an_arrival_past_a_run_inside_its_window() -> None:
    """The reversal, as a row: the second arrival pays, and `pair-contended` is not on it.

    Both legs of this rig's window-15 run are the same question — is the run past its window — and the
    answer is no, so neither arrival is waved through. What the queue still shows is
    `residency_pair_waiters`: #664 made that count descriptive rather than decisive, and a row with the
    count missing would leave a reader unable to tell a held-behind-a-queue request from a held-with-
    nobody-behind-it, which is the one thing the column exists for.
    """
    async with sim_fleet(**_rig(window_s=_WINDOW_HOLDING)) as fleet:
        resid = fleet.server_ids["resid"]
        first_row, second_row = await _drive_arrivals(fleet)

        assert first_row.residency_declined_by is None and (first_row.residency_wait_ms or 0) > 0, (
            f"the first arrival read declined_by={first_row.residency_declined_by!r} with "
            f"{first_row.residency_wait_ms!r} ms: a hold is not achievable behind this resident, so "
            "whatever the second arrival read is measuring a gate that never engages")
        assert first_row.residency_pair_waiters in (0, 1), (
            f"the first arrival's row reads {first_row.residency_pair_waiters!r} others standing. #446's "
            "count is written from the **last** evaluation of a wait, not the first (`router.py` re-stamps "
            "`residency_pair_waiters` on each re-ask), so 1 here means the second arrival had joined by "
            "the time this caller stopped waiting — which is what this rig drives. 2 would be a queue "
            "this file did not build, and NULL the instrument missing from a held row")

        assert second_row.residency_asked_server_id == resid, (
            "the residency gate was never asked of the box the arrival queued at, so the row cannot "
            f"name what it decided; read {second_row.residency_asked_server_id!r}")
        assert second_row.residency_declined_by is None, (
            f"the row reads {second_row.residency_declined_by!r}. Since #664 a queue does not end a claim "
            "that has not reached its window, so this arrival should have been held; "
            f"{HOLD_DECLINED_CONTENDED!r} here means #446's queue boundary is still firing, and "
            f"{HOLD_DECLINED_WINDOW!r} means the rig's window ran out before the arrivals walked")
        assert (second_row.residency_wait_ms or 0) > 0, (
            f"the arrival paid {second_row.residency_wait_ms!r} defending nothing: a caller walking into a "
            "queue behind a live run pays the same wait as one walking into an empty line")
        assert second_row.residency_wait_bound in {"window", "turn", "grace"}, (
            f"the wait was bounded by {second_row.residency_wait_bound!r}; a live run is bounded by its own "
            f"window ({_WINDOW_HOLDING:.0f} s), by one measured turn of its owner ({_TURN_MS} ms of EMA), "
            "or by the grace after its last reply")
        assert second_row.residency_pair_waiters not in (None,), (
            "the count is written on every answer, held ones included: NULL here means the instrument is "
            "missing from a held row and a reader cannot tell this from a hold with nobody behind it")
        assert second_row.server_id == resid, (
            "the arrival should still have been served by the box it queued at — holding it is not moving "
            "the request, and it waits for the slot behind the turn in flight")


@_SLOW
async def test_a_run_past_its_window_yields_and_the_row_blames_the_window() -> None:
    """The other half: when a claim does end, the ending names the clock, queue or no queue.

    Same traffic, window 5 s instead of 15, so both arrivals walk after the run is past its boundary. Both
    are waved through, both read `window-elapsed`, and neither reads a queue's verdict — which is the pair
    of facts #480's and #446's separate endings used to make unguessable from a row alone.
    `turns-elapsed` and `pair-contended` are in `DECLINED_BY_LEGACY` for exactly that reason.
    """
    async with sim_fleet(**_rig(window_s=_WINDOW_SPENT)) as fleet:
        resid = fleet.server_ids["resid"]
        first_row, second_row = await _drive_arrivals(fleet)

        for row, who in ((first_row, "first"), (second_row, "second")):
            assert row.residency_declined_by == HOLD_DECLINED_WINDOW, (
                f"the {who} arrival's row reads {row.residency_declined_by!r} with a window the run has "
                f"already spent: the ending here can only be the clock's, and a queue's or a turn count's "
                "ending would be #446's or #480's, both retired")
            assert (row.residency_wait_ms or 0) == 0, (
                f"the {who} arrival paid {row.residency_wait_ms!r} defending a claim the window had already "
                "spent; the release is what makes a late waiter pay less than an early one")
            assert row.residency_wait_bound is None, (
                f"a hold that was never imposed has no bound; read {row.residency_wait_bound!r} on the "
                f"{who} arrival's row")
            assert row.residency_asked_server_id == resid
            assert row.server_id == resid, (
                f"declining the hold for the {who} arrival is not moving the request — it still waits for "
                "the slot behind the turn in flight, on the box it queued at")

        assert second_row.residency_pair_waiters in (0, 1), (
            f"the row says {second_row.residency_pair_waiters!r} others were standing. NULL would be the "
            "instrument missing from a declined row too — #446's count is written on every answer — and "
            "anything above 1 is a queue this rig did not build")
        assert HOLD_DECLINED_CONTENDED in DECLINED_BY_LEGACY, (
            "rows an older build wrote name the queue as the ending; if that value stops being vocabulary, "
            "the ledger stops being readable")
