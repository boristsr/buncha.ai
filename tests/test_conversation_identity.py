"""Conversation identity instrument (#165 Phase 1): the fingerprint itself.

Covers the ticket body §2 identity rules against the pure registry: turn stability,
fork siblings sharing a prefix, mutation/compaction re-identification, per-owner
multiplexing, TTL re-identification, NULL discipline, and the defensive ceilings.
The request-path wiring and its RequestLog rows live in test_conversation_telemetry.py.

Design record: #165 consolidated body (§2 identity, §5 instrument/scheduler split).
"""
from __future__ import annotations

import time

from buncha_ai.routing import conversation as conv_mod
from buncha_ai.routing.conversation import ConversationRegistry

BLOCK = 100  # canonical chars per prefix block: one longish message ≈ one block
TTL = 1000.0
T0 = 10_000.0

SYS = "system prompt " + ("S" * 120)  # canonical length comfortably > BLOCK: its own block
USR1 = "first user turn"  # < BLOCK on its own: stays in the trailing partial block
AST = "a" * 85  # with USR1 in the run, crosses BLOCK
USR2 = "second user turn"  # crosses BLOCK together with USR1's leftover run


def _msg(role: str, content: str) -> dict:
    return {"role": role, "content": content}


def _chain1() -> list[dict]:
    return [_msg("system", SYS), _msg("user", USR1)]


def _chain2() -> list[dict]:
    return [*_chain1(), _msg("assistant", AST), _msg("user", USR2)]


def _chain3() -> list[dict]:
    return [*_chain2(), _msg("assistant", AST + "2"), _msg("user", "third user turn")]


def test_turns_of_one_conversation_resume_with_stable_identity():
    reg = ConversationRegistry()
    i1 = reg.lookup(1, "m", _chain1(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    i2 = reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0 + 1)
    i3 = reg.lookup(1, "m", _chain3(), block_chars=BLOCK, ttl_s=TTL, now=T0 + 2)
    assert i1 is not None and i2 is not None and i3 is not None
    assert i1.conversation_id == i2.conversation_id == i3.conversation_id
    assert (i1.turn_no, i2.turn_no, i3.turn_no) == (1, 2, 3)
    # New leading blocks accumulate as the conversation grows past known tree nodes.
    assert (i1.prefix_blocks, i2.prefix_blocks, i3.prefix_blocks) == (0, 1, 2)
    assert i1.chain_chars < i2.chain_chars < i3.chain_chars


def test_identical_resend_is_not_a_new_turn():
    reg = ConversationRegistry()
    a = reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    b = reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0 + 1)
    assert (a.conversation_id, a.turn_no) == (b.conversation_id, b.turn_no)


def test_field_order_and_content_shapes_do_not_split_a_conversation():
    reg = ConversationRegistry()
    base = _chain1()
    reordered = [{"content": SYS, "role": "system"}, {"content": USR1, "role": "user"}]
    i1 = reg.lookup(1, "m", base, block_chars=BLOCK, ttl_s=TTL, now=T0)
    # Same content, keys inserted in the opposite order: canonicalization must agree.
    i2 = reg.lookup(1, "m", reordered, block_chars=BLOCK, ttl_s=TTL, now=T0 + 1)
    assert i1.conversation_id == i2.conversation_id and i2.turn_no == 1  # re-send, not a new turn
    # Multimodal parts lists canonicalize fine (sorted keys apply inside them too).
    parts = [*base, {"role": "user", "content": [{"type": "text", "text": "hi"}, {"type": "image_url"}]}]
    i3 = reg.lookup(1, "m", parts, block_chars=BLOCK, ttl_s=TTL, now=T0 + 2)
    assert i3 is not None and i3.conversation_id == i1.conversation_id and i3.turn_no == 2


