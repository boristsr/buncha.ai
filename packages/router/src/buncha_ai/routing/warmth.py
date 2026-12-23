"""Warmth state machine for single-model servers (#103).

A single-model engine keeps one model resident; the first real request for a cold or
mid-swap model lands inside the window where the engine refuses *every* attempt in
milliseconds (the 2026-10-20 soak: 951 × 500 at ~11 ms on 2080ti). `ensure_warm` gates
that first request:

* Tier 1 — engines that publish native load state (`proxy.engine_state`) are read fresh
  (cached for `warm_state_cache_s`): loaded → admit; loading → wait-poll the state;
  not-loaded → probe.
* Tier 2 — opaque engines: run an internal `max_tokens: 1` probe first. On JIT engines
  the probe *is* the load — a 1-token generation answers in load-time + ε — and only the
  probe is exposed to the swap window, never client traffic.
* Tier 3 — feedback: a successful dispatch confirms warmth (and demotes the server's
  other models: serving X means the engine swapped away from them), an instant upstream
  5xx demotes the model so the next arrival re-checks before sending real traffic.

Both inferences also correct the cached native read (#226): a cached `LOADED` for a model
this module just learned was swapped out is a lie that admits real traffic into the swap
window, which is the one thing the gate exists to prevent.

While a probe is in flight the scheduler's probing gate (#98's per-server queue) blocks
slot grants for that model, so same-model waiters queue through the load instead of
landing in it. The gate is per model, but the swap window is per engine: warm probes are
also single-flight per server (#180) — an arrival that wants to probe a *different* model
waits behind the in-flight probe (bounded by `warm_probe_wait_s`) and re-evaluates before
touching a busy engine; waiting out the bound yields a refusal with no engine attempt.
A probe failure sets a cooldown: further requests skip the candidate
without hammering the engine, and the client gets a 503 `model_warming` with
Retry-After instead of a storm of upstream 500s. An instant swap-signature probe failure
re-checks after the shorter `warm_busy_cooldown_s` (#181): "engine mid-swap" is not
"load broken". A failure that spent real time is also remembered as a **failed load** (#312) —
the load is the expensive failure in this fleet, so dispatch consults that memory before taking a
slot and a doomed load costs no queue time, no warm-up probe and no engine round trip. It is
bounded by `warm_cooldown_s` rather than held forever, because a load failure is
usually transient (out of memory while another model is resident, an engine mid-restart), and it
ends early whenever something says the engine's state has moved: a probe that answered, a served
dispatch, the model proved resident, or the server's learned warmth being invalidated. A load the
engine reports as *loading* is the other half of the same memory — when `warm_wait_timeout_s` runs
out, that expired wait is recorded as a failed load too, so the requests queued behind it do not
each pay another full load-wait. A candidate refused this way is skipped before the slot, and when
nothing else answers the caller gets 503 `model_load_failed` with a Retry-After that is the
remaining window — a wait that can actually end — instead of "warming, retry shortly".

The fourth cooldown is the model-thrash axis (#333), and it is the only one of the four that bounds a
swap the router *causes* rather than an engine that is failing. A machine that has just been made to
evict a model is not made to load it back for `model_swap_cooldown_s`, and no machine may make more
than `model_swap_cooldown_max_swaps` router-caused swaps per `model_swap_cooldown_window_s`; 0 turns
the rate cap off (#407), leaving the ping-pong hold and the model lease as the only swap bounds. Both
bind only where a load requires eviction, so an idle engine bringing up its first model and a host
that genuinely holds several models pay nothing. A candidate passed over by either guard is skipped
before its slot, exactly like the load-failure memory above, and the refusal is 503
`model_swap_cooldown` carrying the rest of the hold as `Retry-After`. Each guard yields to a caller
that is starving: the ping-pong hold gives way to a waiter on that machine for that model which has
already waited as long as the hold still has to run (#314's backlog reader), and the rate cap gives
way once the machine has served nothing for a whole window.

The fifth cooldown is #400's quiet period, now the **model lease** (#478), and it is the only one of the
five that is not a refusal. A model this machine has served is not pushed out for another model until it
has served nothing for `model_lease_idle_release_s` (`60`) — so the resident model gets the window in
which the next request it could have served warm would have arrived, instead of losing its cache to
whichever caller happened to arrive first — **and that window stops renewing at `model_lease_s` (`180`)**:
`min(lease_taken_at + model_lease_s, last_service + model_lease_idle_release_s)` is when the resident's
claim on the machine ends, whichever half arrives first. The renewal alone was #400's half-built rule —
every serve pushed its own deadline forward, so a resident with steady traffic held a machine for exactly
as long as its traffic arrived and no other model with demand on it ever got the machine (#386 ruling 4).
The lease is the ceiling that ruling asked for: at the end of a lease the machine goes to the next model
with traffic waiting for it **while the resident's own traffic is still arriving**, which is the hand-over
that stops a one-model machine running one model all day. A caller it holds is admitted to that
machine's **queue** like any other busy-server wait — bounded by `queue_wait_timeout_s`, answered
`504 queue_timeout` if it waits past the router's own patience, never 503 for this reason — and the fact
that has to reach the dispatcher as well as the candidate walk is mirrored as `quiet` in #397's
projection, because the eviction a queued waiter walks into happens at the dispatch, not at the admission
that put it in the queue. Every mirrored deadline is capped at the end of the resident's claim: the grace
half moves with each serve, since what the state mirrors is "this machine has been busy on something else
for less than the window", the lease half does not move at all, and each held caller releases early on the
same starvation floor #333's guards use.

All state is in-memory: a restart re-derives it from the engines (native state) or the
first probe (opaque). `warm_guard_enabled: False` is a kill switch, and it switches off #333's caps
too — turning the guard off means "route exactly as before #103", which is not a sentence that
includes a new refusal class.

Every verdict this module observes is also published to `ServerModel.status` (#227 rule 4):
a native read, a probe answer, a served dispatch and an instant swap-signature refusal are
all facts the stored column should carry, and this is the only component that sees them
between health cycles — which is what keeps the ranking tier, the pin gate and the ledger's
`model_status` from describing an engine that has since changed. The writes go through
`proxy.discovery.publish_model_statuses`, so a row has exactly two writers and neither one
invents a verdict — and one observation is one call, so a native read over every model an
engine reports costs one database session instead of one per model (#530 F4).

They are also mirrored to `routing/startability` (#397), which keeps the dispatcher's one-way copy of
this module's residency, load, hold and refusal state. That mirror exists because #393's fleet-wide
queue and #345's volunteer act both have to ask *can machine B begin model M right now, and what would
that cost*, and the scheduler may not reach into this module for the answer — the same reason
`ServerModel.status` is published rather than read back. The writes are calls to
`scheduler_registry.load_states.*`, made at the handful of points where this module's own state moves,
and each carries **the same deadline this module holds alongside the claim**. That is what makes it a
projection and not a second residency truth: the mirror cannot outlive a claim, because the claim's own
expiry is what bounds it, and anything it cannot see degrades to `unknown` rather than to a guess.
"""
from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from datetime import datetime
from typing import Any

import httpx

from ..config import Settings, get_settings
from ..engine_keys import EngineKeyUnreadable
from ..logging_config import get_logger
from ..models import ModelStatus, Server, utcnow
from ..proxy.body_limit import read_bounded
from ..proxy.engine_state import LOADED, LOADING, NOT_LOADED, load_state_map
from ..proxy.engines import infers_residency_for
from ..proxy.protocols import OPENAI
from ..proxy.upstream_clients import shared_client
from . import claims
from .scheduler import scheduler_registry
from .startability import (
    START_HELD,
    START_LOADABLE,
    START_LOADING,
    START_QUIET,
    START_REFUSED,
    START_RESIDENT,
)

log = get_logger("warmth")

QUIET_REASON = "quiet"
"""The reason `swap_guard_holds` gives when #400's quiet period defers a swap.

Named apart from `"ping_pong"` and `"rate"` because the candidate walk treats the three differently: those
two pass a machine over before its slot and can end as 503 `model_swap_cooldown`; this one admits the
caller to that machine's queue and lets the dispatcher hand it over when the deadline runs out. The
difference is the whole shape of the ruling on #400 — a quiet period is a wait, not a refusal."""

