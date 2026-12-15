"""**`price` reaches a ledger row** (#587 item 9, #439's enforce ratio).

A residency hold spends a caller's patience to protect a warm prefix, and the prefix has a price: rebuilding
it costs `chain_chars` at the fleet's prefill rate. #439's `conv_residency_enforce_ratio` compares the two
and says when the trade is bad — a hold is only taken when the re-prefill it buys is worth at least
`ratio` times the wait it imposes. This is the one decline reason that is not about the resident's state at
all: `resident-below-floor`, `over-capacity`, `window-elapsed`, `grace-elapsed`, `pair-contended`,
`cap-spent` and `hold-cap-reached` each read something about the pair or the caller's ceiling, and this one
does arithmetic on the cache.

The shipped default ratio is 0, which means *no arithmetic*: the decision is left to the operator who
switched the machine on, and the reason can never appear. That is why it has never been seen in a live
window read either, and why this witness is the only proof it works: the sim fleet, with the ratio the one
knob.

**Two classes, and #466 put the second one inside the rule.** Everything above is a hold asked while its
owner sat in its think-gap. The ruling on #466 (maintainer, comment 22866, 2026-12-13, ¶4) is that *"every
hold class passes the same engine-work price test — the in-flight branch gets the price test the grace branch
already has"*, because the class the gate could not reach is the expensive one: #466 measured 71,679 ms of a
caller's wait bought for 8,400 ms of credit on `box-anon`, and 38 % of the bounded waits on the live
box were mid-turn. The last two tests below are that ruling at the row — a resident *generating*, the same
12k-character cache, the same stranger, and the ratio as the only difference — and the refusal there is named
`price-in-flight` so a reader can still tell which trade the fleet refused. The turn in flight runs to its
end either way: what the gate stops is a caller's waiting, never another request's message.

The pair is one box, one resident sitting in its think-gap with a 12k-character chain, one stranger, and
`conv_residency_enforce_ratio`: **0.0**, where the stranger is held for its owner's remaining 5.7 s of grace
and names nothing, and **1.0**, where the same hold — worth 3.0 s of re-prefill, costing 5.7 s of waiting —
is refused outright and the row names `price` with the saved figure it turned down still written beside it.

Same traffic, same cache, same wait: what changed is only whether the fleet required the hold to pay for
itself.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.models import KeyPriority, RequestLog
from buncha_ai.routing.residency import (
    HOLD_BOUND_CAP,
    HOLD_BOUND_GRACE,
    HOLD_BOUND_TURN,
    HOLD_DECLINED_PRICE,
    HOLD_DECLINED_PRICE_IN_FLIGHT,
)
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

# Both request-level legs are slow: each stands up a fleet, and the ratio-0 leg waits out a whole grace.
_SLOW = pytest.mark.slow

_TURN_MS = 700
# The resident's chain, in characters. At the calibrated 250 ms per 1,000 characters this prices the cache
# the hold is defending at 3,000 ms of re-prefill, which is the figure the ratio weighs the wait against.
_CHAIN_CHARS = 12_000

# The stranger knocks 0.3 s after the resident's reply lands, well inside the 6 s think-gap, so both legs
# see the same claim in the same state: finished, warm, and worth defending for 5.7 more seconds.
_ASK_AFTER_S = 0.3

# `conv_residency_enforce_ratio` is the only value the two tests do not share.
RATIO_OFF = 0.0
RATIO_ONE = 1.0

_BASE = {
    "conv_residency_enabled": True,
    "conv_shadow_enabled": True,
    "conv_residency_floor_chars": 0,
    "conv_residency_window_s": 30,
    "conv_residency_min_replies": 1,
    "conv_residency_grace_s": 6,
    "conv_residency_hold_cap_s": 15,
    "conv_prefill_ms_per_kchar": 250.0,
    "conv_residency_credit_turns": 1.0,
    "queue_wait_timeout_s": 25,
    "warm_probe_timeout_s": 2.0,
}

# What the cache is worth at the calibrated rate, and where the ratio-0 leg's wait has to land: the
# remaining grace, bounded by nothing tighter (15 s cap, 30 s window).
_SAVED_MS = _CHAIN_CHARS // 1000 * 250  # 3,000 ms of re-prefill
_WAIT_FLOOR_MS = 4_000
_WAIT_CEILING_MS = 8_000


def _rig(*, ratio: float) -> dict:
    return {
        "engines": [EngineSpec(name="resid", models=("shared",), turn_ms=_TURN_MS, cold_chain_ms=200)],
        "servers": [ServerSpec(name="resid", engine="resid", max_concurrent=1, residency_enabled=True)],
        # Two accounts, so each conversation's row can be found by who sent it.
        "keys": [
            KeySpec(label="owner_conv", user="resident_acct", priority=KeyPriority.medium),
            KeySpec(label="stranger", user="arrival_acct", priority=KeyPriority.high),
        ],
        "settings": {**_BASE, "conv_residency_enforce_ratio": ratio},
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


async def _drive_arrival(fleet) -> RequestLog:
    """Give one conversation a long chain on the box, let its turn finish, then send a stranger into its gap.

    The resident's turn is awaited before the arrival asks because this leg is the *finished* class: the
    pair is warm, the think-gap is running, and `price` is the reason on the row. The mid-turn class — a
    resident still generating — is #466's ruling ¶4, and it is the two tests at the end of this file; they
    cannot share a driver, because they cannot share the moment the arrival knocks.

    The arrival's chain is its own — conversation identity is a chain fingerprint, and replaying the
    resident's messages would make it a continuation, which the planner answers "nothing interrupted" for.
    """
    owner = await _ask(fleet, "owner_conv", [{"role": "user", "content": "x" * _CHAIN_CHARS}])
    assert owner.status_code == 200, await owner.aread()
    await asyncio.sleep(_ASK_AFTER_S)

    resp = await _ask(fleet, "stranger", [{"role": "user", "content": "arrival:1"}])
    assert resp.status_code == 200, await resp.aread()
    return await _row_for(fleet, fleet.users["arrival_acct"])


def test_the_rigs_are_one_setting_apart() -> None:
    """Everything the two legs share, and the one thing they do not: whether a hold has to pay for itself."""
    off, one = _rig(ratio=RATIO_OFF), _rig(ratio=RATIO_ONE)
    assert off["settings"] != one["settings"]
    assert {k for k in off["settings"] if off["settings"][k] != one["settings"][k]} == {
        "conv_residency_enforce_ratio"}
    assert off["engines"] == one["engines"]
    assert off["servers"] == one["servers"]
    assert off["keys"] == one["keys"]


@_SLOW
async def test_a_hold_that_costs_more_than_its_cache_is_named_on_the_row() -> None:
    """`ratio: 1.0`: the hold is refused outright, and the row names **`price`** and the figure it turned down.

    `residency_saved_ms` is the point of this row. A decline with no reason is a machine that stopped holding
    something; a decline that says `price` and carries 3,000 ms says *what was being bought* — so an operator
    reading the Analytics page can see that the fleet decided 5.7 s of someone's waiting was not worth 3 s of
    re-prefill, and can change the ratio knowing what it costs. The wait stays 0 because the caller was never
    held at all: this reason refuses the hold before any waiting starts.
    """
    async with sim_fleet(**_rig(ratio=RATIO_ONE)) as fleet:
        resid = fleet.server_ids["resid"]
        row = await _drive_arrival(fleet)

        assert row.residency_asked_server_id == resid, (
            "the residency gate was never asked of the box the arrival queued at, so the row cannot name "
            f"what it decided; read {row.residency_asked_server_id!r}")
        assert row.residency_declined_by == HOLD_DECLINED_PRICE, (
            f"the row reads {row.residency_declined_by!r}; with `conv_residency_enforce_ratio: 1` and a hold "
            f"costing 5.7 s against a {_SAVED_MS} ms cache the decline recorded here should be "
            f"{HOLD_DECLINED_PRICE!r}. NULL means the ratio is not reaching the ledger")
        assert row.residency_wait_ms == 0, (
            f"the arrival paid {row.residency_wait_ms!r} ms against a hold the ratio refused; a priced-out "
            "hold is refused before any waiting begins")
        assert row.residency_wait_bound is None, (
            "a hold that was never imposed has no bound, and a bound here would price a wait the caller did "
            f"not pay; read {row.residency_wait_bound!r}")
        assert row.residency_saved_ms is not None and row.residency_saved_ms >= _SAVED_MS, (
            f"the row carries {row.residency_saved_ms!r} ms of saved re-prefill; a price verdict without the "
            f"figure it turned down (~{_SAVED_MS} ms for a {_CHAIN_CHARS:,}-character chain at 250 ms per "
            "1,000 characters) is a decision a reader cannot check or re-price")
        assert row.residency_pair_waiters == 0, (
            f"{row.residency_pair_waiters!r} other requests were standing for this pair, so the release here "
            "could be #446's `pair-contended` rather than the ratio's; the rig has one arrival")
        assert row.server_id == resid, (
            "the arrival should have been served by the box it queued at — refusing to hold anything for it "
            "is not moving it elsewhere")


@_SLOW
async def test_the_same_hold_with_the_ratio_off_pays_and_reads_no_decline() -> None:
    """The control: `conv_residency_enforce_ratio: 0`, the shipped default, and the arithmetic never happens.

    Same box, same 12k-character chain, same stranger at the same instant. Now the hold is not priced at all
    and the arrival is held for its owner's remaining grace — about 5.7 s — bounded by `grace`, and its row
    names **no** decline: the pair freed when the think-gap ended rather than anything refusing it. Its
    `residency_saved_ms` still carries the cache's worth, which is what makes the two legs comparable: the
    same 3,000 ms of re-prefill, once bought and once turned down.

    This leg is also the reason the default is safe to ship: ratio 0 means `price` cannot appear, so an
    operator who has not set the ratio never sees a row where a hold was refused for cost.
    """
    async with sim_fleet(**_rig(ratio=RATIO_OFF)) as fleet:
        resid = fleet.server_ids["resid"]
        row = await _drive_arrival(fleet)

        assert row.residency_asked_server_id == resid
        assert row.residency_declined_by is None, (
            f"the row reads {row.residency_declined_by!r} with the ratio off; the ratio is the only rule in "
            "the planner that can price a hold out, so with it at 0 nothing here should decline, and a name "
            "would mean the first test's reason came from something other than the ratio")
        assert _WAIT_FLOOR_MS <= (row.residency_wait_ms or 0) <= _WAIT_CEILING_MS, (
            f"the arrival paid {row.residency_wait_ms!r} ms: it arrives 0.3 s into a 6 s think-gap and should "
            "be held until that gap closes, against a 15 s ceiling and a 30 s window. Zero means residency "
            "never held anything in this rig at all")
        assert row.residency_wait_bound == HOLD_BOUND_GRACE, (
            f"the wait was bounded by {row.residency_wait_bound!r}; between turns the tightest thing in front "
            "of the caller is its owner's think-gap, so `grace` is the boundary a reader should see")
        assert row.residency_saved_ms is not None and row.residency_saved_ms >= _SAVED_MS, (
            f"the row carries {row.residency_saved_ms!r} ms of saved re-prefill; the same cache figure the "
            "priced leg turned down, so the two rows describe one decision and not two machines")
        assert row.server_id == resid



# --------------------------------------------------------------------------- the mid-turn class (#466)

# The engine's turn on these two rigs: long enough that the arrival definitely walks into a live turn, and
# short enough that the ratio-0 leg does not spend a minute being held. The residency ceiling (12 s) sits
# above it, so `cap-spent` cannot be what the two legs disagree about, and the window (30 s) is nowhere near.
_LONG_TURN_MS = 4_000

# When the arrival knocks, measured from the instant its owner's turn went out. A quarter of a turn in: the
# owner is generating, there is no think-gap to speak of, and the only bound the planner has is the ceiling.
_ASK_MID_TURN_S = 0.4

_IN_FLIGHT_BASE = {
    **_BASE,
    # Shortened from the 6 s the finished-class rigs use, so the ratio-0 leg's wait is one turn plus a
    # think-gap it barely reaches rather than ten seconds of a slow set. It is not what the two legs below
    # differ about: with the owner mid-message the grace is not even consulted on the first answer.
    "conv_residency_grace_s": 1,
    # Above the ~4.6 s the ratio-0 leg pays, so the ceiling cannot be the reason the priced leg waited 0 ms.
    "conv_residency_hold_cap_s": 12,
}


def _in_flight_rig(*, ratio: float) -> dict:
    return {
        "engines": [EngineSpec(name="resid", models=("shared",), turn_ms=_LONG_TURN_MS,
                               cold_chain_ms=200)],
        "servers": [ServerSpec(name="resid", engine="resid", max_concurrent=1, residency_enabled=True)],
        "keys": [
            KeySpec(label="owner_conv", user="resident_acct", priority=KeyPriority.medium),
            KeySpec(label="stranger", user="arrival_acct", priority=KeyPriority.high),
        ],
        "settings": {**_IN_FLIGHT_BASE, "conv_residency_enforce_ratio": ratio},
    }


async def _drive_mid_turn_arrival(fleet) -> RequestLog:
    """Send a stranger into a turn that is still running, and return the stranger's row.

    The owner's request is **not** awaited first — that is the whole difference from `_drive_arrival`. The
    owner's response is awaited afterwards and asserted complete, because #466's ruling prices a caller's
    waiting and says nothing about cutting a message short: a refusal that interrupted the turn it was
    refusing would be a different rule, and a much more dangerous one.
    """
    owner = asyncio.create_task(
        _ask(fleet, "owner_conv", [{"role": "user", "content": "x" * _CHAIN_CHARS}]))
    await asyncio.sleep(_ASK_MID_TURN_S)

    resp = await _ask(fleet, "stranger", [{"role": "user", "content": "arrival:1"}])
    assert resp.status_code == 200, await resp.aread()

    done = await owner
    assert done.status_code == 200, await done.aread()
    assert done.json()["choices"][0]["finish_reason"] == "stop", (
        "the resident's turn did not run to its end: #466 refuses a caller's waiting, it never pre-empts the "
        "message in flight")
    return await _row_for(fleet, fleet.users["arrival_acct"])


def test_the_in_flight_rigs_are_one_setting_apart() -> None:
    """The two mid-turn legs share a box, a turn length, a chain and an arrival time. Only the ratio moves."""
    off, one = _in_flight_rig(ratio=RATIO_OFF), _in_flight_rig(ratio=RATIO_ONE)
    assert {k for k in off["settings"] if off["settings"][k] != one["settings"][k]} == {
        "conv_residency_enforce_ratio"}
    assert off["engines"] == one["engines"] and off["servers"] == one["servers"]
    # And the mid-turn rig differs from the finished-class one only in how long the engine takes and in two
    # residency bounds, never in the cache being defended: the same 12k-character chain, the same 250 ms rate.
    assert off["settings"]["conv_residency_window_s"] == _BASE["conv_residency_window_s"]
    assert off["settings"]["conv_prefill_ms_per_kchar"] == _BASE["conv_prefill_ms_per_kchar"]


@_SLOW
async def test_a_mid_turn_hold_that_costs_more_than_its_cache_names_the_class_it_belongs_to() -> None:
    """`ratio: 1.0`, the owner generating: the row reads **`price-in-flight`**, not `price`.

    The bound the planner has is the caller's own ceiling (12 s) — nothing has measured this turn — and the
    cache is worth 3,000 ms, so at ratio 1.0 the trade is refused and the arrival goes straight to the queue
    behind the turn it was not made to wait for. `residency_wait_ms` is 0 and no bound is recorded: this is
    the second name on the same arithmetic, and the reason it is a second *name* is that before #466 a
    reader could see 0 `price` declines and had no way to ask whether the mid-turn class had been weighed at
    all. #438 read exactly that day.
    """
    async with sim_fleet(**_in_flight_rig(ratio=RATIO_ONE)) as fleet:
        resid = fleet.server_ids["resid"]
        row = await _drive_mid_turn_arrival(fleet)

        assert row.residency_asked_server_id == resid, (
            "the residency gate was never asked of the box the arrival queued at, so the row cannot name "
            f"what it decided; read {row.residency_asked_server_id!r}")
        assert row.residency_declined_by == HOLD_DECLINED_PRICE_IN_FLIGHT, (
            f"the row reads {row.residency_declined_by!r}. With the owner mid-message, a 12,000 ms bound "
            f"against a {_SAVED_MS} ms cache and ratio 1, the answer this ruling requires is "
            f"{HOLD_DECLINED_PRICE_IN_FLIGHT!r}. {HOLD_DECLINED_PRICE!r} here would mean the finished-class "
            "name was reused and the two trades can no longer be counted apart")
        assert row.residency_wait_ms == 0, (
            f"the arrival paid {row.residency_wait_ms!r} ms against a hold the ratio refused; a priced-out "
            "hold is refused before any waiting starts")
        assert row.residency_wait_bound is None, (
            f"a refusal records the bound {row.residency_wait_bound!r} on a row that never waited")
        assert row.residency_saved_ms is not None and row.residency_saved_ms >= _SAVED_MS, (
            f"the row carries {row.residency_saved_ms!r} ms; a priced refusal that does not name the cache it "
            f"turned down (~{_SAVED_MS} ms) is a decision nobody can re-price when the rate is fixed")
        assert row.server_id == resid, (
            "refusing to hold anything for this arrival is not the same as moving it elsewhere: it should "
            "still be served by the box it queued at")


@_SLOW
async def test_the_same_mid_turn_hold_with_the_ratio_off_pays_and_reads_no_decline() -> None:
    """The control for the class #466 added: ratio 0, and the mid-turn wait is taken exactly as it was.

    Same box, same turn length, same arrival 0.4 s into it. Nothing is priced, so the caller is held — about
    one turn (4 s) plus the think-gap it barely reaches — and its row names **no** decline: the pair freed
    when the owner's message ended and its gap ran out, rather than anything refusing the hold. Its
    `residency_saved_ms` still carries the same 3,000 ms, which is what makes the two legs one decision read
    twice.

    This is also the leg that shows what the change does *not* do. At the shipped default the mid-turn class
    behaves to the millisecond as it did before #466, because the gate that prices it is switched off; the
    ruling gives the mechanism a voice, it does not give it an opinion.
    """
    async with sim_fleet(**_in_flight_rig(ratio=RATIO_OFF)) as fleet:
        resid = fleet.server_ids["resid"]
        row = await _drive_mid_turn_arrival(fleet)

        assert row.residency_asked_server_id == resid
        assert row.residency_declined_by is None, (
            f"the row reads {row.residency_declined_by!r} with the ratio off; only the ratio can price a "
            "hold out, so a name here would mean the new refusal came from something other than the ratio")
        assert 3_500 <= (row.residency_wait_ms or 0) <= 8_000, (
            f"the arrival paid {row.residency_wait_ms!r} ms: it arrives 0.4 s into a {_LONG_TURN_MS} ms turn "
            "and should be released when that message ends and its 1 s think-gap closes, against a 12 s "
            "ceiling. Zero would mean the mid-turn class held nothing in this rig at all")
        assert row.residency_wait_bound in (HOLD_BOUND_TURN, HOLD_BOUND_GRACE, HOLD_BOUND_CAP), (
            f"the wait was bounded by {row.residency_wait_bound!r}. A mid-turn wait changes its bound as the "
            "turn completes — ceiling, then the turn once it is measured, then the think-gap — and the row "
            "keeps the last one that imposed a wait, so this rig can name the set but not one member of it")
        assert row.residency_saved_ms is not None and row.residency_saved_ms >= _SAVED_MS, (
            f"the row carries {row.residency_saved_ms!r} ms of saved re-prefill; the same cache the priced "
            "leg turned down, so the two rows describe one trade and not two machines")
        assert row.server_id == resid
