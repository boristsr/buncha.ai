"""**`grace-elapsed` reaches a ledger row** (#587 item 7, #441's think-gap rule).

A conversation whose reply has finished keeps its hold on the machine for `conv_residency_grace_s` while it
thinks — the gap from one answer arriving to its next request going out. Past that gap its claim is spent
and an arrival from another conversation goes straight through: defending a warm prefix against a caller who
is here now, on behalf of a conversation that has gone quiet, is the trade this fleet already refused by
nobody arriving (#441, and the live measurement that wrote the rule — a caller held 299.75 s behind a
conversation that had gone quiet minutes earlier).

That verdict had a planner-level witness (`tests/test_residency_enforcement.py`, whose own hand-rolled rig
also reads a `window-elapsed` row) and no request-level one of its own. It is the most consequential of the
decline reasons to instrument: on `router.example` over 24 h it is the most common — 47 of the 75 rows that recorded
a decline — so it is the column value a reader on the Analytics page is most likely to be reasoning from.

The rig is one residency-enabled box, a two-turn resident conversation that *finishes its second turn*, and
then a stranger that arrives after it. Finishing is the rig: the in-flight case is a different rule with a
different reason (`turn`-bounded, and #587's other witnesses cover it), and a resident left idle past
`conv_ttl_s` would be declined by having no cache left at all.

The pair turns `conv_residency_grace_s` and nothing else — 0, which the catalog spells "release now", and 6,
one think-gap the arrival has to outlast. The arrival that pays nothing is the decline. The arrival that pays
about 6 s is the same rule still holding, and its row is where a subtlety of the ledger shows up: the hold
*ends* when the grace runs out, and `_await_residency_hold` deliberately does not write a release's reason
into `residency_declined_by` ("a row that waited 5 s and then reads `grace-elapsed` says two things about one
request"). So the held row reads **no** decline with a `grace`-bounded wait, and the released row reads the
decline with a zero wait — which is the honest pair: the column answers why a caller was not held, and the
one that was held has nothing to answer.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.models import KeyPriority, RequestLog
from buncha_ai.routing.residency import HOLD_DECLINED_GRACE
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

# The two request-level legs are slow: each stands up a fleet, and one of them sleeps a whole think-gap.
_SLOW = pytest.mark.slow

# A resident turn short enough to be over inside the grace, so the held leg is bounded by the gap and not by
# the owner's generation (`turn`) — the whole point of the grace half of the slice rule.
_TURN_MS = 700

# `conv_residency_grace_s` is the only value the two tests do not share. The cap sits above the grace on
# purpose: a wait that ran to `conv_residency_hold_cap_s` would be #473's `hold-cap-reached` row, a different
# reason with a different meaning, and this rig must not be able to produce it. The window is wide so the
# clock half of the slice (#441) never fires either — the only boundary in front of the arrival is the grace.
GRACE_OFF = 0
GRACE_ON = 6

_BASE = {
    "conv_residency_enabled": True,
    "conv_shadow_enabled": True,
    "conv_residency_floor_chars": 0,
    "conv_residency_window_s": 30,
    "conv_residency_hold_cap_s": 10,
    "queue_wait_timeout_s": 20,
    "warm_probe_timeout_s": 2.0,
}

# Where a held arrival's wait has to land: the gap itself, plus at most the 250 ms re-ask slice that finds
# out it ended, and comfortably under the 10 s cap the rig sets above it.
_WAIT_FLOOR_MS = 3_000
_WAIT_CEILING_MS = 8_000


def _rig(*, grace_s: int) -> dict:
    return {
        "engines": [EngineSpec(name="resid", models=("shared",), turn_ms=_TURN_MS, cold_chain_ms=400)],
        "servers": [ServerSpec(name="resid", engine="resid", max_concurrent=1, residency_enabled=True)],
        # Two accounts, so each conversation's row can be found by who sent it: one ledger of interleaved
        # traffic from one key cannot tell the resident's turn from the arrival's.
        "keys": [KeySpec(label="owner_conv", user="resident_acct", priority=KeyPriority.medium),
                 KeySpec(label="stranger", user="arrival_acct", priority=KeyPriority.high)],
        "settings": {**_BASE, "conv_residency_grace_s": grace_s},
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
    messages = [{"role": "user", "content": f"graced-owner|{k}"} for k in range(1, turn + 1)]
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
    """Run a two-turn conversation to its end, then send a stranger into the machine it left.

    Both of the resident's turns are awaited, not fired-and-forgotten: `proxy/router.py::_log_row` calls
    `residency_planner.note_completion` before the handler returns, so a turn the client has received the
    answer for is a turn the planner has already recorded as finished. That ordering is what makes "the
    resident has finished and is thinking" a state this rig can actually be in, rather than a race the test
    happens to win.
    """
    first = await _ask_owner(fleet, 1)
    assert first.status_code == 200, await first.aread()
    second = await _ask_owner(fleet, 2)
    assert second.status_code == 200, await second.aread()

    # A chain of its own: conversation identity is a chain fingerprint, so an arrival that replayed the
    # owner's messages would be a *continuation* of the resident and the planner would answer "nothing
    # interrupted" — a third reason for a zero wait, and the wrong one.
    resp = await _ask(fleet, "stranger", [{"role": "user", "content": "arrival:1"}])
    assert resp.status_code == 200, await resp.aread()
    return await _row_for(fleet, fleet.users["arrival_acct"])


def test_the_rigs_are_one_setting_apart() -> None:
    """Everything the two legs share, and the one thing they do not: how long a finished owner keeps the pair."""
    declined, held = _rig(grace_s=GRACE_OFF), _rig(grace_s=GRACE_ON)
    assert declined["settings"] != held["settings"]
    assert {k for k in declined["settings"] if declined["settings"][k] != held["settings"][k]} == {
        "conv_residency_grace_s"}
    assert declined["engines"] == held["engines"]
    assert declined["servers"] == held["servers"]
    assert declined["keys"] == held["keys"]


@_SLOW
async def test_a_finished_owner_past_its_grace_is_named_on_the_arrival_row() -> None:
    """The stranger is waved through, and its row says **why**: `grace-elapsed`.

    `residency_asked_server_id` has to name the box, because the verdict is about that pair's owner and a
    row without it is a decline about nothing. `residency_pair_waiters` reads 0, which is #446's evidence
    that this is the clock ending a claim and not a queue ending one — the two reasons are the whole
    distinction that ticket ruled, and on a decline with nobody standing behind it only one of them can apply.
    """
    async with sim_fleet(**_rig(grace_s=GRACE_OFF)) as fleet:
        resid = fleet.server_ids["resid"]
        row = await _drive_arrival(fleet)

        assert row.residency_asked_server_id == resid, (
            "the residency gate was never asked of the box the arrival queued at, so the row cannot "
            f"name what it decided; read {row.residency_asked_server_id!r}")
        assert row.residency_declined_by == HOLD_DECLINED_GRACE, (
            f"the row reads {row.residency_declined_by!r}; the decline that should be recorded here is "
            f"{HOLD_DECLINED_GRACE!r} — the resident's second turn had completed and the rig gave it "
            f"{GRACE_OFF} s to think. NULL here means the column is not reaching the ledger at all")
        assert row.residency_wait_ms == 0, (
            f"the arrival paid {row.residency_wait_ms!r} ms defending a claim that had already expired; "
            "the grace rule is the one that lets it through, not the one that makes it wait first")
        assert row.residency_wait_bound is None, (
            "a hold that was never imposed has no bound, and a bound here would price a wait the "
            f"caller did not pay; read {row.residency_wait_bound!r}")
        assert row.residency_pair_waiters == 0, (
            f"{row.residency_pair_waiters!r} other requests were standing for this pair, so the release "
            "here could be #446's `pair-contended` rather than the grace's; the rig has one arrival")
        assert row.server_id == resid, (
            "the arrival should still have been served by the box it queued at — declining the hold is "
            "not moving the request")


@_SLOW
async def test_the_same_arrival_inside_the_same_gap_pays_it_and_reads_no_decline() -> None:
    """The control: `conv_residency_grace_s: 6`, one setting from the rig above, and now there is a wait.

    The traffic, keys, box and every other setting are identical, so a row that still reads no wait here
    would mean the first test's decline came from something other than the think-gap — a resident whose
    completion was never recorded, or a residency gate that never engages.

    The row reads no decline *because it waited*: `_await_residency_hold` reports a release without a
    reason, and the only endings it writes are the caller's own ceiling and #572's award. What carries the
    fact is the bound — `grace`, the one boundary this rig put in front of the arrival.
    """
    async with sim_fleet(**_rig(grace_s=GRACE_ON)) as fleet:
        resid = fleet.server_ids["resid"]
        row = await _drive_arrival(fleet)

        assert row.residency_asked_server_id == resid
        assert row.residency_declined_by is None, (
            f"with a think-gap in force the arrival was declined anyway ({row.residency_declined_by!r}), "
            "which means the reason in the first test was not the grace's — and a `hold-cap-reached` here "
            "would mean the gap outlasted the rig's 10 s cap instead")
        assert _WAIT_FLOOR_MS <= (row.residency_wait_ms or 0) <= _WAIT_CEILING_MS, (
            f"the arrival paid {row.residency_wait_ms!r} ms against a {GRACE_ON} s gap: the wait should be "
            "the gap, plus at most the re-ask slice that notices it ended. Zero means no hold exists in "
            "this rig at all, and a figure above the ceiling means it ran to the cap")
        assert row.residency_wait_bound == "grace", (
            f"the wait was bounded by {row.residency_wait_bound!r}; this rig gives the pair a 30 s window "
            "and a 10 s cap around a 6 s gap, so `grace` is the only boundary that can be the tightest one "
            "— `turn` would mean the rig caught the owner mid-generation, which is the in-flight rule, not "
            "this one")
        assert row.residency_pair_waiters == 0, (
            f"{row.residency_pair_waiters!r} others were standing for this pair, which would make #446's "
            "contention rule the thing ending this hold")
        assert row.server_id == resid