# (server_id, model) → monotonic deadline. `_warm`: proven warm (probe/native/served).
# `_cooldown`: probe just failed — do not re-probe until the deadline, and **which window** set it.
# The kind is part of the value because the two windows answer different questions and only one of
# them has a ledger row: #312's load-failure window refuses as `model_load_failed`, while #181's
# mid-swap window refuses as `model_warming` beside the warm gate's own waits, so after the fact the
# ledger cannot tell them apart. `#718`'s instrument below is therefore this process's memory.
BUSY_COOLDOWN = "busy"
LOAD_COOLDOWN = "load"
_warm: dict[tuple[int, str], float] = {}
_cooldown: dict[tuple[int, str], tuple[float, str]] = {}
# #312: (server_id, model) → a monotonic deadline until which a load must not be attempted, held in
# #476's shared clock. A load is the most expensive failure in this fleet — the engine spends
# `warm_probe_timeout_s` or `warm_wait_timeout_s` saying it cannot do it — so every request queued behind
# the first one must not pay for the same doomed attempt. Bounded by a clock on purpose (#312's own
# wording, "the same shape as `warm_cooldown_s`"): a failed load is usually transient — out of memory
# while another model is resident, an engine mid-restart — and a memory with no deadline would blacklist
# a machine until an operator noticed. It is the same window as the probe cooldown, because the promise is
# the same one: how often a struggling engine is asked again. Anything that says the engine's state has
# moved **ends** it early — a probe that answered, a served dispatch, the model proved resident, or
# `invalidate_server` (a recovered engine rediscovered, an agent reconnecting) — which is the distinction
# the clock keeps for this table: the window running out and an observation ending it are different
# events, and only the second one is a routing decision. An instant swap-signature failure is
# deliberately absent from it: "mid-swap" is not "broken", and #181's short busy cooldown is the right
# bound for that.
# §5's ceiling on that table, not a policy: a fleet this side of 4,096 (machine, model) pairs never
# reaches it, and the pairs that do leave it by the soonest deadline, which is the claim most likely to
# have released itself anyway.
_MAX_LOAD_FAILURES = 4_096
_load_failures: claims.DeadlineClock[tuple[int, str]] = claims.DeadlineClock(_MAX_LOAD_FAILURES)
# #333: the model-thrash axis, in the same in-process shape as the three memories above.
# (server_id, model) → monotonic deadline until which this machine must not be made to load back a
# model it has just evicted. Returning to a just-evicted model is the thrash shape the maintainer
# named (#313's answer: *"thrash prevention is both for prefill cache, but also model thrashing"*):
# two callers alternating between two models pay a load every turn and neither ever gets a warm
# answer. Measured on 2026-11-05, a 2-slot machine did exactly that 99 times in 1 200 s, and the gate
# window cost more than twice the generation it served. A clock, not a grudge, like #312's: the window
# ends by itself, a model proved resident again ends it sooner, and `invalidate_server` ends all of it.
_swap_hold: dict[tuple[int, str], float] = {}
# server_id → monotonic timestamps of router-caused swaps inside `model_swap_cooldown_window_s`, and
# of the refusals the guards produced in the same window (the queue view's counter, #333 scope 6).
_swap_times: dict[int, list[float]] = {}
_swap_refusals: dict[int, list[float]] = {}
# server_id → the last time this machine did work for a caller (a served dispatch, or a probe that
# answered). The rate guard's starvation floor reads it: #165's lesson is that a guard protecting a
# cache must never turn into a refusal that hurts a real caller.
_last_service: dict[int, float] = {}
# server_id → {model → monotonic instant this machine last served *that* model} (#400).
# `_last_service` above says a machine was busy; it cannot say what for, and #400's quiet period is
# about the model, not the machine: the rule is "do not push out a model that has served something
# within this period", which needs the per-model stamp. Kept per server rather than as flat
# (server, model) keys because the read is a max over one machine's models, and a machine has a
# handful of them.
_served_at: dict[int, dict[str, float]] = {}
# (server_id, model) → monotonic instant this machine's current claim on `model` began (#478). The
# lease's own clock, kept apart from `_served_at` because the two answers different questions and move
# differently: the serve stamp is renewed by every turn (that is what makes the idle release a grace),
# the lease stamp is written once, when the claim starts, and is what makes the same window a **bound**.
# Without it the quiet period could only ever say "not yet" — `_restart_quiet_clocks` pushes its
# deadline out on every served turn, so a resident with steady demand held a machine for as long as its
# traffic arrived, which is #386 ruling 4's half that was never built. Cleared when a swap pushes the
# model out (a re-load starts a fresh claim), when the server is invalidated, and by `reset`.
_lease_taken_at: dict[tuple[int, str], float] = {}
# server_id → (monotonic instant of the last router-caused swap, the models it let go) (#381). The
# rotation clock #344's eviction shadow has no use for and #381's ceiling has every use for: "this
# machine changed hands N seconds ago, and the model it is now being asked for is one of the ones that
# swap let go" is the thrash shape the lease exists to break, and it is not answerable from
# `_swap_times` alone, which counts swaps without remembering what each one cost the machine. Written
# only where a swap really happened — `_note_swap`, so a first load with nothing resident is not a
# rotation, and `warm_guard_enabled` off books no swaps at all.
_last_swap: dict[int, tuple[float, tuple[str, ...]]] = {}
# server_id → (monotonic fetch time, native map or None when the engine is opaque). This is the
# **gate's** cache: its timestamp is the promise that the map is fresh enough to admit traffic without
# asking the engine again, so only a read taken for an admission decision may write it (#366).
_native: dict[int, tuple[float, dict[str, str] | None]] = {}
# server_id → (monotonic instant the engine answered, its load-state map). This is the **residency**
# fact: what the machine holds, with no freshness promise attached, because asking "is something else
# resident?" costs nothing and an old engine answer beats no engine answer. It is written by every read
# the router makes — the admission path's (`_native_map`) and the discovery cycle's
# (`note_native_residency`, #366) — and corrected by the same #226 inference as `_native`.
_engine_states: dict[int, tuple[float, dict[str, str]]] = {}
# server_id → monotonic instant of the last router-side correction of those reads (#366). A native read
# that left the engine *before* a correction and lands after it must not put back a `LOADED` this
# process has since proved false (#226), so the correction needs a timestamp of its own.
_correction: dict[int, float] = {}
# server_id → whether this machine's engine family is one whose residency this router is allowed to
# **infer** (#375's ruling, comment 13394): "the model this machine last served is resident until
# something else loaded". The answer was family-scoped on purpose — oMLX and LM Studio take it as a
# fact, vLLM and hosted OpenAI-compatible endpoints stay unknown — and the families come from the
# adapter registry (`EngineAdapter.infers_residency`), so this is a per-machine cache of a stated
# family position, not a second list to maintain. Absent means "not inferred", which is the conservative
# side of #333's scope 4: a guard that imagines a resident model can refuse a load that evicts nothing.
# Recorded wherever warmth is handed the Server row (the guard, the warm gate, a served dispatch),
# because that is the only place `Server.engine_type` exists; dropped with everything else learned
# about a machine by `invalidate_server`, and re-derived from the next Server it is asked about.
_infers_residency: dict[int, bool] = {}
_locks: dict[int, asyncio.Lock] = {}
# server_id → asyncio.Lock: the engine-wide probe gate (#180). One warm-up probe per engine
# may be in flight; arrivals probing other models wait behind it (warm_probe_wait_s).
_probe_gates: dict[int, asyncio.Lock] = {}
# Publishes the router's synchronous hooks queued (#227 rule 4), kept referenced until done.
_pending_verdicts: set[asyncio.Task[None]] = set()

# The engine's own spellings onto the stored column's three values. Nothing is invented here: a
# state the engine did not report is not published at all.
_NATIVE_STATUS = {
    LOADED: ModelStatus.ready,
    LOADING: ModelStatus.loading,
    NOT_LOADED: ModelStatus.unloaded,
}


# #718's instrument for `warm_busy_cooldown_s` (#181's mid-swap window).
#
# This window leaves no ledger row of its own: the admission it declines is recorded as `warming`
# beside the warm gate's other waits, and the instant 5xx that opened it is only a log line. So its
# evidence is this process's memory, and a restart erases it — which the cooldown report states as
# `scope: process` rather than hiding, so silence cannot read as "this value is right" (#66).
#
# An **episode** is one machine-and-model pair from the moment the engine says "mid-swap" until that
# pair answers again. It is what makes the window's length measurable rather than merely counted: the
# gap says how long the engine stayed wedged, and the pokes say how many probes a window shorter than
# that gap paid for.
_BUSY_SAMPLES = 200  # closed episodes kept, oldest dropped: a tuning read, not a history
_BUSY_EPISODES_MAX = 1_000  # open episodes, so a fleet with many models cannot grow this unbounded
_busy_episode: dict[tuple[int, str], list[float]] = {}  # (server, model) → [monotonic start, pokes]
_busy_gaps: deque[float] = deque(maxlen=_BUSY_SAMPLES)
_busy_pokes: deque[int] = deque(maxlen=_BUSY_SAMPLES)
_busy_verdicts = 0  # instant 5xx refusals classified as mid-swap
_busy_skips = 0  # admissions declined while that shorter window was running
_busy_reprobes = 0  # probes that went back to a pair still inside the same episode
_busy_started_at: datetime = utcnow()


def _note_busy_verdict(server_id: int, model: str) -> None:
    """An instant 5xx said "mid-swap": start this pair's episode, or continue the one already open."""
    global _busy_verdicts
    _busy_verdicts += 1
    key = (server_id, model)
    if key in _busy_episode:
        return  # the wedge is still the same wedge; a second verdict does not restart the clock
    if len(_busy_episode) >= _BUSY_EPISODES_MAX:
        _busy_episode.pop(next(iter(_busy_episode)), None)  # oldest first, insertion order
    _busy_episode[key] = [time.monotonic(), 0]


def _note_busy_skip() -> None:
    """An arrival was passed over while #181's shorter window was running.

    The benefit side of the same measurement: every skip is a probe the engine was not asked for.
    """
    global _busy_skips
    _busy_skips += 1


def _note_busy_poke(server_id: int, model: str) -> None:
    """A probe is about to touch an engine this process still believes is mid-swap.

    Counted at the probe, not at its answer: what a window shorter than the wedge costs is the round
    trip, whether or not this attempt succeeds.
    """
    global _busy_reprobes
    episode = _busy_episode.get((server_id, model))
    if episode is None:
        return
    episode[1] += 1
    _busy_reprobes += 1


def _close_busy_episode(server_id: int, model: str) -> None:
    """That pair answered again, so the wedge this episode waited out has an end to measure."""
    episode = _busy_episode.pop((server_id, model), None)
    if episode is None:
        return
    _busy_gaps.append(round(time.monotonic() - episode[0], 1))
    _busy_pokes.append(int(episode[1]))


def busy_cooldowns_live() -> int:
    """How many machine-and-model pairs are inside #181's window right now.

    A reader rather than a field the report computes itself: `_cooldown` is private, and "is anything
    held back this instant" is the one question about this window that a query cannot answer.
    """
    now = time.monotonic()
    return sum(1 for until, kind in _cooldown.values() if kind == BUSY_COOLDOWN and until > now)


def busy_swap_stats() -> dict[str, Any]:
    """What this process has seen of #181's mid-swap window since it started (#718).

    Raw samples rather than percentiles: the cooldown report owns the arithmetic every report in
    `monitor/` uses, and this module must not grow a presentation layer. `since` is when counting
    began, so a figure that spans a restart reads as this process's share rather than the period's.
    """
    return {
        "since": _busy_started_at.isoformat(),
        "verdicts": _busy_verdicts,
        "skips": _busy_skips,
        "reprobes": _busy_reprobes,
        "open_episodes": len(_busy_episode),
        "live_now": busy_cooldowns_live(),
        "gaps_s": list(_busy_gaps),
        "pokes": list(_busy_pokes),
    }


def reset() -> None:
    """Drop all learned state (test isolation / server removal).

    The #718 instrument resets with it, including its counters and its "counting since" stamp: a
    test must see only its own traffic, and a report that mixed another fleet's samples into a
    process-scoped figure would be reporting a number nobody waited for.
    """
    global _busy_verdicts, _busy_skips, _busy_reprobes, _busy_started_at
    _warm.clear()
    _cooldown.clear()
    _load_failures.clear()
    _busy_episode.clear()
    _busy_gaps.clear()
    _busy_pokes.clear()
    _busy_verdicts = 0
    _busy_skips = 0
    _busy_reprobes = 0
    _busy_started_at = utcnow()
    _swap_hold.clear()
    _swap_times.clear()
    _swap_refusals.clear()
    _last_service.clear()
    _served_at.clear()
    _lease_taken_at.clear()
    _last_swap.clear()
    _native.clear()
    _engine_states.clear()
    _correction.clear()
    _infers_residency.clear()
    _locks.clear()  # locks bind to the loop they were created on; never reuse across tests
    _probe_gates.clear()
    # #397: the dispatcher's mirror of everything above. It is a projection, so it has no independent
    # lifetime to preserve — a test that cleared warmth and left the mirror standing would be reading a
    # residency claim this module no longer holds.
    scheduler_registry.load_states.reset()


def _mirror_states(states: dict[str, str]) -> dict[str, tuple[str, float | None]]:
    """Translate an engine's load-state map into #397's projection vocabulary.

    The two vocabularies are deliberately different: `LOADED` / `LOADING` / `NOT_LOADED` are what an
    engine reports, and `resident` / `loading` / `loadable` are what the dispatcher can act on. A model
    spelled in a way this router does not read is skipped rather than guessed at (#66) — the same rule
    `_publish_states` applies when it writes `ServerModel.status`.

    No deadline is carried for a native claim, and that matches what this module itself does: `_engine_states`
    holds an engine's answer until a better answer arrives, and `resident()` asks it without an expiry.
    Giving the mirror a shorter life would make it under-claim against the guard it mirrors.
    """
    translated: dict[str, tuple[str, float | None]] = {}
    for model, state in states.items():
        if state == LOADED:
            translated[model] = (START_RESIDENT, None)
        elif state == LOADING:
            translated[model] = (START_LOADING, None)
        elif state == NOT_LOADED:
            translated[model] = (START_LOADABLE, None)
    return translated


