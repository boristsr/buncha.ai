"""#723's matrix: interleaved agents on one box, and what the two thrash rulings owe them.

The maintainer named this matrix in the 2026-12-11 feedback dump (verbatim, from #723):

> test cases for thrash prevention:
> 2 interleaved agents from server owner
> 2 interleaved agents (server owner + other)
> 4 interleaved agents (mix)
>
> Expectations: server owner gets priority
> PRefill delays happen less frequently (once per period)

Two expectations, and they belong to **two different mechanisms**, which is the first thing this file
had to settle. "Owner gets priority" is SPEC-P1's ladder — the order the queue hands out a freed slot —
and it is the only place ownership enters dispatch (#494). "Prefill delays once per period" is SPEC-H1's
run rule: a conversation keeps its prefix on the box that holds it until its run of service ends, and the
run ends at `conv_residency_window_s` **and** `conv_residency_slice_floor_replies` replies (#664). They
cannot both be asserted on one box, because #570 ruled that a residency hold is **owner-blind** — the
box's owner waits behind another account's warm claim exactly like a stranger does
(`tests/test_residency_owner_blind.py`) — so a rig with residency on is measuring the queue's owner rung
*second*, behind a gate ownership does not reach. So the matrix runs each shape twice: with residency on
it asserts the prefill bound, with residency off it asserts the ladder.

What it measured on the run that shipped it (6 passed, 75 s): the 4-agent interleave costs **7 re-prefills
on 32 turns** with residency on and **29** with it off — 85% of that box's time spent prefilling, the
maintainer's "90% of the time is spent prefill thrashing"; and the owner's traffic waited 400-520 ms in a
queue on average against 1,290-1,460 ms for the three stranger accounts, with 7 awards on the ledger the
shadow booked as decided by the owner rung. `docs/routing-spec.md` SPEC-H1's rig line is this file.

Keys are the same tier throughout. `medium` for every account means the only thing that can distinguish
one account's request from another's is the ladder's owner rung, which is what "server owner gets
priority" is actually about; a `high` key in the owner's hand would prove nothing, because the tier
already outranks.

The engine is a one-resident-prefix box (`cold_chain_ms` above zero): it charges itself a re-prefill
whenever the conversation it is holding changes, which is the delay the maintainer expects to be
rationed. `FakeEngine.reprefill_count()` counts them, so the bound is read off the box rather than
inferred from waits.
"""
from __future__ import annotations

import asyncio
import statistics

import pytest
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.models import KeyPriority, Server
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

# Every rig is a live router with a box that answers in 60 ms and charges 400 ms to change its prefix.
pytestmark = pytest.mark.slow

OWNER = "matrix-owner"
OTHER_A = "matrix-a"
OTHER_B = "matrix-b"

BOX = "onebox"
MODEL = "shared"

TURNS_PER_AGENT = 8

# The box: one model, one resident prefix, and a prefix swap that costs six times a turn. That ratio is
# what makes "once per period" worth testing — at one re-prefill per turn this box spends most of its
# time prefilling, which is the shape #439 opened residency for.
_ENGINE = EngineSpec(name=BOX, models=(MODEL,), turn_ms=60, cold_chain_ms=400)

