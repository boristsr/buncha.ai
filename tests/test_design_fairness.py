"""**SPEC-F1**–**SPEC-F4** — fairness between conversations that want the same warm machine.

Design tests (#472). The ruling is the maintainer's, from the conversation of 2026-11-25, quoted on
#472:

    "I would want conversations to be served in order if there's multiple conversations being held for a
    warm conversation slot, so we're not just bouncing between conversation A and conversation B. We
    need to ensure that conversation C gets a turn — so what I would like to see is conversation A gets a
    time slice, then conversation B, then conversation C, then it would go back to conversation A."

and the two things that bound it, from the same conversation:

    "Priority decides … [my A/B/C example] was assumed that those were all equal priority, so if
    conversation D came in at a higher priority, it would win."

    "26 conversations seems like a weird edge case where essentially that server is now overloaded, so I
    would expect new conversations to either be refused or timed out. I would lean towards time out at
    the moment. We can implement caps later."

Four entries, and what the corpus says about each in today's code:

* **SPEC-F1** — *a machine's warm slot is shared in bounded slices, one conversation at a time.*
  **The bound is built (#480), on the enforcement path only, and #664 ruled what it is bound by.** Three
  conversations with equal, continuous demand are served `A B C A B C …` today (`test_conversations_with_equal_demand_are_served_one_at_a_time`,
  green), so the ruled shape is not exotic, and a run now ends at `conv_residency_window_s` of unbroken
  ownership **and** `conv_residency_slice_floor_replies` replies — both, not either. Measured on that rig:
  a waiting conversation entered the served order at position **7** having paid **311 ms** with a 0.4 s
  window, and at position **27** having paid **2,005 ms** with the window widened to 2.0 s on the same fast
  traffic — far past the 8 replies #480's retired `conv_residency_slice_replies` used to stop a run at,
  because a conversation that fits many replies inside its window keeps them
  (`test_a_conversation_keeps_its_window_and_gives_up_the_machine_at_its_clock`). What stays open is
  that enforcement is off by default, so the live check `scripts/queue_guard.py` SPEC-F1 — like SPEC-H1–H3
  — still counts **96 runs past a slice boundary** in 24 h (24 h to 2026-11-26 07:31 UTC) on machines bounding nothing,
  including one conversation holding a 1-slot machine for **112 consecutive replies**, 1,230 s of engine
  time inside a 1,412 s run, on a pair shared by 67 conversations (#472, `box-anon`). That read
  predates #664, whose answer to a monopolist of short replies is the window itself rather than a turn cap.
* **SPEC-F2** — *priority outranks the slice order.* **Implemented, since #473 item 1 (2026-11-27).**
  It used to be contradicted by the residency path, measured here and not before: a High request that
  arrived while a residency hold was in play waited the hold and then queued *behind* the medium traffic
  it should outrank — 5th of 7, against 2nd of 7 on the same fleet with residency off. The fix is that a
  held caller now takes its place in the queue **before** it pays the hold (`ResidencyStand`), and
  `ServerScheduler._stand_head` will not hand that machine's next slot to lower-ranked traffic while the
  best-ranked candidate for it is mid-hold. Both rigs now agree at **second of seven**.
* **SPEC-F3** — *the slice boundary beats the connection pin, deliberately.* **The units are ruled**
  (#480, 2026-11-26, restated by #664, 2026-12-11): `conv_residency_window_s` of ownership **and**
  `conv_residency_slice_floor_replies` replies, both before either may end a run — so a boundary is
  something a test can be written against, and
  `test_a_conversation_keeps_its_window_and_gives_up_the_machine_at_its_clock` is that test. What the
  entry still cannot conclude is *what a floor costs on a given machine*: `scripts/queue_guard.py` SPEC-F3
  reads each pair's own reply distribution against the floor and found the clock binding first on
  4 of 11 pairs, one pair where the floor costs a waiter more than the clock would have (336 s), and
  6 pairs whose runs never even reached the floor. The blocker named there is unchanged: `conv_residency_enforce_ratio` is 0.0 live and #438's
  shadow charges a hold three turns while crediting one re-prefill, so the reply cost a boundary buys
  down is still not priced.
* **SPEC-F4** — *a newcomer gets no carve-out: under load it is refused.* **Contradicted, in the
  direction** (`test_a_newcomer_is_not_admitted_while_the_contenders_that_asked_first_are_refused`,
  red): under load a conversation that has never been served is still admitted, while requests that
  asked earlier are refused. The refusal that opens the door is #342's per-key waiting bound acting at
  admission, not an eviction — see the correction in #505, which first measured this and which this entry
  previously got backwards. What remains open is #472's policy question (should the newcomer be refused
  at admission once the fleet is overloaded?), not a jump-the-queue mechanism.

Request level, as in `tests/test_design_thrash.py`: conversation identity, pins and residency holds all
live on the request path, so the router and the engines are real. Conversations are sent as a client
sends them — the whole exchange, growing each turn (`SimFleet.chat(history=True)`) — because
`routing/conversation.py` identifies a continuation by the prefix a body *reproduces*, and a test that
sends one new message per turn measures eighteen unrelated conversations instead of three conversations
holding eight turns.

`tests/sim_fleet.py` scales every wall-clock constant by the same factor as the turn length: the slice
below is 0.30 s where the shipped residency window is 60 s, because the assertion is about the shape of
the schedule, and `tests/test_docs_currency.py` is what pins the shipped numbers.
"""
from __future__ import annotations