def _forget_native(server_id: int, models: list[str]) -> None:
    """Correct the router's native reads for models it *knows* are no longer resident (#226).

    A cached `LOADED` is the answer that admits real traffic past the gate without a fresh read.
    When the swap inference evicts a model (serving X on a single-model engine) or a Tier-3
    instant refusal demotes one, that cached claim predates the swap and is a lie — leaving it in
    place is how a request queued behind a load got its drain grant dispatched straight into the
    swap window (the load-average-81 500 this ticket reproduces). Only models the router itself
    observed leaving the engine are rewritten; the gate cache's fetch time is untouched, so the
    engine's next real read still arrives on the `warm_state_cache_s` schedule.

    Both records are corrected (#366): the gate's freshness cache *and* the residency fact, because
    a rival that has been pushed out must stop counting for the swap guard as well as stop admitting
    traffic. The correction is stamped so a read that left the engine earlier and lands later cannot
    put the pushed-out model back (`note_native_residency` below).
    """
    if not models:
        return
    _correction[server_id] = time.monotonic()
    entry = _native.get(server_id)
    if entry is not None and entry[1] is not None:
        fetched, states = entry
        _native[server_id] = (
            fetched,
            {m: (NOT_LOADED if m in models else s) for m, s in states.items()},
        )
    seen = _engine_states.get(server_id)
    if seen is not None:
        taken, states = seen
        _engine_states[server_id] = (
            taken,
            {m: (NOT_LOADED if m in models else s) for m, s in states.items()},
        )
    # #397: the dispatcher's mirror is corrected by exactly the same observation. This is the write that
    # keeps a projection from being optimistic: a model this module has seen leave the engine must stop
    # reading as startable in the dispatcher's copy within the same call, not on the next health cycle.
    mirror = scheduler_registry.load_states
    for model in models:
        mirror.note_absent(server_id, model)


def note_native_residency(server_id: int, states: dict[str, str] | None,
                          *, observed_at: float | None = None) -> None:
    """Record what the engine says it holds, from a read the caller already made (#366).

    Residency used to be learnable only from an admission: `_native_map` was the sole writer of the
    native read, and a machine nobody routed to therefore had no engine fact at all — after
    `warm_valid_s` of quiet #333's guard concluded there was nothing to evict, a load that really was a
    swap paid no cap, and #344's eviction shadow recorded "not evaluated" on a machine that was holding
    a model. Measured on `7600` on 2026-11-06: four swaps booked, 170 s of quiet, then #334's pre-warm
    made a **5th swap inside a window capped at 4** while the engine had been naming its resident model
    on every health cycle.

    The discovery cycle already makes that read — one request per server per `health_check_interval_s`,
    for every family that publishes load state (#227 rules 1 and 2) — so this costs nothing on the wire
    and adds no round trip to admission. It deliberately does **not** fill the gate's cache: that
    cache's timestamp is the promise that a map is fresh enough to admit traffic unprobed, and a
    60-second-old answer must not buy that promise (#226's lie is exactly a trusted `LOADED` that is
    stale). The gate still reads the engine on `warm_state_cache_s` of its own cadence.

    A read that predates a router correction is dropped rather than recorded (#226's rule): the next
    cycle's read is newer and wins, so a wrong turn costs one interval rather than a resident model that
    is already gone. An engine that publishes nothing yields None and nothing is learned: an opaque
    engine's residency stays this module's own inference instead of a guess invented here (#66).
    """
    if states is None:
        return
    taken = time.monotonic() if observed_at is None else observed_at
    corrected = _correction.get(server_id)
    if corrected is not None and corrected > taken:
        log.debug("native_residency_stale", server_id=server_id, models=len(states),
                  corrected_after_s=round(corrected - taken, 3))
        return
    _engine_states[server_id] = (taken, states)
    # #397: the same read is mirrored whole, with whole-map semantics — a model the engine no longer
    # names must stop reading as resident here too, because that is exactly what `resident()` decides
    # with. Mirroring only the models present would keep a departed model startable forever.
    scheduler_registry.load_states.replace(server_id, _mirror_states(states))


def _note_residency_family(server_id: int, engine_type: str | None) -> None:
    """Remember whether this machine's family licenses the #375 residency inference.

    Written wherever warmth is handed the `Server` row, because `Server.engine_type` exists only there:
    the guard and the warm gate on the admission path, and a served dispatch. It is a cache of a stated
    family position (`EngineAdapter.infers_residency`), so a family with no adapter at all — every hosted
    OpenAI-compatible endpoint, and a server nobody has fingerprinted — reads as "infer nothing", which
    is the conservative half of #375's answer rather than an accident of detection.
    """
    _infers_residency[server_id] = infers_residency_for(engine_type)


def _last_served_resident(server_id: int) -> str | None:
    """The model this machine is inferred to hold because it last answered with it (#375), or None.

    The ruled wording is "resident until evidence says otherwise", so this claim has **no clock**: the
    gap it exists to close is precisely the one a clock recreates. #366 measured it — after
    `warm_valid_s` (`120`) of quiet the residency record was empty and `swap_guard_holds()` concluded
    there was nothing to evict, which is how `7600` booked a 5th swap inside a window capped at 4. A
    bounded inference would be that same blindness with a different number on it.

    What bounds the harm instead is everything the claim is only ever used for. It makes a rival
    *visible*, and the holds it can produce are still bounded by the resident's own claim deadline
    (`min(lease, last serve + grace)`), by #400's starvation floor, and by #333's rate floor — so an
    inference about a machine that has been idle for an hour names a rival and then declines to hold
    anything, because the claim it is shortening has already run out.

    Evidence to the contrary wins, in both directions of the #226 rule: a native read that says this
    model is not loaded (or is still loading) cancels the inference until a served turn re-proves it,
    and the latest-serve read itself moves the moment any other model is served here.
    """
    if not _infers_residency.get(server_id):
        return None
    stamps = _served_at.get(server_id)
    if not stamps:
        return None
    model, _served_at_this_machine = max(stamps.items(), key=lambda item: item[1])
    seen = _engine_states.get(server_id)
    if seen is not None and seen[1].get(model) in (NOT_LOADED, LOADING):
        return None  # the engine contradicts the inference; its answer outranks this one (#66)
    return model


def _native_resident_rivals(server_id: int, model: str) -> list[str]:
    """Models the engine itself reported resident besides `model` (#333).

    Read from the residency record, which is synchronous and holds nothing the engine did not report
    (#66): a fresh engine round trip is not affordable on the admission path, and an old engine answer
    is still a better answer than no engine answer.
    """
    entry = _engine_states.get(server_id)
    if entry is None:
        return []
    return [m for m, state in entry[1].items() if state == LOADED and m != model]


def _resident_rivals(server_id: int, model: str) -> list[str]:
    """Models this machine is believed to hold besides `model` (#333).

    A load only *requires* eviction when something else is resident, so this set is what decides
    whether the thrash guards bind at all — the ticket's rule that a machine with room must not pay a
    tax on engines that can take the model without a swap. Three sources, because the router learns
    residency three ways and on a given engine only one of them may know: the warm map (what this
    process has proven), the engine's own reported load state (whatever read produced it — an
    admission's, or the discovery cycle's, #366), and the scheduler's in-flight models (what is being
    served right now, which is the one that knows during a batch before any verdict has been written).
    """
    now = time.monotonic()
    rivals = {
        key[1] for key, until in _warm.items()
        if key[0] == server_id and until > now and key[1] != model
    }
    rivals.update(_native_resident_rivals(server_id, model))
    # #375: the third way residency is known, and on an opaque engine the only one. Without it
    # `swap_guard_holds()` short-circuits on "no rival means this load evicts nothing" for every family
    # that cannot be asked, which is #366's blind count on an oMLX or LM Studio box that stopped
    # reporting. With it, `swaps_in_window` counts the churn the guard then has to bound.
    inferred = _last_served_resident(server_id)
    if inferred is not None and inferred != model:
        rivals.add(inferred)
    sched = scheduler_registry.peek(server_id)
    if sched is not None:
        rivals.update(m for m, count in sched.active_by_model.items() if count > 0 and m != model)
    return sorted(rivals)


def resident(server_id: int, model: str) -> bool:
    """Does this machine hold `model` right now, on the router's own facts (#344)?

    The same test #333's guard makes before refusing a swap — the warm map this process has proven,
    or the engine's own cached `LOADED` — exposed as a read so a second reader cannot invent a third
    notion of residency. #344's eviction shadow needs it because a model that is *already* resident
    is loaded without evicting anything: pricing a swap there would record a cost for an act that was
    never required.
    """
    if _warm.get((server_id, model), 0.0) > time.monotonic():
        return True
    seen = _engine_states.get(server_id)
    if seen is not None and seen[1].get(model) == LOADED:
        return True
    # #375: the inferred fact, so the one question "is it already here" has one answer everywhere it is
    # asked. A model this machine last answered with needs no load, and the guard must not price or defer
    # an eviction that would throw away the very residency the request could use warm.
    return _last_served_resident(server_id) == model


def resident_rivals(server_id: int, model: str) -> list[str]:
    """Public read of the same set #333's guard decides with (#344).

    The eviction shadow must ask the same question the guard asks — *would loading this model push
    something out* — and get the same answer, or the two of them disagree about whether a swap is
    even happening on this machine. Nothing here is recomputed from a second source of residency
    truth: this is the one place the router keeps it.
    """
    return _resident_rivals(server_id, model)


def last_served_s(server_id: int, model: str, *, now: float | None = None) -> float | None:
    """Seconds since this machine last served `model` itself, or None when it never has (#381).

    The stamp #400's quiet period decides with, read rather than re-derived: `_quiet_verdict` and
    `_restart_quiet_clocks` both go through `_last_rival_pair`, which asks "the most recent service
    of any model **but** this one". On a single-model engine the two are the same fact in the case that
    matters — the resident is by construction the last model served, because serving anything else
    evicted the rest — and a shadow that computed its own residency history would be a second residency
    truth, which is exactly what #381 forbids ("the two read the same residency facts and must not each
    invent their own").

    None means this process has never seen this pair serve, which #66 reads as "not measured" and never
    as "a long time ago": a router that just restarted has a resident model and no service history, and
    #381's shadow calls that `unknown` rather than granting the hand-over.
    """
    stamps = _served_at.get(server_id)
    if not stamps or model not in stamps:
        return None
    clock = time.monotonic() if now is None else now
    return max(0.0, clock - stamps[model])


