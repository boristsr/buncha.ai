"""**`hold-cap-reached` reaches a ledger row** (#587 item 6, #473 item 2).

Every other decline reason answers a question about the *resident*: its prefix, its capacity, its clock, its
replies, its think-gap, its unfinished turn. This one answers a question about the **caller**: the hold ran
out its own ceiling, `conv_residency_hold_cap_s`, while the claim in front of it was still alive. #439 rules
that a caller who pays the ceiling is admitted anyway — that floor is what makes residency safe to switch on
— so this is not a refusal. It is the row saying *how the wait ended*, and before #473 item 2 it said
nothing: on `router.example` 22 holds in 24 h ran to the ceiling with an empty `residency_declined_by`, so
`scripts/queue_guard.py` SPEC-H1 had to infer the reason from "wait ≥ 98 % of the cap" against the wrong
clock — the wait is measured from the first ask and the cap is what the caller spent, so a slow event loop
and a genuine ceiling read the same.

The shape that produces it is the one #446 measured on the live fleet: an **agent loop** that dispatches its
next turn at the instant its last one answers. Each new turn moves `dispatched_at`, so the resident's flag is
never old enough for `cap-spent` — the claim is live, not stale — while the arrival standing behind it is
told to wait, again and again, until its own ceiling is what stops it. That is the distinction this witness
exists to keep legible: `cap-spent` is a turn nobody saw end, `hold-cap-reached` is a caller whose patience
ran out against a conversation that is still going. Neither has ever appeared in a live window read, so the
simulated fleet is the only proof available for either.

Getting the loop to *keep* going is the rig's one non-obvious choice, and it is SPEC-F2's own rule doing it:
the loop's key outranks the stranger's, so when a slot frees the dispatcher gives it to the free,
higher-ranked continuation rather than holding it for the held caller — `ServerScheduler._stand_head`'s
rivalry half. A held caller only ever beats *lower*-ranked traffic, and an agent loop that is already in
flight is the traffic it must not outrank.

The pair is one box, one twelve-turn loop, one stranger, and `conv_residency_hold_cap_s`: **2 s**, which the
stranger's own hold reaches while the loop is still dispatching, and **10 s**, which it never gets near
because the loop finishes and its think-gap closes the claim first. Overspent, the row names the ceiling and
says the fleet could not price the wait (`hold-cap`). Not overspent, the same arrival is released by the
grace, pays a real wait, and names no decline at all.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.models import KeyPriority, RequestLog
from buncha_ai.routing.residency import HOLD_BOUND_CAP, HOLD_BOUND_GRACE, HOLD_DECLINED_HOLD_CAP
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

# Both request-level legs are slow: each stands up a fleet and runs a multi-turn conversation through a
# 1-slot box while a second caller waits behind it.
_SLOW = pytest.mark.slow

# Short turns, and many of them: the loop has to still be dispatching when the stranger reaches its 2 s
# ceiling, and every turn it starts is what keeps the residency flag too young for `cap-spent`.
_TURN_MS = 250
_LOOP_TURNS = 12

# When the arrival asks, measured from the instant the loop's first turn was dispatched. Early, on purpose:
# `conv_residency_window_s` is 30 s in both legs, so this rig must not be able to produce `window-elapsed`
# and mistake it for the ceiling.
_ASK_AFTER_S = 0.3

# `conv_residency_hold_cap_s` is the only value the two tests do not share.
CAP_REACHED = 2
CAP_NEVER = 10

_BASE = {
    "conv_residency_enabled": True,
    "conv_shadow_enabled": True,
    "conv_residency_floor_chars": 0,
    "conv_residency_window_s": 30,
    "conv_residency_slice_replies": 30,
    "conv_residency_slice_floor_replies": 1,
    # 4 s: longer than the 2 s ceiling, so in the reached leg the cap is always the tightest bound a held
    # caller is given, and shorter than the 10 s one, so in the release leg the grace is.
    "conv_residency_grace_s": 4,
    "queue_wait_timeout_s": 40,
    "warm_probe_timeout_s": 2.0,
}

# Reached leg: the ceiling is measured from the first re-ask, so a reached wait sits just past 2 s plus the
# 250 ms slice it notices it in. Nothing below 2 s is a ceiling at all.
_REACHED_FLOOR_MS = 2_000
_REACHED_CEILING_MS = 4_000

# Released leg: the loop runs about 3.5 s and its claim closes 4 s after its last reply, so the stranger
# pays roughly 7 s — inside the 10 s ceiling with room either side for queue and re-ask slices.
_RELEASED_FLOOR_MS = 5_000
_RELEASED_CEILING_MS = 9_500


def _rig(*, hold_cap_s: int) -> dict:
    return {
        "engines": [EngineSpec(name="resid", models=("shared",), turn_ms=_TURN_MS, cold_chain_ms=200)],
        "servers": [ServerSpec(name="resid", engine="resid", max_concurrent=1, residency_enabled=True)],
        # Two accounts, so each conversation's row can be found by who sent it. The loop's key outranks the
        # stranger's, which is what lets it keep taking its own turns while the stranger is held (SPEC-F2's
        # rivalry rule) instead of being stalled by the caller standing behind it.
        "keys": [
            KeySpec(label="owner_loop", user="resident_acct", priority=KeyPriority.high),
            KeySpec(label="stranger", user="arrival_acct", priority=KeyPriority.medium),
        ],
        "settings": {**_BASE, "conv_residency_hold_cap_s": hold_cap_s},
    }


async def _ask(fleet, key_label: str, messages: list[dict]) -> httpx.Response:
    """Send one chain to `resid` as `key_label`, the way a client sends a conversation."""
    async with httpx.AsyncClient(base_url=fleet.base, timeout=90.0) as client:
        return await client.post(
            "/v1/chat/completions",
            json={"model": fleet.direct_model("resid", "shared"), "messages": messages},
            headers={"Authorization": f"Bearer {fleet.keys[key_label]}"},
        )


async def _row_for(fleet, user_id: int, *, wanted: int = 1, timeout: float = 45.0) -> RequestLog:  # noqa: ASYNC109
    """This fleet's newest ledger row for `user_id`, polled through the batched writer."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        async with get_session_factory()() as s:
            rows = list((await s.exec(select(RequestLog).where(
                RequestLog.model_requested.contains(fleet.uid),  # type: ignore[arg-type]
                RequestLog.user_id == user_id))).all())
        found = sorted(rows, key=lambda r: int(r.id or 0))
        if len(found) >= wanted:
            return found[-1]
        if loop.time() > deadline:
            raise AssertionError(f"only {len(found)} of {wanted} rows for account {user_id} appeared")
        await asyncio.sleep(0.05)


