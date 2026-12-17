"""Residency on a machine with **more than one execution slot** — the acting path's blind spot (#897), and
the ruling that closed it (#896, maintainer 2026-12-17, Option B).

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

**What the rig pins**, in the order the risk sits. The first test is the control that says the box really has
slots and a hold does not idle a machine that has allowed work it could be doing:

* a conversation's own next turn takes the second slot while its turn is in flight.

The other three are #896's answer and its two edges. The maintainer ruled on 2026-12-17 (**Option B**, on the
question this file raised) that **a residency claim reserves the execution slot its conversation is warm on, not
the machine's whole capacity** — *"the reservation would almost treat each slot as a separate entity, allowing
other conversations onto other slots, with a reservation per slot"*, resting on the engine premise that
*"Most engines do support 1 prefix per slot, so that's a normal condition"*. So:

* a box with slots beyond the resident's **uses** them: a stranger on the defended pair, and a request for a
  different pair, are served beside the resident instead of queueing behind its prefix (`spare-slot` on the row);
* a box with no slot beyond the resident's still holds — the ruling narrows what a stand covers, it does not
  abolish the stand, and three waiters on a saturated box are released into **both** slots together when a slot
  frees (SPEC-F2's stand, and the round-robin half of the maintainer's ask);
* and the resident's **own** slot is inside the count even while it is idle: on a one-slot box an arrival is
  still held for the pair, because the free slot is the one the resident's warm prefix is parked in. That is the
  edge that keeps #441, #632, #714, #664 and #624 intact on the one-slot machines the whole residency suite was
  written against, so it is pinned here at the request level rather than left to the planner's arithmetic.

One thing this rig cannot measure, said plainly because the ticket that produced it is about prefixes: the sim
engine keeps **one** chain warm per box (`sim_fleet._cost_s` re-prefills whenever the conversation changes),
which is the single-prefix box #896's ruling calls *"the engine's problem, we can't work miracles on weird stuff
like this"*. Every assertion below is therefore about what the **router** admitted and recorded — waits, rows,
concurrency — and none of them is about re-prefill saved, which is `tests/test_design_thrash_interleaving.py`'s
currency on an engine that models retention honestly.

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
from buncha_ai.routing.residency import (
    HOLD_BOUND_GRACE,
    HOLD_BOUND_TURN,
    HOLD_BOUND_WINDOW,
    HOLD_DECLINED_SPARE_SLOT,
    HOLD_WAIT_BOUNDS,
)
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


async def test_the_spare_slots_of_a_box_are_used_while_a_pair_is_defended() -> None:
    """#896's finding: a defended pair reserves **its** slot, and the machine's other slots work.

    `alice` holds pair (box, shared) with a turn in flight on a three-slot box. `bob` arrives for **that same
    pair** — the traffic the pre-#896 gate queued behind her prefix for the length of her turn — and `carol`
    arrives a moment later for another pair. All three are generated at once, and `bob`'s row says why: the
    machine had a slot for him besides the one the resident's prefix is parked in, so nothing was owed.

    Three slots rather than two because that is the reading the ruling gives: `max_concurrent` is the
    concurrency a residency box has for new conversations again, one prefix per slot, and a pair under defence
    spends exactly one of them. Before #896 the same traffic peaked at one generation and finished in the time
    a one-slot box takes.
    """
    async with sim_fleet(**_rig(slots=3)) as fleet:
        assert (await _ask(fleet, "a", chain="alice", turn=1)).status_code == 200
        resident = asyncio.create_task(_ask(fleet, "a", chain="alice", turn=2))
        await _in_flight(fleet, "alice")

        held = asyncio.create_task(_ask(fleet, "b", chain="bob", turn=1))
        await asyncio.sleep(0.2)  # let the stranger reach the gate before the other pair arrives
        other = await _ask(fleet, "c", chain="carol", turn=1, model="other")
        bob_response = await held
        assert bob_response.status_code == 200, await bob_response.aread()
        await resident
        assert other.status_code == 200, await other.aread()

        rows = await _rows(fleet, 4)
        by_uid = {r.user_id: r for r in rows}
        bob = by_uid[fleet.users["bob"]]
        carol = by_uid[fleet.users["carol"]]

        assert bob.residency_wait_ms == 0, (
            "a stranger was made to wait for a pair the machine had a slot to serve it beside "
            f"(wait={bob.residency_wait_ms}, bound={bob.residency_wait_bound}): #896's reservation is "
            "one slot again, and a box with room is not a box to queue behind")
        assert bob.residency_declined_by == HOLD_DECLINED_SPARE_SLOT, (
            f"the row that let this caller through names {bob.residency_declined_by!r}, so a reader "
            "cannot tell the box having room from the pair having been given up")
        assert bob.residency_pair_waiters is None, (
            "the waiter count is no part of this rule and is NULL wherever the caller never waited")
        assert bob.queue_wait_ms == 0, (
            f"the machine's spare slot was written as queue time ({bob.queue_wait_ms} ms) rather than "
            "served — the residency gate declined to hold, and the queue did not take the hold back")
        assert carol.residency_wait_ms == 0 and carol.residency_declined_by is None, (
            "a request for another pair stopped walking straight in "
            f"(wait={carol.residency_wait_ms}, declined={carol.residency_declined_by})")
        assert carol.queue_wait_ms == 0, (
            f"the second pair queued {carol.queue_wait_ms} ms for a hold that was never about its pair")
        assert _overlaps(fleet, "alice", "bob", "carol"), (
            "the three conversations were not generated side by side, so the box spent a defended pair "
            "on more of its capacity than the ruling allows")
        assert _peak_concurrency(fleet) == 3, (
            f"the box ran {len(_generations(fleet))} generations and never three at once: either this rig "
            "is not a three-slot box or a residency claim is spending slots again")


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

    Since #896 this rig is also the **negative** proof of that ruling, and it is the only one the corpus has:
    three arrivals paid a hold because the box had no slot besides the resident's, which is what keeps a rule
    written as "a spare slot serves the arrival" from quietly switching holding off. If `spare_slot` ever
    stops asking the queue, `len(held)` drops to zero here long before any residency suite notices.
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
            # The vocabulary rather than a hand-picked triple, because one of these three rows can
            # legitimately name the caller's own ceiling: a released pair re-admits its first waiter as
            # the pair's new resident, and a resident that has not completed a turn has no measured turn
            # to put in front of the next caller, so #441/#480 leave the bound as `hold-cap` rather than
            # invent one. What must never appear is a bound outside the vocabulary — `None` beside a
            # non-zero wait is a wait whose length the router did not have to name (#446).
            assert row.residency_wait_bound in HOLD_WAIT_BOUNDS, (
                f"a held row names {row.residency_wait_bound!r}, which is none of the bounds a pair can "
                "be defended by — the resident's turn, its remaining think-gap, the slice, or the "
                "caller's own ceiling when nothing measured was shorter")
        # And none of the three waited anywhere near the ceiling. This is the cross-check that matters,
        # because `hold-cap` is a legitimate bound on this rig: a released pair re-admits its first waiter
        # as the pair's new resident, and a resident with no completed turn yet has no measured turn to
        # price the next caller against, so #441/#480 name the caller's own ceiling rather than invent a
        # figure. What that name means depends on the number beside it: a 10 s wait on a rig capped at
        # 10 s is a residency clock that stopped firing, and a short one is a pair that freed. This rig
        # caps at 10 s and turns at 1.2 s, so anything past a couple of turns is the first reading.
        assert max(r.residency_wait_ms or 0 for r in held) < 5_000, (
            f"a held row waited {max(r.residency_wait_ms or 0 for r in held)} ms against a "
            f"{KNOBS['conv_residency_hold_cap_s']} s ceiling: the wait ended at the starvation floor, "
            "not at the pair, and the three rows above are measuring the ceiling")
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


async def test_a_one_slot_box_still_defends_the_pair_against_a_stranger() -> None:
    """#896's edge, and the reason the ruling left the rest of residency intact: the resident's own slot
    counts against the machine, so a box with one slot has no slot to spare.

    Two cold conversations from two accounts reach a **one-slot** residency box. One is served; the other is
    held for a pair whose only defence is the resident's own turn, because the machine's single free slot is
    the slot that prefix is parked in — the ruling's words are *"the resident keeps its slot (its prefix stays
    warm there) and the arrival occupies a different slot"*, and on this box there is no different slot. Read
    beside `tests/test_design_thrash_interleaving.py`, which prices exactly this wait, and beside the control
    below: with residency switched off the same arrival pays the same wall time as **queue** waiting, which is
    what keeps this a statement about the acting gate rather than about a busy box.

    This is the test that would have caught the arithmetic mistake this ticket was nearly shipped with. A first
    reading of *"a spare slot serves a non-resident arrival"* counted the idle box's free slot as spare, which
    would have ended every grace on every one-slot residency machine in the fleet — #570's cap, #714's owner
    gap, #664's yield and #624's expiry are all measured on such boxes, and none of them would have held.
    """
    async with sim_fleet(**_rig(slots=1)) as fleet:
        assert (await _ask(fleet, "a", chain="alice", turn=1)).status_code == 200
        resident = asyncio.create_task(_ask(fleet, "a", chain="alice", turn=2))
        await _in_flight(fleet, "alice")
        stranger = await _ask(fleet, "b", chain="bob", turn=1)
        assert stranger.status_code == 200, await stranger.aread()
        await resident

        rows = await _rows(fleet, 3)
        by_uid = {r.user_id: r for r in rows}
        alice = by_uid[fleet.users["alice"]]
        bob = by_uid[fleet.users["bob"]]
        assert (alice.residency_wait_ms or 0) == 0, (
            "the resident was charged for its own pair")
        assert (bob.residency_wait_ms or 0) >= 1_000, (
            f"a one-slot box let a stranger walk onto a defended pair after "
            f"{bob.residency_wait_ms} ms against a 1,200 ms turn: the resident's slot is being counted as "
            "spare, which is every residency grace in the fleet switched off by arithmetic")
        assert bob.residency_declined_by is None, (
            f"the row names {bob.residency_declined_by!r} beside a real hold — the arrival was held, so "
            "nothing was declined")
        assert bob.residency_wait_bound in {
            HOLD_BOUND_WINDOW, HOLD_BOUND_GRACE, HOLD_BOUND_TURN}, (
            f"a held caller on a one-slot box names {bob.residency_wait_bound!r}, which is none of the "
            "three things a pair can be defended by")
        assert bob.queue_wait_ms == 0, (
            f"the hold was booked as queue time ({bob.queue_wait_ms} ms): #439's two windows are one "
            "column again, which is what #896 was careful not to change")
        assert _peak_concurrency(fleet) == 1, (
            "a one-slot box generated two conversations at once, so this rig is not measuring a one-slot "
            "machine and the assertion above is measuring nothing")

    # The control: the same box, the same two arrivals, residency off. The wait is still there — the box only
    # has one slot — but it belongs to the queue and the acting gate is never consulted, which is the pair of
    # readings #896 must not blur.
    async with sim_fleet(**_rig(slots=1, residency=False)) as fleet:
        assert (await _ask(fleet, "a", chain="alice", turn=1)).status_code == 200
        resident = asyncio.create_task(_ask(fleet, "a", chain="alice", turn=2))
        await _in_flight(fleet, "alice")
        stranger = await _ask(fleet, "b", chain="bob", turn=1)
        assert stranger.status_code == 200, await stranger.aread()
        await resident

        rows = await _rows(fleet, 3)
        bob = next(r for r in rows if r.user_id == fleet.users["bob"])
        assert bob.residency_asked_server_id is None, (
            "a box with residency off was asked the residency question, so the control is not a control")
        assert (bob.residency_wait_ms or 0) == 0
        assert (bob.queue_wait_ms or 0) > 0, (
            "the stranger neither waited for the pair nor queued for the slot, so this rig served two "
            "conversations at once on a box that says it has one slot")
