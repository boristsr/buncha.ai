"""Residency on a machine with **two execution slots** — the acting path's blind spot (#897).

The maintainer asked for this rig on 2026-12-11 (the feedback dump, carried on #439 comment 19179 and in #384's
plan), verbatim:

> Setup a test on a simulated fleet that tests conversation residency on 2 concurrent slots on a single server, with
> multiple agents
>
> does conversation pinning work correctly on a server that has two concurrent conversations slots? … make sure that
> the round Robin turn taking works correctly with the residency holds even across the two execution slots

**Why it was worth writing.** Of the thirty residency-enabled servers the suite creates, none runs a hold on a box
that has a slot to spare: nineteen name `max_concurrent=1`, ten take a helper's default of one, and the only
two-slot residency server in the corpus (`tests/test_residency_stateless_endpoints.py:157-164`) has two slots
*specifically so nothing queues* — its own docstring says so. Meanwhile the live fleet runs residency on three boxes
of 1, 2 and 3 slots, and the two rulings that were measured on them — #570's borrower cap and #714's owner gap were
both read off `box-anon`, which has two — have never been reproduced at their own slot count.

**What the rig found**, and what the four tests below pin. Two of them are controls, and they are the reason the
other two can be read as findings rather than as a box that has one slot:

* a conversation's own next turn takes the second slot while its turn is in flight, and
* a request for a **different pair** is admitted into the second slot while a stranger is held for the first pair,

so the box really has two slots and a hold really does not idle a machine that has allowed work it could be doing.
Given those, the third and fourth tests say what a hold does to the traffic it is aimed at: waiters held for a
defended pair keep their place and are taken by **both** slots when the pair releases (SPEC-F2's stand, and the
round-robin half of the ask), and an arrival that is not the resident conversation waits for the pair **even though
a slot sits spare** — which makes a two-slot box serve two new conversations in the time a one-slot box does.

That last one is pinned, not endorsed. Whether a hold should fire when the machine has capacity to serve the arrival
now is **#896**, an open question for the maintainer: what a hold defends is a warm conversation prefix, and the
router holds no fact about whether an engine keeps one prefix or several, so `max_concurrent` is the wrong place to
read it from. The test therefore states the behaviour it pins, in the third person, with the residency-off control
beside it — so that an answer of B or C to #896 arrives as a named edit here rather than as a silent flip. The other
three tests outlive that question: they are what the acting path owes the two-slot boxes regardless of how #896 is
answered.

The conversation-**pin** half of the maintainer's wording is not here: pinning across two slots is the flip/steering
surface (`#352`'s shadow, `tests/test_pin_*.py`), and #897's body says so rather than stretching this file to cover
it.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.models import KeyPriority, RequestLog
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

# Each rig waits out one or two resident turns (1.2 s each) plus a think-gap; the whole file is ~40 s.
pytestmark = pytest.mark.slow

OWNER = "boxowner"
GUESTS = ("alice", "bob", "carol")

# A cold conversation costs 900 ms of prefill and 1.2 s of turn, so "was this caller held for a turn?" is
# answerable from the row: a wait under a turn is a poll, a wait over it is somebody else's generation.
_ENGINE = EngineSpec(name="twobox", models=("shared", "other"), turn_ms=1200, cold_chain_ms=900)

KNOBS = {
    "conv_residency_enabled": True,
    "conv_shadow_enabled": True,
    # The floor is a size gate on the resident's chain; this file is about slots, so it is switched out
    # rather than tuned to keep a hold alive.
    "conv_residency_floor_chars": 0,
    # Short clocks: the waits under test are a turn or a gap, and a shipped 10 s grace would measure the
    # gap rather than the slot. The owner/guest ratio is the shipped one (3x, #714), only shorter.
    "conv_residency_grace_s": 0.5,
    "conv_residency_owner_grace_s": 1.5,
    "conv_residency_window_s": 30,
    # Above anything this rig can produce: no wait here may end at the starvation floor, because then the
    # row would name the ceiling instead of the pair.
    "conv_residency_hold_cap_s": 10.0,
    "queue_wait_timeout_s": 30.0,
    "warm_probe_timeout_s": 2.0,
}


def _rig(*, slots: int = 2, residency: bool = True) -> dict:
    """One box with `slots` execution slots, owned by `OWNER`, used by three guest accounts.

    All keys are `medium` on purpose: rank is not what this file is measuring, and a `high` key would let
    the ladder decide an order that the tests here are about the machine's slots deciding.
    """
    return {
        "engines": [_ENGINE],
        "servers": [ServerSpec(name="box", engine="twobox", max_concurrent=slots,
                               residency_enabled=residency, owner=OWNER)],
        "keys": [KeySpec(label="boss", user=OWNER, priority=KeyPriority.medium)] + [
            KeySpec(label=chr(ord("a") + i), user=u, priority=KeyPriority.medium)
            for i, u in enumerate(GUESTS)],
        "settings": KNOBS,
    }


async def _ask(fleet, key_label: str, *, chain: str, turn: int,
               model: str = "shared") -> httpx.Response:
    """One turn of `chain`, sent as a growing history — that is what a prefix is."""
    messages = [{"role": "user", "content": f"{chain}|{k}"} for k in range(1, turn + 1)]
    async with httpx.AsyncClient(base_url=fleet.base, timeout=90.0) as client:
        return await client.post(
            "/v1/chat/completions",
            json={"model": fleet.direct_model("box", model), "messages": messages},
            headers={"Authorization": f"Bearer {fleet.keys[key_label]}"},
        )


async def _in_flight(fleet, chain: str, timeout: float = 12.0) -> None:  # noqa: ASYNC109
    """Block until `chain`'s newest turn has reached the box and is still generating."""
    engine = fleet.engine("box")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        entries = [e for e in engine.timeline if e["chain"] == chain and not e.get("gap")]
        if entries and entries[-1]["end"] is None:
            return
        if loop.time() > deadline:
            raise AssertionError(f"{chain!r} never got in flight on the box: {entries}")
        await asyncio.sleep(0.005)