def _note_swap(server_id: int, model: str, pushed_out: list[str]) -> None:
    """Book that this machine has just been made to hold `model` instead of something else (#333).

    Called from `_confirm`, which is where the router learns a model is resident. `pushed_out` empty
    means nothing was resident, so this was a first load rather than a swap: only the service stamp
    moves, and a machine bringing up its first model is not thrashing.

    With `warm_guard_enabled` off nothing is booked at all: that switch means "route exactly as before
    #103", so it also removes this module's swap memories, its counters and its log line rather than
    leaving a bookkeeping trail behind a guard that is not reading it.
    """
    now = time.monotonic()
    settings = get_settings()
    _last_service[server_id] = now
    if not pushed_out or not settings.warm_guard_enabled:
        return
    window = max(1.0, settings.model_swap_cooldown_window_s)
    times = [t for t in _swap_times.get(server_id, []) if now - t < window]
    times.append(now)
    _swap_times[server_id] = times
    # #381: the same act, remembered with its cost. `times` above is a rate and prunes to the window;
    # this is one record of the most recent swap and what it took off the machine, and it is *not*
    # pruned — a rotation clock that forgot a swap because it happened more than a window ago would tell
    # #381's shadow the machine has never rotated, which is the opposite of what it is asking. Like the
    # #333 memories above, it survives `invalidate_server`: a flap that only lost the network leaves the
    # engine holding the same model, so "the last swap let go of X" is still true, and if the engine
    # restarted and holds X again, `resident()` says so before anything reads this.
    _last_swap[server_id] = (now, tuple(pushed_out))
    # #400: the quiet period ends on this pair either way. The model being pushed out is now this
    # machine's *rival*, and the rule that was holding it off — "the resident model has been busy" —
    # has just been spent: the swap the quiet period was protecting against has now happened. What keeps
    # it off the machine from here is #333's ping-pong hold below, whose deadline does not move. Leaving
    # a quiet claim in place would hand a model that is not resident a clock that restarts every time
    # something else is served, which is a way of never loading it.
    mirror = scheduler_registry.load_states
    for other in pushed_out:
        mirror.clear_quiet(server_id, other)
        # #478: a model that was just pushed out no longer has a claim on this machine, so its lease
        # clock stops. The next time this machine loads it the claim starts again from zero, which is
        # what keeps `model_lease_s` a bound on one continuous run rather than a total an engine could
        # spend years accumulating in pieces.
        _lease_taken_at.pop((server_id, other), None)
    hold = max(0.0, settings.model_swap_cooldown_s)
    if hold > 0:
        until = now + hold
        for other in pushed_out:
            _swap_hold[(server_id, other)] = until
            # #397: a model under the ping-pong hold is not startable *even though it is merely absent*
            # — the router has decided not to pay that swap yet. Recorded as `held` rather than folded
            # into `loadable`, because the distinction is what stops #393's award order from choosing a
            # model this machine has just refused to reload, and `retry_after_s` on the read is the rest
            # of the hold.
            mirror.note(server_id, other, START_HELD, until=until)
    log.info("model_swap", server_id=server_id, model=model, pushed_out=pushed_out,
             swaps_in_window=len(times), cooldown_s=hold, window_s=window)


def _confirm(server_id: int, model: str, single_model: bool,
             engine_type: str | None = None) -> list[str]:
    """Mark `model` warm; return the models the swap inference evicted.

    `engine_type` is what makes this call also the place the router learns *which kind of machine* it is
    writing about (#375): a served dispatch is the strongest residency evidence there is, and for the two
    families the maintainer ruled infer residency it is the write that starts the claim — "the last model
    this machine answered with is resident until evidence says otherwise". Callers that cannot name the
    family pass nothing, and the pair stays on the conservative path: `infers_residency_for(None)` is
    False, so an unnamed engine is treated like vLLM, not like a guess.
    """
    settings = get_settings()
    now = time.monotonic()
    until = now + max(1.0, settings.warm_valid_s)
    if engine_type is not None:
        _note_residency_family(server_id, engine_type)
    infers = _infers_residency.get(server_id, False)
    _warm[(server_id, model)] = until
    # #718: this pair answering is the end of the mid-swap episode its instant 5xx opened, so the
    # gap this window actually cost becomes measurable here and nowhere else — warmth is proven at
    # one funnel, whether it came from a probe, a native read or a served dispatch.
    _close_busy_episode(server_id, model)
    _last_service[server_id] = now  # #333: this machine did work for a caller
    # #400: the per-model stamp, and with it the restart of every quiet clock this machine is holding.
    # Serving X says X has just proved it wants this machine, which is exactly the fact the rule reads:
    # a model with live traffic does not lose its cache to the first arrival for something else.
    _served_at.setdefault(server_id, {})[model] = now
    # #478: the lease clock starts here and nowhere else. A model already holding this machine keeps the
    # stamp it has — that is what makes `model_lease_s` a bound instead of another rolling window — and a
    # model arriving for the first time, or coming back after a swap pushed it out (whose stamp
    # `_note_swap` dropped), starts a fresh claim.
    _lease_taken_at.setdefault((server_id, model), now)
    _restart_quiet_clocks(server_id, model, now, settings, single_model)
    # #397: the mirror is given the claim **with this module's own deadline attached**, which is the
    # whole mechanism behind its acceptance bar — the dispatcher's copy cannot outlive a warm proof,
    # because the expiry on the proof is what expires the copy.
    # #375 is the one ruling that says a claim *should* outlive that proof, and only for the families it
    # names: there the ruled expiry is "until evidence says otherwise", so the mirror carries no deadline
    # and the evidence that clears it is a native read saying otherwise (`note_native_residency` /
    # `_forget_native`) or the machine being invalidated. Every other family keeps the bounded claim:
    # #397's bar that a projection cannot be more optimistic than what it projects is otherwise untouched.
    scheduler_registry.load_states.note(
        server_id, model, START_RESIDENT, until=None if infers else until
    )
    if not single_model:
        return []
    # Swap inference: a single-model engine hosts one model at a time, so serving this one
    # means the others were evicted. They must re-verify on their next arrival instead of
    # trusting a stale warm flag — and #227 rule 4 treats that inference as an observation
    # worth storing, because it is the only one available between health cycles.
    # #333 reads the engine's own `LOADED` rivals *before* `_forget_native` rewrites them below: a
    # model the engine claimed but this process never proved warm was still pushed out by this swap,
    # and the ping-pong hold has to cover it too.
    engine_rivals = _native_resident_rivals(server_id, model)
    evicted = [k[1] for k in _warm if k[0] == server_id and k[1] != model]
    for key in [k for k in _warm if k[0] == server_id and k[1] != model]:
        _warm.pop(key, None)
    # #226's correction covers the engine's claims too, not only this process's warm flags (#366). A
    # model the engine said `LOADED` and this process never proved warm was pushed out by this same
    # swap; leaving it `LOADED` in the cache is how a residency read *after* the swap still named the
    # old model — a rival that no longer exists, which the guard refuses a load over and #344 prices a
    # eviction for. The router observed this departure, so it is exactly what the cache must not keep.
    pushed_out = sorted(set(evicted) | set(engine_rivals))
    _forget_native(server_id, pushed_out)
    _note_swap(server_id, model, pushed_out)
    return evicted


async def _write_verdict(server_id: int, statuses: dict[str, ModelStatus]) -> None:
    """Store the verdicts one observation produced (#227 rule 4) in one session (#530 F4).

    An observation is one event with something to say about several models at once: a native
    read covering the engine's whole catalog, or a served dispatch on a single-model engine
    that also pushed out its rivals. Passing the group rather than looping keeps that event to
    a single pool checkout, and the row comparison still happens in the writer — a group in
    which nothing moved costs a read and writes nothing.

    Deferred import: `proxy.discovery` imports this module at module level (it clears learned
    warmth when a server is rediscovered), so importing it back here would be a cycle.
    """
    from ..proxy.discovery import publish_model_statuses  # deferred: discovery imports warmth

    if not statuses:
        return
    try:
        await publish_model_statuses(server_id, statuses)
    except Exception as exc:  # a lost verdict costs a ranking tier, never a failed request
        log.debug("model_verdict_publish_failed", server_id=server_id,
                  models=",".join(sorted(statuses)), error=str(exc))


def _publish(server_id: int, statuses: dict[str, ModelStatus]) -> None:
    """Queue an observation's verdicts from the router's synchronous hooks (#227 rule 4).

    `confirm`/`demote` run on the streaming hot path, where an awaited write would sit between
    the first byte and the client, so the write is scheduled instead — one task for the whole
    group, so a swap costs one session rather than one per model it pushed out.
    `flush_verdicts` is what a test awaits to read the rows back.
    """
    if not statuses:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # no loop to write from (synchronous harness, shutdown): nothing is published
    task = loop.create_task(_write_verdict(server_id, statuses))
    _pending_verdicts.add(task)
    task.add_done_callback(_pending_verdicts.discard)


def _ready_plus_evicted(model: str, evicted: list[str]) -> dict[str, ModelStatus]:
    """The verdict group a warm confirmation of `model` carries: this model resident, and every
    rival a single-model engine pushed out not resident.

    `evicted` excludes `model` by construction — `_confirm` builds it from the warm flags that
    are not this model — so the two halves cannot collide on a key.
    """
    group = dict.fromkeys(evicted, ModelStatus.unloaded)
    group[model] = ModelStatus.ready
    return group


async def flush_verdicts() -> None:
    """Await the publishes the synchronous hooks queued (mirrors `log_writer.flush_logs`)."""
    while _pending_verdicts:
        await asyncio.gather(*list(_pending_verdicts), return_exceptions=True)


async def _publish_warm(server_id: int, model: str, single_model: bool,
                        engine_type: str | None = None) -> None:
    """Publish a warm observation from an asynchronous site: this model is resident, and on a
    single-model engine every other model the router still flagged warm was swapped out."""
    evicted = _confirm(server_id, model, single_model, engine_type)
    # #312: the engine says this model is resident, which is an observation about the engine and
    # therefore exactly what ends a remembered load failure.
    _load_failures.end((server_id, model))
    await _write_verdict(server_id, _ready_plus_evicted(model, evicted))


def confirm(server_id: int, model: str, single_model: bool,
            engine_type: str | None = None) -> None:
    """Router hook: a dispatch succeeded → the engine is warm for `model`.

    `engine_type` (#375) is what lets this write also record which families inference residency from it.
    """
    evicted = _confirm(server_id, model, single_model, engine_type)
    # #312: a served request proves the load happened, so the remembered failure for this pair ends with
    # it — the memory ends at the first evidence that the load succeeded, ahead of its window.
    _load_failures.end((server_id, model))
    _publish(server_id, _ready_plus_evicted(model, evicted))


def demote(server_id: int, model: str) -> None:
    """Router hook (Tier 3): an instant upstream 5xx is the swap-window signature —
    forget the warm verdict so the next arrival re-checks (or probes) first."""
    _warm.pop((server_id, model), None)
    # #226: without this the cached native read would answer the *next* arrival with the
    # same LOADED that just produced the 500, re-admitting it into the window until the
    # cache expires — the refusal storm the guard exists to prevent, repeated on a lie.
    _forget_native(server_id, [model])
    # #227 rule 4: the refusal proves the model was not resident enough to serve — that is what
    # the column is for. It does not prove a load is in progress, so this stores `unloaded` and
    # not `loading`: an engine that 500s instantly for some other reason must not be recorded
    # as mid-swap.
    _publish(server_id, {model: ModelStatus.unloaded})