# The residency slice, scaled to this rig's clock. The shipped pair is 60 s and 3 replies; a turn here
# costs 60 ms of generation plus a 400 ms re-prefill after a handover, so the same ratio puts the window
# at about six replies. The floor stays at 2 so that a run reaching its floor is visible without the
# window being long enough to hide it, and the grace is longer than the drain time of the other
# accounts' queued turns: an agent posts its next turn the instant the last one completes (#446 measured
# 88 of 88 gaps under 2 s), and a grace shorter than that spends every claim before its owner comes back.
# The first cut of this rig ran 0.3 s of grace and 0.6 s of window and measured 29 re-prefills on 32
# turns — every handover paid its delay, which is the thrash this mechanism exists to stop.
FLOOR_REPLIES = 2
RESIDENCY_KNOBS = {
    "conv_residency_enabled": True,
    "conv_shadow_enabled": True,
    "backlog_shadow_enabled": True,
    "conv_residency_floor_chars": 0,
    "conv_residency_grace_s": 1.0,
    "conv_residency_window_s": 3.0,
    "conv_residency_slice_floor_replies": FLOOR_REPLIES,
    # Three runs of service: a conversation arriving just after another took the pair may wait out every
    # other conversation's run before its own turn, and #439's cap is what keeps that a bounded wait.
    "conv_residency_hold_cap_s": 10.0,
    "queue_wait_timeout_s": 30.0,
    "warm_probe_timeout_s": 2.0,
}
# The same box with residency out of the way: the only thing ordering the queue is the ladder.
LADDER_KNOBS = {
    "conv_residency_enabled": False,
    "backlog_shadow_enabled": True,
    "queue_wait_timeout_s": 30.0,
    "warm_probe_timeout_s": 2.0,
}


def _rig(*, residency: bool, agents: tuple[str, ...]) -> dict:
    """One one-slot box owned by `OWNER`, with one key per account in `agents`.

    `agents` are account names; the box is shared with everyone (`share_scope: all`), which is the shape
    the matrix describes — several accounts hammering one somebody else's machine.
    """
    keys = [KeySpec(label=f"key-{a}", user=a, priority=KeyPriority.medium) for a in agents]
    return {
        "engines": [_ENGINE],
        "servers": [ServerSpec(name=BOX, engine=BOX, max_concurrent=1, single_model_mode=True,
                               residency_enabled=residency, owner=OWNER)],
        "keys": keys,
        "settings": dict(RESIDENCY_KNOBS if residency else LADDER_KNOBS),
    }


async def _interleave(fleet, agents: tuple[str, ...], *, turns: int = TURNS_PER_AGENT,
                      conversations: int = 1):
    """Every agent works its conversations, each sequentially as an agent does: turn N+1 waits for N.

    Returns the HTTP codes per agent plus this fleet's rows. Sequential-per-conversation is the point: a
    burst of one conversation is a throughput test, and interleaving is what makes the box change its
    prefix. `conversations` is how many pairs an account keeps in flight — 1 for the thrash shapes, and
    2 for the ladder shapes, where a single pair per account leaves the machine with nothing to choose
    between (see `test_a_contended_box_hands_the_freed_slot_to_its_owner`).
    """
    async def _work(account: str, conv: int) -> list[int]:
        codes = []
        for n in range(1, turns + 1):
            resp = await fleet.chat(f"key-{account}", MODEL, chain=f"{account}-conv-{conv}", turn=n,
                                    history=True)
            codes.append(resp.status_code)
        return codes

    tasks = [_work(a, c) for a in agents for c in range(conversations)]
    codes = await asyncio.gather(*tasks)
    per_agent: dict[str, list[int]] = {a: [] for a in agents}
    for (a, _c), got in zip(((a, c) for a in agents for c in range(conversations)), codes, strict=True):
        per_agent[a] += got
    rows = await fleet.wait_rows(turns * len(agents) * conversations)
    return per_agent, rows


async def _assert_the_box_is_the_owner_s(fleet) -> Server:
    """State the premise rather than assume it: this box belongs to `OWNER` and is shared."""
    async with get_session_factory()() as s:
        box = (await s.exec(select(Server).where(Server.id == fleet.server_ids[BOX]))).one()
    assert box.owner_id == fleet.users[OWNER], "the box is not the account the owner key belongs to"
    return box


def _prefill_report(engine, turns_total: int) -> dict:
    """How often this box paid its prefill delay, in the units the expectation is stated in."""
    reprefills = engine.reprefill_count()
    return {"turns": turns_total, "reprefills": reprefills,
            "turns_per_reprefill": (turns_total / reprefills) if reprefills else float("inf"),
            "engine_time_s": round(sum(e["cost_s"] for e in engine.timeline), 2),
            "prefill_time_s": round(reprefills * _ENGINE.cold_chain_ms / 1000.0, 2)}


