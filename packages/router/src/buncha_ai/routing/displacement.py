"""Shadow displacement planner (#352): is a client's pin costing it its turn?

Pins and cache protection are a preference, never a guarantee (§6.4, `routing/pins.py`). The
maintainer's rule for what to do when that preference starts costing a client its turn (#352) is:
*"if it's leaving other resources under utilised for the sake of cache, then a flip to another
resource is acceptable, as long as it's within some reasonable limit so the flip flopping doesn't
occur every few seconds."*

Two facts decide that, and only one of them is measured today:

* **Saturation is measured.** #122's pin gate (`_pin_has_capacity`) and #314's startable-first order
  read the *pinned server's own counters* — free headroom, no waiters, queue not full — and drop or
  demote the pin when it cannot usefully take the request.
* **Displacement is not.** Nothing answers "is *this* client being outranked on that machine while
  another machine it is authorized to use could start right now". That is the shape the rule names:
  a `high` key taking every freed slot (§6.1 ranks it ahead) while a shared `medium` request waits
  behind it, and a second host sitting idle with the model already resident. `queued` says somebody
  is waiting; only the waiters' ranks say whether they beat *this* request, which is what
  `ServerScheduler.outranking_waiters` answers.

Like #165's Phase-2b residency shadow, this planner decides **without acting**. It runs at the
dispatch boundary on the synchronous counters the gate already trusts (#227 rule 4 — no engine call,
nothing to await), and its verdict rides the request-log row. Nothing sleeps, reorders, or moves a
client, so a deployment with the shadow on routes byte-identically to the same deployment with it
off. The verdict is the evidence #352 needs before any cache is deliberately spent: how often
displacement happens, what a flip would cost that client's prefix, and how often the limit would
have refused to move it twice.

The cooldown clock is the rule's "reasonable limit". It is per `(key, model)` — the credential's pair,
**not** the conversation `routing/pins.py` has keyed a pin on since #868, and deliberately so: move the
clock to the conversation too and a caller mints fresh windows by opening conversations, which is #208's
mistake in a new place — so one client bouncing between two machines cannot spend its cache every turn
while the rest of the fleet is untouched. Two decisions inside it are deliberate:

* The clock runs on the flips the shadow **would** have made, because that is the churn the limit
  exists to bound. Today's gate already moves a saturated client off its pin, so those flips are
  real and their cache cost is already being paid; the clock measures the shape #333's swap cooldown
  measures for engine swaps.
* A `cooldown` verdict does **not** push the deadline out. A client that stays displaced would
  otherwise have its window extended by every refusal to move it, and would never be allowed to
  move again — the opposite of the rule. Only a verdict that would move the client re-arms the
  window, which is also what keeps a client displaced on its *new* server from flipping straight
  back ("a flip must not be re-armed while the client is still being displaced", #352 item 3).

The `previous_response_id` chain is out of scope and stays a hard constraint (§6.8,
`routing/sticky.py`): its response state lives on the engine that produced it, so flipping it is a
different decision with visible consequences (#355). The dispatch path records it as `chain` rather
than ignoring it — a turn held up on a chain machine that cannot take it is exactly the evidence
that decision needs — and `decide` never sees it, because which engine holds a response is not one
of the counters this planner weighs.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from ..config import get_settings
from . import claims

# The five answers this planner gives, stored as `RequestLog.flip_verdict`. Each says *why* the
# pinned machine is or is not worth holding, so a row explains a client's move instead of only
# recording it. NULL on a row means this planner asked no question — the switch is off, the request
# had no pin (#208's keyless caller holds none), or the pinned machine could start the request this
# instant, which is the pin working as intended and nothing to weigh (#66: absent is not a verdict).
VERDICT_DISPLACED = "displaced"
"""Outranked on the pinned machine while another authorized candidate could start now, and the flip
window is clear — the flip the maintainer's rule endorses."""
VERDICT_COOLDOWN = "cooldown"
"""The same situation inside this (key, model)'s flip window: moving it again is the flip-flop the
limit exists to stop, so the answer is to wait out the outranking rather than rebuild a prefix."""
VERDICT_LOAD = "load"
"""The client is being moved off its pin with nobody outranking it — the cache is spent for
capacity, not for priority. The rule does not endorse this one, so it is counted apart."""
VERDICT_NO_ALT = "no_alt"
"""The pinned machine could not start this request this instant and no other authorized candidate
could either, so staying is the honest answer. **It says nothing about priority**: `decide` returns
this before it reads `outranking`, so a caller with nobody ahead of it and a caller waiting behind
three high-priority requests both land here (#672). The outranking count is on the shadow's log line,
not on the row, and the line is `debug` in exactly the case where it is 0."""
VERDICT_CHAIN = "chain"
"""A `previous_response_id` turn: a hard constraint (§6.8), never a flip candidate. Recorded so #355
can see how often the chain is the only thing preventing a justified flip."""

