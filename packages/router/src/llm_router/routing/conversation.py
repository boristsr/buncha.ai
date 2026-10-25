"""Conversation identity instrument (#165 Phase 1).

The #165 design (ticket body §2) needs to know *which conversation* a chat request
continues, at dispatch time, from the request body alone: the engine's prompt/KV
cache is reusable exactly as long as the **leading prefix** of the message chain is
unchanged, and this module turns that physical fact into a cheap, stable fingerprint:

- Each message is canonicalized deterministically (sorted-key JSON) and hashed into
  a **chained** per-message hash ``h_i = sha256(h_{i-1} + message_i)``, so ``h_n-1``
  identifies the whole chain up to the last message. The identity rule "hash the
  history, excluding the turn being newly dispatched" is then what a continuation
  naturally does: it resumes a known conversation from its stored deepest hash.
- Messages group into message-aligned **prefix blocks** (~``conv_block_chars``
  canonical characters); the block-end chain hashes form the nodes of the prefix
  tree. Matching leading blocks mirrors engine prefix-cache affinity: fork siblings
  share nodes (they interleave cheaply), disjoint chains share none (full re-prefill).
- A mutated history (system-prompt or agents.md rewrite, session compaction)
  re-identifies as a **new** conversation: the shared leading-block depth collapses
  — which is physically correct, because the engine's cache collapses at the same
  point. The matched depth is still logged, so analytics can follow the ancestry.

Semantics:
- A request whose chain extends a known conversation's chain **resumes** it: stable
  ``conversation_id``, ``turn_no`` increments only on genuinely new content (an
  identical re-send is the same turn, not a new one).
- A request that resumes nothing — a fork, a mutation/compaction, a different
  (key, model) owner, or an expired conversation — opens a **new** identity whose
  ``prefix_blocks`` records how much known tree it shares.
- Conversations live in memory only, like pins and the last-used model signal, and
  age out on ``conv_ttl_s`` idle. A conversation returning after expiry re-identifies
  with fresh turns: its KV is gone from the engine anyway, and the lapsed identity
  described a cache that no longer exists.
- Instrument only: nothing in routing reads any of this, and Phase 1 changes no
  dispatch decision. With ``conv_telemetry_enabled`` off nothing is hashed at all and
  the RequestLog identity columns stay NULL — never a fabricated 0 (#66 discipline).

Cost: Phase 1 hashes the full chain per request. sha256 runs at roughly GB/s and
``max_request_body_bytes`` bounds the body, so even a 400 KB conversation costs
single-digit milliseconds — noise against the minute-long prefills this instrument
exists to make rarer. The stored block hashes let a later phase resume hashing from
the known prefix (O(new content)), the incremental form the #165 design describes.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from hashlib import sha256

from ..config import get_settings

_SEED = "lr165v1"  # domain separator: identity hashes mean "chain under this rule"
_MAX_CONVS = 2048  # defensive ceiling on tracked conversations
_MAX_NODES = 131_072  # defensive ceiling on prefix-tree nodes
_SWEEP_LOOKUPS = 256  # lazy-expiry cadence


@dataclass
class ConvIdentity:
    """What a lookup knows about the request's conversation; mirrors the RequestLog columns."""

    conversation_id: str
    turn_no: int
    prefix_blocks: int
    chain_chars: int


@dataclass
class _Conv:
    conversation_id: str
    owner: tuple[int | None, str | None]  # (key_id, model_requested) multiplexing identity
    last_hash: str  # chained hash of the deepest message this conversation has been seen at
    block_ends: list[str]  # chain hashes at its completed block boundaries (its tree nodes)
    turn_no: int
    last_seen: float


