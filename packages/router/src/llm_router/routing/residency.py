"""Shadow residency planner (#165 Phase 2b, and #344's priced eviction): what residency
scheduling *would* do.

Phase 1 instrumented which request continues which conversation; Phase 2a mined how
expensive that interleaving is. Phase 2b puts the decision on the live routing path
**without letting it act**: at the moment a request is about to take a slot on a server,
the planner answers the question Phase 3 will eventually ask — "would a residency window
have protected a warm conversation here, and what would that have cost and saved?" — and
the answer is recorded on the request-log row. Nothing sleeps, nothing is re-ordered: a
short-conversation server behaves byte-identically to today's fair interleaving, and
turning the shadow off costs nothing at all (§8 Phase-2 acceptance, §5 discardability).

#344 adds the other end of the same cache question, in the same shadow shape: when a
single-model machine is warm on a model this request does not want, `evict_verdict` answers
"would pushing that model out be worth the swap" — the resident is eligible only when it is
genuinely unused (#313's rule: nothing in flight, no live pin, no waiter wanting it, outside
this module's residency window), and the swap is priced with the same economics this planner
already holds against the queueing it would remove. It records the verdict and acts on none of
it; the acting commit is #344's next step, after the shadow rows say the pricing is right.

The rule it evaluates is §3's cost-gating, in the shape the design specifies:

- Only a conversation at or above the residency floor is protectable. Below it, a lost
  prefix is cheap to rebuild, so interleaving stays fair — this is the per-conversation
  side of the regime gate.
- The hold is a **horizon**, not a queue priority: the resident conversation keeps the
  engine until it has been given its missing turns (`conv_residency_window_s` plus
  `conv_residency_deficit_turns` turn costs), and the batch drains at that boundary.
  The horizon never exceeds `conv_residency_hold_cap_s`, so no request can starve —
  the window boundary is the starvation floor.
- The shadow's value estimate is the protected conversation's re-prefill
  (`chain_chars x conv_prefill_ms_per_kchar`) against the hold the interrupter would have
  paid. Phase 2a's mining measures the real rate; Phase 3 enforces only where its
  per-server verdict says enforcement pays.

State is the pair the engine cache actually belongs to — (server, model) — and it is
in-memory, bounded, and idle-expiring like the Phase-1 registry: a restart simply starts
measuring again, and no routing state depends on it.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from ..config import Settings, get_settings
from .conversation import ConvIdentity

_ALPHA = 0.4  # EMA weight on the newest turn: converges within a few turns, stays smooth
_MAX_PAIRS = 4_096  # defensive ceiling on tracked (server, model) pairs


@dataclass(frozen=True)
class ShadowDecision:
    """The counterfactual for one dispatch. `eligible` False means "no residency decision",
    which is also what the kill switch returns — off means zero work, not a different answer.
    """

    eligible: bool
    hold_ms: int | None
    saved_ms: int | None
    interrupt_id: str | None  # the resident conversation this request would have interrupted


_NO_DECISION = ShadowDecision(eligible=False, hold_ms=None, saved_ms=None, interrupt_id=None)


# #344 (#165's Phase 3): the nine answers the eviction shadow gives, stored as
# `RequestLog.shadow_evict_verdict`. Each names *why* a swap is or is not worth making, so a row
# explains a machine that was left on its resident model instead of only recording that it was
# skipped. NULL on a row means no question was asked: the switch is off, the server is not in
# single-model mode, the wanted model is already resident, or nothing else is resident at all —
# "not evaluated" rather than a verdict (#66).
#
# The first four are the ticket's "genuinely unused" test, one failure each: something in flight, a
# live pin, a waiter that wants this model (#314), or the model still inside #165's residency window.
# `cooldown` is #333's thrash timer refusing the swap, which #313's answer makes a hard condition:
# *"a load may evict an unused model, as long as it doesn't violate any of our thrash prevention
# cooldown timers."* `unknown` is the pricing half having no measurement — conversation telemetry off,
# or this pair has never served a chain — so there is nothing to price and no guess is written.
# `costly` and `evict` are the priced answer: the queue does not reach the swap's price, or it does.
VERDICT_EVICT = "evict"
VERDICT_COSTLY = "costly"
VERDICT_COOLDOWN = "cooldown"
VERDICT_UNKNOWN = "unknown"
VERDICT_WINDOW = "window"
VERDICT_WANTED = "wanted"
VERDICT_PINNED = "pinned"
VERDICT_INFLIGHT = "inflight"

EVICT_VERDICTS: tuple[str, ...] = (
    VERDICT_EVICT, VERDICT_COSTLY, VERDICT_COOLDOWN, VERDICT_UNKNOWN,
    VERDICT_WINDOW, VERDICT_WANTED, VERDICT_PINNED, VERDICT_INFLIGHT,
)

# The swap must pay for the cache it spends by at least this much — the same ratio
# `monitor/thrash.py` enforces a residency hold by (#165's Phase 3 enforce rule). Below it the queue
# does not justify rebuilding somebody's prefix, so the answer is to leave the machine alone.
_EVICT_ENFORCE_RATIO = 2.0


@dataclass(frozen=True)
class EvictionDecision:
    """The counterfactual for one candidate: would pushing `rival` out be worth the swap.

    `cost_ms` is what `rival`'s own conversation pays re-prefilling when it comes back — #165's
    prefill rate over the chain the residency planner measured for that pair — and None when there is
    no measurement to price with. `saved_ms` is the queueing the swap removes: the wait already
    accrued on this server by requests wanting the model this candidate serves. `waiters` is how many
    of them there are, because the same milliseconds mean different things at one request and at
    twenty.
    """

    verdict: str
    rival: str
    cost_ms: int | None
    saved_ms: int | None
    waiters: int



@dataclass
class _Resident:
    """The conversation currently holding (or last holding) this pair's engine cache."""

    conv_id: str
    chain_chars: int
    dispatched_at: float
    finished_at: float | None
    turn_ms: float | None  # EMA of this conversation's own served turn latency


