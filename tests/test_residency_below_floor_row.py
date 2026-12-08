"""**`resident-below-floor` reaches a ledger row** (#587 item 5, §3 and #465).

`residency.hold_before_dispatch` answers *"nobody is going to be held"* when the conversation
currently owning the pair has a chain shorter than `conv_residency_floor_chars`. The floor is a fact
about the **resident**, not about the arrival: what a hold would defend is the resident's prefix, and a
short prefix is cheap to rebuild, so the arrival goes straight through (§3, and the meaning line of
`conv_residency_floor_chars` itself). #465 renamed the verdict from `below-floor`, which had been read
as describing the caller — the retired name is kept in `DECLINED_BY_LEGACY` and nothing writes it.

That verdict had a planner-level witness (`tests/test_residency_enforcement.py` calls the planner and
reads the returned reason) and no request-level one. The distinction matters because the column reaches
the ledger through `proxy/router.py:3116`, not through the planner: a walk that never asked the gate, or
asked it and wrote something else, would leave every planner test green while the Analytics page's
decline histogram quietly stopped naming the most common reason on a fleet with a real floor. On
`router.example` over 24 h it is not the most common — but `resident-below-floor` appears at all only because
somebody asked, and a column nobody can prove is written is a column that can stop being written.

The rig is one residency-enabled box and a two-turn resident conversation with a deliberately short
chain, then a stranger arriving while that resident holds the machine.

The second test is the control, and it is the reason this file is a witness rather than a description:
the **same rig** with `conv_residency_floor_chars` set to 0 — where the resident is no longer below the
floor, and nothing else about the traffic, the keys, or the box changes — must make the identical
arrival pay a hold. One knob moving, and the row flipping from `resident-below-floor` to a wait, is
what shows the floor rule is the thing being measured, not a wait that never arrives for either reason.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.models import KeyPriority, RequestLog
from buncha_ai.routing.residency import HOLD_DECLINED_RESIDENT_BELOW_FLOOR
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

# The resident's turn is what the arrival would otherwise be held behind: 1.6 s, so a held control
# pays a visible wait and a declined one pays nothing.
pytestmark = pytest.mark.slow

_ENGINE = EngineSpec(name="resid", models=("shared",), turn_ms=1600, cold_chain_ms=800)

# `conv_residency_floor_chars` is the only value the two tests do not share. Everything else is a
# residency setup that *can* hold: enforcement on, a window and grace wide enough to still be open,
# and a cap above the resident turn so a held wait is bounded by the resident, not by the ceiling.
_BASE = {
    "conv_residency_enabled": True,
    "conv_shadow_enabled": True,
    "conv_residency_grace_s": 5.0,
    "conv_residency_window_s": 30.0,
    "conv_residency_hold_cap_s": 10.0,
    "queue_wait_timeout_s": 20.0,
    "warm_probe_timeout_s": 2.0,
}

# Above every chain this rig produces (a two-turn conversation of short messages is a few dozen
# characters), so the resident is below the floor for the first test. Zero takes the floor rule out:
# no chain is below nothing, and the hold becomes the ordinary one.
FLOOR_ON = 4096
FLOOR_OFF = 0


def _rig(*, floor_chars: int) -> dict:
    return {
        "engines": [_ENGINE],
        "servers": [ServerSpec(name="resid", engine="resid", max_concurrent=1,
                               residency_enabled=True)],
        # Two accounts, so each conversation's row can be found by who sent it: one ledger of
        # interleaved traffic from one key cannot tell the resident's turn from the arrival's.
        "keys": [KeySpec(label="owner_conv", user="resident_acct", priority=KeyPriority.medium),
                 KeySpec(label="stranger", user="arrival_acct", priority=KeyPriority.high)],
        "settings": {**_BASE, "conv_residency_floor_chars": floor_chars},
    }


async def _ask(fleet, key_label: str, *, chain: str, turn: int) -> httpx.Response:
    """One turn of `chain`, sent the way a client sends a conversation (the whole exchange)."""
    messages = [{"role": "user", "content": f"{chain}|{k}"} for k in range(1, turn + 1)]
    async with httpx.AsyncClient(base_url=fleet.base, timeout=60.0) as client:
        return await client.post(
            "/v1/chat/completions",
            json={"model": fleet.direct_model("resid", "shared"), "messages": messages},
            headers={"Authorization": f"Bearer {fleet.keys[key_label]}"},
        )


async def _in_flight(fleet, chain: str, timeout: float = 8.0) -> None:  # noqa: ASYNC109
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


async def _drive_arrival(fleet, *, floor_chars: int) -> RequestLog:
    """Take a resident conversation onto the box, send a stranger into it, and hand back the row.

    The resident's *second* turn is in flight when the arrival walks: a resident that finished and sat
    idle would be declined by the grace rule instead, which is a different row with a different reason,
    and the two must not be confused. The arrival uses a high-priority key of its own so it is not also
    a continuation of the resident conversation.
    """
    first = await _ask(fleet, "owner_conv", chain="short-owner", turn=1)
    assert first.status_code == 200, await first.aread()
    turn = asyncio.create_task(_ask(fleet, "owner_conv", chain="short-owner", turn=2))
    await _in_flight(fleet, "short-owner")

    resp = await _ask(fleet, "stranger", chain="arrival", turn=1)
    await asyncio.gather(turn)
    assert resp.status_code == 200, await resp.aread()
    return await _row_for(fleet, fleet.users["arrival_acct"])


async def test_a_resident_below_the_floor_is_named_on_the_arrival_row() -> None:
    """The stranger is waved through, and its row says **why**: `resident-below-floor`.

    `residency_asked_server_id` has to name the box, because a row with a decline reason and no machine
    would look like a gate that answered about nothing. `residency_wait_ms` is 0 and not NULL — #66's
    discipline that "asked and owed nothing" is a different fact from "never asked" — and the arrival's
    whole turn cost is its own: it stood nowhere.
    """
    async with sim_fleet(**_rig(floor_chars=FLOOR_ON)) as fleet:
        resid = fleet.server_ids["resid"]
        row = await _drive_arrival(fleet, floor_chars=FLOOR_ON)

        assert row.residency_asked_server_id == resid, (
            "the residency gate was never asked of the box the arrival queued at, so the row cannot "
            f"name what it decided; read {row.residency_asked_server_id!r}")
        assert row.residency_declined_by == HOLD_DECLINED_RESIDENT_BELOW_FLOOR, (
            f"the row reads {row.residency_declined_by!r}; the decline that should be recorded here is "
            f"{HOLD_DECLINED_RESIDENT_BELOW_FLOOR!r}, and no other reason can be written by the floor "
            "rule — if the reason is NULL the column is not reaching the ledger at all")
        assert row.residency_wait_ms == 0, (
            f"the arrival paid {row.residency_wait_ms!r} ms of residency hold behind a chain below the "
            f"floor ({FLOOR_ON} chars); the resident's own row reads "
            f"{row.conv_chain_chars!r} chain characters, and §3 says that prefix is not worth a wait")
        assert row.residency_wait_bound is None, (
            "a hold that was never imposed has no bound, and a bound here would price a wait the "
            f"caller did not pay; read {row.residency_wait_bound!r}")
        assert row.server_id == resid, (
            "the arrival should still have been served by the box it queued at — declining the hold is "
            "not moving the request")


async def test_raising_the_floor_above_the_same_resident_makes_the_same_arrival_wait() -> None:
    """The control: `conv_residency_floor_chars: 0`, one knob from the rig above, and now there is a hold.

    If the first test passed for a reason unrelated to the floor — a residency gate that never fires, a
    resident that was never recorded — this row would also read no wait, and the pair would be two
    descriptions of nothing. The held row's bound must be one of the three measured bounds (#446), not
    `hold-cap`: a resident whose turn is running is a claim the router *can* price.
    """
    async with sim_fleet(**_rig(floor_chars=FLOOR_OFF)) as fleet:
        resid = fleet.server_ids["resid"]
        row = await _drive_arrival(fleet, floor_chars=FLOOR_OFF)

        assert row.residency_asked_server_id == resid
        assert row.residency_declined_by is None, (
            f"with no floor the arrival was still declined ({row.residency_declined_by!r}), which means "
            "the reason recorded in the first test was not the floor's")
        assert row.residency_wait_ms and row.residency_wait_ms > 0, (
            f"the arrival paid {row.residency_wait_ms!r} with no floor in the way, so nothing here "
            "establishes that a hold is even possible behind this resident — the first test's decline "
            "is measuring a mechanism that does not engage")
        assert row.residency_wait_bound in {"turn", "window", "grace"}, (
            f"the hold was bounded by {row.residency_wait_bound!r}; a resident turn in flight is a "
            "claim the router can price, and `hold-cap` here would mean it could not")
        assert row.server_id == resid
