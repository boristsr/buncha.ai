# SPEC-C1's shadow half (#355): is this chained turn reconstructable from its own body?
#
# The maintainer ruled option 2 on #355 (comment 13434): the chain may yield, but **only when the
# conversation can be reconstructed**, and reconstruction is decided by looking at the request in
# hand, never by storing anything. Read as a hint the client sends so the fast path is taken — which
# is what it is to a client of OpenAI too — the condition becomes:
#
#   * the body carries the conversation → the chain is a preference;
#   * the body carries only a new turn plus an id → nothing to replay → it waits, exactly as today.
#
# That reframing is what makes the whole thing cheaper than the ticket assumed, and it also sets the
# one hard privacy boundary: **no conversation content is ever kept in the router**. The request log
# holds no bodies and the deletion vault exists precisely so nothing like this is quietly added
# later. This module reads a body that is already in memory for the request, classifies it, and
# throws it away. Nothing here is stored, and nothing here decides where the turn goes.
#
# The caveat the shadow exists for
# --------------------------------
# The ruling's own honest caveat, quoted because it is the only way this can be subtly wrong:
#
#   "The Responses API lets a client send back its own items, and a client that sends a *message*
#   history may not send the engine's reasoning and tool-call items. Replaying such a history to a
#   different machine produces a correct-looking answer that has silently lost the chain's reasoning
#   trace. So 'the body carries the conversation' is not the same as 'the body carries everything the
#   next turn needs', and the shadow has to distinguish them rather than infer reconstructability
#   from turn number alone."
#
# So the answer is not a boolean. It is a shape, and `messages` and `messages+items` are deliberately
# kept apart: the first says a replay would *look* fine and quietly drop the trace, the second says a
# replay carries it. A decision made on a boolean would have moved conversations that could not
# survive moving.
#
# Leaf module, in the shape `routing/displacement.py` set: pure classification from what the caller
# already read, no scheduler, no database, no engine, and no acting on any answer.

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass

from .startability import (
    START_HELD,
    START_LOADABLE,
    START_LOADING,
    START_QUIET,
    START_REFUSED,
    START_RESIDENT,
    START_UNKNOWN,
)

# What a chained turn's body carries. `turn_only` is today's normal agent shape: the id is the whole
# handle on the conversation, so there is nothing to replay and the turn must wait for its holder.
BODY_TURN_ONLY = "turn-only"
# A message history, but no reasoning or tool items: replayable to another machine, and the replay
# would be silently missing the chain's reasoning trace (the ruling's caveat, and the reason this is
# not collapsed into a yes).
BODY_MESSAGES = "messages"
# A message history that includes the engine's reasoning or tool items: a replay carries the trace.
BODY_MESSAGES_WITH_ITEMS = "messages+items"
# The body points at items by id instead of resending them (`item_reference`). The content is on the
# holder, so the body is not self-contained however long the history looks — the one shape where a
# history count actively misleads.
BODY_REFERENCED = "referenced"

BODY_STATES: tuple[str, ...] = (
    BODY_TURN_ONLY, BODY_MESSAGES, BODY_MESSAGES_WITH_ITEMS, BODY_REFERENCED,
)

# Item types that are *prior turns coming back* rather than the turn being asked for now. A reasoning
# item can only be history; a client cannot ask for one as its new input. `message` is handled
# separately, because a single message item is normally the new turn itself.
_REASONING_TYPES = frozenset({"reasoning", "compilation"})
_TOOL_TYPES = frozenset({
    "function_call", "function_call_output", "custom_tool_call", "custom_tool_call_output",
    "computer_call", "computer_call_output", "web_search_call", "file_search_call",
})
_REFERENCE_TYPES = frozenset({"item_reference"})


@dataclass
class ChainBody:
    """What the request in hand carries, and what rebuilding it elsewhere would cost.

    `carries` is `BODY_STATES`'s vocabulary. `carried_chars` is the canonical size of the history the
    body itself brought — the part a replay to another machine would have to re-prefill — and it is
    None when the body carries no history at all, because then the prefix worth pricing lives only on
    the holder and the router cannot see it. None there is the honest answer and never a zero (#66).
    """

    carries: str
    carried_chars: int | None

    @property
    def replayable(self) -> bool:
        """Could this turn be continued by a machine that has never seen the conversation?

        False for `turn_only` (nothing to send) and for `referenced` (the content is on a pointer).
        True for both history shapes, *including* `messages`, whose replay is lossy — this predicate
        answers "is there anything to send", and `carries` is what says whether what you can send is
        everything the next turn needs. Collapsing the two is exactly the mistake the ruling warned
        about.
        """
        return self.carries in (BODY_MESSAGES, BODY_MESSAGES_WITH_ITEMS)


