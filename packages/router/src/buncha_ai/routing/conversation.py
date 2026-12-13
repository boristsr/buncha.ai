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
- Two rules decide what the registry is allowed to forget (#629, ruled 2026-12-13). **A conversation
  under a live residency claim is not evictable**: neither the idle window nor a defensive ceiling
  takes it, because a claim only means something while the identity it protects still exists. **An
  identity a ceiling did take may be resumed**: the registry keeps the three facts a continuation of
  that chain needs — its id, the turn it stood at, and the deepest chain hash a continuation
  reproduces — so the chain's next turn continues it instead of opening a new identity at turn 1
  beside 26 known prefix blocks, which is #442's self-contradictory row. Nothing is inferred here:
  a mutation or a fork does not reproduce the hash the evicted chain ended at, so #165 §2's rule that
  a rewritten history is a new conversation is untouched, and an identity that *expired* writes no
  such record because its cache expired with it.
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
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256

from ..config import get_settings
from ..logging_config import get_logger

log = get_logger("conversation")

_SEED = "lr165v1"  # domain separator: identity hashes mean "chain under this rule"
_MAX_CONVS = 2048  # defensive ceiling on tracked conversations
_MAX_NODES = 131_072  # defensive ceiling on prefix-tree nodes
_MAX_RECALLS = 16_384  # #629: ceiling on the records a ceiling eviction leaves behind
_SWEEP_LOOKUPS = 256  # lazy-expiry cadence


@dataclass
class ConvIdentity:
    """What a lookup knows about the request's conversation; mirrors the RequestLog columns."""

    conversation_id: str
    turn_no: int
    prefix_blocks: int
    chain_chars: int


# What a caller-supplied `previous_response_id` contributed to one row's identity (#514).
# #476's ruling: "Should `previous_response_id` feed conversation identity? Yes: a supplied parent
# counts as evidence." The four verdicts are the whole vocabulary, and all four describe the *row*:
# none of them is read by a pin, a lease, a residency hold or a candidate, and §6.8's hard route is
# decided in `routing/sticky.py` without consulting any of them.
PARENT_VERDICTS = ("confirmed", "resolved", "diverged", "unseen")


@dataclass
class ParentEvidence:
    """The router's own record of the conversation a named parent belongs to.

    Built only from a `ResponseState` this caller owns and that actually has an identity recorded on
    it — so an id the router has never seen, an expired one, or another key's id carries nothing here
    (#141: an id is not a credential). `turn_no` is the parent's own turn, which the resolution reads
    as one less than this turn's.
    """

    conversation_id: str
    turn_no: int


@dataclass
class IdentityResolution:
    """Which conversation this request's row will name, and what the named parent contributed to it.

    `prefix_blocks` and `chain_chars` always describe the body the router itself read — the fingerprint
    of what was sent — so a row whose verdict is `diverged` still shows the chain the router recognised
    in the body it was arguing about, and a row with nothing to fingerprint (`resolved` from no body at
    all) leaves both NULL rather than borrowing the parent's size it cannot see (#66).
    """

    conversation_id: str | None
    turn_no: int | None
    prefix_blocks: int | None
    chain_chars: int | None
    parent_verdict: str | None


def resolve_identity(inferred: ConvIdentity | None, parent: ParentEvidence | None, *,
                     named_parent: bool) -> IdentityResolution:
    """Combine what the messages say with what the caller says, as evidence rather than proof.

    The rule, in the order it decides:

    * no parent named → the inferred identity, verdict NULL. Nothing changed, and NULL is not "agreed".
    * parent named, no usable record of it → the inferred identity, verdict `unseen`. A parent the
      router has never seen is still a fact about this request, and still not an identity: inventing one
      from an unrecorded id would let any caller mint conversations, which is the same mistake #208
      closed for anonymous traffic.
    * parent's conversation is the one the fingerprint already found → `confirmed`. The corroboration is
      the point of recording it: a later reader can tell an identity two sources agree on from one the
      router guessed.
    * the inference is **ambiguous** — nothing to read at all, or a brand-new identity that resumed no
      known chain and shares no known prefix → the identity follows the caller and continues the
      parent's turn: `resolved`. This is the shape #442 was about: a body carrying only the new turn, or
      a short or re-worded one, says nothing about what it continues, and the caller has just said.
      Nothing is being overruled here, because there was nothing to overrule — the router had no
      inference of its own, and a chain whose first link was read from a `messages` body now hands its
      children an identity through its own records. Since #629 one population has moved out of this
      branch: a chain that reproduces an identity a ceiling eviction took is now a **resumption** of
      that identity rather than a new one, so the router has an inference of its own again and a parent
      that disagrees with it reads `diverged`. The branch keeps exactly the population it was written
      for — a body the router could read nothing about.
    * parent and a **firm** inference disagree → the inferred identity stands and the disagreement is
      the verdict: `diverged`. This is the exact edge "evidence, not proof" rules. A parent the caller
      named corroborates an inference and fills a gap; it does not outvote a chain the router itself
      recognised, because a string the caller typed is not a fact about this body's history — it is a
      claim about one, and #141 already ruled that an id is not a credential. #442's finding is served
      by the record rather than by the override: the row shows that the caller's chain and the router's
      chain were not the same chain, which is the measurement that ticket asked for. What a divergence
      costs nobody: this function reads values and writes none, so both identities keep their own
      registry record and neither gains a hold, a pin or a defence from the verdict.

    Pure by construction: it takes the inferred identity and the parent record as values, mutates
    neither registry nor argument, and can be tested without a fleet.
    """
    if not named_parent:
        return IdentityResolution(
            inferred.conversation_id if inferred else None,
            inferred.turn_no if inferred else None,
            inferred.prefix_blocks if inferred else None,
            inferred.chain_chars if inferred else None,
            None)
    if parent is None:
        return IdentityResolution(
            inferred.conversation_id if inferred else None,
            inferred.turn_no if inferred else None,
            inferred.prefix_blocks if inferred else None,
            inferred.chain_chars if inferred else None,
            "unseen")
    if inferred is not None and inferred.conversation_id == parent.conversation_id:
        return IdentityResolution(inferred.conversation_id, inferred.turn_no,
                                  inferred.prefix_blocks, inferred.chain_chars, "confirmed")
    # The two cases #476's ruling separates. An inference that resumed nothing — a brand-new identity
    # sharing no known prefix — is the router guessing, which is exactly where #442 says the guess can
    # be wrong; a body carrying only the new turn says nothing about what it continues, and the caller
    # has just said. An inference that resumed a known chain, or found known prefix under it, is the
    # router's own evidence about this conversation, and a parent that disagrees with *that* is a
    # contradiction the row has to show rather than a gap it gets to fill.
    ambiguous = inferred is None or (inferred.turn_no == 1 and inferred.prefix_blocks == 0)
    if ambiguous:
        return IdentityResolution(
            parent.conversation_id, parent.turn_no + 1,
            inferred.prefix_blocks if inferred else None,
            inferred.chain_chars if inferred else None,
            "resolved")
    return IdentityResolution(
        inferred.conversation_id, inferred.turn_no,
        inferred.prefix_blocks, inferred.chain_chars, "diverged")


@dataclass
class _Conv:
    conversation_id: str
    owner: tuple[int | None, str | None]  # (key_id, model_requested) multiplexing identity
    last_hash: str  # chained hash of the deepest message this conversation has been seen at
    block_ends: list[str]  # chain hashes at its completed block boundaries (its tree nodes)
    turn_no: int
    last_seen: float


@dataclass
class _Recall:
    """What a ceiling eviction leaves in the tree so its chain can come back (#629).

    Keyed by ``last_hash``: the chained hash this conversation was last seen at. That key is what
    makes the record safe. A continuation reproduces it — that is exactly what "extends this
    conversation" means to `lookup` — while a mid-chain mutation or a sibling fork does not, so
    resuming from a recall cannot re-name a rewritten history as the conversation it diverged from
    (#165 §2 stays ruled, and #629's ruling says so explicitly).

    `turn_no` is the turn the chain stood at when it was taken, not one derived afterwards: it is the
    number #442's row contradicted itself about, and the reason the row was self-contradictory is that
    the count lived on the conversation object while the prefix it implies lived in the tree.
    """

    last_seen: float
    owner: tuple[int | None, str | None]
    conversation_id: str
    turn_no: int


def chain_from_body(payload: dict, *, conversation_surface: bool) -> list[object] | None:
    """The conversation this body carries, whatever wire shape it arrived in (#514).

    #165's fingerprint read `messages`, which is a Chat-Completions and `/v1/messages` field. A
    `/v1/responses` turn carries `input` instead — a string, or a list of items — and so the surface
    that *owns* `previous_response_id` was the one surface whose turns had no conversation identity to
    carry. That is why the parent evidence #514 adds had nothing to attach to: a chain's first link has
    to have an identity before a later turn can be told it continues one.

    `conversation_surface` says whether the route this body arrived on is one whose body *is* a
    conversation. It is not a detail: `input` is the text to embed on `/v1/embeddings` and the new turn
    of a chat on `/v1/responses`, and a field only means what the surface that defines it says it means.
    Reading an embeddings body as a one-turn conversation would give every embedding request a
    conversation identity and a turn count, which is the fabricated-identity mistake #208 closed for
    keyless traffic wearing a different hat. `messages` is read on any route, exactly as before #514.

    Shapes, in the order they are read:

    * `messages` — a list of objects, unchanged: the same canonical bytes as before #514, so every
      existing identity witness is byte-identical.
    * `input` as a string — one user turn. This is what a client that carries only the new turn sends,
      and it is deliberately *not* read as a continuation: the history lives on the machine holding the
      parent, and `resolve_identity` decides whether the caller's parent resolves it.
    * `input` as a list — the items themselves. They are canonicalized exactly like messages
      (sorted keys, compact JSON), so a re-sent history under `input` resumes the same conversation,
      which is the `messages+items` shape #355's `routing/chain_shadow` prices a replay of.

    None means "this body carries no conversation the fingerprint can read" — a multipart upload, a
    moderation body, an `input` of a type nothing here can canonicalize. That is the existing NULL
    discipline, not a zero (#66).
    """
    messages = payload.get("messages")
    if isinstance(messages, list) and messages and all(isinstance(m, dict) for m in messages):
        return messages
    if not conversation_surface:
        return None
    items = payload.get("input")
    if isinstance(items, str):
        return [{"role": "user", "content": items}] if items else None
    if isinstance(items, list) and items and all(isinstance(i, dict) for i in items):
        return items
    return None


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
        # Why the registry shrank (#442). The ledger cannot tell these apart: a conversation that
        # expired, and a conversation the instrument evicted while its caller was still mid-chain,
        # both appear as turn 1 with a deep `conv_prefix_blocks`. They mean opposite things. TTL
        # expiry is the instrument working as designed — the chain's engine cache is gone by then;
        # a ceiling eviction is the instrument forgetting a conversation that was still warm, and is
        # the one identity-churn cause an operator can act on (raise the ceiling, or accept the
        # churn). Recorded apart so the difference is a reading rather than an inference.
        self._convs_expired = 0
        self._convs_capped = 0
        self._nodes_expired = 0
        self._nodes_capped = 0
        # #629: what a ceiling eviction left behind, keyed by the evicted chain's deepest hash.
        self._recalls: dict[str, _Recall] = {}
        self._convs_recalled = 0
        # #629: who to ask whether a conversation is under a live residency claim. Set once at import
        # by `routing/residency.py`, which is the only module that knows what a claim is; the registry
        # never imports it. None means nobody to ask, which is exactly the pre-#629 behaviour: every
        # conversation is evictable, and the ceilings hold as tightly as they always did.
        self._hold_source: Callable[[], set[str]] | None = None
        # True when the last sweep could not reach `max_convs` because every candidate was under a
        # live claim — the state the rule intends, and the reason `lookup` must not sweep again on
        # every request afterwards.
        self._convs_cap_held_open = False

    def set_hold_source(self, source: Callable[[], set[str]] | None) -> None:
        """Say who answers "is this conversation under a live residency claim?" (#629).

        A reader rather than a registration list, so the dependency stays one-way: this module never
        learns what a residency horizon or a floor is, it only agrees not to forget what somebody else
        is still defending. The source is called while dropping something and once per sweep — never
        once per request, which is the whole reason the answer is a set of ids and not a predicate.
        """
        self._hold_source = source

    def _held_ids(self) -> set[str]:
        """The conversations a live residency claim protects; empty when nobody could be asked.

        A failing source is reported, not swallowed quietly: an exception here means the ceilings are
        about to take conversations the planner is still defending, which is the failure #629 rules
        out. `snapshot` says separately whether a source is wired at all, so "nothing is claimed" and
        "nobody was asked" stay two readings rather than one zero (#66).
        """
        if self._hold_source is None:
            return set()
        try:
            return self._hold_source()
        except Exception as exc:  # identity is never allowed to break a request (#165)
            log.warning("residency_hold_source_failed", error=type(exc).__name__)
            return set()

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
        held: set[str] | None = None  # asked once per lookup, and only if something below is idle out
        for cid in self._by_owner.get((key_id, model), ()):
            conv = self._convs.get(cid)
            if conv is None:
                continue
            # Idle past the window is normally the instrument being right: the engine's cache for this
            # chain is gone by now. A live residency claim says otherwise — the planner is still
            # defending this pair's cache — so dropping the identity would leave a claim protecting a
            # conversation nobody remembers, and its holder's next turn would resume cold (#629).
            if t - conv.last_seen > ttl:
                if held is None:
                    held = self._held_ids()
                if conv.conversation_id not in held:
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

        # #629 before opening a new identity: does this body reproduce a chain a ceiling eviction
        # took? Deepest wins, as the resume loop above does, and the key is the evicted conversation's
        # own deepest hash — so a continuation of that chain resumes it, while a mutation or a sibling
        # fork, which by definition does not reproduce that hash, still opens a fresh identity. This
        # is the whole of #442's contradiction: the row could see 26 known prefix blocks and say turn 1
        # at the same time because the turn count lived on the object the ceiling had just taken.
        recall: _Recall | None = None
        recall_at = -1
        for i in range(len(hashes) - 1, -1, -1):
            rec = self._recalls.get(hashes[i])
            if rec is None or rec.owner != (key_id, model) or t - rec.last_seen > ttl:
                continue
            recall, recall_at = rec, i
            break

        if recall is not None:
            turn = recall.turn_no
            if recall_at + 1 < len(hashes):
                turn += 1  # the resume path's own rule: new content is a turn, an identical re-send is not
            del self._recalls[hashes[recall_at]]
            self._convs_recalled += 1
            resumed = _Conv(recall.conversation_id, (key_id, model), hashes[-1], block_ends, turn, t)
            for bh in block_ends:
                self._nodes[bh] = t
            self._track(resumed, t, ttl)
            return ConvIdentity(recall.conversation_id, turn, prefix, chain_chars)

        # Owner-scoped id: the same messages sent under two keys (or two models) are two
        # conversations analytically; 64-bit truncation is collision-safe at telemetry scale.
        conv_id = sha256(f"o|{key_id}|{model}|{hashes[-1]}".encode()).hexdigest()[:16]
        opened = _Conv(conv_id, (key_id, model), hashes[-1], block_ends, 1, t)
        for bh in block_ends:
            self._nodes[bh] = t
        self._track(opened, t, ttl)
        return ConvIdentity(conv_id, 1, prefix, chain_chars)

    def _track(self, conv: _Conv, t: float, ttl: float) -> None:
        """Put a conversation on the registry and on its owner's list, then enforce the ceilings."""
        self._convs[conv.conversation_id] = conv
        ids = self._by_owner.setdefault(conv.owner, [])
        if conv.conversation_id not in ids:
            ids.append(conv.conversation_id)
        self._enforce_caps(t, ttl)

    def _enforce_caps(self, t: float, ttl: float) -> None:
        """Bring the registries back under their ceilings, unless a live claim is holding one open.

        The blocked case is the state #629 rules in: every conversation past `max_convs` is under a
        residency claim, so the ceiling is held open on purpose, and it is bounded by the number of
        claims (one per machine-and-model pair), not by the request rate. The flag is what stops a
        lookup from sweeping on every request afterwards — a sweep that cannot shed anything is work
        with no outcome. The state is re-checked once the registry has grown another `_SWEEP_LOOKUPS`
        entries past the ceiling, the same cadence as the lazy expiry sweep, so a claim ending does
        not leave the ceiling open forever.
        """
        if len(self._nodes) > _MAX_NODES:
            self._sweep(t, ttl)
            return
        if len(self._convs) > _MAX_CONVS and (not self._convs_cap_held_open
                                              or len(self._convs) > _MAX_CONVS + _SWEEP_LOOKUPS):
            self._sweep(t, ttl)

    def _drop(self, conv: _Conv, *, capped: bool = False) -> None:
        # The conversation's tree nodes age on their own TTL: a sibling fork may still share
        # that prefix, so nodes outlive the conversation object that registered them.
        # `capped` is the difference between #442's two stories and is the only place the ledger
        # cannot see it, so it travels as an argument rather than being inferred by a caller.
        if capped:
            self._convs_capped += 1
            # #629: leaving the id and the turn behind is the ruling's second half. A ceiling eviction
            # is the registry forgetting a chain that was still warm, and the continuation of that
            # chain used to arrive to an empty registry and open a new identity at turn 1 — #442's row.
            # Keyed by the hash the chain ended at, which only a continuation reproduces.
            self._recalls[conv.last_hash] = _Recall(conv.last_seen, conv.owner,
                                                    conv.conversation_id, conv.turn_no)
            if len(self._recalls) > _MAX_RECALLS:
                oldest = min(self._recalls.items(), key=lambda kv: kv[1].last_seen)[0]
                del self._recalls[oldest]
        else:
            self._convs_expired += 1
            # An expiry leaves no recall: the idle window is the instrument deciding the engine's cache
            # for this chain is gone, so resuming the old turn count would describe a warm prefix that
            # no longer exists. #442's two endings stay two different behaviours, not two spellings.
            rec = self._recalls.get(conv.last_hash)
            if rec is not None and rec.conversation_id == conv.conversation_id:
                del self._recalls[conv.last_hash]  # only this conversation's own record, never another owner's
        self._convs.pop(conv.conversation_id, None)
        ids = self._by_owner.get(conv.owner)
        if ids is not None:
            if conv.conversation_id in ids:
                ids.remove(conv.conversation_id)
            if not ids:
                del self._by_owner[conv.owner]

    def _sweep(self, t: float, ttl: float) -> None:
        held = self._held_ids()
        for conv in list(self._convs.values()):
            # #629: a conversation under a live residency claim is not evictable, idle window included.
            # The claim ends on the planner's own bounds, so this is a stay, not an extension: the next
            # sweep after the claim lapses drops it exactly as this one would have.
            if t - conv.last_seen > ttl and conv.conversation_id not in held:
                self._drop(conv)
        for h, seen in list(self._nodes.items()):
            if t - seen > ttl:
                del self._nodes[h]
                self._nodes_expired += 1
        for h, rec in list(self._recalls.items()):
            if t - rec.last_seen > ttl:
                del self._recalls[h]
        # Hard ceilings: TTLs aside, a runaway stream of distinct bodies must not grow the
        # registries without bound — evict the least-recently-seen until the caps hold.
        self._convs_cap_held_open = self._cap_convs(held)
        while len(self._nodes) > _MAX_NODES:
            oldest = min(self._nodes.items(), key=lambda kv: kv[1])[0]
            del self._nodes[oldest]
            self._nodes_capped += 1

    def _cap_convs(self, held: set[str]) -> bool:
        """Evict past the conversation ceiling; return True when a live claim stopped the cap closing.

        #629's first half, and the only place the ceiling can lawfully be over its number. The surplus
        is bounded by the claims themselves — the planner holds at most one per (server, model) pair —
        so sparing them cannot turn a defensive ceiling into an unbounded registry.
        """
        if len(self._convs) <= _MAX_CONVS:
            return False
        surplus = len(self._convs) - _MAX_CONVS
        evictable = sorted((c for c in self._convs.values() if c.conversation_id not in held),
                           key=lambda c: c.last_seen)
        for conv in evictable[:surplus]:
            self._drop(conv, capped=True)
        return len(self._convs) > _MAX_CONVS  # everything past the ceiling was under a claim

    def stats(self) -> tuple[int, int]:
        """(tracked conversations, tracked tree nodes) — for tests and operators."""
        return len(self._convs), len(self._nodes)

    def snapshot(self) -> dict[str, int]:
        """The registry's own state and its eviction history, for the routing digest (#442).

        Everything here is **process-lifetime**, not window-scoped: the registry is in-memory and the
        counters began at zero when the router started. The digest therefore has to label the line as
        such — a reader comparing it against the window's row counts above would otherwise be dividing
        one lifetime by one window.

        The split that matters is `convs_expired` against `convs_capped`. #442's finding is a
        conversation restarting at turn 1 while carrying deep known prefix, and the ledger shows that
        shape identically whether the identity aged out (expected: the chain's engine cache is gone)
        or was evicted by the ceiling while still warm (a churn the fleet is paying for and can act
        on). This is the only place the two are distinguishable.

        The four #629 figures are the other side of that: what the registry is *not allowed* to forget,
        and what that bought back. `convs_held` and `recalls` are gauges of the state right now;
        `convs_recalled` counts continuations that resumed an evicted identity instead of restarting at
        turn 1, and `convs_held_over_cap` says when the residency rule is holding the ceiling open past
        `max_convs`. `hold_wired` is 0 when nothing was ever asked — telemetry off, or a build that has
        not connected the planner — which is not the same reading as 0 conversations under a claim (#66).
        """
        held = self._held_ids()
        return {
            "convs": len(self._convs),
            "nodes": len(self._nodes),
            "max_convs": _MAX_CONVS,
            "max_nodes": _MAX_NODES,
            "lookups": self._lookups,
            "convs_expired": self._convs_expired,
            "convs_capped": self._convs_capped,
            "nodes_expired": self._nodes_expired,
            "nodes_capped": self._nodes_capped,
            "convs_held": sum(1 for cid in self._convs if cid in held),
            "convs_held_over_cap": (len(self._convs) - _MAX_CONVS
                                    if self._convs_cap_held_open and len(self._convs) > _MAX_CONVS
                                    else 0),
            "recalls": len(self._recalls),
            "convs_recalled": self._convs_recalled,
            "hold_wired": 1 if self._hold_source is not None else 0,
        }

    def clear(self) -> None:
        self._by_owner.clear()
        self._convs.clear()
        self._nodes.clear()
        self._recalls.clear()
        self._lookups = 0
        self._convs_expired = 0
        self._convs_capped = 0
        self._nodes_expired = 0
        self._nodes_capped = 0
        self._convs_recalled = 0
        self._convs_cap_held_open = False
        # `_hold_source` survives deliberately: it is wiring, not state. Clearing it here would leave
        # every later test in the module running with the ceilings closed over live residency claims,
        # which is the behaviour #629 rules out, and nobody would notice.


conversation_registry = ConversationRegistry()
