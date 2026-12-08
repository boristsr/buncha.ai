"""**`cap-spent` reaches a ledger row** (#587 item 8, #441's unfinished-turn rule).

A resident whose turn is *still running* has a claim on the pair, and #441's re-ask is what keeps that
claim honest. But a completion that never arrives — a client abort, an engine error, a turn that died
before its completion was recorded — would otherwise leave that machine unclaimable for as long as anyone
bothers to knock at it. So the planner says: a residency flag older than `conv_residency_hold_cap_s` has
spent its claim, because whoever is waiting has already paid the fleet's worst-case wait for a turn this
router can no longer prove is running. That is `cap-spent`, and it is the only decline reason written about
a *missing* completion rather than an expired clock or a spent slice.

It had no witness at any level. `resident-below-floor`, `over-capacity`, `grace-elapsed`,
`window-elapsed` and `pair-contended` now have request-level rigs of their own; `cap-spent` and `price` had
neither a planner test nor a row test, and neither has appeared in a live window read — so for these two
the simulated fleet is the only proof available.

The pair is one box, one resident mid-turn, one stranger, and `conv_residency_hold_cap_s`: **1 s**, which
the resident's own in-flight turn has already overspent, and **8 s**, which it has not. Overspent, the
arrival is waved through at once and the row names the reason. Not overspent, the same arrival is held,
pays 4.5 s, and is released by its owner's completion — so its row names **no** decline at all. A row that
paid a wait and named nothing, against a row that paid nothing and named the cap: that is the pair a reader
needs to tell "this machine's owner is gone and nobody saw it end" from "this machine's owner came back".

`hold-cap-reached` cannot appear in the 8 s leg and that is deliberate: the hold stops at the grace the
moment the turn's completion is recorded, so the caller never spends the whole ceiling. That ceiling is
#473's own reason and wants a resident that finished, which is what
`tests/test_residency_hold_cap_row.py` builds.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.models import KeyPriority, RequestLog
from buncha_ai.routing.residency import HOLD_BOUND_GRACE, HOLD_DECLINED_CAP_SPENT
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

# Both request-level legs are slow: each stands up a fleet, and one of them waits out a hold and a grace.
_SLOW = pytest.mark.slow

# Long enough that the resident's turn is still in flight when the arrival knocks at 2.5 s in — the whole
# condition `cap-spent` is written about, since every other release branch needs a finished turn.
_TURN_MS = 5_000

# When the arrival asks, measured from the moment the resident's turn was dispatched.
_ASK_AFTER_S = 2.5

# `conv_residency_hold_cap_s` is the only value the two tests do not share. 1 s is overspent by a turn
# that has been running 2.5 s; 8 s is not. The window sits above both so the mid-turn bound in the 8 s leg
# is the cap's own and not the clock's, and the grace is short enough to end that hold well inside it.
CAP_SPENT = 1
CAP_FRESH = 8

_BASE = {
    "conv_residency_enabled": True,
    "conv_shadow_enabled": True,
    "conv_residency_floor_chars": 0,
    "conv_residency_window_s": 30,
    "conv_residency_slice_replies": 8,
    "conv_residency_slice_floor_replies": 1,
    "conv_residency_grace_s": 2,
    "queue_wait_timeout_s": 25,
    "warm_probe_timeout_s": 2.0,
}

# Where the held arrival's wait has to land in the 8 s leg. It arrives 2.5 s into a 5 s turn and leaves
# when its owner's 2 s think-gap runs out at 7 s, so the wait is the 4.5 s between the two — plus or minus
# the 250 ms re-ask slice it notices the release in, and the completion landing a few ms either side of
# `turn_ms`. Well clear of the 8 s ceiling above it, which is the point: this caller never pays a ceiling.
_WAIT_FLOOR_MS = 3_500
_WAIT_CEILING_MS = 6_500


def _rig(*, hold_cap_s: int) -> dict:
    return {
        "engines": [EngineSpec(name="resid", models=("shared",), turn_ms=_TURN_MS, cold_chain_ms=400)],
        "servers": [ServerSpec(name="resid", engine="resid", max_concurrent=1, residency_enabled=True)],
        # Two accounts, so each conversation's row can be found by who sent it: one interleaved ledger
        # under one key cannot tell the resident's turn from the arrival's.
        "keys": [
            KeySpec(label="owner_conv", user="resident_acct", priority=KeyPriority.medium),
            KeySpec(label="stranger", user="arrival_acct", priority=KeyPriority.high),
        ],
        "settings": {**_BASE, "conv_residency_hold_cap_s": hold_cap_s},
    }


async def _ask(fleet, key_label: str, messages: list[dict]) -> httpx.Response:
    """Send one chain to `resid` as `key_label`, the way a client sends a conversation."""
    async with httpx.AsyncClient(base_url=fleet.base, timeout=60.0) as client:
        return await client.post(
            "/v1/chat/completions",
            json={"model": fleet.direct_model("resid", "shared"), "messages": messages},
            headers={"Authorization": f"Bearer {fleet.keys[key_label]}"},
        )


async def _row_for(fleet, user_id: int, *, wanted: int = 1, timeout: float = 30.0) -> RequestLog:  # noqa: ASYNC109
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


async def _drive_arrival(fleet) -> tuple[RequestLog, httpx.Response]:
    """Start a long turn on the box, wait, then send a stranger into the middle of it.

    The resident's turn is fired and left running, and the arrival knocks 2.5 s into it: that is the exact
    situation `cap-spent` exists for, a pair whose owner is still in flight and whose completion this
    router has no evidence about. Every other release branch needs a *finished* turn, so nothing else in
    the planner can produce this row while the engine is mid-message.

    Returns the arrival's row and the resident's response, so the caller can await the resident last and
    leave no request unfinished.
    """
    ongoing = asyncio.create_task(_ask(fleet, "owner_conv", [{"role": "user", "content": "cap-owner:1"}]))
    await asyncio.sleep(_ASK_AFTER_S)

    # A chain of its own: conversation identity is a chain fingerprint, so an arrival that replayed the
    # resident's messages would be a *continuation* of it, and the planner would answer "nothing
    # interrupted" — a third reason for a zero wait, and the wrong one.
    resp = await _ask(fleet, "stranger", [{"role": "user", "content": "arrival:1"}])
    assert resp.status_code == 200, await resp.aread()
    row = await _row_for(fleet, fleet.users["arrival_acct"])
    owner = await ongoing
    assert owner.status_code == 200, await owner.aread()
    return row, owner


def test_the_rigs_are_one_setting_apart() -> None:
    """Everything the two legs share, and the one thing they do not: the ceiling on a hold."""
    spent, fresh = _rig(hold_cap_s=CAP_SPENT), _rig(hold_cap_s=CAP_FRESH)
    assert spent["settings"] != fresh["settings"]
    assert {k for k in spent["settings"] if spent["settings"][k] != fresh["settings"][k]} == {
        "conv_residency_hold_cap_s"}
    assert spent["engines"] == fresh["engines"]
    assert spent["servers"] == fresh["servers"]
    assert spent["keys"] == fresh["keys"]


@_SLOW
async def test_a_flag_past_the_cap_is_named_on_the_arrival_row() -> None:
    """The stranger goes through at once, and its row says **why**: `cap-spent`.

    `residency_wait_ms` 0 is the half a reader needs beside the reason. This decline is not a refusal of
    service and it is not a release the caller timed out into: the claim was already spent when the caller
    arrived, so nothing was asked of it. With the reason absent the row would be indistinguishable from
    "nothing was resident", which is the reading #587 exists to make impossible.
    """
    async with sim_fleet(**_rig(hold_cap_s=CAP_SPENT)) as fleet:
        resid = fleet.server_ids["resid"]
        row, _owner = await _drive_arrival(fleet)

        assert row.residency_asked_server_id == resid, (
            "the residency gate was never asked of the box the arrival queued at, so the row cannot name "
            f"what it decided; read {row.residency_asked_server_id!r}")
        assert row.residency_declined_by == HOLD_DECLINED_CAP_SPENT, (
            f"the row reads {row.residency_declined_by!r}; the decline recorded here should be "
            f"{HOLD_DECLINED_CAP_SPENT!r} — the resident's turn had been running {_ASK_AFTER_S} s against "
            "a 1 s ceiling. NULL here means either the column is not reaching the ledger, or something "
            "other than the cap released the pair")
        assert row.residency_wait_ms == 0, (
            f"the arrival paid {row.residency_wait_ms!r} ms against a claim that had already spent the "
            "ceiling; a spent flag is the case where the arrival pays nothing")
        assert row.residency_wait_bound is None, (
            "a hold that was never imposed has no bound, and a bound here would price a wait the caller "
            f"did not pay; read {row.residency_wait_bound!r}")
        assert row.residency_pair_waiters == 0, (
            f"{row.residency_pair_waiters!r} other requests were standing for this pair, so this release "
            "could be #446's `pair-contended` rather than the cap's; the rig has one arrival")
        assert row.server_id == resid, (
            "the arrival should still have been served by the box it queued at — releasing a spent claim "
            "is not moving the request")


@_SLOW
async def test_the_same_arrival_under_an_unspent_cap_pays_and_reads_no_decline() -> None:
    """The control: `conv_residency_hold_cap_s: 8`, one setting from the rig above, and now there is a wait.

    Same engine, same box, same two chains, same turn length. With the ceiling no longer overspent by the
    turn in flight the arrival is held: re-asking every 250 ms, mid-turn it is bounded by the ceiling (the
    window has 27 s left), and once the resident's completion is recorded the boundary that closes in front
    of it is the 2 s think-gap. It leaves at the end of that gap having paid 4.5 s, and its row names **no
    decline** — because nothing declined it; #441's re-ask released it. The last wait it paid says which
    rule left standing: `grace`.

    That is the reading the two legs separate. A `cap-spent` row paid nothing and names a reason; a row from
    a machine whose cap was not overspent paid a real wait and names nothing. Same traffic, one setting
    apart, so the first leg's reason can only have come from the cap.
    """
    async with sim_fleet(**_rig(hold_cap_s=CAP_FRESH)) as fleet:
        resid = fleet.server_ids["resid"]
        row, _owner = await _drive_arrival(fleet)

        assert row.residency_asked_server_id == resid
        assert row.residency_declined_by is None, (
            f"the row reads {row.residency_declined_by!r} against a cap the resident's turn had not "
            "overspent; a caller held and then released by its owner's completion is not a declined caller, "
            "and a decline here would mean the first test's reason came from something other than the cap")
        assert _WAIT_FLOOR_MS <= (row.residency_wait_ms or 0) <= _WAIT_CEILING_MS, (
            f"the arrival paid {row.residency_wait_ms!r} ms against an unspent 8 s cap: it arrives 2.5 s "
            "into a 5 s turn and should leave when the owner's 2 s grace ends at 7 s. Zero means residency "
            "never held anything in this rig at all")
        assert row.residency_wait_bound == HOLD_BOUND_GRACE, (
            f"the last wait was bounded by {row.residency_wait_bound!r}; the release came from the think-gap "
            "running out, so `grace` is the boundary that was standing in front of the caller, and "
            "`hold-cap` would mean this wait ran to the ceiling instead — which is #473's reason, not this "
            "rig's")
        assert row.server_id == resid