def invalidate_server(server_id: int) -> None:
    """#132: forget every learned verdict about one server — warmth, cooldowns, remembered load
    failures, cached native state. A server that was degraded/offline and is rediscovered online may
    sit on a restarted engine (nothing resident) while a pre-outage `_warm` entry still
    claims it is loaded; that stale flag would let the guard admit the first dispatch
    straight into the cold swap window the guard exists to shield. After this call the
    next arrival re-derives from native state or pays a probe."""
    warm = [key for key in _warm if key[0] == server_id]
    cooldown = [key for key in _cooldown if key[0] == server_id]
    episodes = [key for key in _busy_episode if key[0] == server_id]
    for key in warm:
        _warm.pop(key, None)
    for key in cooldown:
        _cooldown.pop(key, None)
    # #718: an episode waiting on a machine this call has just declared unknowable is no longer
    # waiting on anything. Its verdict stays counted; only the gap it was waiting to measure is gone,
    # which is why `verdicts` can exceed the number of measured gaps in the report.
    for key in episodes:
        _busy_episode.pop(key, None)
    # #312: this is the memory's "something says the engine's state may have moved" clause — a
    # server rediscovered after an outage (possibly a restarted engine) and an agent reconnecting to
    # its engine both land here, so a load failure that was really a transient engine fault is
    # re-asked on the next arrival rather than held for the rest of the window.
    failed_windows = _load_failures.forget_server(lambda key: key[0] == server_id)
    native = _native.pop(server_id, None)
    # #366: the residency record goes with it. A rediscovered server, or an agent reconnecting, may
    # have an engine behind it that restarted; a residency fact kept across that is a rival the guard
    # would refuse a swap over, and it is the same lie #132 cleared the warm flags for.
    residency = _engine_states.pop(server_id, None)
    _correction.pop(server_id, None)
    # #375: the family *identity* stays, deliberately. What #132 clears is a claim about what the engine
    # holds; which family an endpoint belongs to is not such a claim, and dropping it would make the
    # guard blind on exactly the machines this inference exists for until some other caller happened to
    # hand warmth the Server row. The claim the family licenses is bounded another way: an inferred
    # resident can only ever hold a swap out to `min(its lease, its last serve + grace)`, so a fact about
    # a machine that restarted is a hold that has already run out, and `_served_at` — which survives this
    # call for the same reason #333's swap memories do — is what it decays against.
    # #397: the mirror goes with everything else learned about this machine — a rediscovered server may
    # sit behind a restarted engine holding nothing, and #132's stale warm flag is exactly the lie this
    # call exists to clear. One thing is re-pushed rather than dropped: #333's swap memories deliberately
    # survive this call (see below), so a model still under a ping-pong hold has to stay `held` in the
    # dispatcher's copy. Dropping it would leave the mirror *more* optimistic than the guard it mirrors,
    # which is the one direction a projection must never drift.
    holds = {key[1]: until for key, until in _swap_hold.items() if key[0] == server_id}
    # #400: the same argument as the ping-pong holds below. `_served_at` survives this call (see the
    # #333 note at the end), so a machine whose quiet clock is still running has a guard in this process
    # that will refuse the swap on the next arrival — and a mirror that dropped the claim would read
    # *more* startable than the guard holding it, which is the one direction #397's projection must not
    # drift.
    quiet = scheduler_registry.load_states.quiet_claims(server_id)
    # #478: the lease clock survives this call for the same reason `_served_at` does, and for the opposite
    # reason to `_warm`. A flap that only lost the network leaves the engine holding the same model, so
    # "this model has been on this machine for 140 s" is still true; clearing the stamp would let a
    # machine that flaps every two minutes renew its lease for free and never hand the model over at all.
    scheduler_registry.load_states.invalidate(server_id)
    mirror = scheduler_registry.load_states
    for model, until in holds.items():
        mirror.note(server_id, model, START_HELD, until=until)
    for model, quiet_until in quiet.items():   # `quiet_claims` may carry an unbounded claim (#422)
        mirror.note(server_id, model, START_QUIET, until=quiet_until)
    if (warm or cooldown or failed_windows or episodes or native is not None or residency is not None):
        log.info("warmth_invalidated", server_id=server_id, dropped_warm=len(warm),
                 dropped_cooldown=len(cooldown), dropped_load_failed=failed_windows,
                 dropped_busy_episodes=len(episodes),
                 dropped_native=native is not None, dropped_residency=residency is not None)
    # #333's swap memories deliberately survive this call. A flap that only lost the network leaves
    # the engine holding the same model, and dropping the ping-pong hold there would restore the
    # thrash the guard exists to prevent on the first arrival after recovery. A real engine restart
    # needs no clearing either: warmth and the native read are gone, so nothing is believed resident,
    # and the guard's own "a load that evicts nothing is not a swap" test releases the hold on the
    # next arrival. The rate window needs no help — it is a wall-clock rate and ages out by itself.


def load_failed(server_id: int, model: str) -> bool:
    """Is this pair remembered as a load that failed, inside its window (#312)?

    Synchronous, and it only drops an entry whose window has already run out, so dispatch can consult
    it before taking a slot: a load that cannot happen must not be attempted by every request queued
    behind the first one.
    """
    return _load_failures.remaining_s((server_id, model)) > 0.0


def load_failure_retry_after(server_id: int, model: str) -> int:
    """Seconds left on this pair's load-failure window: the `Retry-After` its refusal carries.

    Honest to give because the memory is a clock and not a grudge — the window ends on its own, and
    an observation about the engine (a probe that answered, a served dispatch, the model proved
    resident, `invalidate_server`) ends it sooner.
    """
    return max(1, math.ceil(_load_failures.remaining_s((server_id, model))))


def record_load_failure(server_id: int, model: str, *, cause: str, latency_ms: int,
                        probe: int | None) -> None:
    """Remember that this machine could not bring this model up (#312).

    The two places that learn it are a warm-up probe that spent real time and failed, and a load the
    engine reported as `loading` whose wait ran out. The window is `warm_cooldown_s`, the same bound
    a failed probe gets, because the promise is the same one: how often a struggling engine is asked
    again. Held by a clock rather than forever on purpose — the common causes (out of memory while
    another model is resident, an engine mid-restart) heal by themselves, and a machine blacklisted
    until an operator notices would take its traffic out of the fleet on a transient fault.
    """
    until = _load_failures.arm((server_id, model), get_settings().warm_cooldown_s)
    # #397: mirrored with the same deadline. `refused` and `held` are different states because they end
    # for different reasons — a load failure ends when the engine is asked again and answers, a hold
    # ends when its window runs out — and a dispatcher deciding whether to pay a load needs to know
    # which of the two it is waiting for.
    scheduler_registry.load_states.note(server_id, model, START_REFUSED, until=until)
    log.warning("warm_load_failed", server_id=server_id, model=model, probe=probe,
                latency_ms=latency_ms, cause=cause,
                retry_after_s=max(1, math.ceil(until - time.monotonic())))


def forget_load_failure(server_id: int, model: str) -> None:
    """Drop one remembered load failure — the router's own current fact about residency (#312)."""
    _load_failures.end((server_id, model))
    # #397: the refusal is gone, which is not the same as the model being startable. This call is made
    # when a *different* fact ended the memory (the model proved resident on a stored verdict, #312's
    # "the memory ends on evidence" clause), and that fact may live outside this module — so the mirror
    # goes to `unknown`, its honest floor, rather than adopting a claim it did not observe.
    scheduler_registry.load_states.forget(server_id, model)


def _starving(server_id: int, model: str, hold_left_s: float) -> bool:
    """#333's starvation floor for the ping-pong guard, read through #314's backlog reader.

    The ticket's rule is that the guard must never become a refusal that hurts a real caller, which
    is #165's residency floor written down. A waiter on this machine for this model that has already
    waited at least as long as the router still intends to hold it has paid the cooldown's worth of
    waiting, so letting the swap happen is cheaper for that caller than refusing it again.

    Compared against the **remaining** hold rather than the whole `model_swap_cooldown_s`. That
    sizing was written when `queue_wait_timeout_s` defaulted to 60 s, so a waiter could not outlive
    a cooldown and a floor against the full cooldown was a guard that never fired. #409 raised the
    ceiling to 600 s, and the live fleet waits against it: #478's read (comment 16945) saw served
    rows at 154, 216, 490 and 517 s and two callers ending at exactly 600.0 s. Both forms now fire,
    so "sized so it can fire" is no longer a reason to prefer one over the other — whether it should
    compare against the remaining hold or the whole cooldown is on #478 with #400 and #414, and this
    code stays as it is until that answer arrives. Consulted only when a guard is about to bite, so
    the request path never pays the heap scan.
    """
    try:
        rows = scheduler_registry.backlog_by_model()
    except Exception as exc:  # a reader that cannot answer must not change the answer
        log.debug("swap_starvation_reader_failed", server_id=server_id, model=model, error=str(exc))
        return False
    for row in rows:
        if row.model != model:
            continue
        for srv in row.servers:
            if srv.server_id == server_id and srv.oldest_wait_s >= hold_left_s:
                log.info("model_swap_cooldown_starved", server_id=server_id, model=model,
                         waited_s=srv.oldest_wait_s, hold_left_s=round(hold_left_s, 1))
                return True
    return False


def _last_rival_pair(server_id: int, model: str) -> tuple[str, float] | None:
    """The same read as above, with **which** model that was: #478's lease is a bound on one model's
    claim, so the guard needs the name whose claim it is shortening, not only the instant."""
    stamps = _served_at.get(server_id)
    if not stamps:
        return None
    latest: tuple[str, float] | None = None
    for other, at in stamps.items():
        if other == model:
            continue
        if latest is None or at > latest[1]:
            latest = (other, at)
    return latest


def _parked_rivals(server_id: int, served: str) -> set[str]:
    """Waiters standing on this machine for a model that serving it here would have to load (#478).

    The subjects of a claim that does not exist yet. Two kinds are not rivals at all: a model already
    proven resident here needs no load, so there is no swap to defer (the same exemption
    `swap_guard_holds` makes when it finds no rival); and a model with a warm-up probe in flight is
    already mid-load on this machine (#103), which the dispatcher holds back by its own rule.
    """
    sched = scheduler_registry.peek(server_id)
    if sched is None:
        return set()  # a machine the router has never queued for has no waiters to write about (#66)
    out: set[str] = set()
    for model in sched.waiting_models(exclude=served):
        if model in sched.probing or resident(server_id, model):
            continue
        out.add(model)
    return out