async def _rows(fleet, wanted: int, timeout: float = 40.0) -> list[RequestLog]:  # noqa: ASYNC109
    """Every ledger row this fleet wrote, oldest first, polled through the batched writer."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        async with get_session_factory()() as s:
            rows = list((await s.exec(select(RequestLog).where(
                RequestLog.model_requested.contains(fleet.uid),  # type: ignore[arg-type]
            ))).all())
        rows = sorted(rows, key=lambda r: int(r.id or 0))
        if len(rows) >= wanted:
            return rows
        if loop.time() > deadline:
            raise AssertionError(f"only {len(rows)} of {wanted} rows appeared: {rows}")
        await asyncio.sleep(0.05)


def _generations(fleet) -> list[tuple[str, float, float]]:
    """Real generations on the box as `(chain, start, end)`.

    Probes are excluded: they carry no conversation, and a warm-up probe is not a turn anybody queued for.
    """
    return [(e["chain"], e["asked_at"], e["end"]) for e in fleet.engine("box").timeline
            if not e.get("gap") and e["chain"] and e["end"]]


def _peak_concurrency(fleet) -> int:
    """How many generations the box actually ran at the same instant, at most.

    Probed a breath after each generation starts, which is where an engine that could have batched would
    have shown it: a request admitted at t and a request admitted at t + 2.1 s never overlap.
    """
    spans = _generations(fleet)
    return max((sum(1 for _c, a, b in spans if a <= start + 0.02 <= b)
                for _chain, start, _end in spans), default=0)


def _overlaps(fleet, *chains: str) -> bool:
    """Did any two of `chains` generate at the same instant?"""
    spans = {c: [(a, b) for ch, a, b in _generations(fleet) if ch == c] for c in chains}
    named = {c: v for c, v in spans.items() if v}
    assert len(named) == len(chains), f"a chain never reached the box: {spans}"
    keys = list(named)
    for i, a_key in enumerate(keys):
        for b_key in keys[i + 1:]:
            for a0, a1 in named[a_key]:
                for b0, b1 in named[b_key]:
                    if a0 < b1 and b0 < a1:
                        return True
    return False



async def test_a_residents_own_next_turn_takes_the_second_slot() -> None:
    """Control one: a continuation owes nothing, and the box uses both slots for one conversation.

    `alice` takes the pair, and while its turn is generating it posts its own next turn. The pair is
    already this conversation's, so the acting gate answers "nothing owed" (#66's three states: asked, and
    owed nothing) and the queue has a second free slot to hand out — the continuation is generated
    *beside* the turn that made it warm. If a future change made a hold bind a conversation against
    itself, this goes red as a residency wait on a row that has no business paying one, and as the box's
    second slot going unused.
    """
    async with sim_fleet(**_rig(slots=2)) as fleet:
        # Alice earns the pair first, so the arrival under test really is a continuation of a defended
        # pair rather than a second request that met an idle box.
        assert (await _ask(fleet, "a", chain="alice", turn=1)).status_code == 200
        running = asyncio.create_task(_ask(fleet, "a", chain="alice", turn=2))
        await _in_flight(fleet, "alice")
        again = await _ask(fleet, "a", chain="alice", turn=3)
        await running
        assert again.status_code == 200

        rows = await _rows(fleet, 3)
        for row in rows:
            assert row.residency_asked_server_id == fleet.server_ids["box"], (
                "a residency-enabled box never asked the question, so its rows cannot show what the "
                "continuation was owed")
            assert row.residency_wait_ms == 0, (
                "a conversation was held behind its own warm claim "
                f"(wait={row.residency_wait_ms}, bound={row.residency_wait_bound}): the continuation "
                "exemption has stopped following the conversation")
            assert row.queue_wait_ms == 0, (
                f"a continuation queued for a slot on a box with two of them free "
                f"(queue={row.queue_wait_ms} ms) — the stand is reserving a slot nobody may take")
        assert _peak_concurrency(fleet) == 2, (
            f"the box ran {len(_generations(fleet))} generations and never two at once: this rig is "
            "no longer a two-slot box, and every other test in this file reads it as one")


async def test_a_hold_on_one_pair_leaves_the_other_pair_the_second_slot() -> None:
    """Control two: a stand reserves the pair, not the machine.

    `alice` holds pair (box, shared) with a turn in flight; `bob` arrives for that same pair and is held;
    `carol` arrives a moment later for **another** model, which is another pair, and is served immediately
    beside the resident. #446's count and #570's relations are all about a pair, and this is the rig that
    shows the residency gate cannot spend a slot on work that belongs to no contested pair.
    """
    async with sim_fleet(**_rig(slots=2)) as fleet:
        assert (await _ask(fleet, "a", chain="alice", turn=1)).status_code == 200
        resident = asyncio.create_task(_ask(fleet, "a", chain="alice", turn=2))
        await _in_flight(fleet, "alice")

        held = asyncio.create_task(_ask(fleet, "b", chain="bob", turn=1))
        await asyncio.sleep(0.2)  # let the held caller reach its hold before the control arrives
        other = await _ask(fleet, "c", chain="carol", turn=1, model="other")
        assert (await held).status_code == 200, "the held caller should still be served once the pair frees"
        await resident

        assert other.status_code == 200, await other.aread()
        rows = await _rows(fleet, 4)
        by_uid = {r.user_id: r for r in rows}
        carol = by_uid[fleet.users["carol"]]
        bob = by_uid[fleet.users["bob"]]

        assert carol.residency_wait_ms == 0, (
            "the second pair was made to wait for the first "
            f"(wait={carol.residency_wait_ms}, bound={carol.residency_wait_bound}): a hold is no longer "
            "a fact about one (machine, model) pair, and it now idles machines that have other work")
        assert carol.queue_wait_ms == 0, (
            f"the second pair queued {carol.queue_wait_ms} ms behind a hold that was never about its pair")
        assert bob.residency_wait_ms and bob.residency_wait_ms > 0, (
            "the stranger walked onto the defended pair unheld "
            f"(wait={bob.residency_wait_ms}, declined={bob.residency_declined_by}): the acting gate has "
            "stopped holding the pair it was asked about")
        assert _overlaps(fleet, "alice", "carol"), (
            "the other pair was not served beside the resident's turn, so the box's second slot went "
            "unused while a hold was owed — the claim this control exists to keep honest")


async def test_waiters_held_for_a_pair_are_taken_by_both_slots_when_it_releases() -> None:
    """The round-robin half of the ask: a hold does not cost a waiter its place, and both slots drain it.

    Two residents occupy both slots, one on each of two pairs, and three more conversations arrive for the
    pair `alice` is defending. SPEC-F2 is the ruling in play — *"waiting for a warm machine must not cost a
    High caller its rank — being held is not being queued afresh"* — and #473 implemented it by taking the
    waiter's place at the instant it arrived, before the hold is awaited. So the two that stood longest
    should be released into the machine **together** rather than one at a time: that is the difference
    between a stand that reserves a turn and one that reserves a machine, and on a one-slot box the two
    claims are indistinguishable, which is the whole reason this rig exists.

    Two claims come out of the same rows. #446's contention count is asserted where it must be non-zero —
    three conversations standing for one defended pair — rather than per row, because the count excludes
    whoever is resident at the instant of the ask and a released pair re-admits its first waiter as that
    resident. What the test deliberately does **not** re-assert is #439's two windows staying apart (a hold
    in `residency_wait_ms`, a slot wait in `queue_wait_ms`): that is
    `tests/test_design_claim_expiry.py`'s and
    `tests/test_residency_window_not_the_queue_row.py`'s rule, and this rig's release timing depends on
    which waiter meets which bound, so a copy of it here would be a flake wearing another ticket's name.
    """
    async with sim_fleet(**_rig(slots=2)) as fleet:
        for label, chain, model in (("a", "alice", "shared"), ("b", "bob", "other")):
            assert (await _ask(fleet, label, chain=chain, turn=1, model=model)).status_code == 200
        busy = [asyncio.create_task(_ask(fleet, "a", chain="alice", turn=2, model="shared")),
                asyncio.create_task(_ask(fleet, "b", chain="bob", turn=2, model="other"))]
        await _in_flight(fleet, "alice")
        await _in_flight(fleet, "bob")

        # Staggered so arrival order is the test's, not the event loop's: SPEC-F2 is about place.
        third = asyncio.create_task(_ask(fleet, "a", chain="third", turn=1))
        await asyncio.sleep(0.25)
        fourth = asyncio.create_task(_ask(fleet, "b", chain="fourth", turn=1))
        await asyncio.sleep(0.25)
        fifth = asyncio.create_task(_ask(fleet, "c", chain="fifth", turn=1))

        assert [r.status_code for r in await asyncio.gather(third, fourth, fifth)] == [200, 200, 200]
        await asyncio.gather(*busy)

        rows = await _rows(fleet, 7)
        held = [r for r in rows if (r.residency_wait_ms or 0) > 0]
        assert len(held) == 3, (
            f"{len(held)} of the three arrivals for a defended pair paid a residency wait: "
            f"{[(r.user_id, r.residency_wait_ms, r.residency_declined_by) for r in rows]}")
        for row in held:
            assert row.residency_wait_bound in {"turn", "grace", "window"}, (
                f"a held row names {row.residency_wait_bound!r}, which is not the resident's turn, its "
                "remaining think-gap, or the slice — the three things a pair can be defended by")
        # #446's count, on a rig where three conversations really are standing for one pair. Read as
        # `any`, not per-row, for a reason worth recording: the count excludes whoever is resident at the
        # instant of the ask, and a released pair re-admits its first waiter as that resident — so the
        # last ask of a waiter behind it can correctly read the line as shorter than it was. Three
        # standing waiters is the shape where the count must be non-zero, and it is the shape this rig
        # produces on every run.
        assert any((r.residency_pair_waiters or 0) >= 1 for r in held), (
            f"nobody counted the line: #446's count reads "
            f"{[r.residency_pair_waiters for r in held]} for three conversations standing for one pair")
        # Both slots take them: the two first in the line went together, not one at a time.
        assert _overlaps(fleet, "third", "fourth"), (
            "the two waiters the machine owed were served one after another, so a hold serialized them "
            "twice: once for the pair and once for a slot the box had")


async def test_a_second_pair_waits_for_the_pair_although_a_slot_is_spare() -> None:
    """What a hold costs a box with capacity: pinned, with the control beside it, and open on #896.

    Two cold conversations from two accounts arrive at an **idle** two-slot residency box. One is served;
    the other is held for a pair that had nothing else in flight but the resident's own turn, and the box's
    second slot is never used: the peak is one generation, and it stays one until the pair is released.

    The rig is then run again with residency switched off, which is the same box, the same traffic, and a
    peak of two. That is why this test asserts the pair of outcomes together — either half on its own could
    be read as a one-slot box or as ordinary queueing.

    **This is the behaviour #896 asks about, not a ruling.** It is written down so the answer changes a
    named assertion: if the maintainer rules that a spare slot may serve the arrival, the expectation here
    becomes two generations and a zero residency wait for the second row, and the change lands in the
    acting gate rather than in this file's reading of it.
    """
    async with sim_fleet(**_rig(slots=2)) as fleet:
        both = await asyncio.gather(*[_ask(fleet, k, chain=c, turn=1)
                                      for k, c in (("a", "alice"), ("b", "bob"))])
        assert [r.status_code for r in both] == [200, 200]
        rows = await _rows(fleet, 2)
        waits = sorted(int(r.residency_wait_ms or 0) for r in rows)

        assert waits[0] == 0, (
            f"neither conversation got the pair outright ({waits}): whoever arrived first should be "
            "admitted with nothing owed")
        assert waits[1] >= 1_200, (
            f"the second conversation paid only {waits[1]} ms for a pair whose turn is 1,200 ms — it was "
            "not held for the resident's generation, and this rig is measuring a poll instead")
        held_row = next(r for r in rows if (r.residency_wait_ms or 0) > 0)
        assert held_row.residency_wait_bound in {"turn", "grace", "window"}
        assert held_row.residency_pair_waiters == 0, (
            f"#446's count says {held_row.residency_pair_waiters} others stood for a pair with one "
            "resident and one caller: the exclusions have moved")
        assert held_row.queue_wait_ms == 0, (
            f"the wait was booked as queue time ({held_row.queue_wait_ms} ms) rather than residency, "
            "which is what a hold that stopped being a hold would look like on a row")
        assert _peak_concurrency(fleet) == 1, (
            f"the box ran {len(_generations(fleet))} generations, two at once, with residency on: "
            "#896's question has been answered in code without a ticket, and this is the assertion that "
            "has to be rewritten when it is answered on purpose")

    # The control: the same box, the same two arrivals, residency off. Two slots means two.
    async with sim_fleet(**_rig(slots=2, residency=False)) as fleet:
        both = await asyncio.gather(*[_ask(fleet, k, chain=c, turn=1)
                                      for k, c in (("a", "alice"), ("b", "bob"))])
        assert [r.status_code for r in both] == [200, 200]
        rows = await _rows(fleet, 2)
        assert _peak_concurrency(fleet) == 2, (
            "the rig's two slots are not both usable even with residency off, so the comparison above "
            "measured a one-slot box and this file's conclusion with it")
        for row in rows:
            assert row.residency_asked_server_id is None, (
                "a box with residency off was asked the residency question, so the control is not a "
                "control")