async def _agent_loop(fleet, turns: int) -> None:
    """The shape #446 measured on the live fleet: a conversation with no gap between its turns.

    Each turn is awaited and its next request goes out the instant the answer lands — an agent loop, not a
    human typing. That is what makes this reason reachable at all: a turn that *finished* is released by the
    grace, and a turn that never ended is `cap-spent`. A conversation that keeps ending turns and starting
    the next one keeps `dispatched_at` young against the ceiling while a stranger stands behind it, which is
    the only way a hold can run out the caller's patience with nothing stale about the resident.
    """
    for turn in range(1, turns + 1):
        messages = [{"role": "user", "content": f"loop-owner|{k}"} for k in range(1, turn + 1)]
        resp = await _ask(fleet, "owner_loop", messages)
        assert resp.status_code == 200, await resp.aread()


async def _drive_arrival(fleet) -> RequestLog:
    """Run the loop, send a stranger 0.3 s into it, and return the stranger's row.

    The chain the stranger sends is its own: conversation identity is a chain fingerprint, so replaying the
    loop's messages would make it a *continuation* and the planner would answer "nothing interrupted" — a
    third reason for a short wait, and the wrong one.
    """
    loop_task = asyncio.create_task(_agent_loop(fleet, _LOOP_TURNS))
    await asyncio.sleep(_ASK_AFTER_S)
    resp = await _ask(fleet, "stranger", [{"role": "user", "content": "arrival:1"}])
    assert resp.status_code == 200, await resp.aread()
    row = await _row_for(fleet, fleet.users["arrival_acct"])
    await loop_task
    return row


def test_the_rigs_are_one_setting_apart() -> None:
    """Everything the two legs share, and the one thing they do not: the caller's own ceiling."""
    reached, never = _rig(hold_cap_s=CAP_REACHED), _rig(hold_cap_s=CAP_NEVER)
    assert reached["settings"] != never["settings"]
    assert {k for k in reached["settings"] if reached["settings"][k] != never["settings"][k]} == {
        "conv_residency_hold_cap_s"}
    assert reached["engines"] == never["engines"]
    assert reached["servers"] == never["servers"]
    assert reached["keys"] == never["keys"]


