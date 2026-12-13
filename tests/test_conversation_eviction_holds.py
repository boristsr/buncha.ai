"""What the conversation registry is allowed to forget (#629, ruled by the maintainer 2026-12-13).

Two rules, each ruling out something #442 had measured on the live fleet:

1. **A conversation holding a live residency claim is not evictable.** Neither the idle window nor the
   defensive ceiling takes it: a claim that protects an identity the registry has forgotten protects
   nothing, and the holder's next turn resumes cold — the exact waste residency exists to prevent.
2. **An identity a ceiling did take may be resumed.** The chain's next turn rebuilds that identity at
   its own turn instead of opening a new one at turn 1 beside deep known prefix, which is the
   self-contradictory row #442 found (turn 1, 26 known prefix blocks).

The edges the ruling does *not* widen are the second half of these tests: a mutation and a sibling
fork are not continuations (#165 §2 stands, and #629's ruling says so), a recall belongs to the owner
that made it, an identity that *expired* is not recalled because its cache expired with it, and a stay
granted by a claim is not an extension of the idle window. The planner's answer to "what is claimed" is
the same rule a hold is raised on, so sparing follows the mechanism rather than a second definition of
it.

Design record: #629's ruling (comment 23190), #624's claim ruling (comment 22882), #442's measurement,
#165 §2's identity rules.
"""
from __future__ import annotations

import contextlib

from buncha_ai.config import get_settings
from buncha_ai.routing import conversation as conv_mod
from buncha_ai.routing.conversation import (
    ConversationRegistry,
    ConvIdentity,
    ParentEvidence,
    resolve_identity,
)
from buncha_ai.routing.residency import residency_planner

BLOCK = 100  # canonical chars per prefix block
TTL = 1000.0
T0 = 10_000.0

SYS = "system prompt " + ("S" * 120)
USR1 = "first user turn"
AST = "a" * 85
USR2 = "second user turn"


def _msg(role: str, content: str) -> dict:
    return {"role": role, "content": content}


def _chain1() -> list[dict]:
    return [_msg("system", SYS), _msg("user", USR1)]


def _chain2() -> list[dict]:
    return [*_chain1(), _msg("assistant", AST), _msg("user", USR2)]


def _chain3() -> list[dict]:
    return [*_chain2(), _msg("assistant", AST + "2"), _msg("user", "third user turn")]


def _stranger(i: int = 0) -> list[dict]:
    """A chain sharing nothing with the ones above: a distinct conversation for the ceiling to take."""
    return [_msg("system", f"another agent {i} " + "V" * 120), _msg("user", "w" * 110)]


@contextlib.contextmanager
def _settings(**overrides):
    """Override live settings on the cached instance (restored afterwards)."""
    s = get_settings()
    prev = {k: getattr(s, k) for k in overrides}
    for k, v in overrides.items():
        setattr(s, k, v)
    try:
        yield
    finally:
        for k, v in prev.items():
            setattr(s, k, v)