import asyncio

import pytest

from sim_fleet import EngineSpec, KeyPriority, KeySpec, ServerSpec, sim_fleet

pytestmark = pytest.mark.slow

# One warm turn is 60 ms, and a conversation that has to be re-prefilled pays `cold_chain_ms` on top.
# That is what makes a slice boundary something the fleet pays for rather than gets for free, and it is
# the cost the maintainer's own arithmetic is about: pay a prefill once per slice instead of once per
# message ("1/10th or 1/100th of the time").
TURN_MS = 60
COLD_PREFILL_MS = 240
SLICE_S = 0.30

# A slice can only ever be honoured *between* turns: a message is never preempted (shipped rule, and
# #446's measurement of why), so the shortest enforceable slice is one turn. That fact is what #472's
# open question is about, and `SLICE_S` scaled by the same factor as `TURN_MS` keeps the test rig about
# the shape of the schedule rather than the wall clock.

KNOBS = {
    "conv_residency_enabled": True,
    # The floor exists because a re-prefill below it is cheap. These turns are not measuring that; they
    # are measuring who gets the machine, so the floor is taken out of the way rather than gamed.
    "conv_residency_floor_chars": 0,
    "conv_residency_grace_s": 0.05,
    "conv_residency_window_s": SLICE_S,
    "conv_residency_hold_cap_s": SLICE_S,
    "queue_wait_timeout_s": 10.0,
    "warm_probe_timeout_s": 2.0,
}


def _fleet(*, residency: bool = True, keys: tuple[KeySpec, ...] | None = None, **settings) -> dict:
    """One 1-slot machine serving one model: the shape #472 was opened about."""
    return {
        "engines": [EngineSpec(name="warmbox", models=("m1",), turn_ms=TURN_MS,
                               cold_chain_ms=COLD_PREFILL_MS)],
        "servers": [ServerSpec(name="warmbox", engine="warmbox", max_concurrent=1,
                               residency_enabled=residency)],
        "keys": list(keys or (KeySpec(label="caller"),)),
        "settings": {**KNOBS, **settings},
    }


def _sequence(rows) -> tuple[list[str], dict[str, str]]:
    """The served conversation sequence, labelled in order of first service.

    Sorted by service start, not by the completion stamp `ts` (#155): sorting on `ts` orders by who
    finished first, which is not the order admission decided.
    """
    turns = sorted((r for r in rows if r.status < 400 and r.conversation_id),
                   key=lambda r: r.ts.timestamp() - (r.latency_ms or 0) / 1000.0)
    index: dict[str, str] = {}
    out: list[str] = []
    for r in turns:
        conv = str(r.conversation_id)
        if conv not in index:
            index[conv] = chr(ord("A") + len(index) % 26)
        out.append(index[conv])
    return out, index


async def _work(fleet, chain: str, turns: int) -> list[int]:
    """One conversation working its own turns sequentially, like a real one: turn N+1 waits for N.

    Sequential per conversation is what makes the demand *continuous*, which is the condition the
    ruling is written for ("multiple conversations being held for a warm conversation slot").
    """
    codes: list[int] = []
    for n in range(1, turns + 1):
        codes.append((await fleet.chat("caller", "m1", chain=chain, turn=n,
                                       history=True)).status_code)
    return codes