def _canonical(message: object) -> str | None:
    """Deterministic serialization of one message: sorted keys, compact separators, so field
    ordering or formatting variations cannot split a conversation. An unserializable message
    yields None — the request's identity then stays NULL rather than being guessed (#66)."""
    try:
        return json.dumps(message, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return None


class ConversationRegistry:
    """In-memory conversation identity for the instrumented request path (#165 Phase 1)."""

    def __init__(self) -> None:
        # (key_id, model_requested) -> conversation ids that owner multiplexes
        self._by_owner: dict[tuple[int | None, str | None], list[str]] = {}
        self._convs: dict[str, _Conv] = {}
        # block-end chain hash -> last_seen: the prefix tree itself
        self._nodes: dict[str, float] = {}
        self._lookups = 0

    def lookup(
        self,
        key_id: int | None,
        model: str | None,
        messages: list[object],
        *,
        block_chars: int | None = None,
        ttl_s: float | None = None,
        now: float | None = None,
    ) -> ConvIdentity | None:
        """Identify the conversation this chat request continues, or open a new one.

        Returns None only when the chain cannot be canonicalized. ``block_chars``, ``ttl_s``
        and ``now`` are injectable for deterministic unit tests; the request path passes
        just the body facts and gets the runtime knobs plus the monotonic clock.
        """
        if not messages:
            return None
        settings = get_settings()
        block = settings.conv_block_chars if block_chars is None else block_chars
        ttl = settings.conv_ttl_s if ttl_s is None else ttl_s
        t = time.monotonic() if now is None else now

        # Chained per-message hashes and canonical lengths, in one pass over the chain.
        hashes: list[str] = []
        lens: list[int] = []
        chain_chars = 0
        for message in messages:
            canon = _canonical(message)
            if canon is None:
                return None
            chain_chars += len(canon)
            lens.append(len(canon))
            prev = hashes[-1] if hashes else _SEED
            hashes.append(sha256(f"{prev}|{canon}".encode()).hexdigest())

        # Message-aligned prefix blocks: their end hashes are the nodes of the prefix tree.
        block_ends: list[str] = []
        run = 0
        for i, length in enumerate(lens):
            run += length
            if run >= block:
                block_ends.append(hashes[i])
                run = 0

        self._lookups += 1
        if self._lookups % _SWEEP_LOOKUPS == 0:
            self._sweep(t, ttl)

        pos = {h: i for i, h in enumerate(hashes)}  # O(1) resume probes against this chain

        # Resume: the known conversation of this (key, model) whose deepest chain hash this
        # body reproduces at the deepest position. Deepest wins, which correctly prefers a
        # fork over its parent — the parent's chain is also a prefix of the fork's body.
        best: _Conv | None = None
        best_at = -1
        for cid in self._by_owner.get((key_id, model), ()):
            conv = self._convs.get(cid)
            if conv is None:
                continue
            if t - conv.last_seen > ttl:
                self._drop(conv)
                continue
            at = pos.get(conv.last_hash)
            if at is not None and at > best_at:
                best, best_at = conv, at

        if best is not None:
            # This body extends `best`'s chain through hashes[0..best_at]; every block `best`
            # had completed lies in that matched region: that is the cached prefix affinity.
            prefix = sum(1 for bh in best.block_ends if pos.get(bh, len(hashes)) <= best_at)
            if best_at + 1 < len(hashes):
                best.turn_no += 1  # genuinely new content is a new turn; an identical re-send is not
            best.last_hash = hashes[-1]
            best.block_ends = block_ends
            best.last_seen = t
            for bh in block_ends:
                self._nodes[bh] = t
            return ConvIdentity(best.conversation_id, best.turn_no, prefix, chain_chars)

        # Nothing resumed: a fork, a mutation/compaction, a different owner, or an expired
        # conversation. Walk the block tree to measure how much known prefix this chain shares.
        prefix = 0
        for bh in block_ends:
            seen = self._nodes.get(bh)
            if seen is None or t - seen > ttl:
                break
            prefix += 1
        # Owner-scoped id: the same messages sent under two keys (or two models) are two
        # conversations analytically; 64-bit truncation is collision-safe at telemetry scale.
        conv_id = sha256(f"o|{key_id}|{model}|{hashes[-1]}".encode()).hexdigest()[:16]
        conv = _Conv(conv_id, (key_id, model), hashes[-1], block_ends, 1, t)
        self._convs[conv_id] = conv
        self._by_owner.setdefault((key_id, model), []).append(conv_id)
        for bh in block_ends:
            self._nodes[bh] = t
        if len(self._convs) > _MAX_CONVS or len(self._nodes) > _MAX_NODES:
            self._sweep(t, ttl)
        return ConvIdentity(conv_id, 1, prefix, chain_chars)

    def _drop(self, conv: _Conv) -> None:
        # The conversation's tree nodes age on their own TTL: a sibling fork may still share
        # that prefix, so nodes outlive the conversation object that registered them.
        self._convs.pop(conv.conversation_id, None)
        ids = self._by_owner.get(conv.owner)
        if ids is not None:
            if conv.conversation_id in ids:
                ids.remove(conv.conversation_id)
            if not ids:
                del self._by_owner[conv.owner]

    def _sweep(self, t: float, ttl: float) -> None:
        for conv in list(self._convs.values()):
            if t - conv.last_seen > ttl:
                self._drop(conv)
        for h, seen in list(self._nodes.items()):
            if t - seen > ttl:
                del self._nodes[h]
        # Hard ceilings: TTLs aside, a runaway stream of distinct bodies must not grow the
        # registries without bound — evict the least-recently-seen until the caps hold.
        while len(self._convs) > _MAX_CONVS:
            self._drop(min(self._convs.values(), key=lambda c: c.last_seen))
        while len(self._nodes) > _MAX_NODES:
            oldest = min(self._nodes.items(), key=lambda kv: kv[1])[0]
            del self._nodes[oldest]

    def stats(self) -> tuple[int, int]:
        """(tracked conversations, tracked tree nodes) — for tests and operators."""
        return len(self._convs), len(self._nodes)

    def clear(self) -> None:
        self._by_owner.clear()
        self._convs.clear()
        self._nodes.clear()
        self._lookups = 0


conversation_registry = ConversationRegistry()