def _canonical_chars(value: object) -> int:
    """The canonicalized character size of one item or instruction, for the same prefill rate the
    residency and displacement shadows price with.

    Sorted-key JSON, the same canonical form `routing/conversation` fingerprints messages with, so a
    client that reorders its keys does not present a different size to the fleet. A value that cannot
    be serialized is sized from its `repr` rather than skipped: an unknown item is still tokens on
    the wire, and pricing it as absent would understate a replay.
    """
    try:
        return len(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return len(repr(value))


def inspect(payload: object) -> ChainBody | None:
    """Classify what a Responses request in hand carries, from its body alone.

    Returns None when there is no question to answer: no payload, or a body whose `input` is neither
    a string nor a list of objects (an embeddings call, a malformed body). None means "not looked at",
    not "carries nothing".

    The newest message item is the turn being asked for now and is not history; everything else in
    `input` is prior turns coming back, which is what a replay would cost. A body with one message and
    no other items is therefore `turn_only` even though it is a list, and a body whose list is only
    reasoning or tool items is history — a client cannot ask for a reasoning item as its new turn.
    """
    if not isinstance(payload, dict):
        return None
    raw = payload.get("input")
    if raw is None:
        return None
    if isinstance(raw, str):
        # A string input is the new turn. Whatever came before it lives on the holder alone.
        return ChainBody(BODY_TURN_ONLY, None)
    if not isinstance(raw, list):
        return None
    items = [item for item in raw if isinstance(item, dict)]
    if not items:
        # An empty list, or a list of things that are not items at all, is not a turn shape. It gets
        # the same silence as an absent `input`: the router saw nothing it could classify, which is
        # kept apart from a turn that really did carry only itself (#66).
        return None

    references = any(
        (item.get("type") in _REFERENCE_TYPES) or ("id" in item and "type" not in item and "role" not in item)
        for item in items
    )
    has_items = any(
        (item.get("type") in _REASONING_TYPES) or (item.get("type") in _TOOL_TYPES) for item in items
    )
    messages = [item for item in items if item.get("type") == "message" or "role" in item]
    # Beyond a single message, the earlier ones are history: the client is resending the conversation.
    has_history = has_items or len(messages) > 1

    if references:
        # Pointing at content is not carrying it. Reported apart even when messages are also present,
        # because the history count is a lie about self-containment in exactly this shape.
        carried = None
        return ChainBody(BODY_REFERENCED, carried)
    if not has_history:
        return ChainBody(BODY_TURN_ONLY, None)
    return ChainBody(
        BODY_MESSAGES_WITH_ITEMS if has_items else BODY_MESSAGES,
        _canonical_chars(raw) + _canonical_chars(payload.get("instructions") or ""),
    )


# How able another machine is to take this chain turn, best first. `resident` is the only state that
# answers the ruling's question outright — *"could another machine have started this turn"* — so it
# leads; the rest say how far away the ability is rather than that it is absent. `quiet` and `held`
# are both "not now, and it ends at a deadline", but they end for different reasons and stay apart,
# matching `routing/startability`'s own reasoning for not folding them together.
_ALT_ABILITY: tuple[str, ...] = (
    START_RESIDENT, START_LOADING, START_LOADABLE, START_QUIET, START_HELD, START_REFUSED,
    START_UNKNOWN,
)


def best_state(states: Iterable[str]) -> str | None:
    """The most able state in `states`, or None when the caller has no machine to ask about.

    Ranking is `_ALT_ABILITY`'s order, not alphabetical and not insertion order: an aggregate that
    quietly reported "the last machine I looked at" would make a `resident` alternate disappear
    behind an `unknown` one, which is the direction a reader would get wrong.
    """
    best_rank: int | None = None
    best: str | None = None
    for state in states:
        rank = _ALT_ABILITY.index(state) if state in _ALT_ABILITY else len(_ALT_ABILITY)
        if best_rank is None or rank < best_rank:
            best_rank, best = rank, state
    return best


@dataclass(frozen=True)
class ChainShadow:
    """The four facts #355's ruling asked for, as recorded on one chained turn.

    The wait half is absent by design. A chained turn has exactly one candidate, so the row's own
    `queue_wait_ms` **is** the time it spent waiting on the machine holding its prefix; a fifth field
    repeating that would let two numbers describe one wait.

    `alt_count` NULL and `alt_count` 0 are different answers and deliberately so: NULL means the
    question was not asked, because the machine holding the chain could take the turn this instant
    and nothing was being withheld (#66). Zero means it was asked and no other machine this key may
    use offers the chain's model at all — a real and rather important finding, not a gap.
    """

    reconstructable: str
    replay_cost_ms: int | None
    alt_startable: str | None
    alt_count: int | None


def replay_cost_ms(carried_chars: int | None, prefill_ms_per_kchar: int) -> int | None:
    """Price rebuilding the carried history elsewhere, or None when there is nothing carried to price.

    The same rate the residency and displacement shadows use, so the three of them quote one fleet
    number rather than each inventing one. A `None` here is not a free replay: it is the turn whose
    prefix only the holder has, which is the case the ruling says must wait.
    """
    if carried_chars is None or prefill_ms_per_kchar <= 0:
        return None
    return int(carried_chars / 1000.0 * prefill_ms_per_kchar)