# --------------------------------------------------------------------------- SPEC-F1
async def test_conversations_with_equal_demand_are_served_one_at_a_time():
    """SPEC-F1 coverage half: the ruled rotation is not exotic — it happens today on equal demand.

    Three conversations each hold a continuous stream on one residency-on slot. `A B C A B C …` is what
    the ruling asks for and what the router does, so the entry is not "the order never appears". The
    **bound** is the other half, and #480 built it on the enforcement path — see
    `test_a_conversation_gives_up_the_machine_at_its_replies_rather_than_its_clock` below, which measures
    it. This test stays the control for the order alone: enforcement off, or a slice wide enough not to
    bite, must still produce the rotation rather than a bounce. Measured on the live fleet, the absence
    of any bound let one conversation hold a 1-slot machine for **112 consecutive replies** on a pair
    shared by 67 conversations (#472, `box-anon`), which is why the entry's red proof remains
    the live check
    `scripts/queue_guard.py` SPEC-F1: a simulated monopolist cannot reproduce it without inventing a rule
    the ruling does not state, because under one queue with rank then arrival (#386 ruling 2) a request
    that queued *behind* twelve others should wait for them.
    """
    async with sim_fleet(**_fleet()) as fleet:
        results = await asyncio.gather(_work(fleet, "a", 9), _work(fleet, "b", 6),
                                       _work(fleet, "c", 3))
        seq, _ = _sequence(await fleet.wait_rows(18))
        first_repeat = next((i for i in range(1, len(seq)) if seq[i] == seq[i - 1]), len(seq))
        # A run is legitimate only once the others have run out of demand: that is the whole rule.
        assert all(x == seq[first_repeat - 1] for x in seq[first_repeat:]), (
            f"SPEC-F1: served {seq}; a conversation ran on while {sorted(set(seq[first_repeat:]))} "
            f"still had turns to be served. The ruled order is one conversation's slice, then the "
            f"next: A, B, C, then back to A (#472)."
        )
        assert all(code == 200 for codes in results for code in codes), (
            f"SPEC-F1: rotation must not become refusals; statuses {results}"
        )


async def _hold_a_run(*, window_s: float, turns: int = 60) -> tuple[int, int, list[str]]:
    """One conversation chaining `turns` on a 1-slot residency box, a second arriving after ~2 of them.

    Returns what the second conversation's own row says — the residency wait it paid and its position
    in the served order — against a fleet whose ownership window is `window_s`. At 60 ms a turn the wide
    leg's 2.0 s is ~33 turns, so a run of short replies is what the leg is built out of: the two legs
    differ in the clock and in nothing else, which since #664 is the only way this rig can make a run
    last longer. `conv_residency_slice_floor_replies` is 1 in both legs, so the floor is not what they
    disagree about either; `test_residency_enforcement.py` is where the floor itself is checked.
    """
    knobs = {"conv_residency_window_s": window_s,
             # The floor is met by the second turn so this rig measures the *bound* and not the
             # minimum; `test_residency_enforcement.py` is where the floor itself is checked.
             "conv_residency_slice_floor_replies": 1, "conv_residency_hold_cap_s": 3.0}
    async with sim_fleet(**_fleet(**knobs)) as fleet:
        owner = asyncio.create_task(_work(fleet, "a", turns))
        await asyncio.sleep(2 * TURN_MS / 1000.0)  # A has taken the pair and answered twice
        late = await fleet.chat("caller", "m1", chain="b", turn=1, history=True)
        codes = await owner
        rows = await fleet.wait_rows(turns + 1)
        seq, index = _sequence(rows)
        assert late.status_code == 200, f"the waiting conversation was refused: {late.status_code}"
        assert all(c == 200 for c in codes), f"a slice must not become refusals; statuses {codes}"
        b_row = next(r for r in rows
                     if r.conversation_id and index.get(str(r.conversation_id)) == "B")
        return int(b_row.residency_wait_ms or 0), seq.index("B"), seq


# The turn counts #480's retired reply cap would have ended these runs at, in each leg's own units. The
# wide leg deliberately serves far more replies than that before its clock fires: this is the leg that
# says a fast conversation keeps the window it was given.
_REPLY_CAP_WAS = 8