def _assert_once_a_period(report: dict, *, agents: int) -> None:
    """The maintainer's "once per period", as arithmetic — SPEC-H1's run rule read off the box.

    A period is a run of service: at least `FLOOR_REPLIES` replies (#664's floor, the reply half of the
    AND). So N replies may cost at most one prefill delay per `FLOOR_REPLIES` replies, plus one to get
    each conversation onto the box in the first place. Slacker than that and the bound is not being
    enforced; tighter than the box ever changing its prefix and the rig never interleaved, which is why
    the lower bound on `reprefills` is in the same assertion.
    """
    assert report["reprefills"] >= agents, (
        f"the rig did not interleave: {agents} conversations on a box that charges for changing its "
        f"prefix, and {report['reprefills']} prefix changes measured. Nothing was being prevented.")
    ceiling = report["turns"] / FLOOR_REPLIES + agents
    assert report["reprefills"] <= ceiling, (
        f"thrash prevention is not holding: {report['turns']} turns across {agents} conversations cost "
        f"{report['reprefills']} prefill delays ({report['turns_per_reprefill']:.2f} turns per delay, "
        f"{report['prefill_time_s']}s of {report['engine_time_s']}s this box spent prefilling). The "
        f"ruling rations a delay to one per run of service — at least {FLOOR_REPLIES} replies "
        f"(#664) — so the ceiling here is {ceiling:.1f}. A box that re-prefills on every handover is "
        f"the #439 thrash this whole mechanism exists to stop."
    )


def _owner_awards(rows) -> list:
    """Awards the ledger says the machine's owner won against a better-ranked stranger (#315, #494)."""
    return [r for r in rows if r.backlog_verdict == "owner_pass"]


def _mean_queue_wait(rows, users: dict[str, int]) -> dict[str, float]:
    """Mean queue wait per account over this fleet's served rows.

    `user_id` is the only account the ledger carries, so the account names come from the rig that made
    the traffic. A row admitted without queueing counts as 0 ms rather than being left out: never
    standing in the line is the best case the owner rung can produce, and excluding those rows would
    compare only the traffic that lost their place. Residency hold time is not in here — this is the
    queue's ordering, which is where SPEC-P1 acts (#570, #801).
    """
    names = {key: name for name, key in users.items()}
    waits: dict[str, list[int]] = {}
    for row in rows:
        account = names.get(row.user_id)
        if account is not None and row.status == 200:
            waits.setdefault(account, []).append(row.queue_wait_ms or 0)
    return {account: statistics.fmean(ws) for account, ws in waits.items()}


# --------------------------------------------------------------------------- 1. two agents, one account
async def test_two_agents_from_the_owner_s_account_re_prefill_once_a_period():
    """Shape 1, prefill half: 2 interleaved conversations, both from the box owner's own account.

    No ownership question here — both callers are the owner, so this row isolates the thrash mechanism
    on its own: two conversations, one resident prefix, and a box that bills itself 400 ms every time
    that prefix changes.
    """
    async with sim_fleet(**_rig(residency=True, agents=(OWNER,))) as fleet:
        box = await _assert_the_box_is_the_owner_s(fleet)
        assert box.residency_enabled, "residency is off on the box, so nothing is being rationed"
        per_agent, _rows = await _interleave(fleet, (OWNER,), conversations=2)
        report = _prefill_report(fleet.engine(BOX), TURNS_PER_AGENT * 2)
        assert all(c == 200 for c in per_agent[OWNER]), (
            f"the owner's two conversations on their own box got refusals: {per_agent[OWNER]}")
        _assert_once_a_period(report, agents=2)


