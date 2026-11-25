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
  **Partly there, and not by rule.** Three conversations with equal, continuous demand are served
  `A B C A B C …` today (`test_conversations_with_equal_demand_are_served_one_at_a_time`, green), so the
  ruled shape is not exotic. What is missing is the **bound**, and it shows on the live fleet rather
  than in a rig: one conversation held a 1-slot machine for **98 consecutive turns while 26 others
  waited** (#472, `box-anon`). This entry's red proof is therefore the live check
  `scripts/queue_guard.py` SPEC-F1, like SPEC-H1–H3, and the reason is written out in the green test.
* **SPEC-F2** — *priority outranks the slice order.* **Contradicted, by the residency path** — measured
  here and not before. A High request that arrives while a residency hold is in play waits the hold and
  then queues *behind* the medium traffic it should outrank: 5th of 7 served, against 2nd of 7 on the
  same fleet with residency off. That is #473's "waiting costs a caller its standing" in its sharpest
  form, and the only thing in this file that is not an unbuilt feature.
* **SPEC-F3** — *the slice boundary beats the connection pin, deliberately.* **Open**: what a slice is
  made of (turns? seconds? whichever comes first?) is the half of #472 the maintainer has not answered,
  and #438/#466 mean the re-prefill a boundary causes cannot yet be priced. No test is written against
  an undecided rule; `docs/routing-spec.md` carries the entry and both blockers.
* **SPEC-F4** — *a newcomer gets no carve-out: under load it is refused.* **Contradicted, in the
  direction** (`test_a_newcomer_is_not_admitted_while_the_contenders_that_asked_first_are_refused`,
  red): of 28 queued turns 21 were refused, and the request issued *last* of all was served — because
  `queue_wait_timeout_s` evicts the waiters that have been queued longest. The queue's patience clears
  room for the newest arrival and refuses the ones that asked first.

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
    the ruling asks for and what the router does, so the entry is not "the order never appears": it is
    "nothing bounds it". Measured on the live fleet, the same absence let one conversation hold a 1-slot
    machine for **98 consecutive turns while 26 others waited** (#472, `box-anon`), which is why
    this entry's red proof is the live guard `scripts/queue_guard.py` SPEC-F1 rather than a simulated
    case. A simulated monopolist cannot reproduce it without inventing a rule the ruling does not state:
    under one queue with rank then arrival (#386 ruling 2), a request that queued *behind* twelve others
    should wait for them.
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


# --------------------------------------------------------------------------- SPEC-F2
@pytest.mark.xfail(strict=False, reason=(
    "SPEC-F2 (#472): 'priority decides'. Measured on a 1-slot residency-on machine with a medium "
    "backlog queued and one High request arriving behind it: the High request is served fifth of seven, "
    "behind four medium turns. The residency hold is awaited *before* the queue (`proxy/router.py`), so "
    "the High caller loses the standing its rank should give it and re-enters the queue by the clock. "
    "Same fleet, residency off: second of seven — the green control below says this is the hold's doing "
    "and not the queue's. #473 item 1."))
async def test_a_higher_priority_request_beats_the_machine_even_while_a_hold_is_in_play():
    """A High request is served ahead of queued medium traffic — including while a hold is in play.

    The ruling assumes the rotating conversations are equal priority ("A/B/C was assumed equal"); a
    higher-priority D wins the freed slot. Today rank wins *in the queue* and loses to the hold that
    sits in front of it.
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
    """SPEC-F2 control: the queue itself does honour rank, so the red test above is about the hold.

    Green today. Without it, the test above could be read as "the queue never orders by rank", which is
    not what is measured.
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
    "SPEC-F4 (#472): under overload a conversation that has never been served is refused or times out; "
    "it does not get in. Measured on a 1-slot machine with 28 turns queued from two conversations and "
    "`queue_wait_timeout_s = 1.0`: 21 of those 28 were refused, and the request issued **last** of all "
    "was served. The mechanism is the queue's own patience: `queue_wait_timeout_s` evicts the waiters "
    "that have been queued longest, so a deep backlog clears room for the most recent arrival and "
    "refuses the ones that asked first. That is the reverse of the ruling, and it is the argument for "
    "#342 (bound how many requests one key may have waiting) rather than for patience-based eviction."))
async def test_a_newcomer_is_not_admitted_while_the_contenders_that_asked_first_are_refused():
    """SPEC-F4 (#472): no admission carve-out for a conversation that has never been served.

    A rotation invites the question "what about a brand-new conversation, which is not in the rotation
    yet?" — 26 contenders at a one-minute slice is a 26-minute first wait, against
    `queue_wait_timeout_s = 600`. The ruling is that the newcomer does not jump: under load it is
    refused, and timeouts are preferred to caps for now. This asserts the refusal; which refusal *code*
    arrives (per-machine `queue_full` against a fleet bound) is SPEC-R1's question, not this one.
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
