"""**`window-elapsed` reaches a ledger row** (#587 item 5, #441's ownership ceiling).

The yield rule (#441, #480's floor, and since #664 an AND of the two) bounds a conversation's run in two
units — `conv_residency_window_s` of unbroken ownership **and** `conv_residency_slice_floor_replies`
replies — and the run yields only when both are spent. Then the arrival is waved through **without paying
anything**, and its wait moves from `residency_wait_ms` to `queue_wait_ms`, behind the turn in flight and
ahead of the owner's next turn. That is #446's yield.

`window-elapsed` is the decline reason a reader on the Analytics page is most likely to meet: on `router.example`
over the pinned 24 h read it sits just behind `grace-elapsed` in the live distribution, and unlike that
one it is a *setting's* verdict rather than the owner's behaviour — a reader who cannot tell the two
apart cannot tell a machine whose owner went quiet from one whose window is too long. It had a
planner-level witness (`tests/test_residency_enforcement.py`, whose hand-rolled end-to-end rig reaches a
`window-elapsed` row as a side effect of testing #446) and no rig that varied the boundary.

The pair is one box, one two-turn resident, one stranger, and `conv_residency_window_s`: **1**, which
the two turns have already overspent, and **30**, which they have not. Overspent, the arrival pays
nothing and the row says which rule let it through. Not overspent, the same arrival is held and pays its
owner's remaining grace, and the row says nothing about a decline — because nothing declined it.

The floor is set to 1 here, and the run reaches it in **both** legs, so `window-elapsed` on the first row
can only come from the clock. This rig has always been a clock witness rather than a reply witness:
#480's second unit (`conv_residency_slice_replies`) is retired by #664, so there is no reply half left to
exclude, and the floor's own behaviour — a fired clock held open below the floor — is witnessed at
planner level in `tests/test_residency_enforcement.py`.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.models import KeyPriority, RequestLog
from buncha_ai.routing.residency import HOLD_DECLINED_WINDOW
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

# The two request-level legs are slow: each stands up a fleet, and the held leg waits out a grace.
_SLOW = pytest.mark.slow

# Short enough that the two awaited turns and a third fired concurrently stay inside one second of each
# other, so the arrival's ask lands either mid-turn or inside the owner's grace — both of which the
# clock-bound release answers the same way.
_TURN_MS = 700

# `conv_residency_window_s` is the only value the two tests do not share. 1 s is overspent by two turns;
# 30 s is nowhere near spent. The hold cap sits above the grace on purpose: a wait that ran to
# `conv_residency_hold_cap_s` would be #473's `hold-cap-reached` row, a different reason with a different
# meaning, and this rig must not be able to produce it.
WINDOW_SPENT = 1
WINDOW_FRESH = 30

_BASE = {
    "conv_residency_enabled": True,
    "conv_shadow_enabled": True,
    "conv_residency_floor_chars": 0,
    "conv_residency_slice_floor_replies": 1,
    "conv_residency_grace_s": 2,
    "conv_residency_hold_cap_s": 15,
    "queue_wait_timeout_s": 20,
    "warm_probe_timeout_s": 2.0,
}

# Where the held arrival's wait has to land: its owner's remaining grace (2 s, plus at most one 250 ms
# re-ask slice to notice it ended), and well clear of the 15 s cap above it.
_WAIT_FLOOR_MS = 1_000
_WAIT_CEILING_MS = 6_000


def _rig(*, window_s: int) -> dict:
    return {
        "engines": [EngineSpec(name="resid", models=("shared",), turn_ms=_TURN_MS, cold_chain_ms=400)],
        "servers": [ServerSpec(name="resid", engine="resid", max_concurrent=1, residency_enabled=True)],
        # Two accounts, so each conversation's row can be found by who sent it: one ledger of interleaved
        # traffic from one key cannot tell the resident's turn from the arrival's.
        "keys": [KeySpec(label="owner_conv", user="resident_acct", priority=KeyPriority.medium),
                 KeySpec(label="stranger", user="arrival_acct", priority=KeyPriority.high)],
        "settings": {**_BASE, "conv_residency_window_s": window_s},
    }


async def _ask(fleet, key_label: str, messages: list[dict]) -> httpx.Response:
    """Send one chain to `resid` as `key_label`, the way a client sends a conversation."""
    async with httpx.AsyncClient(base_url=fleet.base, timeout=60.0) as client:
        return await client.post(
            "/v1/chat/completions",
            json={"model": fleet.direct_model("resid", "shared"), "messages": messages},
            headers={"Authorization": f"Bearer {fleet.keys[key_label]}"},
        )


async def _ask_owner(fleet, turn: int) -> httpx.Response:
    """One turn of the resident conversation, sent the way a client sends a chain (the whole exchange)."""
    messages = [{"role": "user", "content": f"windowed-owner|{k}"} for k in range(1, turn + 1)]
    return await _ask(fleet, "owner_conv", messages)


async def _row_for(fleet, user_id: int, *, wanted: int = 1, timeout: float = 25.0) -> RequestLog:  # noqa: ASYNC109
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


async def _drive_arrival(fleet) -> RequestLog:
    """Run a conversation twice, start its third turn, and send a stranger in behind it.

    The first two turns are awaited: each completion is what moves the ownership clock and what brings
    the run up to the one reply #480's floor needs before a fired boundary may be read as a release. The
    third is fired and left running, because the live shape this reason was written for is an agent
    dispatching its next turn while someone else knocks — and it is also the case where declining the
    hold visibly costs the arrival nothing, which is the whole point of #446's yield.
    """
    for turn in (1, 2):
        resp = await _ask_owner(fleet, turn)
        assert resp.status_code == 200, await resp.aread()

    ongoing = asyncio.create_task(_ask_owner(fleet, 3))

    # A chain of its own: conversation identity is a chain fingerprint, so an arrival that replayed the
    # owner's messages would be a *continuation* of the resident and the planner would answer "nothing
    # interrupted" — a third reason for a zero wait, and the wrong one.
    resp = await _ask(fleet, "stranger", [{"role": "user", "content": "arrival:1"}])
    assert resp.status_code == 200, await resp.aread()
    row = await _row_for(fleet, fleet.users["arrival_acct"])
    await ongoing
    return row


def test_the_rigs_are_one_setting_apart() -> None:
    """Everything the two legs share, and the one thing they do not: how long a run may own the pair."""
    declined, held = _rig(window_s=WINDOW_SPENT), _rig(window_s=WINDOW_FRESH)
    assert declined["settings"] != held["settings"]
    assert {k for k in declined["settings"] if declined["settings"][k] != held["settings"][k]} == {
        "conv_residency_window_s"}
    assert declined["engines"] == held["engines"]
    assert declined["servers"] == held["servers"]
    assert declined["keys"] == held["keys"]


@_SLOW
async def test_a_run_past_its_window_is_named_on_the_arrival_row() -> None:
    """The stranger goes through at once, and its row says **why**: `window-elapsed`.

    `residency_wait_ms` 0 is the half a reader needs beside the reason: the decline is not a refusal of
    service, it is the release of a claim, and the arrival's wait — behind the owner's turn in flight —
    is booked as queue time. That split is what #446's yield means, and it is the fact a row without the
    reason could not carry: a zero here with no reason reads indistinguishably from "nothing was resident
    and nothing interrupted".
    """
    async with sim_fleet(**_rig(window_s=WINDOW_SPENT)) as fleet:
        resid = fleet.server_ids["resid"]
        row = await _drive_arrival(fleet)

        assert row.residency_asked_server_id == resid, (
            "the residency gate was never asked of the box the arrival queued at, so the row cannot "
            f"name what it decided; read {row.residency_asked_server_id!r}")
        assert row.residency_declined_by == HOLD_DECLINED_WINDOW, (
            f"the row reads {row.residency_declined_by!r}; the decline that should be recorded here is "
            f"{HOLD_DECLINED_WINDOW!r} — the run had used its {WINDOW_SPENT} s of ownership. NULL here "
            "means either the column is not reaching the ledger, or the release came from another rule")
        assert row.residency_wait_ms == 0, (
            f"the arrival paid {row.residency_wait_ms!r} ms against a slice that had already expired; "
            "a spent run is the case where the arrival pays nothing and queues instead")
        assert row.residency_wait_bound is None, (
            "a hold that was never imposed has no bound, and a bound here would price a wait the "
            f"caller did not pay; read {row.residency_wait_bound!r}")
        assert row.residency_pair_waiters == 0, (
            f"{row.residency_pair_waiters!r} other requests were standing for this pair, so this rig has "
            "an arrival walking into a queue when it was written to walk into an empty line; the count "
            "no longer changes the verdict (#664), but it is what a reader distinguishes the two by")
        assert row.server_id == resid, (
            "the arrival should still have been served by the box it queued at — releasing the owner's "
            "claim is not moving the request")


@_SLOW
async def test_the_same_arrival_inside_the_window_pays_and_reads_no_decline() -> None:
    """The control: `conv_residency_window_s: 30`, one setting from the rig above, and now there is a wait.

    The traffic, keys, box and every other setting are identical, so a row that still reads no wait here
    would mean the first test's decline came from something other than the window — a resident that was
    never recorded at all, or a residency gate that never engages. What ends this wait is the owner's
    grace, not its slice, and the row says so in `residency_wait_bound`: `grace`, the boundary that was
    actually left standing in front of the caller.
    """
    async with sim_fleet(**_rig(window_s=WINDOW_FRESH)) as fleet:
        resid = fleet.server_ids["resid"]
        row = await _drive_arrival(fleet)

        assert row.residency_asked_server_id == resid
        assert row.residency_declined_by != HOLD_DECLINED_WINDOW, (
            "with the window nowhere near spent the arrival was still released by it, which means the "
            f"first test's reason was not the clock's ({row.residency_declined_by!r})")
        assert _WAIT_FLOOR_MS <= (row.residency_wait_ms or 0) <= _WAIT_CEILING_MS, (
            f"the arrival paid {row.residency_wait_ms!r} ms against a fresh {WINDOW_FRESH} s window: the "
            "wait should be its owner's remaining grace (2 s, plus the re-ask slice that notices it "
            "ended). Zero means residency never held anything in this rig at all")
        assert row.residency_wait_bound == "grace", (
            f"the wait was bounded by {row.residency_wait_bound!r}; this rig gives the pair a 30 s "
            "window and a 15 s cap around a 2 s grace, so `grace` is the only boundary that can be the "
            "tightest one, and `hold-cap` would mean the wait ran to the ceiling")
        assert row.server_id == resid