# --------------------------------------------------------------------------- rule 1: a claim is not evictable
def test_a_claimed_conversation_survives_the_idle_window():
    reg = ConversationRegistry()
    first = reg.lookup(1, "m", _chain1(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    reg.set_hold_source(lambda: {first.conversation_id})

    # The same owner returns past the idle window on a different chain: this is the lazy-expiry drop
    # `test_idle_expiry_reidentifies_with_zero_matched_depth` relies on, and a live claim refuses it.
    reg.lookup(1, "m", _stranger(), block_chars=BLOCK, ttl_s=TTL, now=T0 + TTL + 1)
    assert reg.stats()[0] == 2, "the idle window took a conversation a residency claim was defending"

    # What the claim was for: its next turn resumes at its own turn, not cold at turn 1.
    later = reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0 + TTL + 2)
    assert later.conversation_id == first.conversation_id and later.turn_no == 2


def test_an_unclaimed_conversation_still_expires():
    reg = ConversationRegistry()  # nobody to ask, which is the pre-#629 behaviour exactly
    first = reg.lookup(1, "m", _chain1(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    reg.lookup(1, "m", _stranger(), block_chars=BLOCK, ttl_s=TTL, now=T0 + TTL + 1)
    assert reg.stats()[0] == 1 and first.conversation_id not in reg._convs
    assert reg.snapshot()["convs_expired"] == 1


def test_a_stay_from_a_claim_is_not_an_extension_of_the_window():
    """The claim refuses the drop while it stands; it does not age the conversation backwards.

    #629 spares a claimed identity, and #624 bounds a claim: the horizon is the planner's clock, not a
    longer `conv_ttl_s`. So the sweep after the claim lapses must drop the conversation on the same
    idle rule that would have dropped it before — otherwise the sparing had quietly become a TTL knob.
    """
    claimed: set[str] = set()
    reg = ConversationRegistry()
    first = reg.lookup(1, "m", _chain1(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    claimed.add(first.conversation_id)
    reg.set_hold_source(lambda: set(claimed))

    reg.lookup(1, "m", _stranger(), block_chars=BLOCK, ttl_s=TTL, now=T0 + TTL + 1)
    assert first.conversation_id in reg._convs, "the claim did not hold the conversation back"

    claimed.clear()  # the residency horizon ran out
    reg.lookup(1, "m", _stranger(1), block_chars=BLOCK, ttl_s=TTL, now=T0 + TTL + 2)
    assert first.conversation_id not in reg._convs, (
        "a lapsed claim left the identity alive: the sparing became an idle-window extension")


def test_ceiling_eviction_spares_the_claimed_one_and_takes_the_oldest_unclaimed(monkeypatch):
    monkeypatch.setattr(conv_mod, "_MAX_CONVS", 2)
    claimed: set[str] = set()
    reg = ConversationRegistry()
    reg.set_hold_source(lambda: set(claimed))

    ids = [reg.lookup(1, "m", _stranger(i), block_chars=BLOCK, ttl_s=TTL, now=T0 + i).conversation_id
           for i in range(2)]
    claimed.add(ids[0])  # the oldest conversation is the one under a claim

    # A third conversation with the ceiling at two: the least-recently-seen candidate the rule may take
    # is `ids[1]`, even though `ids[0]` is older — `ids[0]` is being defended.
    third = reg.lookup(1, "m", _stranger(2), block_chars=BLOCK, ttl_s=TTL, now=T0 + 2).conversation_id

    tracked = set(reg._convs)
    assert ids[0] in tracked, "the ceiling took a conversation under a claim"
    assert ids[1] not in tracked, "the ceiling took the wrong conversation"
    assert third in tracked
    assert reg.snapshot()["convs_capped"] == 1, "the eviction was not counted, so #442's churn is invisible"
    assert reg.snapshot()["convs"] == 2, "the ceiling did not close once it could take something"
    assert reg.snapshot()["convs_held_over_cap"] == 0, (
        "a ceiling that closed is reported as one held open")


def test_a_ceiling_held_open_by_claims_does_not_sweep_on_every_request(monkeypatch):
    """The pathological fleet: every conversation past the ceiling is claimed.

    The ceiling then cannot close, which is what the rule intends, and the registry must say so rather
    than re-sweep on each of the thousands of requests that arrive afterwards — a sweep that cannot
    shed anything is work with no outcome. The surplus is bounded by the claims (the planner holds at
    most one per machine-and-model pair), so sparing is not an unbounded registry.
    """
    monkeypatch.setattr(conv_mod, "_MAX_CONVS", 2)
    reg = ConversationRegistry()
    reg.set_hold_source(lambda: set(reg._convs))  # every tracked conversation is being defended
    sweeps: list[float] = []
    original = reg._sweep

    def counting(t: float, ttl: float) -> None:
        sweeps.append(t)
        original(t, ttl)

    reg._sweep = counting  # type: ignore[method-assign]

    for i in range(5):
        reg.lookup(1, "m", _stranger(i), block_chars=BLOCK, ttl_s=TTL, now=T0 + i)

    assert reg.stats()[0] == 5, "the ceiling closed over live claims, or the sweep ran on each request"
    assert len(sweeps) == 1, f"expected one sweep to find the ceiling blocked, got {len(sweeps)}"
    snap = reg.snapshot()
    assert snap["convs_held_over_cap"] == 3, f"the digest's figure is not what the registry holds: {snap}"
    assert snap["convs_capped"] == 0


def test_the_residency_planner_answers_what_a_claim_is():
    """The population the registry spares is exactly the population a hold would defend.

    Same three conditions `protection_left_ms` answers with — inside the idle window, at or above the
    residency floor, inside the horizon — so the identity rule cannot spare a conversation no hold was
    ever raised for, and cannot forget one that is.
    """
    residency_planner.clear()
    conv = ConvIdentity(conversation_id="conv-a", turn_no=4, prefix_blocks=3, chain_chars=9_000)
    with _settings(conv_shadow_enabled=True, conv_residency_floor_chars=4_000,
                   conv_residency_window_s=60, conv_residency_deficit_turns=0,
                   conv_residency_hold_cap_s=300, conv_ttl_s=1_800):
        residency_planner.note_dispatch(7, "m", conv, now=T0)
        assert residency_planner.live_conv_ids(now=T0) == {"conv-a"}

        # Inside the horizon: still claimed. Past it: fair interleaving has resumed, so nothing is
        # being defended and the registry may forget it.
        assert residency_planner.live_conv_ids(now=T0 + 59) == {"conv-a"}
        assert residency_planner.live_conv_ids(now=T0 + 61) == set()

        # Below the floor no hold is worth having (§3), so a small resident is not a claim either.
        residency_planner.note_dispatch(8, "m", ConvIdentity(
            conversation_id="conv-small", turn_no=1, prefix_blocks=0, chain_chars=3_999), now=T0)
        assert residency_planner.live_conv_ids(now=T0) == {"conv-a"}

        # Idle past `conv_ttl_s`: the cache is gone by construction, claimed by nothing.
        assert residency_planner.live_conv_ids(now=T0 + 1_801) == set()
    residency_planner.clear()


def test_the_live_planner_is_the_registrys_hold_source():
    """The wiring is the rule: without it the ceilings close over claims and #629 is not in the build.

    A unit test on either module alone passes with the wiring deleted, which is how a rule that lives
    in two files goes missing. This asserts the connection and that a claimed resident reaches the
    registry through it.
    """
    residency_planner.clear()
    conv = ConvIdentity(conversation_id="conv-live", turn_no=2, prefix_blocks=1, chain_chars=5_000)
    with _settings(conv_shadow_enabled=True, conv_residency_floor_chars=4_000,
                   conv_residency_window_s=60, conv_residency_deficit_turns=0):
        residency_planner.note_dispatch(11, "m", conv, now=None)
        assert conv_mod.conversation_registry._held_ids() == {"conv-live"}
        assert conv_mod.conversation_registry.snapshot()["hold_wired"] == 1
    residency_planner.clear()


def test_a_failing_hold_source_costs_the_request_nothing():
    """Identity must never break a request (#165), so a planner that raises is answered as "no claim"."""
    def broken() -> set[str]:
        raise RuntimeError("planner walked into a missing pair")

    reg = ConversationRegistry()
    first = reg.lookup(1, "m", _chain1(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    reg.set_hold_source(broken)
    later = reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0 + 1)
    assert later.conversation_id == first.conversation_id and later.turn_no == 2
    assert reg.snapshot()["convs_held"] == 0


# --------------------------------------------------------------------------- rule 2: an evicted identity resumes
def test_an_evicted_identity_resumes_at_its_own_turn_under_its_own_id(monkeypatch):
    """#442's row made self-consistent: turn 27 with 26 known blocks, not turn 1 with 26.

    The turn count lived on the conversation object the ceiling took while the prefix it implies lived
    in the tree, so the row could disagree with itself and the residency gate read "no standing" off a
    chain with a deep warm cache behind it.
    """
    monkeypatch.setattr(conv_mod, "_MAX_CONVS", 1)
    reg = ConversationRegistry()
    a1 = reg.lookup(1, "m", _chain1(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    a2 = reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0 + 1)
    assert (a2.turn_no, a2.prefix_blocks) == (2, 1)

    # Another chain arrives, the ceiling takes this one: the eviction #442 measured.
    reg.lookup(1, "m", _stranger(), block_chars=BLOCK, ttl_s=TTL, now=T0 + 2)
    assert reg.snapshot()["convs_capped"] == 1

    back = reg.lookup(1, "m", _chain3(), block_chars=BLOCK, ttl_s=TTL, now=T0 + 3)
    assert back.conversation_id == a1.conversation_id, "the continuation opened a new identity"
    assert back.turn_no == 3, f"the turn count restarted: {back}"
    assert back.prefix_blocks >= 2
    assert reg.snapshot()["convs_recalled"] == 1

    # The recall is spent: the rebuilt conversation is tracked again, so a re-send is the same turn
    # and a third copy of the record could not resurrect an identity the registry already holds.
    again = reg.lookup(1, "m", _chain3(), block_chars=BLOCK, ttl_s=TTL, now=T0 + 4)
    assert (again.conversation_id, again.turn_no) == (back.conversation_id, back.turn_no)
    assert back.conversation_id in reg._convs, "the resumed identity is not tracked, so what spent its recall?"
    assert reg.snapshot()["convs_recalled"] == 1, "the re-send was counted as a second resumption"


def test_an_identical_resend_of_an_evicted_chain_is_not_a_new_turn(monkeypatch):
    monkeypatch.setattr(conv_mod, "_MAX_CONVS", 1)
    reg = ConversationRegistry()
    opened = reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    reg.lookup(1, "m", _stranger(), block_chars=BLOCK, ttl_s=TTL, now=T0 + 1)
    back = reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0 + 2)
    assert (back.conversation_id, back.turn_no) == (opened.conversation_id, opened.turn_no)


def test_a_fork_of_an_evicted_chain_is_still_a_new_identity(monkeypatch):
    """Q2 resumes a continuation; it does not merge a sibling branch into what it branched from."""
    monkeypatch.setattr(conv_mod, "_MAX_CONVS", 1)
    reg = ConversationRegistry()
    evicted = reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    reg.lookup(1, "m", _stranger(), block_chars=BLOCK, ttl_s=TTL, now=T0 + 1)

    fork = [*_chain1(), _msg("assistant", AST), _msg("user", "a completely different third turn!!")]
    f = reg.lookup(1, "m", fork, block_chars=BLOCK, ttl_s=TTL, now=T0 + 2)
    assert f.turn_no == 1, f"a fork adopted the evicted chain's turn: {f}"
    assert f.conversation_id != evicted.conversation_id
    assert f.prefix_blocks >= 1  # the shared leading blocks are still known tree, and still logged


def test_a_mutated_chain_does_not_adopt_an_evicted_identity(monkeypatch):
    """#165 §2 stands: a rewritten history is a new conversation, ceiling eviction or not.

    This is the edge the ruling names, and the reason the resume key is the hash the evicted chain
    ended at rather than its deepest shared block: a mutation shares blocks and does not reproduce that
    hash, so it cannot be read as a continuation of it.
    """
    monkeypatch.setattr(conv_mod, "_MAX_CONVS", 1)
    reg = ConversationRegistry()
    evicted = reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    reg.lookup(1, "m", _stranger(), block_chars=BLOCK, ttl_s=TTL, now=T0 + 1)

    mutated = [_msg("system", SYS + " EDITED"), *_chain2()[1:]]
    m = reg.lookup(1, "m", mutated, block_chars=BLOCK, ttl_s=TTL, now=T0 + 2)
    assert m.turn_no == 1 and m.prefix_blocks == 0
    assert m.conversation_id != evicted.conversation_id


def test_a_recall_belongs_to_the_owner_that_made_it(monkeypatch):
    """A tree node is content, and content is shared across keys; an identity is not (#141, #206).

    Two keys sending the same messages are two conversations analytically, so a recall taken from one
    owner's chain must not name the other one's identity — that would put one caller's conversation id
    on another caller's row.
    """
    monkeypatch.setattr(conv_mod, "_MAX_CONVS", 1)
    reg = ConversationRegistry()
    mine = reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    reg.lookup(1, "m", _stranger(), block_chars=BLOCK, ttl_s=TTL, now=T0 + 1)

    theirs = reg.lookup(2, "m", _chain3(), block_chars=BLOCK, ttl_s=TTL, now=T0 + 2)
    assert theirs.conversation_id != mine.conversation_id
    assert theirs.turn_no == 1, "another key's chain resumed this owner's identity"


def test_an_expired_identity_is_not_recalled():
    """The two endings of #442 stay two behaviours: an expiry means the cache went with it."""
    reg = ConversationRegistry()
    first = reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    reg.lookup(1, "m", _stranger(), block_chars=BLOCK, ttl_s=TTL, now=T0 + TTL + 1)  # lazy expiry
    assert reg.snapshot()["convs_expired"] == 1
    assert reg.snapshot()["recalls"] == 0, "an expired identity left a recall, describing a cache that is gone"

    later = reg.lookup(1, "m", _chain3(), block_chars=BLOCK, ttl_s=TTL, now=T0 + TTL + 2)
    assert later.turn_no == 1 and later.conversation_id != first.conversation_id


def test_clear_forgets_the_recalls_but_not_who_to_ask():
    reg = ConversationRegistry()
    reg.set_hold_source(lambda: set())
    reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    reg.clear()
    assert reg.snapshot()["recalls"] == 0 and reg.snapshot()["convs_recalled"] == 0
    assert reg.snapshot()["hold_wired"] == 1, (
        "clear() dropped the wiring: every later caller runs with the ceilings closed over live claims")


# --------------------------------------------------------------------------- what the narrowed inference means
def test_a_resumed_identity_is_firm_evidence_against_a_named_parent():
    """#476's evidence rule, read against #629: a resumption is an inference, not a gap.

    `resolved` exists for a body the router could read nothing about. A chain that reproduces an
    evicted identity is now a resumption of it, so the router has an inference of its own again and a
    parent that disagrees with it is a contradiction the row has to show — `diverged`, not a fill.
    """
    inferred = conv_mod.ConvIdentity("conv-a", 27, 26, 584_000)
    out = resolve_identity(inferred, ParentEvidence("conv-b", 9), named_parent=True)
    assert out.parent_verdict == "diverged"
    assert (out.conversation_id, out.turn_no) == ("conv-a", 27)

    # The gap case is unchanged: nothing read, nothing known, so the caller's parent fills it.
    blank = conv_mod.ConvIdentity("conv-c", 1, 0, 120)
    filled = resolve_identity(blank, ParentEvidence("conv-b", 9), named_parent=True)
    assert filled.parent_verdict == "resolved" and filled.turn_no == 10
