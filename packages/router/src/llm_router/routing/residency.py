"""Shadow residency planner (#165 Phase 2b): what residency scheduling *would* do.

Phase 1 instrumented which request continues which conversation; Phase 2a mined how
expensive that interleaving is. Phase 2b puts the decision on the live routing path
**without letting it act**: at the moment a request is about to take a slot on a server,
the planner answers the question Phase 3 will eventually ask — "would a residency window
have protected a warm conversation here, and what would that have cost and saved?" — and
the answer is recorded on the request-log row. Nothing sleeps, nothing is re-ordered: a
short-conversation server behaves byte-identically to today's fair interleaving, and
turning the shadow off costs nothing at all (§8 Phase-2 acceptance, §5 discardability).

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

from ..config import get_settings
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
        key = (server_id, model)
        pair = self._pairs.get(key)
        if pair is None or pair.resident is None:
            return _NO_DECISION  # nothing warm to protect yet on this pair
        resident = pair.resident
        ref = resident.finished_at if resident.finished_at is not None else resident.dispatched_at
        if (now - ref) > settings.conv_ttl_s:
            # Idle past the resumability window: its cache is gone in physical reality, so
            # there is no residency left to defend (mirrors the Phase-1 identity rule).
            self._pairs.pop(key, None)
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

        horizon_s = settings.conv_residency_window_s + settings.conv_residency_deficit_turns * (
            turn_ms / 1000.0
        )
        horizon_s = min(horizon_s, settings.conv_residency_hold_cap_s)  # the starvation floor
        remaining_ms = horizon_s * 1000.0 - (now - ref) * 1000.0
        if remaining_ms <= 0:
            return _NO_DECISION  # the window has elapsed: fair interleaving resumes (§3)

        cap_ms = settings.conv_residency_hold_cap_s * 1000.0
        # The interrupter would wait out the horizon plus the resident's in-flight turn — the
        # batch drains at the boundary, it is not cut off mid-turn (no mid-turn preemption).
        hold_ms = int(min(remaining_ms + turn_ms, cap_ms))
        saved_ms = int(resident.chain_chars / 1000.0 * settings.conv_prefill_ms_per_kchar)
        return ShadowDecision(True, hold_ms, saved_ms, resident.conv_id)

    def note_dispatch(self, server_id: int, model: str, conv: ConvIdentity | None,
                      *, now: float | None = None) -> None:
        """Record that `conv` has taken the pair: it is the conversation a later arrival
        would interrupt."""
        if not get_settings().conv_shadow_enabled or conv is None:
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
        if not settings.conv_shadow_enabled or conv_id is None:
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


def _last_active(pair: _Pair) -> float:
    if pair.resident is None:
        return 0.0
    r = pair.resident
    return r.finished_at if r.finished_at is not None else r.dispatched_at


residency_planner = ResidencyPlanner()
