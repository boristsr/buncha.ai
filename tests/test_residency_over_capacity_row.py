"""**`over-capacity` reaches a ledger row** (#587 item 6, #439's capacity rule).

`residency.hold_before_dispatch` declines to hold when the conversation currently owning the pair has a
prefix that cannot fit the context window that machine *reported* for that model: a prefix larger than
the box's own window has no warm KV to defend, so a caller held behind it would pay a wait for a benefit
that physically cannot exist (#439, third unchanged rule). `context_length` reaches the planner from the
`ServerModel` row the discovery wrote (#85/#218, `proxy/router.py:3101`), and an engine that reported
nothing — `None` — declines nothing.

That verdict had a planner-level witness (`tests/test_residency_enforcement.py` calls the planner and
reads the returned reason) and no request-level one. The distinction matters for this rule more than for
most: the value being compared is not a setting, it is a fact the router learned from an engine, so a
planner test that hands in `context_length=8` proves only that the comparison works. Whether the acting
path hands in the *reported* window, and whether the answer reaches the ledger, is a different claim — and
it is the claim a reader needs, because a fleet whose rows stopped carrying `over-capacity` would look
like a fleet whose machines all have room. On `router.example` over 24 h the reason appears 3 times.

The rig is one residency-enabled box, a two-turn resident chain deliberately larger than that box's
reported window, then a stranger arriving while the resident holds the machine. The arrival's own chain is
small: the rule is about the prefix the hold would protect, not about what the caller is carrying.

The second test is the control, and the only thing it changes is the window the engine reports — 64
tokens on a box that cannot hold the resident's prefix, 8,192 on one that can. The same traffic, the same
keys, the same chain lengths, and a hold that now arrives. One knob moving, and the row flipping from
`over-capacity` to a wait, is what shows the reported window is the thing being measured rather than a
resident who was never recorded or a gate that never engages.

The margins are wide on purpose: the resident's two-turn chain is ~870 characters, the small box bounds a
defended prefix at 320 characters and the wide box at 40,960. The verdict moves with the knob, not with
the arithmetic, and `test_the_two_reported_windows_sit_on_opposite_sides_of_the_chain` says so in numbers
the rule itself uses.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.models import KeyPriority, RequestLog
from buncha_ai.routing.conversation import _canonical
from buncha_ai.routing.residency import (
    _CAPACITY_MARGIN,
    _CHARS_PER_TOKEN,
    HOLD_DECLINED_CAPACITY,
)
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

# The two request-level legs are slow: each stands up a fleet and waits out a 1.6 s resident turn. The
# premise checks beside them are arithmetic, so they stay in the quick set.
_SLOW = pytest.mark.slow

# The two windows the pair is run against. 64 is smaller than any real engine's window and that is the
# point: the rule is a comparison against what the engine *said*, so an absurd number is a legal one.
# 8,192 stands for the ordinary case, and it is well under `sim_fleet.CTX_WINDOW` (128,000, the value
# every other residency rig uses so this gate never fires by accident) — a control that could only pass
# at the rig's own default would not show the rule is a threshold.
CTX_TINY = 64
CTX_WIDE = 8_192

# A resident chain big enough to overshoot `CTX_TINY` by a factor of two and still fit `CTX_WIDE` fifty
# times over. Filler is what makes the chain big; the `big-owner|N` marker is what keeps every turn of it
# one conversation (`sim_fleet` keys its re-prefill charge on the text before the first `|`).
_OWNER = "big-owner"
_FILLER = "x" * 400


def _owner_turns(turn: int) -> list[dict]:
    return [{"role": "user", "content": f"{_OWNER}|{k}:{_FILLER}"} for k in range(1, turn + 1)]


# The chain as the router itself measures it: `conversation.py` sums the canonical length of every
# message, and `residency.py` compares that against `context_length * _CHARS_PER_TOKEN`-in-tokens.
_RESIDENT_CHAIN_CHARS = sum(len(_canonical(m)) for m in _owner_turns(2))


def _defensible_chars(context_length: int) -> float:
    """How large a prefix this box can still be worth defending, in characters.

    `residency._over_capacity` reads an overshoot as `chain_chars / _CHARS_PER_TOKEN > context_length *
    _CAPACITY_MARGIN`; the margin keeps a chain that merely brushes a reported window from declining a
    hold. Same numbers, inverted, so the rig's premise is stated in the rule's own units.
    """
    return context_length * _CAPACITY_MARGIN * _CHARS_PER_TOKEN


def _rig(*, context_length: int) -> dict:
    return {
        "engines": [EngineSpec(name="resid", models=("shared",), turn_ms=1600, cold_chain_ms=800,
                               context_length=context_length)],
        "servers": [ServerSpec(name="resid", engine="resid", max_concurrent=1,
                               residency_enabled=True)],
        # Two accounts, so each conversation's row can be found by who sent it: one ledger of
        # interleaved traffic from one key cannot tell the resident's turn from the arrival's.
        "keys": [KeySpec(label="owner_conv", user="resident_acct", priority=KeyPriority.medium),
                 KeySpec(label="stranger", user="arrival_acct", priority=KeyPriority.high)],
        # `conv_residency_floor_chars` stays at 0: the capacity rule sits *below* the floor rule, so a
        # rig that also had a floor up would have two candidate reasons for the same decline. Enforcement
        # ratio stays at its 0 default for the same reason — `price` is another rule's witness (#587).
        "settings": {
            "conv_residency_enabled": True,
            "conv_shadow_enabled": True,
            "conv_residency_floor_chars": 0,
            "conv_residency_grace_s": 5.0,
            "conv_residency_window_s": 30.0,
            "conv_residency_hold_cap_s": 10.0,
            "queue_wait_timeout_s": 20.0,
            "warm_probe_timeout_s": 2.0,
        },
    }


async def _ask(fleet, key_label: str, *, messages: list[dict]) -> httpx.Response:
    """One turn of `messages`, sent the way a client sends a conversation (the whole exchange)."""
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


async def _drive_arrival(fleet) -> RequestLog:
    """Take a resident conversation onto the box, send a stranger into it, and hand back the row.

    The resident's *second* turn is in flight when the arrival walks: a resident that finished and sat
    quiet would be declined by the grace rule instead, which is a different row with a different reason,
    and the two must not be confused. The arrival uses a high-priority key of its own so it is not also a
    continuation of the resident conversation, and its chain is one short message.
    """
    first = await _ask(fleet, "owner_conv", messages=_owner_turns(1))
    assert first.status_code == 200, await first.aread()
    turn = asyncio.create_task(_ask(fleet, "owner_conv", messages=_owner_turns(2)))
    await _in_flight(fleet, _OWNER)

    resp = await _ask(fleet, "stranger", messages=[{"role": "user", "content": "arrival:1"}])
    await asyncio.gather(turn)
    assert resp.status_code == 200, await resp.aread()
    return await _row_for(fleet, fleet.users["arrival_acct"])


def test_the_two_reported_windows_sit_on_opposite_sides_of_the_chain() -> None:
    """The rig's premise, in the rule's own arithmetic: one chain, two verdicts.

    This is not the claim the file makes — it is the reason the claim below could come out either way.
    If a future edit to the chains or to `_CHARS_PER_TOKEN`/`_CAPACITY_MARGIN` moved the resident's prefix
    onto the same side of both boxes, the pair would become two descriptions of the same situation and the
    row witnesses would stop being witnesses.
    """
    tiny_room, wide_room = _defensible_chars(CTX_TINY), _defensible_chars(CTX_WIDE)
    assert tiny_room < _RESIDENT_CHAIN_CHARS, (
        f"the resident's chain is {_RESIDENT_CHAIN_CHARS} chars, which a {CTX_TINY}-token box can defend "
        f"({tiny_room:.0f} chars): nothing here overshoots a reported window, so the "
        "`over-capacity` row below would be measuring some other rule")
    assert wide_room > _RESIDENT_CHAIN_CHARS, (
        f"the control's box ({CTX_WIDE} tokens) cannot hold this chain either "
        f"({_RESIDENT_CHAIN_CHARS} chars against {wide_room:.0f}), so the held row that "
        "is the pair's other half is unreachable")


def test_the_rigs_are_one_engine_report_apart() -> None:
    """Everything the two legs share, and the one thing they do not: what the engine publishes.

    The two rigs are built from the same function, so the only difference between the leg that declines
    and the leg that waits is the `context_length` in the model listing the router reads.
    """
    declined, held = _rig(context_length=CTX_TINY), _rig(context_length=CTX_WIDE)
    assert declined["engines"][0].context_length != held["engines"][0].context_length
    assert declined["servers"] == held["servers"]
    assert declined["keys"] == held["keys"]
    assert declined["settings"] == held["settings"]


@_SLOW
async def test_a_prefix_too_big_for_the_reported_window_is_named_on_the_arrival_row() -> None:
    """The stranger is waved through, and its row says **why**: `over-capacity`.

    `residency_asked_server_id` has to name the box, because the verdict is about *that machine's* window
    and a row without it would be a decline about no machine. `residency_wait_ms` is 0 and not NULL — #66's
    discipline that "asked and owed nothing" is a different fact from "never asked" — and the arrival stood
    nowhere: the box it queued at is the box that served it.
    """
    async with sim_fleet(**_rig(context_length=CTX_TINY)) as fleet:
        resid = fleet.server_ids["resid"]
        row = await _drive_arrival(fleet)

        assert row.residency_asked_server_id == resid, (
            "the residency gate was never asked of the box the arrival queued at, so the row cannot "
            f"name what it decided; read {row.residency_asked_server_id!r}")
        assert row.residency_declined_by == HOLD_DECLINED_CAPACITY, (
            f"the row reads {row.residency_declined_by!r}; the decline that should be recorded here is "
            f"{HOLD_DECLINED_CAPACITY!r} — a {_RESIDENT_CHAIN_CHARS}-char prefix against the "
            f"{CTX_TINY}-token window this engine reported. If it is NULL the reported window is not "
            "reaching the planner, and if it is another reason the rules are being reached in a different "
            "order than the planner documents")
        assert row.residency_wait_ms == 0, (
            f"the arrival paid {row.residency_wait_ms!r} ms of residency hold defending a prefix that "
            f"cannot fit the box holding it; a hold is only owed when there is warm KV to protect")
        assert row.residency_wait_bound is None, (
            "a hold that was never imposed has no bound, and a bound here would price a wait the "
            f"caller did not pay; read {row.residency_wait_bound!r}")
        assert row.server_id == resid, (
            "the arrival should still have been served by the box it queued at — declining the hold is "
            "not moving the request, and #573 is the ticket about whether it should")


@_SLOW
async def test_the_same_chain_on_a_box_that_can_hold_it_makes_the_same_arrival_wait() -> None:
    """The control: `context_length: 8192`, one engine report from the rig above, and now there is a hold.

    The resident's prefix, the traffic, the keys and the settings are identical, so a row that still reads
    no wait here would mean the first test's decline came from something other than the window the engine
    published. The held row's bound must be one of the three measured bounds (#446), not `hold-cap`: a
    resident whose turn is running is a claim the router can price.
    """
    async with sim_fleet(**_rig(context_length=CTX_WIDE)) as fleet:
        resid = fleet.server_ids["resid"]
        row = await _drive_arrival(fleet)

        assert row.residency_asked_server_id == resid
        assert row.residency_declined_by is None, (
            f"on a box with room the arrival was still declined ({row.residency_declined_by!r}), which "
            "means the reason in the first test was not the reported window's")
        assert row.residency_wait_ms and row.residency_wait_ms > 0, (
            f"the arrival paid {row.residency_wait_ms!r} with a defensible prefix in front of it, so "
            "nothing here establishes that a hold is even possible behind this resident — the first "
            "test's decline is measuring a mechanism that does not engage")
        assert row.residency_wait_bound in {"turn", "window", "grace"}, (
            f"the hold was bounded by {row.residency_wait_bound!r}; a resident turn in flight is a "
            "claim the router can price, and `hold-cap` here would mean it could not")
        assert row.server_id == resid