# --------------------------------------------------------------------------- 2. owner + another account
async def test_the_owner_and_another_account_re_prefill_once_a_period():
    """Shape 2, prefill half: 2 interleaved agents, one from the box's owner and one from a stranger.

    The account mix the residency ruling was argued over (#570): the owner's conversation and a
    stranger's compete for one prefix, and the hold is blind to which account is asking — the box's own
    owner waits behind a stranger's warm claim exactly like anybody else
    (`tests/test_residency_owner_blind.py`). What the ruling does promise is that the *delay* is
    rationed the same for both accounts, and that is what this measures.
    """
    async with sim_fleet(**_rig(residency=True, agents=(OWNER, OTHER_A))) as fleet:
        per_agent, _rows = await _interleave(fleet, (OWNER, OTHER_A))
        report = _prefill_report(fleet.engine(BOX), TURNS_PER_AGENT * 2)
        refusals = {a: [c for c in codes if c != 200] for a, codes in per_agent.items()}
        assert not any(refusals.values()), f"agents were refused: {refusals}"
        _assert_once_a_period(report, agents=2)


async def test_four_mixed_agents_re_prefill_once_a_period():
    """Shape 3, prefill half: 4 interleaved agents — the owner and three other accounts.

    The worst case for a one-prefix box: four conversations, so the naive schedule is a prefix change on
    every turn. Rationing it to one per run of service is what the maintainer asked for and what #664's
    floor makes countable.
    """
    agents = (OWNER, OTHER_A, OTHER_B, "admin")
    async with sim_fleet(**_rig(residency=True, agents=agents)) as fleet:
        per_agent, _rows = await _interleave(fleet, agents)
        report = _prefill_report(fleet.engine(BOX), TURNS_PER_AGENT * len(agents))
        refusals = {a: [c for c in codes if c != 200] for a, codes in per_agent.items()}
        assert not any(refusals.values()), (
            f"four conversations on a one-slot box starved somebody: {refusals}. #400 rules a "
            f"protection that refuses is a bug, not a safeguard.")
        _assert_once_a_period(report, agents=len(agents))


async def test_residency_rations_delays_a_box_without_it_would_pay():
    """The "less frequently" half of the expectation, measured against the same box with residency off.

    "Once per period" is a ceiling, and a ceiling can be met by a mechanism doing nothing. The
    comparison the maintainer's wording asks for is against the schedule residency replaced — fair
    interleaving, where the queue hands the freed slot to whoever is next and every handover between two
    conversations costs the box its prefix. That control was measured at **29 re-prefills on 32 turns**
    (85% of the box's time spent prefilling, the maintainer's "90% of the time is spent prefill
    thrashing"); the guarded rig at the same knobs measured **7** (4.6 turns per delay). The assertion
    keeps a 2x margin so it fails on a mechanism that stops rationing rather than on measurement noise.
    """
    agents = (OWNER, OTHER_A, OTHER_B, "admin")
    turns = TURNS_PER_AGENT * len(agents)
    async with sim_fleet(**_rig(residency=True, agents=agents)) as guarded:
        await _interleave(guarded, agents)
        with_residency = _prefill_report(guarded.engine(BOX), turns)
    async with sim_fleet(**_rig(residency=False, agents=agents)) as plain:
        await _interleave(plain, agents)
        without_residency = _prefill_report(plain.engine(BOX), turns)
    assert without_residency["reprefills"] >= 2 * with_residency["reprefills"], (
        f"residency is not making the delay rarer: the same 4-agent interleave cost "
        f"{without_residency['reprefills']} prefill delays with residency off and "
        f"{with_residency['reprefills']} with it on ({without_residency['prefill_time_s']}s against "
        f"{with_residency['prefill_time_s']}s of engine time spent prefilling). Either the acting path "
        f"is not holding, or this rig is not interleaving, which the other assertions here would catch.")