@_SLOW
async def test_a_hold_that_runs_out_its_ceiling_is_named_on_the_row() -> None:
    """The stranger pays its ceiling, is admitted anyway, and its row says **how it ended**.

    This is the row #473 item 2 exists for. Before it, a long wait with an empty `residency_declined_by` left
    a reader guessing whether the residency mechanism ever had a chance to release the caller or the clock
    simply ran out — and #439 rules the ceiling an admission, so there is no refusal to point at. The bound
    beside it is what turns the figure into a reading: `hold-cap` says nothing the router measured bounded
    this wait, only the caller's patience did.
    """
    async with sim_fleet(**_rig(hold_cap_s=CAP_REACHED)) as fleet:
        resid = fleet.server_ids["resid"]
        row = await _drive_arrival(fleet)

        assert row.residency_asked_server_id == resid, (
            "the residency gate was never asked of the box the arrival queued at, so the row cannot name "
            f"what it decided; read {row.residency_asked_server_id!r}")
        assert row.residency_declined_by == HOLD_DECLINED_HOLD_CAP, (
            f"the row reads {row.residency_declined_by!r}; the ending recorded here should be "
            f"{HOLD_DECLINED_HOLD_CAP!r} — a 2 s ceiling against a loop that was still dispatching. NULL is "
            "exactly the gap #473 item 2 closed, and `cap-spent` here would mean the resident's flag went "
            "stale rather than the caller's patience running out")
        assert _REACHED_FLOOR_MS <= (row.residency_wait_ms or 0) <= _REACHED_CEILING_MS, (
            f"the arrival paid {row.residency_wait_ms!r} ms against a 2 s ceiling: the ceiling is measured "
            "from the first re-ask, so a reached wait sits just past it, and anything below 2 s is not a "
            "ceiling at all")
        assert row.residency_wait_bound == HOLD_BOUND_CAP, (
            f"the wait was bounded by {row.residency_wait_bound!r}; with 30 s of window left and a 4 s grace "
            "in front of a 2 s ceiling, only the caller's ceiling is tighter, and `hold-cap` is what tells a "
            "reader the fleet could not price this wait")
        assert row.residency_pair_waiters == 0, (
            f"{row.residency_pair_waiters!r} other requests were standing for this pair, so the ending "
            "could be #446's `pair-contended` rather than the ceiling's; the loop's own next turn and the "
            "asker itself are excluded by design")
        assert row.status == 200, "a caller that paid its ceiling is admitted (#439), not refused"
        assert row.server_id == resid, (
            "the arrival should have been served by the box it queued at — paying a ceiling buys admission "
            "to that machine, not a move to another")


@_SLOW
async def test_the_same_arrival_under_a_ceiling_it_never_reaches_reads_no_decline() -> None:
    """The control: `conv_residency_hold_cap_s: 10`, one setting from the rig above, and the ending changes.

    Same box, same engine, same twelve-turn loop, same stranger at the same instant. Now nothing ends the
    hold but the loop going quiet and its 4 s think-gap closing: the arrival pays about 7 s — real seconds, a
    seventh of the ceiling it now has — and its row names **no** decline, because the pair freed rather than
    anything refusing it. The bound it was last given is `grace`, not the cap.

    That pairing is the whole instrument: the same traffic, and the reason the waiting stopped moves from the
    caller's patience to the owner's silence with nothing but the ceiling changed.
    """
    async with sim_fleet(**_rig(hold_cap_s=CAP_NEVER)) as fleet:
        resid = fleet.server_ids["resid"]
        row = await _drive_arrival(fleet)

        assert row.residency_asked_server_id == resid
        assert row.residency_declined_by is None, (
            f"the row reads {row.residency_declined_by!r} against a 10 s ceiling the loop cannot reach; a "
            "hold released by its owner's think-gap running out is not a ceiling ending, and a name here "
            "would mean the first test's reason came from something other than the cap")
        assert _RELEASED_FLOOR_MS <= (row.residency_wait_ms or 0) <= _RELEASED_CEILING_MS, (
            f"the arrival paid {row.residency_wait_ms!r} ms: the loop runs about 3.5 s and its claim closes "
            "4 s after its last reply, so the stranger should pay well inside the 10 s ceiling. Zero means "
            "residency never held anything in this rig at all")
        assert row.residency_wait_bound == HOLD_BOUND_GRACE, (
            f"the last wait was bounded by {row.residency_wait_bound!r}; between the loop's turns the only "
            "boundary in front of the caller is its owner's think-gap, so `grace` is the tightest, and "
            "`hold-cap` here would mean the wait ran to the ceiling instead")
        assert row.status == 200
        assert row.server_id == resid