async def test_a_conversation_keeps_its_window_and_gives_up_the_machine_at_its_clock():
    """SPEC-F1's bound, and SPEC-F3's units, as #664 ruled them: *the window, and only the window*.

    #480 bounded a run at "8 replies or 60 seconds, whichever comes first", on the reading that a
    **fast** conversation must not spend the whole window on turns. The maintainer reversed that half on
    #664: *"no, regardless of waiters, a residency should end when 60 seconds AND 3 replies have been
    met ... if you can get 20 replies in 60 seconds, good for you. You still got the 60 seconds. The
    point is to limit prefilling, while not starving other agents."* A run of short replies is therefore
    not a defect to cut short — the window is what limits the engine time one conversation may claim,
    whatever number of turns that is, and this is the request-level witness that it is the only limit.

    Two legs, same rig, one difference: `conv_residency_window_s` 0.4 s against 2.0 s, on a box whose
    turns take 60 ms. Narrow, the waiting conversation is handed the machine after a few replies; wide,
    the same conversation waits the window and enters the served order long **past** the 8 replies the
    retired cap would have stopped the run at. The first assertion is that the clock is what released it
    (the wait tracks the window), the second is that no reply count cut the wide run short at 8.
    """
    narrow, narrow_pos, seq_narrow = await _hold_a_run(window_s=0.4)
    wide, wide_pos, seq_wide = await _hold_a_run(window_s=2.0)

    assert narrow < 1_000, (
        f"SPEC-F1: with a 0.4 s window the waiting conversation still paid {narrow} ms of residency "
        f"hold — the clock did not end the run, so nothing else did either. Served {seq_narrow}."
    )
    assert wide > 1_500, (
        f"SPEC-F1: with a 2.0 s window the same rig released the waiter after only {wide} ms, which "
        f"means something other than the window ended the run — a reply cap is the only candidate, and "
        f"#664 retired it. Served {seq_wide}."
    )
    assert wide_pos > _REPLY_CAP_WAS, (
        f"SPEC-F1: the run yielded after {wide_pos} turns of a 2.0 s window, at or under the 8 replies "
        f"#480's `conv_residency_slice_replies` used to stop a fast run at. A conversation that fits "
        f"many replies inside its window keeps them: *"
        f"if you can get 20 replies in 60 seconds, good for you.* Served {seq_wide}."
    )
    assert narrow_pos < wide_pos, (
        f"SPEC-F1: the wider window moved the waiting conversation from position {narrow_pos} to "
        f"{wide_pos} in the served order; the window is the bound, so widening it has to hand the "
        f"machine over later, not sooner."
    )


# --------------------------------------------------------------------------- SPEC-F2
async def test_a_higher_priority_request_beats_the_machine_even_while_a_hold_is_in_play():
    """A High request is served ahead of queued medium traffic — including while a hold is in play.

    The ruling assumes the rotating conversations are equal priority ("A/B/C was assumed equal"); a
    higher-priority D wins the freed slot. #473 item 1 made this green: the caller now takes its place in
    the queue **before** it pays the hold (`ResidencyStand`), and `ServerScheduler._stand_head` refuses to
    hand a freed slot to lower-ranked traffic while the best-ranked candidate for it is mid-hold on that
    machine. Before it, rank won *in* the queue and lost to the hold sitting in front of it — fifth of
    seven on this rig (#472's measurement).
    """
    keys = (KeySpec(label="caller"), KeySpec(label="boss", priority=KeyPriority.high))
    async with sim_fleet(**_fleet(keys=keys)) as fleet:
        backlog = await fleet.burst("caller", "m1", chain="a", turns=6, history=True)
        await asyncio.sleep(0.05)
        high = await fleet.chat("boss", "m1", chain="boss", turn=1, history=True)
        codes = [r.status_code for r in await asyncio.gather(*backlog)]
        rows = await fleet.wait_rows(7)
        seq, index = _sequence(rows)
        boss = next((str(r.conversation_id) for r in rows
                     if str(getattr(r.key_priority, "value", r.key_priority)) == "high"), "")
        assert high.status_code == 200, f"SPEC-F2: the High request answered {high.status_code}"
        position = (seq.index(index[boss]) + 1) if boss in index else len(seq) + 1
        assert position == 2, (
            f"SPEC-F2: the High request was served {position} of {len(seq)} ({seq}, medium statuses "
            f"{codes}). 'Priority decides' means second — behind only the turn already in flight. "
            f"The ruled ladder is Owner High > Owner Medium > Other High > Other Medium > Owner Low > "
            f"Other Low (#386 ruling 2), and rank outranks any per-machine turn order (#472)."
        )