def test_fork_opens_a_new_identity_sharing_the_known_prefix():
    reg = ConversationRegistry()
    t1 = reg.lookup(1, "m", _chain1(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0 + 1)  # parent at turn 2
    # Same leading chain, different final turn: a sibling branch, not a continuation.
    fork = [*_chain1(), _msg("assistant", AST), _msg("user", "a completely different third turn!!")]
    f = reg.lookup(1, "m", fork, block_chars=BLOCK, ttl_s=TTL, now=T0 + 2)
    assert f.turn_no == 1
    assert f.conversation_id != t1.conversation_id
    assert f.prefix_blocks >= 1  # the shared leading blocks are matched known tree nodes
    # The parent conversation is untouched by the fork: it still resumes at its own turn.
    t3 = reg.lookup(1, "m", _chain3(), block_chars=BLOCK, ttl_s=TTL, now=T0 + 3)
    assert t3.conversation_id == t1.conversation_id and t3.turn_no == 3


def test_mid_chain_mutation_reidentifies_collapsing_matched_depth():
    reg = ConversationRegistry()
    original = reg.lookup(1, "m", _chain1(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0 + 1)  # resume at turn 2
    # System prompt rewritten mid-session (agents.md update): every leading hash changes,
    # so the engine must re-prefill from the start and the identity opens fresh.
    mutated = [_msg("system", SYS + " EDITED"), *_chain2()[1:]]
    m = reg.lookup(1, "m", mutated, block_chars=BLOCK, ttl_s=TTL, now=T0 + 2)
    assert m is not None and m.turn_no == 1 and m.prefix_blocks == 0
    assert m.conversation_id != original.conversation_id


def test_compaction_reidentifies_but_keeps_the_surviving_prefix():
    reg = ConversationRegistry()
    original = reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    # Session compacted: the system prompt survives, the middle history is summarised away.
    compacted = [_msg("system", SYS), _msg("user", "summary of everything: " + USR2)]
    c = reg.lookup(1, "m", compacted, block_chars=BLOCK, ttl_s=TTL, now=T0 + 1)
    assert c is not None and c.turn_no == 1
    assert c.conversation_id != original.conversation_id
    assert c.prefix_blocks == 1  # the system block is physically still cached affinity


def test_idle_expiry_reidentifies_with_zero_matched_depth():
    reg = ConversationRegistry()
    first = reg.lookup(1, "m", _chain1(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    # The conversation resurfaces after the idle window: its KV is gone from the engine,
    # and the lapsed tree nodes expired with it, so nothing matches any more.
    later = reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0 + TTL + 1)
    assert later is not None and later.turn_no == 1 and later.prefix_blocks == 0
    assert later.conversation_id != first.conversation_id
    assert reg.stats()[0] == 1  # the expired conversation was lazily dropped, the new one tracked


def test_multiplexed_conversations_under_one_key_resume_independently():
    reg = ConversationRegistry()
    a1 = reg.lookup(1, "m", _chain1(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    b1 = reg.lookup(1, "m", [_msg("system", SYS.replace("S", "T")), _msg("user", "other agent")],
                    block_chars=BLOCK, ttl_s=TTL, now=T0 + 1)
    a2 = reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0 + 2)
    b2 = reg.lookup(1, "m", [_msg("system", SYS.replace("S", "T")), _msg("user", "other agent"),
                             _msg("assistant", AST), _msg("user", "other agent turn 2")],
                    block_chars=BLOCK, ttl_s=TTL, now=T0 + 3)
    assert a1.conversation_id != b1.conversation_id
    assert a2.conversation_id == a1.conversation_id and a2.turn_no == 2
    assert b2.conversation_id == b1.conversation_id and b2.turn_no == 2


def test_owner_scoping_splits_identical_chains_across_keys_and_models():
    reg = ConversationRegistry()
    by_key1 = reg.lookup(1, "m", _chain1(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    by_key2 = reg.lookup(2, "m", _chain1(), block_chars=BLOCK, ttl_s=TTL, now=T0 + 1)
    other_model = reg.lookup(1, "other", _chain1(), block_chars=BLOCK, ttl_s=TTL, now=T0 + 2)
    assert len({by_key1.conversation_id, by_key2.conversation_id, other_model.conversation_id}) == 3
    # Each owner still tracks its own conversation: key 1 resumes its own chain.
    resume = reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0 + 3)
    assert resume.conversation_id == by_key1.conversation_id and resume.turn_no == 2


def test_non_canonicalizable_and_empty_chains_stay_null():
    reg = ConversationRegistry()
    assert reg.lookup(1, "m", [], block_chars=BLOCK, ttl_s=TTL, now=T0) is None
    unserializable = [{"role": "user", "content": "fine", "meta": {1, 2, 3}}]  # a set: not JSON
    assert reg.lookup(1, "m", unserializable, block_chars=BLOCK, ttl_s=TTL, now=T0) is None
    assert reg.stats() == (0, 0)  # NULL discipline: nothing was recorded, nothing fabricated


def test_default_knobs_read_the_runtime_settings():
    reg = ConversationRegistry()
    # No injected knobs: the request path gets the configured defaults (4096-char blocks,
    # 1800 s TTL); a short conversation completes no block and matches no node.
    short = [_msg("user", "hello"), _msg("assistant", "hi"), _msg("user", "how are you?")]
    i1 = reg.lookup(1, "m", short)
    i2 = reg.lookup(1, "m", [*short, _msg("assistant", "great"), _msg("user", "and you?")])
    assert i1 is not None and i2 is not None
    assert i1.conversation_id == i2.conversation_id and i2.turn_no == 2
    assert (i1.prefix_blocks, i2.prefix_blocks) == (0, 0)
    assert reg.stats()[1] == 0  # under the default block size this conversation has no full blocks


def test_defensive_ceilings_evict_the_oldest(monkeypatch):
    from buncha_ai.routing import conversation as conv_mod

    monkeypatch.setattr(conv_mod, "_MAX_CONVS", 3)
    reg = ConversationRegistry()
    ids = []
    for i in range(5):  # five distinct conversations, same clock: caps must hold despite TTL
        ident = reg.lookup(1, "m", [_msg("system", f"prompt number {i}" + "P" * 120),
                                    _msg("user", "x" * 110)], block_chars=BLOCK, ttl_s=TTL, now=T0)
        ids.append(ident.conversation_id)
    assert reg.stats()[0] <= 3
    # The most recently opened conversations survive; the oldest were evicted. An extended
    # body proves the newest conversation resumed (a re-created one would restart at turn 1).
    live = reg.lookup(1, "m", [_msg("system", "prompt number 4" + "P" * 120), _msg("user", "x" * 110),
                               _msg("assistant", "reply " + "Q" * 110)], block_chars=BLOCK, ttl_s=TTL, now=T0)
    assert live.conversation_id == ids[4] and live.turn_no == 2
    # The evicted oldest conversation re-identifies as new when it returns.
    back = reg.lookup(1, "m", [_msg("system", "prompt number 0" + "P" * 120), _msg("user", "x" * 110)],
                      block_chars=BLOCK, ttl_s=TTL, now=T0)
    assert back.turn_no == 1 and back.conversation_id == ids[0]  # deterministic ids: same content, same id


def test_expiry_and_cap_eviction_are_counted_apart(monkeypatch):
    """#442: the ledger cannot tell the two ways an identity disappears, and they are not the same fact.

    An identity that **expired** is the instrument being right — its chain's engine cache is gone with
    it, so re-identifying at turn 1 costs nothing. An identity the defensive ceiling took while its
    caller was still mid-chain is churn the fleet pays for in re-prefill, and can act on. Both land in
    the request log as turn 1 with a deep known prefix, so the split has to be recorded where it is
    known: here. These tests assert the counters separately, because a counter that mixes the two is
    the same blindness with a number attached.
    """
    reg = ConversationRegistry()
    reg.lookup(1, "m", _chain1(), block_chars=BLOCK, ttl_s=TTL, now=T0)

    # Lazy expiry: the next request from this owner finds the stored conversation past its TTL and
    # drops it. Same clock advance the existing expiry test uses, so this is that path and not a sweep.
    reg.lookup(1, "m", [_msg("system", "unrelated prompt " + "U" * 120), _msg("user", "y" * 110)],
               block_chars=BLOCK, ttl_s=TTL, now=T0 + TTL + 1)
    snap = reg.snapshot()
    assert snap["convs_expired"] == 1, "an expired conversation was not counted as expiry"
    assert snap["convs_capped"] == 0, "an expired conversation was counted as a ceiling eviction"
    assert snap["lookups"] == 2

    # Ceiling eviction, with nothing expired: one clock, so every drop below is the cap's doing.
    monkeypatch.setattr(conv_mod, "_MAX_CONVS", 2)
    for i in range(5):
        reg.lookup(1, "m", [_msg("system", f"prompt {i} " + "P" * 120), _msg("user", "x" * 110)],
                   block_chars=BLOCK, ttl_s=TTL, now=T0 + TTL + 1)
    capped = reg.snapshot()
    assert capped["convs_capped"] == 4, (
        f"expected 4 conversations evicted at the ceiling, got {capped['convs_capped']}: the cap "
        "eviction is not being counted, and #442's churn is invisible again")
    assert capped["convs_expired"] == 1, "a ceiling eviction was counted as an expiry"
    assert capped["convs"] == 2 == capped["max_convs"], "the ceiling did not hold"


def test_expired_and_capped_nodes_are_counted_apart(monkeypatch):
    """The tree nodes get the same split, because a lost node is a lost prefix block.

    A node's own TTL and the node ceiling are checked in one sweep, so this test pins the order too:
    with the clock unmoved the sweep can only be dropping at the cap, and after an age the same sweep
    must attribute the drop to expiry instead.
    """
    monkeypatch.setattr(conv_mod, "_MAX_NODES", 1)
    reg = ConversationRegistry()
    reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0)  # >= 1 completed block
    assert reg.snapshot()["nodes"] >= 1

    # Nothing has aged, so a node going over the ceiling can only be the ceiling.
    reg.lookup(1, "m", _chain3(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    snap = reg.snapshot()
    assert snap["nodes_capped"] >= 1, f"no node was counted as a ceiling eviction: {snap}"
    assert snap["nodes_expired"] == 0, "a node the cap took was counted as an expiry"

    # Now age the tree and let one more sweep run: the same code path must blame the TTL.
    before = reg.snapshot()["nodes_expired"]
    reg.lookup(1, "m", [_msg("system", "aged prompt " + "A" * 250), _msg("user", "b" * 250),
                        _msg("assistant", "c" * 250)], block_chars=BLOCK, ttl_s=TTL, now=T0 + TTL + 1)
    assert reg.snapshot()["nodes_expired"] > before, (
        "an aged-out node was not counted as an expiry: the sweep's two reasons have merged")


def test_snapshot_reports_the_state_the_digest_line_is_built_from():
    """The digest renders this dict, so its shape is the contract between the two files."""
    reg = ConversationRegistry()
    reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    snap = reg.snapshot()
    convs, nodes = reg.stats()

    assert snap["convs"] == convs and snap["nodes"] == nodes, (
        "snapshot() and stats() describe different registries: the digest line is not what stats() says")
    assert snap["lookups"] == 1
    assert snap["max_convs"] == conv_mod._MAX_CONVS
    assert snap["max_nodes"] == conv_mod._MAX_NODES
    assert set(snap) == {"convs", "nodes", "max_convs", "max_nodes", "lookups",
                         "convs_expired", "convs_capped", "nodes_expired", "nodes_capped",
                         "convs_held", "convs_held_over_cap", "recalls", "convs_recalled",
                         "hold_wired"}
    # A registry nobody wired to the residency planner reports that, not a zero: "nothing is claimed"
    # and "nobody was ever asked" are different readings of the same eviction count (#66, #629).
    assert snap["hold_wired"] == 0 and snap["convs_held"] == 0


def test_clear_resets_the_eviction_counters():
    """A counter that outlives `clear()` blames the previous test's traffic for this one's."""
    reg = ConversationRegistry()
    reg.lookup(1, "m", _chain1(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0 + TTL + 1)
    assert reg.snapshot()["convs_expired"] >= 1
    reg.clear()
    snap = reg.snapshot()
    assert snap["convs_expired"] == snap["convs_capped"] == 0
    assert snap["nodes_expired"] == snap["nodes_capped"] == 0
    assert snap["lookups"] == 0 and snap["convs"] == snap["nodes"] == 0


def test_clear_resets_everything():
    reg = ConversationRegistry()
    reg.lookup(1, "m", _chain2(), block_chars=BLOCK, ttl_s=TTL, now=T0)
    assert reg.stats()[0] >= 1
    reg.clear()
    assert reg.stats() == (0, 0)


def test_chain_hashing_cost_stays_in_noise_territory():
    # A ~360 KB conversation (100k-token scale): the instrument must stay millisecond-cheap
    # against the minute-long prefills it exists to make rarer. Guarding against accidental
    # quadratic behavior, with a generous ceiling so it never flakes.
    reg = ConversationRegistry()
    big = [_msg("system", SYS)] + [_msg("user" if i % 2 else "assistant", f"turn {i}: " + "z" * 900)
                                   for i in range(400)]
    start = time.perf_counter()
    ident = reg.lookup(1, "m", big, block_chars=20_000, ttl_s=TTL, now=T0)
    elapsed = time.perf_counter() - start
    assert ident is not None and ident.chain_chars > 350_000
    assert elapsed < 2.0, f"fingerprinting a 400-message chain took {elapsed:.3f}s — check for O(n²)"