VERDICTS: tuple[str, ...] = (
    VERDICT_DISPLACED, VERDICT_COOLDOWN, VERDICT_LOAD, VERDICT_NO_ALT, VERDICT_CHAIN,
)

# The flip window (#352 item 3): (key_id, model) → a monotonic deadline, held in #476's shared clock.
# Bounded and idle-expiring like every other routing table in this package (§5 discardability) — a
# restart simply forgets the windows, and the shadow starts measuring again. What the clock contributes
# is the ceiling and the order entries leave it by. The *policy* — that only a `displaced` verdict arms a
# window, and that a `cooldown` verdict must never lengthen one — stays in `note` below, because that is
# a rule about pin flips and not a rule about deadlines.
_MAX_CLOCK_ENTRIES = 4_096
_flip_window: claims.DeadlineClock[tuple[int, str]] = claims.DeadlineClock(_MAX_CLOCK_ENTRIES)

# How many pin writes this window has refused since the process started (#643). The shadow has always
# counted its own verdicts from the ledger; what no view could say was whether the limit stopped a pin
# **moving**, because the completion path used to write the pin whatever the clock said. Counting here,
# beside the clock that made each refusal, is what lets `GET /admin/api/v1/pins` answer "is
# `pin_flip_cooldown_s` doing anything on this router" without a second source of truth (#643's
# instrument half). It is a process figure, not a window one: `cooldown_report` reads verdicts out of
# the ledger over a period, and this counts in-memory refusals since boot, which is why the two are
# reported on different routes rather than in the same dict.
_writes_held = 0


@dataclass(frozen=True)
class DisplacementDecision:
    """The counterfactual for one dispatch. `cost_ms` is the priced rebuild of the client's prefix
    on the pinned machine — what a flip would spend — and None when there is nothing to price (the
    conversation instrument is off, or this is not a chat request)."""

    verdict: str
    cost_ms: int | None


def reset() -> None:
    """Drop all flip windows, and the count of writes they held (test isolation, and a cheap
    operator reset of the limit).

    The counter resets with the windows because they are the same instrument: `reset()` is what a
    test or an operator reaches for to start the limit's evidence over, and a held-write total from
    the previous run would read as this one's.
    """
    _flip_window.clear()
    global _writes_held
    _writes_held = 0


def cooldown_remaining_s(key_id: int | None, model: str, *,
                         now: float | None = None) -> float:
    """Seconds until this (key, model) may be flipped again; 0 when no window is running.

    The shadow does not act, so this number is not a `Retry-After` and nobody waits on it: it is the
    remaining hold the acting half would refuse with, written on the shadow's log line so an operator
    can see the limit working without a flip happening.

    The key check is here rather than in the clock: a keyless caller (#208) holds no pin, and a pin is
    the only thing a flip window belongs to, so there is no pair to look up. That is this table's key
    policy, which is exactly the part #476's ruling leaves with the record.
    """
    if key_id is None:
        return 0.0
    return _flip_window.remaining_s((key_id, model), now=now)