async def test_rank_orders_the_queue_when_no_hold_is_in_play():
    """SPEC-F2 control: the queue itself does honour rank, so the test above is about the hold.

    Green on both rigs now. It stays because it names the half that was never broken: without it, a
    red on the rig above could be read as "the queue never orders by rank", which is not what is
    measured — the loss used to happen before the queue, in the hold sitting in front of it (#473).
    """
    keys = (KeySpec(label="caller"), KeySpec(label="boss", priority=KeyPriority.high))
    async with sim_fleet(**_fleet(residency=False, keys=keys)) as fleet:
        backlog = await fleet.burst("caller", "m1", chain="a", turns=6, history=True)
        await asyncio.sleep(0.05)
        high = await fleet.chat("boss", "m1", chain="boss", turn=1, history=True)
        await asyncio.gather(*backlog)
        rows = await fleet.wait_rows(7)
        seq, index = _sequence(rows)
        boss = next((str(r.conversation_id) for r in rows
                     if str(getattr(r.key_priority, "value", r.key_priority)) == "high"), "")
        assert high.status_code == 200
        assert boss in index, f"no High-key row in the ledger; sequence {seq}"
        position = seq.index(index[boss]) + 1
        assert position == 2, (
            f"SPEC-F2 control: with residency off the High request was served {position} of {len(seq)} "
            f"({seq}) — the queue's own order is rank-first, so the red test above is about what "
            f"happens before the queue."
        )


# --------------------------------------------------------------------------- SPEC-F4
@pytest.mark.xfail(strict=False, reason=(
    "SPEC-F4 (#472): the half this test asks is still open. What was built on 2026-11-29 (#513) is the "
    "other half of the same id: at `queue_global_depth` a higher-ranked arrival now takes the place of "
    "the lowest-ranked waiter in its line, who goes back to the tail rather than being refused, so "
    "admission is no longer rank-blind. This test asserts something else — that a conversation which has "
    "never been served should be refused outright once the fleet is overloaded, rather than contending "
    "inside the shipped bounds — and that is #472's policy question, whose cap half SPEC-F4 itself "
    "defers to 'a later decision'. What it previously blamed was also wrong: `queue_wait_timeout_s` does "
    "not evict the longest-queued waiters to clear room for the newest arrival. #505 measured that the "
    "refusals here are #342's per-key waiting bound at admission (`error_class: queue_full`, "
    "`queue_wait_ms = 0`), and that with arrivals genuinely ordered the newcomer waits its turn behind "
    "every request that asked earlier."))
async def test_a_newcomer_is_not_admitted_while_the_contenders_that_asked_first_are_refused():
    """SPEC-F4 (#472): no admission carve-out for a conversation that has never been served.

    A rotation invites the question "what about a brand-new conversation, which is not in the rotation
    yet?" — 26 contenders at a one-minute slice is a 26-minute first wait, against
    `queue_wait_timeout_s = 600`. What is ruled is that the newcomer does not jump the line and gets no
    reservation; what is still being decided is whether it should also be refused at the door once the
    fleet is overloaded. Since #513 the line itself answers rank at its bound, which makes this
    question narrower, not answered: an arrival that outranks nobody here still waits or is refused by
    the bounds, exactly as this test's contenders were. Which refusal *code* arrives (per-key
    `queue_full` at admission, against a fleet-bound one) is SPEC-R1's question, not this one.
    """
    async with sim_fleet(**_fleet(queue_wait_timeout_s=1.0)) as fleet:
        backlog = await fleet.burst("caller", "m1", chain="a", turns=14, history=True)
        second = await fleet.burst("caller", "m1", chain="b", turns=14, history=True)
        late = await fleet.chat("caller", "m1", chain="latecomer", turn=1, history=True)
        codes = [r.status_code for r in await asyncio.gather(*backlog, *second)]
        refused = sum(1 for c in codes if c >= 400)
        assert late.status_code >= 400, (
            f"SPEC-F4: a newcomer was admitted (HTTP {late.status_code}) to a pair that had already "
            f"refused {refused} of {len(codes)} contenders' turns, all of which asked before it. "
            f"Ruled: under overload a new conversation is refused or times out, not admitted ahead "
            f"of the ones already waiting (#472)."
        )