def lease_age_s(server_id: int, model: str, *, now: float | None = None) -> float | None:
    """How long this machine's current claim on `model` has been running (#478), or None when it has no
    claim this module stamped — a model proved resident by an engine read rather than by a served
    dispatch, or one that arrived before this clock existed.

    Read by #381's lease shadow to name the age of the claim it is deciding about, and by the guard to
    decide when that claim ends. A model the router pushed out has no age: its next load starts a fresh
    claim, which is what keeps a re-load from inheriting an expired lease.
    """
    taken = _lease_taken_at.get((server_id, model))
    return None if taken is None else (now or time.monotonic()) - taken


def _claim_deadline(server_id: int, resident: str, last_served: float, now: float,
                    settings) -> tuple[float, str]:
    """When the resident model's claim on this machine ends, and which half of #478's pair set it.

    `min(lease_taken_at + model_lease_s, last_served + model_lease_idle_release_s)`: the grace renews on
    activity, the lease does not. That asymmetry is the whole mechanism — #400's quiet period alone could
    only ever answer "not yet", because `_restart_quiet_clocks` moves its deadline with every served turn
    and a model with steady traffic therefore held a machine for exactly as long as its traffic arrived.
    The lease is the number that says *this model has had the machine long enough*, which is what
    `SPEC-M4`'s prevention and #386 ruling 4's ceiling both need.

    Returns `(deadline, bound)` where `bound` is `"idle"` or `"lease"`, so the log line and #381's shadow
    can say which rule ended the run. A resident with no lease stamp — one the router proved resident
    through an engine read rather than a served turn — is bounded by the grace alone, which is the
    pre-#478 behaviour rather than a new one.

    Which of the two won is #476's `claims.tightest`, and the ordering there is what makes `"lease"` mean
    what it says: the idle release is the bound this resident **always** has, so it is the fallback that
    wins ties, and the lease has to be strictly sooner to be named. A pair of bounds that agreed and
    reported the lease anyway would have the row claim a reason the machine did not act on.
    """
    idle_until = last_served + max(0.0, settings.model_lease_idle_release_s)
    taken = _lease_taken_at.get((server_id, resident))
    lease_s = max(0.0, settings.model_lease_s)
    if taken is None or lease_s <= 0.0:
        return idle_until, "idle"
    bound, until = claims.tightest((("lease", taken + lease_s),), otherwise=("idle", idle_until))
    return until, bound


def _is_asked_for(server_id: int, model: str) -> bool:
    """Is this machine's resident model still being asked for — a turn in flight, or a waiter parked for it?

    The distinction #478's pair of numbers turns on. 60 s of *no new requests* is not 60 s of no activity
    (`SPEC-Q4`, #441, #446): a generation running for three minutes is a busy model, and the machine that
    is answering it is mid-slice, not quiet. So the read takes the two facts the router actually has — a
    slot this model is holding, or a waiter on this machine's queue that wants it — rather than a rate.
    """
    sched = scheduler_registry.peek(server_id)
    if sched is None:
        return False  # a machine the router has never queued for is not being asked for anything (#66)
    if sched.active_by_model.get(model, 0) > 0:
        return True
    return sched.wait_facts(model)[0] > 0


def _starvation_floor(server_id: int, resident: str, bound: str, left_s: float,
                      settings: Settings) -> float:
    """How long a waiter has to have waited before a claim must give way to it (#400, read for #478).

    #400's sentence is *"the hold releases early when a waiter has already waited as long as the hold has
    left to run"*, and it is the right number when what is holding the machine is **silence**: the grace is
    a silence window, its deadline does not move while nobody is served, and what it has left to run is
    exactly what the caller is being asked to wait.

    Read against a **busy** resident that same sentence dissolves the number #478 exists to author. A grace
    deadline moves with every served turn, so a machine whose resident is being asked for continuously
    always has the grace's whole length left to run, and a floor measured on it fires the moment a waiter
    has sat out one grace — which is not a bounded residence but the old rotating churn with a longer name.
    Measured on the #478 rig: 40 turns on a one-slot box changed resident model every 0.66 s against a
    1.80 s lease, the floor releasing the rival at the grace on every one of those hand-overs. So while the
    resident is still asked for, the claim is weighed against **the whole lease**: the claim ends when its
    lease ends, which is the hand-over the ruling asked for ("a model that is being asked for keeps the
    machine for up to 180 s, even when another model is wanted"), and the floor is still what releases a
    waiter that has sat through a whole lease because the machine kept taking fresh leases for other models
    under it. #400's point (#165: a guard protecting a cache must never become a refusal that hurts a real
    caller) is preserved at the scale of the number being guarded: the wait a claim can ask is never longer
    than the window the claim itself is running.
    """
    if bound == "lease" or _is_asked_for(server_id, resident):
        return max(0.0, settings.model_lease_s)
    return left_s


def _quiet_starved(server_id: int, model: str, left_s: float, *, event: str) -> bool:
    """#400's starvation floor: has a waiter on this machine already waited as long as this claim's floor
    asks it to wait (#400, read for #478 by `_starvation_floor`)?

    The same rule #333 applies to its own hold (#165: a guard protecting a cache must never become a
    refusal that hurts a real caller), read the cheap way — this machine's own queue through
    `ServerScheduler.oldest_wait_s`, not #314's fleet scan, because a quiet wait is by construction on
    this machine: the caller that is held here is queued here.
    """
    sched = scheduler_registry.peek(server_id)
    if sched is None:
        return False
    waited = sched.oldest_wait_s(model)
    if waited is None or waited < left_s:
        return False
    log.info(event, server_id=server_id, model=model, waited_s=round(waited, 1),
             quiet_left_s=round(left_s, 1))
    return True


def _quiet_verdict(server: Server, model: str, now: float) -> tuple[str, int]:
    """Is this machine's resident model still inside its claim on the machine — the grace or the lease,
    whichever ends first (#400, bounded by #478)?

    Returns `("", 0)` when nothing is being served here inside either window — or when a waiter has already
    waited as long as the claim has left to run, which is the same starvation floor #333's guards use. When
    it binds, the mirror is stamped `quiet` with the deadline, because the dispatcher, not only this walk,
    has to decline the pair: a request that reached this machine's queue would otherwise be handed a freed
    slot and walk straight into the eviction the rule exists to defer.

    The lease half is what turns this from a renewal into a bound. Past `model_lease_s` of ownership the
    resident is pushed out **while its own traffic is still arriving**, which is the hand-over #478 exists
    to make happen: a model loaded for its lease has been paid for, and the machine goes to the next model
    with demand on it. The caller that wanted the resident's model is still queued, never refused — #400's
    ruling is untouched in that direction.
    """
    settings = get_settings()
    idle = max(0.0, settings.model_lease_idle_release_s)
    if idle <= 0:
        return "", 0
    pair = _last_rival_pair(server.id, model)
    if pair is None:
        return "", 0
    resident, last = pair
    until, bound = _claim_deadline(server.id, resident, last, now, settings)
    left = until - now
    if left <= 0:
        scheduler_registry.load_states.clear_quiet(server.id, model)
        return "", 0
    # #400's starvation floor: a claim never outlasts the wait it is asking of a caller who has already
    # paid that wait. Which number that is — the grace's remaining time, or the whole lease — is what
    # `_starvation_floor` rules, and it is the difference between a lease that holds a machine and a lease
    # that renews its way out of holding one.
    if _quiet_starved(server.id, model,
                      _starvation_floor(server.id, resident, bound, left, settings),
                      event="model_lease_starved"):
        scheduler_registry.load_states.clear_quiet(server.id, model)
        return "", 0
    scheduler_registry.load_states.note(server.id, model, START_QUIET, until=until)
    log.info("model_lease_hold", server_id=server.id, model=model, resident=resident,
             served_s_ago=round(now - last, 1),
             lease_age_s=round(lease_age_s(server.id, resident, now=now) or 0.0, 1),
             bound_by=bound, retry_after_s=max(1, math.ceil(left)))
    return QUIET_REASON, max(1, math.ceil(left))


def _restart_quiet_clocks(server_id: int, served: str, now: float, settings,
                          single_model: bool) -> None:
    """Give every claim this machine holds its resident's deadline — and write the ones that were missing
    (#400, bounded by #478).

    Two verbs, and only the first one used to exist here.

    **Renew** is #400's: the idle release is measured from the last thing this machine served, so the
    deadlines the mirror holds have to move with the fact they mirror. Without this a model with steady
    traffic would lose its cache the moment the *first* window expired, however busy it had been since —
    which is the opposite of the rule the maintainer ruled on #400.

    **Create** is the half #478 was opened for and #400 left unbuilt (#478 comment 14443: "this commit
    bounds every hold the guard gives; it does not yet change how often the guard is asked"). A claim was
    only ever written by `swap_guard_holds`, which the router consults on the candidate walk — so the only
    waiters this rule ever reached were ones whose walk happened to arrive while a rival was already
    resident. A waiter that parked *first* has no claim at all: when the machine's residency moves under
    it, which is this instant, nothing has been written about it, and the dispatcher hands it the freed
    slot and the engine pays the eviction the rule exists to defer. That is #400's own original finding —
    on a one-slot machine with a queue the guard bounded nothing that mattered — and it is why the lease
    tests were still red after the bound shipped. Serving a model is the moment every other model's wait
    on this machine begins, so this is where their claim is created.

    The lease is the half that does not move (#478): every renewed deadline is capped at
    `lease_taken_at + model_lease_s` for the model that is resident, so a model with uninterrupted demand
    still has a run that **ends**, and the callers held behind it are dispatched at that instant rather
    than pushed behind a fresh window. That cap is what #386 ruling 4 asked for and #400 did not build:
    before it a resident with steady traffic pushed its own deadline forward forever, and no other model
    with demand on the machine ever got it.

    `served` itself is skipped: this call happens beside the `resident` write for the model that was
    just served, and a resident model has no claim to wait out on the machine it is on.

    Costs one read of this machine's mirrored pairs and one of its own waiters on every served request on a
    single-model machine, both empty in the common case (nobody is being held away from this machine, nobody
    is waiting for another model), and both bounded by the handful of models one engine holds and the queue
    ceiling §5 sets. Each held model is weighed against the same starvation floor the guard uses, so a
    waiter that has already paid the window is not pushed back behind a fresh one — the rule #478 records
    the lease inheriting from #400 unchanged, and the reason a *busy* machine's slice can still end early.
    """
    quiet = max(0.0, settings.model_lease_idle_release_s)
    if not settings.warm_guard_enabled or quiet <= 0:
        return
    mirror = scheduler_registry.load_states
    mirror.clear_quiet(server_id, served)
    held = set(mirror.quiet_claims(server_id))
    created: set[str] = set()
    if single_model:
        created = _parked_rivals(server_id, served) - held
        held |= created
    if not held:
        return
    until, bound = _claim_deadline(server_id, served, now, now, settings)
    if until <= now:
        # #478: the resident's lease has run out on this very serve, so nothing may be held behind it any
        # more. The held callers are dispatched at this instant rather than pushed behind a fresh window,
        # and the next arrival with demand for another model takes the machine. This is the hand-over the
        # lease exists to make happen on a *busy* machine, which is the case #400's renewal could never
        # produce: a resident with steady traffic used to renew its way past every deadline.
        for other in held:
            mirror.clear_quiet(server_id, other)
        log.info("model_lease_ended", server_id=server_id, resident=served,
                 lease_age_s=round(lease_age_s(server_id, served, now=now) or 0.0, 1),
                 released=sorted(held))
        return
    for other in held:
        # Same rule as `_quiet_verdict`, through the same floor: a grace-bounded wait yields to a caller
        # that has already sat it out, a lease-bounded one runs to its lease.
        if _quiet_starved(server_id, other,
                          _starvation_floor(server_id, served, bound, until - now, settings),
                          event="model_lease_starved"):
            mirror.clear_quiet(server_id, other)
            continue
        mirror.note(server_id, other, START_QUIET, until=until)
    log.debug("model_lease_renewed", server_id=server_id, resident=served, bound_by=bound,
              until_s=round(until - now, 1), held=sorted(held), created=sorted(created))