@dataclass
class _Pair:
    resident: _Resident | None = None


class ResidencyPlanner:
    """Per-(server, model) shadow state: who last ran, how big they are, what a turn costs them."""

    def __init__(self) -> None:
        self._pairs: dict[tuple[int, str], _Pair] = {}

    def clear(self) -> None:
        """Drop all shadow state (test isolation, and a cheap operator reset)."""
        self._pairs.clear()

    def decide(self, server_id: int, model: str, conv: ConvIdentity | None,
               *, now: float | None = None) -> ShadowDecision:
        """Would dispatching `conv` here interrupt a conversation worth protecting?

        Read-only: consults shadow state, mutates nothing, and cannot change an admission.
        """
        settings = get_settings()
        if not settings.conv_shadow_enabled or conv is None:
            return _NO_DECISION  # off, or the body carried no conversation identity: zero work
        now = now if now is not None else time.monotonic()
        resident = self._live_resident(server_id, model, now)
        if resident is None:
            # Nothing warm to protect on this pair yet, or idle past the resumability window: its
            # cache is gone in physical reality, so there is no residency left to defend.
            return _NO_DECISION
        if resident.conv_id == conv.conversation_id:
            return _NO_DECISION  # a continuation of the resident chain: nothing interrupted
        if resident.chain_chars < settings.conv_residency_floor_chars:
            return _NO_DECISION  # below the calibrated floor: rebuilding it is cheap (§3)

        turn_ms = resident.turn_ms
        if turn_ms is None:
            # No turn sample yet: a cache-deficit conversation pays roughly its own
            # re-prefill per turn, which is the cost the deficit turns are counted in.
            turn_ms = resident.chain_chars / 1000.0 * settings.conv_prefill_ms_per_kchar

        remaining_ms = _horizon_ms(resident, settings) - (now - _ref(resident)) * 1000.0
        if remaining_ms <= 0:
            return _NO_DECISION  # the window has elapsed: fair interleaving resumes (§3)

        cap_ms = settings.conv_residency_hold_cap_s * 1000.0
        # The interrupter would wait out the horizon plus the resident's in-flight turn — the
        # batch drains at the boundary, it is not cut off mid-turn (no mid-turn preemption).
        hold_ms = int(min(remaining_ms + turn_ms, cap_ms))
        saved_ms = int(resident.chain_chars / 1000.0 * settings.conv_prefill_ms_per_kchar)
        return ShadowDecision(True, hold_ms, saved_ms, resident.conv_id)

    def _live_resident(self, server_id: int, model: str, now: float) -> _Resident | None:
        """The resident this pair still has a cache for, with #165's idle-expiry applied.

        Shared by `decide` and the #344 eviction read so both answer "is anything resident here?" from
        one rule: a pair idle past `conv_ttl_s` has lost its cache in physical reality, so the entry
        is dropped and there is nothing left to protect or to evict (mirrors the Phase-1 identity
        rule).
        """
        key = (server_id, model)
        pair = self._pairs.get(key)
        if pair is None or pair.resident is None:
            return None
        resident = pair.resident
        ref = resident.finished_at if resident.finished_at is not None else resident.dispatched_at
        if (now - ref) > get_settings().conv_ttl_s:
            self._pairs.pop(key, None)
            return None
        return resident

    def protection_left_ms(self, server_id: int, model: str, *,
                           now: float | None = None) -> float | None:
        """How much of this pair's residency window is still running, or None if there is none.

        #344's "outside the residency window" condition, asked of a model this request is *not*
        continuing: the window #165 would hold a conversation in is exactly the period during which
        that model is not free to push out. Below the residency floor the hold is not worth having
        (§3), so a small resident is not protected and eviction may price it; past the horizon fair
        interleaving resumes, which is also the answer here.
        """
        settings = get_settings()
        now = now if now is not None else time.monotonic()
        resident = self._live_resident(server_id, model, now)
        if resident is None or resident.chain_chars < settings.conv_residency_floor_chars:
            return None  # nothing resident, or below the floor where a hold is worth having (§3)
        left_ms = _horizon_ms(resident, settings) - (now - _ref(resident)) * 1000.0
        return left_ms if left_ms > 0 else None

    def evict_verdict(self, server_id: int, rival: str, *, rival_inflight: int,
                      rival_pinned: bool, rival_waiters: int, wanted_waiters: int,
                      wanted_waited_s: float, cooldown: str,
                      now: float | None = None) -> EvictionDecision | None:
        """Would pushing `rival` out to load the wanted model be worth the swap (#344)?

        Evaluation only, the same contract `decide` keeps: it reads the residency pair and the facts
        the caller gathered at the dispatch boundary, mutates nothing, and cannot change an admission.
        It is deliberately handed those facts rather than reaching for the scheduler, the pin table or
        #333's guard itself — `routing/` does not decide which of them a caller has already consulted,
        and the candidate walk has all of them in hand at this point.

        The order is the ticket's rule, cheapest test first: **"genuinely unused"** (in flight →
        pinned → wanted by a waiter → inside its residency window), then **#333's thrash timer**
        (#313's answer makes that a hard condition, not a preference), then the **price**. A verdict
        that fails a condition carries no price, because nothing was weighed.

        `wanted_waited_s` is the *seconds* the caller read from `ServerScheduler.wait_facts` — the
        summed accrued wait of the live waiters on this machine wanting the wanted model — and it is
        converted to milliseconds here because the ledger column is a duration in ms, like every other
        timing column on the row.
        """
        settings = get_settings()
        if not settings.model_evict_shadow_enabled:
            return None  # off: zero work, not a different answer (#66)
        now = now if now is not None else time.monotonic()
        if rival_inflight > 0:
            return EvictionDecision(VERDICT_INFLIGHT, rival, None,
                                    int(wanted_waited_s * 1000), wanted_waiters)
        if rival_pinned:
            return EvictionDecision(VERDICT_PINNED, rival, None,
                                    int(wanted_waited_s * 1000), wanted_waiters)
        if rival_waiters > 0:
            return EvictionDecision(VERDICT_WANTED, rival, None,
                                    int(wanted_waited_s * 1000), wanted_waiters)
        if self.protection_left_ms(server_id, rival, now=now) is not None:
            return EvictionDecision(VERDICT_WINDOW, rival, None,
                                    int(wanted_waited_s * 1000), wanted_waiters)
        if cooldown:
            return EvictionDecision(VERDICT_COOLDOWN, rival, None,
                                    int(wanted_waited_s * 1000), wanted_waiters)

        # Priced, and only from a measurement: the chain the residency planner saw on this pair is
        # what a pushed-out conversation would rebuild, and telemetry off means that number does not
        # exist. Guessing a size would put a price in the ledger nobody measured (#66).
        resident = self._live_resident(server_id, rival, now)
        saved_ms = int(wanted_waited_s * 1000)
        if resident is None or resident.chain_chars <= 0:
            return EvictionDecision(VERDICT_UNKNOWN, rival, None, saved_ms, wanted_waiters)
        cost_ms = int(resident.chain_chars / 1000.0 * settings.conv_prefill_ms_per_kchar)
        verdict = VERDICT_EVICT if saved_ms >= _EVICT_ENFORCE_RATIO * cost_ms else VERDICT_COSTLY
        return EvictionDecision(verdict, rival, cost_ms, saved_ms, wanted_waiters)

    def note_dispatch(self, server_id: int, model: str, conv: ConvIdentity | None,
                      *, now: float | None = None) -> None:
        """Record that `conv` has taken the pair: it is the conversation a later arrival
        would interrupt."""
        # Either shadow needs the pair table filled: #165's `decide` reads who is resident, and
        # #344's eviction price reads how big that resident's chain is. Recording while only #344 is
        # on therefore costs memory and changes nothing `decide` can see — it is gated separately.
        settings = get_settings()
        if not (settings.conv_shadow_enabled or settings.model_evict_shadow_enabled) or conv is None:
            return
        now = now if now is not None else time.monotonic()
        self._pairs[(server_id, model)] = _Pair(resident=_Resident(
            conv_id=conv.conversation_id, chain_chars=conv.chain_chars,
            dispatched_at=now, finished_at=None, turn_ms=None,
        ))
        if len(self._pairs) > _MAX_PAIRS:
            self._evict(now)

    def note_completion(self, server_id: int, model: str, conv_id: str | None, *,
                        ok: bool, latency_ms: int, now: float | None = None) -> None:
        """Record the end of a turn: it re-warms the resident chain and supplies the turn-cost
        sample the horizon is built from. The residency clock moves on every attempt — the pair
        starts owing its turns whenever it last used the engine, served or not — but only served
        turns feed the EMA, because a failed attempt produced no work worth defending."""
        settings = get_settings()
        if not (settings.conv_shadow_enabled or settings.model_evict_shadow_enabled) or conv_id is None:
            return
        now = now if now is not None else time.monotonic()
        pair = self._pairs.setdefault((server_id, model), _Pair())
        resident = pair.resident
        if resident is None or resident.conv_id != conv_id:
            resident = _Resident(conv_id=conv_id, chain_chars=0, dispatched_at=now,
                                 finished_at=now, turn_ms=None)
            pair.resident = resident
        else:
            resident.finished_at = now
        if ok and latency_ms > 0:
            resident.turn_ms = latency_ms if resident.turn_ms is None else (
                (1 - _ALPHA) * resident.turn_ms + _ALPHA * latency_ms
            )

    def _evict(self, now: float) -> None:
        """Keep the shadow table bounded: drop idle pairs, then the least recently active."""
        ttl = get_settings().conv_ttl_s
        for key, pair in list(self._pairs.items()):
            resident = pair.resident
            if resident is None:
                self._pairs.pop(key, None)
                continue
            ref = resident.finished_at if resident.finished_at is not None else resident.dispatched_at
            if (now - ref) > ttl:
                self._pairs.pop(key, None)
        if len(self._pairs) > _MAX_PAIRS:
            surplus = len(self._pairs) - _MAX_PAIRS
            oldest = sorted(self._pairs.items(), key=lambda kv: _last_active(kv[1]))[:surplus]
            for key, _pair in oldest:
                self._pairs.pop(key, None)


def _ref(resident: _Resident) -> float:
    """The moment this resident's residency clock runs from: its last completion, or its dispatch."""
    return resident.finished_at if resident.finished_at is not None else resident.dispatched_at


def _horizon_ms(resident: _Resident, settings: Settings) -> float:
    """The protection horizon in milliseconds: #165's window plus the deficit turns, at the cap.

    One function because `decide` (#165's hold) and `protection_left_ms` (#344's eviction condition)
    ask the same question from opposite ends, and two copies of the horizon would drift the moment
    one of the three residency settings moved.
    """
    turn_ms = resident.turn_ms
    if turn_ms is None:
        turn_ms = resident.chain_chars / 1000.0 * settings.conv_prefill_ms_per_kchar
    horizon_s = settings.conv_residency_window_s + settings.conv_residency_deficit_turns * (
        turn_ms / 1000.0
    )
    return min(horizon_s, settings.conv_residency_hold_cap_s) * 1000.0


def _last_active(pair: _Pair) -> float:
    if pair.resident is None:
        return 0.0
    return _ref(pair.resident)


residency_planner = ResidencyPlanner()
