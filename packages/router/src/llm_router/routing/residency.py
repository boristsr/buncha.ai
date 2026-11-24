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

`hold_before_dispatch` is the acting half (#439), and since #441 it does **not** evaluate the
§3 horizon described above: a conversation is defended while its turn is in flight, for
`conv_residency_grace_s` after it, and for at most `conv_residency_window_s` of unbroken
ownership. §3's arithmetic stays what `decide` and #344's window condition compute, so the
shadow's recorded history remains comparable with everything recorded before enforcement ran.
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

# The swap must pay for the cache it spends by at least this much — the same ratio #439's acting
# path enforces a residency hold by. Below it the queue does not justify rebuilding somebody's
# prefix, so the answer is to leave the machine alone.
_EVICT_ENFORCE_RATIO = 2.0


@dataclass(frozen=True)
class ResidencyHold:
    """The acting path's answer for one arrival (#439): may it take the pair, or wait.

    The planner returns None instead of this when no question was asked at all — the global switch
    off, or a body with no conversation identity — so "not evaluated" stays a different state from
    "evaluated and admitted", as every instrument column in the ledger requires (#66).

    Inside an answer, `wait_ms` None means "go now": nothing resident, this request continues the
    resident conversation, or some rule below refused a hold. A non-null `wait_ms` is how long this
    arrival is held **before** taking a slot, bounded by the hold cap, and `declined_by` names the
    rule that stopped a hold from being worth having, so a row can explain a machine that was left
    interleaving rather than only recording that it was.
    """

    wait_ms: int | None
    saved_ms: int | None
    interrupt_id: str | None
    declined_by: str | None


HOLD_DECLINED_BELOW_FLOOR = "below-floor"      # a lost prefix is cheap to rebuild (§3)
HOLD_DECLINED_CAPACITY = "over-capacity"       # the prefix cannot fit this row's context window
HOLD_DECLINED_WINDOW = "window-elapsed"        # fair interleaving has already resumed (§3)
HOLD_DECLINED_GRACE = "grace-elapsed"          # the resident finished and did not come back (#441)
HOLD_DECLINED_CAP_SPENT = "cap-spent"          # its turn has already cost the fleet the hold cap
HOLD_DECLINED_PRICE = "price"                  # the hold costs more than the cache it protects

DECLINED_BY: tuple[str, ...] = (
    HOLD_DECLINED_BELOW_FLOOR, HOLD_DECLINED_CAPACITY, HOLD_DECLINED_WINDOW,
    HOLD_DECLINED_GRACE, HOLD_DECLINED_CAP_SPENT, HOLD_DECLINED_PRICE,
)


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
    # When this conversation first took the pair *in an unbroken run of turns*: #441's acting path
    # bounds continuous ownership by `conv_residency_window_s` absolutely, which is a fact about the
    # run, not about the last turn. `dispatched_at` resets every turn and cannot answer it.
    owner_since: float = 0.0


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

    def hold_before_dispatch(self, server_id: int, model: str, conv: ConvIdentity | None, *,
                             context_length: int | None = None,
                             now: float | None = None) -> ResidencyHold | None:
        """The acting path (#439, corrected by #441): may this arrival take the pair, or wait.

        #441 measured what the first shape of this function did on a live fleet and it was not what
        the ticket meant. Two defects, both fixed here:

        * The hold length was `window_s` **plus one turn cost per missing turn**, and the turn cost
          fell back to a full re-prefill of the resident's chain whenever its EMA was empty — which it
          always was, because `note_dispatch` rebuilt the resident every turn. A 584 KB chain on a
          250 ms/kchar rate priced its own turn at 146 s, the horizon came out at 498 s, and every
          hold was therefore pinned to the `hold_cap_s` ceiling. A caller waited 299.75 s.
        * The clock ran from the resident's **last completion**, so a conversation that had finished
          and gone quiet defended its cache for as long as one still generating. Nothing released the
          wait early either: the figure was computed once and slept out, and the only exit was the
          caller hanging up.

        What acts now, which is the shape the maintainer described:

        * **In flight, protected.** While the resident's turn is running, the arrival waits. The turn
          is never cut off mid-message — there is no engine-level cancellation to do it with.
        * **Finished, then a grace.** Once its turn completes, the resident keeps the pair for
          `conv_residency_grace_s` while it thinks. Past that its claim is spent and the arrival goes
          through: holding a machine against a conversation that is not coming back defends nothing,
          and #438 measured what defending nothing costs.
        * **Ownership is capped absolutely, and the cap yields.** `conv_residency_window_s` is how long
          one conversation may hold a pair in an unbroken run, measured from when it took it, not a base
          that its turn cost inflates. Past the boundary the pair stops being defended *for* that
          conversation, including while its turn is still running: arrivals are told to go and queue,
          which puts them ahead of the owner's next turn instead of behind a re-ask that could never
          catch a gap between its turns (#446). The turn already in flight still runs to its end.
        * **The caller re-asks.** `wait_ms` is the outer bound on *this* evaluation, not a promise of
          how long the wait lasts. The caller sleeps a slice and asks again, so a pair frees the moment
          the grace expires or the turn completes rather than when a pre-computed timer says so.

        `conv_residency_deficit_turns` no longer feeds this path. It still shapes the shadow's
        counterfactual and #344's eviction window, which stay on #165's arithmetic so their history
        remains comparable; only the half that delays a request changed.

        Three rules from #439 are unchanged: capacity (a prefix that cannot fit the reported context
        window has no warm KV to defend, and an engine that reported nothing declines nothing), price
        (a positive `conv_residency_enforce_ratio` makes the hold pay for the cache it spends, and the
        default 0 leaves the decision to the operator who switched the machine on), and credit shape
        (`saved_ms` counts `conv_residency_credit_turns` re-prefills).

        None answers "the question was not asked" — the global switch off, or no conversation
        identity — which is what lets the ledger keep "not evaluated" apart from "asked and
        admitted" (#66). Anything else is an answer, including one that imposes no wait.

        Nothing here sleeps: the caller holds, and this only answers for how long it may be.
        """
        settings = get_settings()
        if not settings.conv_residency_enabled or conv is None:
            return None  # off: zero work, and not a verdict either
        now = now if now is not None else time.monotonic()
        resident = self._live_resident(server_id, model, now)
        if resident is None:
            return ResidencyHold(None, None, None, None)  # nothing resident: nothing to protect
        if resident.conv_id == conv.conversation_id:
            return ResidencyHold(None, None, None, None)  # a continuation: nothing interrupted
        if resident.chain_chars < settings.conv_residency_floor_chars:
            return ResidencyHold(None, None, None, HOLD_DECLINED_BELOW_FLOOR)
        if _over_capacity(resident.chain_chars, context_length):
            return ResidencyHold(None, None, None, HOLD_DECLINED_CAPACITY)

        cap_ms = settings.conv_residency_hold_cap_s * 1000.0
        window_ms = settings.conv_residency_window_s * 1000.0
        owned_ms = (now - resident.owner_since) * 1000.0

        if resident.finished_at is None:
            # In flight. A completion that never arrives — client abort, engine error, a request that
            # died before its completion was recorded — would otherwise make a machine unclaimable
            # forever, and no arrival is ever held past the cap anyway. So a flag older than the cap
            # has spent its claim: whoever is waiting has already paid the fleet's worst-case wait for
            # a turn we can no longer prove is running.
            if (now - resident.dispatched_at) * 1000.0 >= cap_ms:
                return ResidencyHold(None, None, None, HOLD_DECLINED_CAP_SPENT)
            if owned_ms >= window_ms:
                # #446: the run is spent, and saying so is what makes the window a cap rather than a
                # number a busy owner walks straight past. Measured on the live fleet, every release
                # branch below sits *between* the owner's turns, and an agent loop dispatches its next
                # turn at the instant its last one completes — 88 of 88 gaps under 2 s, median about
                # zero — so an arrival never saw one. Returning the cap here instead made a late
                # waiter pay *more* than an early one: the fleet's waits split into eight at 60—80 s
                # (arrived inside the run, released at its boundary) and thirteen at 84—294 s (arrived
                # after it), with three of those at the ceiling.
                #
                # Declining does not preempt the turn in flight, which is the rule that stays: the
                # resident's message runs to its end. What changes is where the arrival waits — it
                # goes to the scheduler's queue, behind the turn in flight and *ahead of the owner's
                # next turn*, which it would otherwise have lost to a 250 ms poll against a gap that
                # does not exist. The window is thereby a yield to the next conversation, and one
                # conversation was measured holding a pair for 148 s of a 60 s setting.
                return ResidencyHold(None, None, None, HOLD_DECLINED_WINDOW)
            # Never preempted mid-message, and the run still has room: the bound is its boundary, and
            # the caller re-asks there rather than trusting this figure.
            wait_ms = int(min(cap_ms, window_ms - owned_ms))
            return ResidencyHold(wait_ms, _saved_ms(resident, settings), resident.conv_id, None)

        grace_left_ms = (resident.finished_at + settings.conv_residency_grace_s) * 1000.0 - now * 1000.0
        if grace_left_ms <= 0:
            # The resident used the engine, finished, and has not come back. Its prefix is still warm,
            # but defending it against an arrival that is here now is the trade this fleet already
            # refused by not arriving.
            return ResidencyHold(None, None, None, HOLD_DECLINED_GRACE)
        if owned_ms >= window_ms:
            # Grace and the absolute ceiling both apply, and the ceiling is the earlier news: this
            # conversation has had its run whatever the grace says.
            return ResidencyHold(None, None, None, HOLD_DECLINED_WINDOW)

        saved_ms = _saved_ms(resident, settings)
        # The earliest moment this claim definitively ends: the grace, the cap, or the ownership
        # boundary — whichever comes first. Reporting a bound longer than the claim would be reporting
        # a wait the caller might have to pay for a reason that has already expired.
        wait_ms = int(min(grace_left_ms, cap_ms, window_ms - owned_ms))
        if settings.conv_residency_enforce_ratio > 0 and saved_ms < (
            settings.conv_residency_enforce_ratio * wait_ms
        ):
            return ResidencyHold(None, saved_ms, resident.conv_id, HOLD_DECLINED_PRICE)
        return ResidencyHold(wait_ms, saved_ms, resident.conv_id, None)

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
        # All three readers of the pair table gate this fill: #165's `decide` and #439's
        # `hold_before_dispatch` read who is resident, and #344's eviction price reads how big that
        # resident's chain is. Recording while only #344 is on therefore costs memory and changes
        # nothing `decide` can see — it is gated separately. Enforcement is in the list because the
        # acting path is the one reader that a missing row would silently defeat: an operator who
        # switched residency on without the shadow would get a machine that never holds anything.
        settings = get_settings()
        if not (settings.conv_shadow_enabled or settings.model_evict_shadow_enabled
                or settings.conv_residency_enabled) or conv is None:
            return
        now = now if now is not None else time.monotonic()
        key = (server_id, model)
        previous = self._pairs.get(key)
        prior = previous.resident if previous is not None else None
        if prior is not None and prior.conv_id == conv.conversation_id:
            # The same conversation taking its own pair again: its turn EMA and its ownership run
            # survive. #441 measured what replacing them cost — a fresh `_Resident` reset the EMA to
            # None on every turn, so the acting path priced the resident's turn as a *full re-prefill
            # of its chain* (146 s for a 584 KB one), which pinned every hold to the ceiling.
            prior.chain_chars = conv.chain_chars
            prior.dispatched_at = now
            prior.finished_at = None
            self._pairs[key] = _Pair(resident=prior)
        else:
            self._pairs[key] = _Pair(resident=_Resident(
                conv_id=conv.conversation_id, chain_chars=conv.chain_chars,
                dispatched_at=now, finished_at=None, turn_ms=None, owner_since=now,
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
        if not (settings.conv_shadow_enabled or settings.model_evict_shadow_enabled
                or settings.conv_residency_enabled) or conv_id is None:
            return
        now = now if now is not None else time.monotonic()
        pair = self._pairs.setdefault((server_id, model), _Pair())
        resident = pair.resident
        if resident is None or resident.conv_id != conv_id:
            resident = _Resident(conv_id=conv_id, chain_chars=0, dispatched_at=now,
                                 finished_at=now, turn_ms=None, owner_since=now)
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


# Canonical characters per token, for the capacity test only. Agent transcripts and JSON tool
# payloads sit near 4. The margin below is what makes the test a guard rather than a guess: a
# chain this divisor calls short can still be longer in tokens (digit-heavy or code-heavy text
# tokenizes near 1 char/token), and #437 measured engines whose own token counts are off by two
# orders of magnitude, so nothing that protects a conversation should depend on those being right.
_CHARS_PER_TOKEN = 4.0
_CAPACITY_MARGIN = 1.25


def _over_capacity(chain_chars: int, context_length: int | None) -> bool:
    """Can this prefix not fit the pair's reported context window (#439)?

    True only on a clear overshoot. `context_length` None means the engine reported nothing, and an
    unknown window declines nothing rather than guessing. A conversation larger than the window has
    no warm prefix to defend — the cache is gone by construction — so holding a machine for it would
    spend somebody's wait for a benefit that cannot exist.
    """
    if not context_length or context_length <= 0:
        return False
    return chain_chars / _CHARS_PER_TOKEN > context_length * _CAPACITY_MARGIN


def _saved_ms(resident: _Resident, settings: Settings) -> int:
    """The re-prefill a hold is buying, in ms: the resident's chain at the fleet's prefill rate.

    `conv_residency_credit_turns` shapes it (#439), so the figure a row carries is the same one the
    enforce ratio weighs a wait against. Both `decide` and the acting path answer for the same cache,
    and two copies of this arithmetic would be two numbers in the ledger for one thing.
    """
    return int(resident.chain_chars / 1000.0 * settings.conv_prefill_ms_per_kchar
               * settings.conv_residency_credit_turns)


def _horizon_ms(resident: _Resident, settings: Settings) -> float:
    """The protection horizon in milliseconds: #165's window plus the deficit turns, at the cap.

    One function because `decide` (#165's hold) and `protection_left_ms` (#344's eviction condition)
    ask the same question from opposite ends, and two copies of the horizon would drift the moment
    one of the three residency settings moved.

    **The acting path does not use this since #441.** It is #165 §3's counterfactual, and the shadow's
    history and the eviction shadow's window condition both depend on it staying #165's arithmetic
    rather than becoming whatever the live rule settles on. A row whose shadow says one thing and
    whose wait says another is not a contradiction; it is the measurement.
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