# --------------------------------------------------------------------------- and the same shapes on the ladder
async def test_a_contended_box_hands_the_freed_slot_to_its_owner():
    """Shape 2, priority half: the owner and a stranger queue, and the owner takes the freed slot.

    With residency switched off the ladder is the only ordering mechanism left, and every key is
    `medium`, so an owner winning against a stranger who arrived first can only be the owner rung.
    #315's shadow books that as `backlog_verdict = owner_pass`: the winner holds the box's account and a
    plain-rank queue would have handed the slot to the other waiter. That column is what `router.example`'s 7-day
    read counted — 453 awards decided by the rung — and this is the same instrument, in a rig.

    **Each account runs two conversations.** Not decoration: the first cut of this rig had one
    conversation per account, and it produced zero `owner_pass` rows for a structural reason. On a
    one-slot box two sequential agents leave at most one waiter, and the ladder is only consulted when
    the machine freeing a slot has more than one waiter to choose between — with a single waiter both
    today's pop and the plain-rank counterfactual pick it, and the verdict is `same`. "The owner wins
    when we both want it" needs two rivals in the line, so each of the two accounts keeps two
    conversations in flight, which is what an agent with parallel work does anyway.
    """
    agents = (OWNER, OTHER_A)
    async with sim_fleet(**_rig(residency=False, agents=agents)) as fleet:
        per_agent, rows = await _interleave(fleet, agents, conversations=2)
        served = {a: sum(1 for c in codes if c == 200) for a, codes in per_agent.items()}
        assert all(v == TURNS_PER_AGENT * 2 for v in served.values()), (
            f"the owner's traffic or the stranger's was refused: "
            f"{ {a: [c for c in codes if c != 200] for a, codes in per_agent.items()} }")
        awards = _owner_awards(rows)
        assert awards, (
            f"the box's owner never took a slot ahead of a stranger who was already waiting: "
            f"{len(rows)} rows, verdicts {sorted({str(r.backlog_verdict) for r in rows})}. SPEC-P1 says "
            f"ownership lifts a request one rung, and on a contended one-slot box with equal keys that "
            f"is every award where the two accounts were waiting together with a rival behind them.")


async def test_four_mixed_agents_on_a_contended_box_reach_their_owner_first():
    """Shape 3, priority half: 4 interleaved agents, and the owner's rung still shows up.

    The 4-account shape is where an owner's preference could plausibly be lost in the noise of three
    other accounts. It is not. Two measurements, both from the ledger this rig wrote:

    * #315's verdict column recorded **7** awards the owner won against a stranger a plain-rank queue
      would have preferred, out of 31 awards the shadow evaluated;
    * the owner's own traffic waited **~400-520 ms** in a queue on average against **~1,290-1,460 ms**
      for the three stranger accounts across two runs — the effect the expectation asks for, read as
      served waits rather than as verdicts.

    Every key here is `medium`, so the band bound SPEC-P1 puts on ownership ("one rung, no further") has
    no rival to cross in this rig; `tests/test_design_priority.py` holds that bound against a mixed-tier
    line, and `scripts/queue_guard.py` SPEC-P1 reads it live (#801).
    """
    agents = (OWNER, OTHER_A, OTHER_B, "admin")
    async with sim_fleet(**_rig(residency=False, agents=agents)) as fleet:
        per_agent, rows = await _interleave(fleet, agents)
        served = {a: sum(1 for c in codes if c == 200) for a, codes in per_agent.items()}
        assert all(v == TURNS_PER_AGENT for v in served.values()), (
            f"an account was refused while the box was busy with the others: {per_agent}")
        awards = _owner_awards(rows)
        assert awards, (
            f"no award in a 4-account interleave was decided by the owner rung; verdicts present: "
            f"{sorted({str(r.backlog_verdict) for r in rows})}")
        waits = _mean_queue_wait(rows, fleet.users)
        strangers = [w for account, w in waits.items() if account != OWNER]
        assert waits[OWNER] < statistics.fmean(strangers), (
            f"the owner's traffic waited longer than the strangers' on the box its own account owns: "
            f"{waits} ms mean queue wait, owner rung recorded on {len(awards)} award(s). SPEC-P1 puts "
            f"Owner Medium ahead of Other Medium, so on a contended box with equal keys the owner's "
            f"wait should be the shorter one.")