def decide(*, key_id: int | None, model: str, pinned_id: int | None,
           pinned_startable: bool, outranking: int, alt_count: int,
           chain_chars: int | None, now: float | None = None) -> DisplacementDecision | None:
    """Weigh holding this request on its pinned server against moving it.

    Pure read: it consults the flip window and mutates nothing, the same split as the residency
    planner's `decide`/`note_dispatch`. Every argument is a fact the caller read synchronously at
    the dispatch boundary — this module never touches the scheduler, the candidate list, or an
    engine, which is what keeps it importable from `routing/` without reaching into `proxy/`.

    `pinned_startable` is #314's question asked of the pinned machine (`_can_start_now`: a slot it
    may take, no waiter ahead of it, the model resident); `alt_count` is how many *other*
    authorized candidates could start now; `outranking` is the count of live waiters on the pinned
    machine holding a strictly better rank than this request (§6.1).

    Returns None when there is no question to answer: the switch off, no pin at all, or the pinned
    machine able to start the request this instant.

    A `previous_response_id` turn never reaches here: §6.8's constraint is a fact about routing
    state (which engine holds the response), not one of these counters, so the dispatch path
    records `chain` itself rather than pretending it was weighed from startability.
    """
    settings = get_settings()
    if not settings.pin_flip_shadow_enabled or pinned_id is None:
        return None  # off, or nothing pinned: zero work, not a different answer
    now = now if now is not None else time.monotonic()
    # #165's own prefill rate prices the prefix a flip would abandon, so the two shadows quote the
    # fleet the same number rather than each inventing one. No chain size means nothing to price, and
    # nothing to price is stored absent rather than zero (#66). Since #476 that arithmetic is one
    # function in `routing/claims.py`, read the same way by the residency holds and #475's warm-wait
    # trade, so a rebuild has one price per fleet rather than one per shadow that happens to need it.
    cost_ms = int(claims.prefix_cost_ms(chain_chars, settings)) if chain_chars is not None else None

    if pinned_startable:
        return None  # the pin is working: nothing is being held up, nothing to trade
    if alt_count <= 0:
        return DisplacementDecision(VERDICT_NO_ALT, cost_ms)
    if outranking <= 0:
        return DisplacementDecision(VERDICT_LOAD, cost_ms)
    remaining = cooldown_remaining_s(key_id, model, now=now)
    if remaining > 0:
        return DisplacementDecision(VERDICT_COOLDOWN, cost_ms)
    return DisplacementDecision(VERDICT_DISPLACED, cost_ms)


def note(verdict: str | None, key_id: int | None, model: str, *,
         now: float | None = None) -> float:
    """Book one verdict on the clock and return the window it armed (0 when nothing was armed).

    Only `displaced` re-arms the window: a `cooldown` verdict is a refusal to move, and re-arming on
    it would extend the hold every time the client is refused, so a displaced client would never be
    allowed to move again. `load`, `no_alt` and `chain` flip nothing, so they book nothing either.
    """
    if verdict != VERDICT_DISPLACED or key_id is None:
        return 0.0
    window = max(0.0, get_settings().pin_flip_cooldown_s)
    if window <= 0:
        return 0.0  # a zero window means the limit is off, so nothing is armed to be measured
    now = now if now is not None else time.monotonic()
    _flip_window.arm((key_id, model), window, now=now)
    return window


def note_pin_write_held() -> int:
    """Book one pin write that a running window refused (#643).

    Called from `routing/pins.py`'s write path, which is the only place that knows a write was
    refused: the shadow's `cooldown` verdict says the planner would not move the client, and this
    says the completion path did not either. They are the same ruling seen from two sides, and the
    second side is the one an operator could not check before #643 — the ledger had the verdict and
    the pin table had the pin, with nothing joining them.

    Returns the running total so a caller can log both without a second read.
    """
    global _writes_held
    _writes_held += 1
    return _writes_held


def pin_writes_held() -> int:
    """Pin writes this process has held back, since it started or since `reset()`.

    A process figure on purpose. `cooldown_report` answers the windowed question from the ledger's
    verdict rows; this answers the live one — "has the limit bitten anything on this router since it
    came up" — which no ledger row can say because a held write produces no row at all: the request
    was served, and the only thing that happened was the pin not moving (#66: an instrument that
    records nothing is not a measurement of nothing).
    """
    return _writes_held