def swap_guard_holds(server: Server, model: str) -> tuple[str, int]:
    """Does the router decline to make this machine swap *right now* in order to serve `model`?

    Returns `("", 0)` when the load may proceed, else the reason and the seconds the caller should wait:

    * `"ping_pong"` / `"rate"` — #333's two axes. The walk **passes the candidate over** on these,
      before its slot, and a caller with no other answer gets 503 `model_swap_cooldown`.
    * `"quiet"` — the model lease (#400, bounded by #478): this machine served another model inside
      `model_lease_idle_release_s`, or the model that is resident here has not yet used up its
      `model_lease_s`, so pushing it out is deferred rather than declined. The deadline is
      `min(lease_taken_at + model_lease_s, last_served + model_lease_idle_release_s)`. The walk does
      **not** skip on this reason: the caller is admitted to that machine's queue and the dispatcher
      holds the pair until the deadline, which is the difference the maintainer ruled on #400 —
      *"eviction waits out a quiet period, it is not a refusal"*.

    Synchronous and cheap by construction, so the candidate walk can consult it **before taking a slot**
    (#312's shape: no queue time, no warm-up probe, no engine round trip, no attempt row). It reads only
    this process's memories; the one call that could be expensive, #314's backlog scan, happens only when
    a guard is already about to bite.
    """
    settings = get_settings()
    if not settings.warm_guard_enabled or not server.single_model_mode:
        return "", 0
    # #375: the guard is the place the router most needs to know *what kind of machine* this is, and the
    # candidate walk is where a Server row is in hand on every admission. Recording it here is what makes
    # the residency inference available on the read side (`resident()`, `resident_rivals()`), which is the
    # half #366 could not close for a family that cannot be asked what it holds.
    _note_residency_family(server.id, server.engine_type)
    now = time.monotonic()
    key = (server.id, model)
    # The router's own current fact about residency outranks the memory, exactly as #312's does: a
    # model proven resident needs no load at all, so there is no swap to cooldown and the hold is
    # stale rather than protective. `resident()` is that fact, and #344's eviction shadow reads the
    # same one, so the two of them cannot disagree about whether a swap is happening at all.
    if resident(server.id, model) or not _resident_rivals(server.id, model):
        # No rival means this load evicts nothing, so it is not a swap (#333 scope 4): an idle
        # single-model engine bringing up its first model, and any host that really holds several
        # models, must not pay a cap. The hold is spent by that decision.
        _swap_hold.pop(key, None)
        # #397: demote the mirrored hold only, not the pair's state — on the resident branch another
        # write already recorded `resident`, and overwriting it with `unknown` here because a guard
        # released would lose a fact to tidy the mirror. #400: same for a quiet wait — a load that
        # evicts nothing has no resident model to keep quiet.
        scheduler_registry.load_states.clear_held(server.id, model)
        scheduler_registry.load_states.clear_quiet(server.id, model)
        return "", 0
    hold_until = _swap_hold.get(key)
    if hold_until is not None:
        left = hold_until - now
        if left <= 0:
            _swap_hold.pop(key, None)
            scheduler_registry.load_states.clear_held(server.id, model)
        elif not _starving(server.id, model, left):
            return "ping_pong", max(1, math.ceil(left))
    window = max(1.0, settings.model_swap_cooldown_window_s)
    times = [t for t in _swap_times.get(server.id, []) if now - t < window]
    if times:
        _swap_times[server.id] = times
    else:
        _swap_times.pop(server.id, None)
    # #400: both of #333's axes having said "go", the quiet period gets the last word. It is checked
    # last rather than first on purpose: a pair already refused on its cooldown keeps the reason, the
    # hint and the refusal shape it had before this rule existed, and the quiet period only ever defers
    # a swap that #333 would have allowed. Nothing here is softer than what was already binding.
    if settings.model_swap_cooldown_max_swaps <= 0:
        # #407: the cap switched off. The swaps are still counted (the queue view and #381's rotation
        # clock read them), and the two guards that were never this one — the ping-pong hold above and
        # the lease below — keep their say.
        return _quiet_verdict(server, model, now)
    if len(times) < settings.model_swap_cooldown_max_swaps:
        return _quiet_verdict(server, model, now)
    if now - _last_service.get(server.id, 0.0) >= window:
        # The rate guard's starvation floor: this machine has done nothing for a whole window, so
        # what the cap is protecting is a cache nobody is waiting for.
        return _quiet_verdict(server, model, now)
    # The honest hint: the moment the oldest swap leaves the window is when the cap opens, which is
    # strictly better information than "1 second" (#362 measured what that floor costs a polite
    # client). Floored at 1 because the window is a float and a hint of 0 asks the client to retry
    # into the same refusal.
    return "rate", max(1, math.ceil(window - (now - min(times))))


def note_swap_refusal(server_id: int) -> None:
    """Count one candidate this guard passed over, for the queue view (#333 scope 6)."""
    window = max(1.0, get_settings().model_swap_cooldown_window_s)
    now = time.monotonic()
    kept = [t for t in _swap_refusals.get(server_id, []) if now - t < window]
    kept.append(now)
    _swap_refusals[server_id] = kept


def swap_counters(server_id: int) -> dict[str, int]:
    """This machine's live #333 figures, for the queue view and the per-server stats rows.

    `swaps_in_window` counts router-caused swaps inside `model_swap_cooldown_window_s`,
    `swap_refusals` the candidates the guards passed over in the same window, `swap_holds` the models
    the ping-pong cooldown is holding right now. Live and in-process, like `active` and `queued` on
    the same row — the history is already the ledger's `model_swap_cooldown` rows (#133). Zeroes are
    the truth here rather than an unmeasured figure: these describe the router's own decisions, not
    an engine's answer, so a machine that has not swapped really has not swapped.
    """
    window = max(1.0, get_settings().model_swap_cooldown_window_s)
    now = time.monotonic()
    return {
        "swaps_in_window": sum(1 for t in _swap_times.get(server_id, []) if now - t < window),
        "swap_refusals": sum(1 for t in _swap_refusals.get(server_id, []) if now - t < window),
        "swap_holds": sum(
            1 for (sid, _model), until in _swap_hold.items() if sid == server_id and until > now
        ),
    }


def last_swap_s(server_id: int, *, now: float | None = None) -> float | None:
    """Seconds since this machine's last router-caused swap, or None when it has never made one here.

    #381's rotation clock. A long value is not a stale one — this deliberately reads past
    `model_swap_cooldown_window_s`, where the rate guard's own list prunes — because "this machine has
    been on one model for 40 minutes" is the fact a ceiling is being chosen against, and pruning it to
    the rate window would report a machine nobody has swapped in an hour as one that has never swapped.
    None is a third fact: no swap has happened in this process, which is what a freshly booted router
    or a machine that has only ever held one model looks like (#66).
    """
    entry = _last_swap.get(server_id)
    if entry is None:
        return None
    clock = time.monotonic() if now is None else now
    return max(0.0, clock - entry[0])


def swap_back_s(server_id: int, model: str, *, now: float | None = None) -> float | None:
    """Seconds since the last router-caused swap **that let `model` go**, or None when no swap in
    memory did (#381).

    The one question #381's ceiling exists to answer, answered without a threshold: this machine is
    being asked for a model its own most recent swap evicted, so the hand-over it is contemplating is
    a way back, not a way forward. Not the same as `last_served_s` — a model can be served, then
    evicted by a swap, then served again by an engine that really holds several, and only the swap
    record says which of those made it leave. Both the interval and the fact that the last swap was the
    one that evicted it are what the ceiling's default has to be chosen from, which is why this is a
    reader rather than a log line.
    """
    entry = _last_swap.get(server_id)
    if entry is None or model not in entry[1]:
        return None
    clock = time.monotonic() if now is None else now
    return max(0.0, clock - entry[0])


def retry_after(server_id: int, model: str, reason: str) -> int:
    """Retry-After hint for the 503 `model_warming` refusal."""
    if reason == "cooldown":
        cooling = _cooldown.get((server_id, model))
        if cooling is None:
            return 1  # the window has already run out; a retry now costs nothing extra
        return max(1, math.ceil(cooling[0] - time.monotonic()))
    if reason == "loading_timeout":
        # #312: this wait has just recorded a failed load, so the hint is that window rather than
        # the 5 s guess below — the next arrival is refused `model_load_failed` until it ends, and a
        # client told "5" would retry into a refusal that costs it nothing but changes nothing.
        return load_failure_retry_after(server_id, model)
    return 5


async def _native_map(server: Server) -> dict[str, str] | None:
    """Fresh-enough native load-state map, shared across concurrent admissions: one
    fetch per `warm_state_cache_s` per server, serialized by a lock so a queue of
    waiting requests cannot turn admission into a GET storm.

    A fresh read is also an observation, so #227 rule 4 publishes it: this is the path that
    keeps `ServerModel.status` honest inside a health interval, on the engines whose state
    changes as models load and swap. Publishing happens only after a fetch, never on a cache
    hit, and the writer skips a row that already holds that verdict.
    """
    settings = get_settings()
    lock = _locks.setdefault(server.id, asyncio.Lock())
    async with lock:
        now = time.monotonic()
        fetched, states = _native.get(server.id, (0.0, None))
        if now - fetched >= max(settings.warm_state_cache_s, 0.25):
            states = await load_state_map(server)
            _native[server.id] = (time.monotonic(), states)
            if states is not None:
                # The read is both a gate answer and an observation: the gate keeps its own freshness
                # window, and the residency record takes the fact (#366) so a later admission that
                # finds the gate cache still warm does not lose what the engine said.
                note_native_residency(server.id, states)
                await _publish_states(server.id, states)
        return states


async def _publish_states(server_id: int, states: dict[str, str]) -> None:
    """Store every load state one native read reported (#227 rule 4), skipping anything the
    engine spells in a way this router does not read.

    One call for the whole read (#530 F4): an engine that names fourteen models used to cost
    fourteen pool checkouts for it, on the admission path, every `warm_state_cache_s`.
    """
    statuses = {
        model: status for model, state in states.items()
        if (status := _NATIVE_STATUS.get(state)) is not None
    }
    await _write_verdict(server_id, statuses)


