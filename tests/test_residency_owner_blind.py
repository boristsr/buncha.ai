"""Residency holds are blind to who owns the machine (#587 item 4, #570's ruled half).

`router.example`'s residency is switched on at one box, `box-anon`, which belongs to one account and is
shared with everybody else (`share_scope: all`, restored on 2026-12-05). The traffic that got held there
was not the owner's: over the 24 h ending 2026-12-05 11:41 UTC the box took 2,039 turns from several
accounts, and the owner's own requests were among the rows that paid a hold behind **another account's**
warm claim on the machine they own. That is what #570 was opened to decide, and the maintainer ruled on
2026-12-05 (comment 16107) that a hold stays **owner-blind**: the box's owner waits like anybody else,
and the change ordered instead is a cap on a *different* account's claim against the owner — 20 s total,
which is not built yet and needs its own ticket.

Nothing in the suite pinned the blindness. `tests/test_residency_enforcement.py` measures the planner with
one identity asking about one pair, and `tests/test_residency_pair_waiters.py` counts waiters without ever
comparing accounts. So a refactor could quietly give the owner a free pass through the gate on their own
box — which is exactly the direction #386 ruling 2 forbids — and no test would notice. These two
witnesses are the tripwire, and they are the population #570's 20 s cap will later have to be measured
against.

SPEC-P1 is the ladder ruling this sits beside: *"Ownership lifts a request one tier and no further…
ownership is not 'owner first' and it is not a privilege on the owner's own box."* A hold is not a slot,
so the ladder does not reach it: an owner's `High` request still outranks a stranger's `Medium` for the
next turn, and is still asked to wait for the conversation that currently owns the pair. The first test
puts a high-priority key in the owner's hand for that reason.

The axis residency *does* keep is the conversation: the second test shows the same account paying nothing
when its own conversation holds the pair, and a stranger paying when it does. Two bounds on a **claim** have
since been handed these facts to read — #632's cap on how long another account's warm claim may keep the
machine's owner out, and #714's longer think-gap for the owner's own finished claim against a stranger — and
neither one moves a request in a queue or excuses an owner from waiting. So the premise this file keeps is
the narrower ruling, the one that has not moved: ownership never exempts and it never ranks. These tests are
the tripwire on that, and they are where the two rows below — the owner paying behind a stranger, a stranger
paying behind the owner — stay an asymmetry about **who is holding the pair** rather than about who is
asking.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.models import KeyPriority, RequestLog, Server
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

# Each rig waits out two resident turns (1.8 s each) plus a think-gap, so ~9 s per test.
pytestmark = pytest.mark.slow

OWNER = "boxowner"
STRANGER = "otheracct"

_ENGINE_RESID = EngineSpec(name="resid", models=("shared",), turn_ms=1800, cold_chain_ms=900)

KNOBS = {
    "conv_residency_enabled": True,
    "conv_shadow_enabled": True,
    # The floor is about the resident's chain; this file is about whose chain it is, so the size gate is
    # switched out of the way rather than tuned to keep a hold alive.
    "conv_residency_floor_chars": 0,
    # A short think-gap: the wait under test is the stranger's turn, and a long grace would only measure
    # the gap twice.
    "conv_residency_grace_s": 0.4,
    # #714 gives the machine's own owner the longer gap, and every row in this file is about whose claim is
    # held, so the ratio is kept — three times the guest's, as the shipped default is — and only the length
    # is scaled down. The shipped 30 s against this rig's 10 s hold cap would end every stranger's wait here
    # at `hold-cap` instead of at the resident's turn: a true consequence of #714, and the wrong thing for
    # these witnesses to be measuring.
    # `tests/test_residency_enforcement.py::test_the_owner_s_gap_still_pays_at_the_hold_cap` is where that
    # ceiling is pinned, and the test at the end of this file is where a longer gap is shown on a live fleet.
    "conv_residency_owner_grace_s": 1.2,
    "conv_residency_window_s": 30,
    # Above any wait this rig can produce, so no row here ends at the starvation floor.
    "conv_residency_hold_cap_s": 10.0,
    "queue_wait_timeout_s": 20.0,
    "warm_probe_timeout_s": 2.0,
}


def _rig() -> dict:
    """One residency-enabled box owned by `OWNER`, used by two accounts."""
    return {
        "engines": [_ENGINE_RESID],
        "servers": [
            ServerSpec(name="resid", engine="resid", max_concurrent=1,
                       residency_enabled=True, owner=OWNER),
        ],
        # The owner holds the *higher* entitlement: if ownership bought anything at the residency gate,
        # this is the key that would show it.
        "keys": [KeySpec(label="boss", user=OWNER, priority=KeyPriority.high),
                 KeySpec(label="guest", user=STRANGER, priority=KeyPriority.medium)],
        "settings": KNOBS,
    }


async def _ask(fleet, key_label: str, *, chain: str, turn: int) -> httpx.Response:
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


async def _assert_owner_holds_the_box(fleet) -> int:
    """The rig's premise, stated rather than assumed: the box is the boss's, and residency is on there."""
    resid = fleet.server_ids["resid"]
    async with get_session_factory()() as s:
        box = (await s.exec(select(Server).where(Server.id == resid))).one()
    assert box.owner_id == fleet.users[OWNER], (
        "the residency box is not the account the high-priority key belongs to, so this rig is not "
        "measuring the owner's own machine")
    assert box.residency_enabled, "residency is off on the box, so the acting gate is never asked"
    return resid


async def test_the_machines_own_account_is_held_by_another_accounts_warm_claim() -> None:
    """The owner pays: a stranger's conversation owns the pair, and the owner's `High` key buys nothing.

    The order: the stranger takes two turns on the box — its conversation is the resident — and its second
    turn is still generating when the owner's request arrives. SPEC-P1 has already done its work by then
    (the owner sits one rung above the stranger's `Medium` traffic), and the residency gate is asked
    anyway: the owner is made to wait for a warm prefix belonging to somebody else, on a machine they own.

    #570's ruling is that this is correct as it stands, and that the change is a *cap* on the stranger's
    claim rather than an exemption for the owner. If the cap lands, this witness changes shape: the same
    row would then read a 20 s ceiling against the owner instead of the stranger's turn. Until then a
    green run here is what keeps "owner-blind" from drifting into "owner first".
    """
    async with sim_fleet(**_rig()) as fleet:
        resid = await _assert_owner_holds_the_box(fleet)

        first = await _ask(fleet, "guest", chain="stranger", turn=1)
        assert first.status_code == 200, await first.aread()
        turn = asyncio.create_task(_ask(fleet, "guest", chain="stranger", turn=2))
        await _in_flight(fleet, "stranger")

        resp = await _ask(fleet, "boss", chain="owner", turn=1)
        await asyncio.gather(turn)

        assert resp.status_code == 200, await resp.aread()
        row = await _row_for(fleet, fleet.users[OWNER])
        assert row.server_id == resid
        assert row.key_priority is not None and row.key_priority.name == "high", (
            "the owner's request is not carrying the high entitlement, so this row does not show "
            "ownership and rank both being present at the gate")
        assert row.residency_asked_server_id == resid, (
            "the residency gate was never asked of the box the owner queued at, so the row cannot show "
            "what its wait was priced against")
        assert row.residency_wait_ms and row.residency_wait_ms > 0, (
            f"the machine's own owner was waved through a stranger's warm claim "
            f"(wait={row.residency_wait_ms}, declined_by={row.residency_declined_by}): residency is no "
            "longer owner-blind, and #570 ruled it should be")
        # The bound is the stranger's turn or its think-gap, never the caller's ceiling: a wait pinned to
        # `hold-cap` here would mean the gate could not price the claim it was defending.
        assert row.residency_wait_bound in {"turn", "window", "grace"}, (
            f"the owner's wait was bounded by {row.residency_wait_bound!r}, which is not the stranger's "
            "turn or grace")
        assert row.residency_declined_by is None, (
            f"a held request reads {row.residency_declined_by!r}, which is the column's answer to "
            "'why was this caller not held?'")
        # #446's count excludes the resident and the caller asking, so on a one-caller box it reads 0 —
        # including when that one caller is the machine's owner.
        assert row.residency_pair_waiters == 0, (
            f"the count says {row.residency_pair_waiters} others were standing for the pair, so the "
            "exclusions have moved and #570's cost reading with them")
        # #569: and the row says **whose** claim the owner's seconds were spent defending — which is the
        # whole point of these two columns. The holder here is the stranger's conversation and the box
        # belongs to the caller, so this row is exactly the population #570's ruled 20 s cap applies to:
        # a different account's warm claim against the machine's owner. If the cap lands, this pair of
        # readings is what its effect is measured against, so they are pinned rather than observed.
        assert row.residency_holder_same_account is False, (
            f"the row reports the holder relation as {row.residency_holder_same_account!r}, but the "
            "resident is `stranger` and the caller is `boss`: the holder-side ownership relation has "
            "stopped being recorded, and #570's capped population becomes unmeasurable again")
        assert row.residency_holder_owns_asked is False, (
            f"the row says the holder owns the box it was paid against "
            f"({row.residency_holder_owns_asked!r}), but `stranger` holds the pair and `boss` owns "
            "`resid`: this is the exact case the cap was ruled for, and a wrong reading here sizes it "
            "wrong")
        # #765: the third relation, and the one that made this population countable. The two holder
        # relations above are both False here — but they are also both False for a stranger waiting
        # behind *another stranger* on a third account's box, which #570 leaves alone. Only this column
        # separates the capped row from its look-alike, which is why #765 found eight hours of live holds
        # with no readable candidate rather than no candidate at all.
        assert row.residency_caller_owns_asked is True, (
            f"the row reports the caller's relation to the box it queued at as "
            f"{row.residency_caller_owns_asked!r}, but `boss` owns `resid`: without this the capped "
            "population is a guess and the cap's effect is unmeasurable")


async def test_the_account_that_holds_the_pair_is_not_held_and_a_stranger_is() -> None:
    """The control that fixes the axis: the exemption follows the conversation, not the account.

    Same box, same two accounts, one difference — the *owner's* conversation is the resident now. The
    owner's next turn is its own pair continuing, so residency answers "go" and the row records the ask
    with a zero wait (#66's three states: NULL never asked, 0 asked and owed nothing, above 0 held). A
    stranger arriving at the same instant is held for it, at the same box, on the same machine owner.

    Read beside the first test this is the whole ruling in two rows: whoever is not the resident
    conversation pays, whoever owns the machine.
    """
    async with sim_fleet(**_rig()) as fleet:
        resid = await _assert_owner_holds_the_box(fleet)

        first = await _ask(fleet, "boss", chain="owner", turn=1)
        assert first.status_code == 200, await first.aread()
        turn = asyncio.create_task(_ask(fleet, "boss", chain="owner", turn=2))
        await _in_flight(fleet, "owner")

        # Both arrive while the owner's turn is running: one continues the pair, the other interrupts it.
        guest = asyncio.create_task(_ask(fleet, "guest", chain="stranger", turn=1))
        again = asyncio.create_task(_ask(fleet, "boss", chain="owner", turn=3))

        assert (await again).status_code == 200
        owner_row = await _row_for(fleet, fleet.users[OWNER], wanted=2)
        assert owner_row.residency_asked_server_id == resid, (
            "the continuation was never asked about its own pair, so the row cannot show residency "
            "consulted and admitted it")
        assert owner_row.residency_wait_ms == 0, (
            f"the resident conversation was made to wait for itself "
            f"(wait={owner_row.residency_wait_ms}): the exemption has stopped following the conversation")
        assert owner_row.residency_declined_by is None
        assert owner_row.residency_pair_waiters is None, (
            "a continuation that never reached the contention question should leave the count unasked "
            f"rather than report {owner_row.residency_pair_waiters}")
        # #569: on the continuation, the holder is the caller's own conversation, so the relation is
        # True by construction — and the columns record it rather than leaving a reader to infer it
        # from which branch the row's other residency columns came from.
        assert owner_row.residency_holder_same_account is True, (
            f"a row continuing its own pair reports the holder relation as "
            f"{owner_row.residency_holder_same_account!r}, not True")
        assert owner_row.residency_holder_owns_asked is True, (
            f"the machine's own conversation holding its own box reports the ownership relation as "
            f"{owner_row.residency_holder_owns_asked!r}, not True: this is the case #570's cap must "
            "leave alone, and a row that cannot name it cannot show the cap leaving it alone")
        # #765: the owner's own account, on its own box. The cap needs the holder to be a *different*
        # account, so this row has one True relation and two that exclude it — the witness that the
        # caller's ownership alone is not the population either, which is the mistake #765 corrects.
        assert owner_row.residency_caller_owns_asked is True, (
            f"{owner_row.residency_caller_owns_asked!r}: the box's own account asking about its own box "
            "must read True here, or the three-relation read of the cap's population is missing an axis")

        assert (await guest).status_code == 200
        guest_row = await _row_for(fleet, fleet.users[STRANGER])
        assert guest_row.residency_wait_ms and guest_row.residency_wait_ms > 0, (
            f"the stranger walked onto the owner's warm prefix unheld "
            f"(wait={guest_row.residency_wait_ms}, declined_by={guest_row.residency_declined_by})")
        assert guest_row.residency_wait_bound in {"turn", "window", "grace"}, (
            f"the stranger's wait was bounded by {guest_row.residency_wait_bound!r}")
        # #569: the other half of the population #570's cap is drawn against. Here a stranger pays
        # behind the **machine's own** conversation, so the holder is not another account's claim on
        # somebody else's box and the cap does not reach it. Read beside the first test — where the
        # owner pays behind a stranger on the owner's own box — the two rows are the cap's whole
        # distinction, and only one of them is capped.
        assert guest_row.residency_holder_same_account is False, (
            f"a stranger continuing nobody reports the holder relation as "
            f"{guest_row.residency_holder_same_account!r}")
        assert guest_row.residency_holder_owns_asked is True, (
            f"a hold paid behind the box's own owner's conversation reports "
            f"{guest_row.residency_holder_owns_asked!r}, not True — this is the case the ruled cap "
            "must NOT apply to, and a row that reads it wrong would cap the owner's own traffic")
        # #765: the other exclusion, stated independently of the holder relation. Here both say "not
        # capped"; the population the cap *does* reach reads False/False/True across these three, and
        # its look-alike — a stranger behind a stranger on somebody else's box — reads False/False/False.
        # Before this column those two rows were indistinguishable from the ledger.
        assert guest_row.residency_caller_owns_asked is False, (
            f"a stranger's row reports its caller as owning the asked box "
            f"({guest_row.residency_caller_owns_asked!r})")
        await asyncio.gather(turn)


async def test_the_ruled_cap_ends_the_owner_s_wait_and_the_row_names_it() -> None:
    """#632 end to end: the owner's wait against a stranger's claim stops at the ruled total, and the row
    says so in all three of the columns that describe it — the bound, the ending, and whose machine it was.

    #570 ruled a **cap**, not an exemption, and sized it at 20 s from 24 h of this fleet. That figure is
    far above any wait this rig can produce, so the knob is shortened to 1 s — the mechanism under test is
    "a narrower bound fires first inside the ceiling and the row names which one", not the 20 itself, which
    the guard reads from the live ledger. The stranger's turn here is 1.8 s, so an uncapped owner would pay
    the whole turn; the capped one is released into the scheduler's queue and still gets served.

    This is the witness the two tests above cannot be: they pin the *relations* that identify the
    population, and a population nobody ever ends is not a mechanism.
    """
    rig = _rig()
    rig["settings"] = {**KNOBS, "conv_residency_borrower_cap_s": 1}
    async with sim_fleet(**rig) as fleet:
        resid = await _assert_owner_holds_the_box(fleet)

        first = await _ask(fleet, "guest", chain="stranger", turn=1)
        assert first.status_code == 200, await first.aread()
        turn = asyncio.create_task(_ask(fleet, "guest", chain="stranger", turn=2))
        await _in_flight(fleet, "stranger")

        resp = await _ask(fleet, "boss", chain="owner", turn=1)
        await asyncio.gather(turn)
        assert resp.status_code == 200, await resp.aread()

        row = await _row_for(fleet, fleet.users[OWNER])
        assert row.residency_asked_server_id == resid
        # Cut short of the stranger's turn (1.8 s), and the hold figure is the time actually spent, not the
        # bound the caller was offered — so a wait here above the 1 s cap plus one poll slice would mean
        # the deadline was read but not enforced.
        assert row.residency_wait_ms is not None and row.residency_wait_ms > 0
        assert row.residency_wait_ms < 1_500, (
            f"the owner paid {row.residency_wait_ms} ms against a 1,000 ms borrower cap: the bound is "
            "recorded but the hold still runs its length, which is #570's complaint in one number")
        # Both columns: which bound was in front of the wait, and that this caller's claim on the machine
        # expired rather than the pair coming round. `residency_declined_by` stays the answer to "why was
        # this arrival not held", and #473 item 2 already made an ending writable — this is the second.
        assert row.residency_wait_bound == "borrower-cap", (
            f"the wait was bounded by {row.residency_wait_bound!r}, not the ruled borrower total")
        assert row.residency_declined_by == "borrower-cap-spent", (
            f"a wait ended at the borrower cap reads {row.residency_declined_by!r}: without the verdict a "
            "reader cannot tell this from a hold the pair released on its own, which is the whole reason "
            "#446 could not be answered from the wait figure")
        assert row.residency_holder_same_account is False
        assert row.residency_holder_owns_asked is False
        # #765: all three relations on the one row the cap actually ended — the record that lets a
        # window count how often the cap was in play, not only how often it fired.
        assert row.residency_caller_owns_asked is True


async def test_a_stranger_waits_the_machines_owner_s_think_gap_and_not_its_own() -> None:
    """#714 end to end: the gap that holds a stranger off the owner's box is the **owner's** gap.

    The witnesses above read the relations; the enforcement file's cases ask the planner directly. What
    neither has shown is the acting path carrying the two accounts into that decision on a live fleet, which
    is the difference between a rule that exists and a rule a request feels: `asked_owner_id` reaches the
    planner from the candidate's `owner_id` (#765 added it for #632's cap) and the holder's account only
    from what `note_dispatch` recorded at the moment the pair was taken.

    The rig therefore separates the two gaps by time rather than by a column. The owner's conversation
    answers twice and goes quiet; the stranger arrives 0.6 s later, which is **past the guest's 0.4 s** and
    well inside the owner's 2.5 s. Before #714 that arrival walked: the claim had spent its gap, the row
    read `grace-elapsed`, and the owner's prefix was rebuilt for a stranger's convenience — the exact
    twenty-seconds-late knock the ruling names. It is now held, for longer than any gap a guest is given,
    and the bound it names is `grace`.

    The margins are the test. The guest's gap is 0.4 s and the wait asserted below is at least twice that, so
    no timing jitter can turn this green by arriving early; and the owner's gap is 2.5 s against a 10 s hold
    cap, so the answer is a measured think-gap and not the starvation floor standing in for one (which is
    #714's accepted cost taken to its ceiling, and is pinned on its own in
    `tests/test_residency_enforcement.py::test_the_owner_s_gap_still_pays_at_the_hold_cap`).
    """
    rig = _rig()
    rig["settings"] = {**KNOBS, "conv_residency_owner_grace_s": 2.5}
    async with sim_fleet(**rig) as fleet:
        resid = await _assert_owner_holds_the_box(fleet)

        for turn in (1, 2):
            resp = await _ask(fleet, "boss", chain="owner", turn=turn)
            assert resp.status_code == 200, await resp.aread()

        # The owner has answered and stopped. The guest arrives inside the owner's gap and outside its own.
        await asyncio.sleep(0.6)
        guest = await _ask(fleet, "guest", chain="stranger", turn=1)
        assert guest.status_code == 200, await guest.aread()

        row = await _row_for(fleet, fleet.users[STRANGER])
        assert row.residency_asked_server_id == resid, (
            "the stranger's request was never asked about the box it was held off, so its wait cannot be "
            "attributed to this rule")
        assert row.residency_declined_by is None, (
            f"the stranger was waved onto the pair ({row.residency_declined_by!r}) after the guest's own "
            "0.4 s gap had run out: the acting path is not reading the machine owner's longer gap")
        assert row.residency_wait_ms and row.residency_wait_ms >= 900, (
            f"the stranger waited {row.residency_wait_ms} ms, which the guest's 400 ms gap alone explains "
            "— #714's 2.5 s owner gap is not what held this arrival")
        assert row.residency_wait_bound == "grace", (
            f"the wait was bounded by {row.residency_wait_bound!r}, not the owner's remaining think-gap")
        # And the row still identifies itself as the population: the owner's claim, a stranger's arrival.
        assert row.residency_holder_same_account is False
        assert row.residency_holder_owns_asked is True
        assert row.residency_caller_owns_asked is False