async def _probe(
    server: Server, model: str, path: str, probe_body: dict, protocol: str = OPENAI
) -> tuple[bool, str]:
    """Tier 2 (and Tier 1 not-loaded): an internal 1-token request that carries the
    engine through the load. The caller holds this request's scheduler slot across the
    probe; the scheduler's probing gate keeps same-model waiters queued until it ends.

    #180: B6 showed the per-model gate cannot see probe-vs-probe collisions — two cold
    models probing at once land in the same swap window (194 instant 500s, 749 cascade
    refusals). The engine-wide `_probe_gates` lock makes the probe single-flight per
    server: an arrival for another model waits behind the in-flight probe up to
    `warm_probe_wait_s`, then re-evaluates (`_probe_under_gate`); waiting the bound out
    yields `probe_busy` — 503 model_warming + Retry-After with no engine attempt (no 502
    warm_probe_failed row)."""
    settings = get_settings()
    gate = _probe_gates.setdefault(server.id, asyncio.Lock())
    try:
        async with asyncio.timeout(max(0.1, settings.warm_probe_wait_s)):
            await gate.acquire()
    except TimeoutError:
        log.info("warm_probe_waited_out", server_id=server.id, model=model,
                 waited_s=settings.warm_probe_wait_s)
        return False, "probe_busy"
    try:
        return await _probe_under_gate(server, model, path, probe_body, protocol)
    finally:
        gate.release()


async def _probe_under_gate(
    server: Server, model: str, path: str, probe_body: dict, protocol: str = OPENAI
) -> tuple[bool, str]:
    """The probe proper, run engine-exclusively. The world may have moved while this
    arrival queued behind the gate, so re-derive the verdict before touching the engine:
    warm → admit, cooling → refuse, native LOADED (warmed meanwhile) → admit."""
    settings = get_settings()
    key = (server.id, model)
    now = time.monotonic()
    cooling = _cooldown.get(key)
    if cooling is not None:
        if cooling[0] > now:
            if cooling[1] == BUSY_COOLDOWN:
                _note_busy_skip()
            return False, "cooldown"
        _cooldown.pop(key, None)
    if _warm.get(key, 0.0) > now:
        return True, "warm"
    states = await _native_map(server)
    if states is not None and states.get(model) == LOADED:
        await _publish_warm(server.id, model, server.single_model_mode, server.engine_type)
        return True, "native_loaded"
    sched = scheduler_registry.get(server)
    # #718: this probe is a second touch of an engine this process still believes is mid-swap.
    # Counted before the round trip, because the cost of too short a window is the attempt itself.
    _note_busy_poke(server.id, model)
    sched.begin_probe(model)
    start = time.monotonic()
    status: int | None = None
    key_unreadable = False
    try:
        # #529: the probe rides the server's shared client. This is the case the shared pool was held back
        # for in the first commit — a probe is the router's own unadmitted traffic, and `PROBE_HEADROOM`
        # in `transport.upstream_limits` is what keeps it from queueing behind inference on a saturated
        # machine, which would time out and be recorded as a sick engine.
        async with shared_client(server, protocol) as client:
            resp = await read_bounded(
                client,
                "POST",
                path,
                json=probe_body,
                timeout=httpx.Timeout(
                    connect=settings.upstream_connect_timeout,
                    read=settings.warm_probe_timeout_s,
                    write=settings.upstream_connect_timeout,
                    pool=settings.upstream_connect_timeout,
                ),
            )
            status = resp.status_code
    except EngineKeyUnreadable:
        # #247: the probe never reached the engine because this router cannot read the server's
        # stored credential (`decrypt_failed` is already logged naming the server). Keep it apart
        # from a load failure so neither the cooldown nor the client's 503 says "warming".
        key_unreadable = True
        status = None
    except Exception:
        # Transport failure, timeout, or an answer over #266's cap (#949): none of them is a load verdict,
        # so the pair stays where it was rather than being marked warm or sick on a body this router
        # refused to hold.
        status = None
    latency_ms = int((time.monotonic() - start) * 1000)
    try:
        if status is not None and status < 400:
            await _publish_warm(server.id, model, True, server.engine_type)
            # #397: a probe that answered *is* the load on an opaque engine — the 1-token request carries
            # the engine through the swap — so its latency is this pair's observed load time. Recorded
            # only here and at the native-warm wait, never for a warm hit: an estimate polluted by ~0 ms
            # admissions would make every cold choice look cheap, which is why #334's pre-warm prices a
            # load from `warm_gate_ms` rows for the same reason.
            scheduler_registry.load_states.note_load_ms(server.id, model, latency_ms)
            log.info("warm_probe_ok", server_id=server.id, model=model, latency_ms=latency_ms)
            return True, "probed"
        if status is not None and status < 500:
            if latency_ms > settings.warm_instant_failure_ms:
                # The engine spent time on the warmup payload: the model loaded, it only
                # rejected the synthetic body. Warm enough for real traffic.
                await _publish_warm(server.id, model, True, server.engine_type)
                scheduler_registry.load_states.note_load_ms(server.id, model, latency_ms)
                log.info("warm_probe_4xx_warm", server_id=server.id, model=model,
                         status=status, latency_ms=latency_ms)
                return True, "probe_4xx_warm"
            # A fast 4xx means the engine answers HTTP but not this probe route/payload
            # (e.g. an embeddings-only model). Not a warmth verdict — let the real
            # request through so the engine can answer the client directly.
            log.debug("warm_probe_refused", server_id=server.id, model=model, status=status)
            return True, "probe_refused"
        # 5xx / transport failure: the load itself failed (or the engine is swapping).
    finally:
        sched.end_probe(model)
    if key_unreadable:
        # Nothing was learned about the model and nothing is cooled down: the engine was never
        # touched. The caller records the attempt as `decrypt_failed` and answers config, not
        # "warming" (#247).
        return False, "key_unreadable"
    _warm.pop((server.id, model), None)
    # #227 rule 4: the probe is the engine's answer about this load, so it is what the column
    # should record — a load that failed leaves the model unresident. The cooldown above is the
    # scheduling decision; this is the fact, and it is the only one available on engines that
    # publish no native load state at all.
    await _write_verdict(server.id, {model: ModelStatus.unloaded})
    # #181: classify the failure. An instant 5xx is the swap-window signature — the same
    # `warm_instant_failure_ms` rule Tier 3 applies to dispatch answers: the engine said
    # "I am mid-swap", not "this load failed". Re-check after the short busy cooldown.
    # A failure that spent real time (slow 5xx, read timeout, transport error) is a real
    # failure signal and keeps the long one.
    busy = status is not None and status >= 500 and latency_ms <= settings.warm_instant_failure_ms
    cooldown_s = settings.warm_busy_cooldown_s if busy else settings.warm_cooldown_s
    cd_until = time.monotonic() + cooldown_s
    _cooldown[(server.id, model)] = (cd_until, BUSY_COOLDOWN if busy else LOAD_COOLDOWN)
    if busy:
        _note_busy_verdict(server.id, model)  # #718: this is the verdict the short window is for
    # #397: a failed probe means this machine declined to bring the model up and will decline again
    # until the cooldown runs out, which is what `refused` says — regardless of whether the cause was a
    # load that spent real time failing (#312's memory, recorded below) or the instant 5xx that is an
    # engine mid-swap (#181). The mirror does not need the distinction; a dispatcher deciding whether to
    # place a waiter here needs only the deadline, and `retry_after_s` on the read carries it.
    scheduler_registry.load_states.note(server.id, model, START_REFUSED, until=cd_until)
    # #312: only a failure that spent real time is remembered as a failed load. An instant 5xx is
    # the swap signature (#181) — the engine is busy moving a model, not broken — so it keeps only
    # the short busy cooldown. A slow 5xx, a probe read timeout or a transport error is the engine
    # saying it cannot bring this model up, and on an opaque engine this probe *is* the load.
    if not busy:
        record_load_failure(server.id, model, cause="probe_failed", latency_ms=latency_ms,
                            probe=status)
    log.warning("warm_probe_failed", server_id=server.id, model=model, probe=status,
                latency_ms=latency_ms, cooldown_s=cooldown_s, busy=busy)
    return False, "probe_failed"


async def ensure_warm(
    server: Server, model: str, path: str, probe_body: dict, protocol: str = OPENAI
) -> tuple[bool, str]:
    """May this request be handed to the engine now?

    Returns ``(ok, reason)``. When ok is False the caller must skip this candidate
    (failover semantics, no client-visible attempt happened); the reason drives the
    client-facing 503 `model_warming` fallback and its Retry-After when no candidate
    could serve — except `key_unreadable` (#247), which is not a warmth verdict at all and
    is answered as a named configuration fault. ``protocol`` (#163 Phase 2) shapes the
    probe's credentials: a Messages probe reaches a keyed Anthropic engine the way that
    engine expects to be authenticated.
    """
    settings = get_settings()
    if not settings.warm_guard_enabled:
        return True, "guard_off"
    _note_residency_family(server.id, server.engine_type)  # #375: see `swap_guard_holds`
    key = (server.id, model)
    now = time.monotonic()
    cooling = _cooldown.get(key)
    if cooling is not None:
        if cooling[0] > now:
            if cooling[1] == BUSY_COOLDOWN:
                _note_busy_skip()
            return False, "cooldown"
        _cooldown.pop(key, None)
    if _warm.get(key, 0.0) > now:
        return True, "warm"

    states = await _native_map(server)
    if states is not None:
        state = states.get(model)
        if state == LOADED:
            await _publish_warm(server.id, model, server.single_model_mode, server.engine_type)
            return True, "native_loaded"
        if state == LOADING:
            # The engine is already swapping (external load, or one we triggered that
            # outlived its probe): wait the load out by polling state — probing now
            # would only poke the swap window.
            loading_seen = time.monotonic()
            deadline = loading_seen + settings.warm_wait_timeout_s
            interval = max(0.25, settings.warm_state_cache_s)
            while time.monotonic() < deadline:
                await asyncio.sleep(interval)
                states = await _native_map(server)
                if states is not None and states.get(model) == LOADED:
                    await _publish_warm(server.id, model, server.single_model_mode, server.engine_type)
                    # #397: the same price figure as a probe's, measured the same way — the wait this
                    # router spent while the engine brought the model up is what starting it here costs.
                    scheduler_registry.load_states.note_load_ms(
                        server.id, model, int((time.monotonic() - loading_seen) * 1000))
                    log.info("warm_native_warmed", server_id=server.id, model=model)
                    return True, "native_warmed"
            # #312: the engine said "loading" and the wait ran out. On an engine that does not load
            # on request — LM Studio answers a cold model with "Please load a model" rather than
            # loading it — a reported load can sit there indefinitely, and without the memory every
            # waiter behind this one pays another full `warm_wait_timeout_s` for a load that will not
            # finish. That is the most expensive repeat in the router, and it is what this records.
            record_load_failure(server.id, model, cause="loading_timeout",
                                latency_ms=int(settings.warm_wait_timeout_s * 1000), probe=None)
            return False, "loading_timeout"
        # state == NOT_LOADED, or the model is absent from the native map: probe.

    return await _probe(server, model, path, probe_body, protocol)
