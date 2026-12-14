"""Startability: can this machine begin model M now, and what would that cost (#397).

The dispatcher has always been able to ask one machine whether its **own admission rules** permit a
waiter — #98's same-model gate and #103's probe window, through `ServerScheduler._may_take`. It has
never been able to ask the question in front of that one: is this model actually resident here, or
how long would bringing it up take. "Can serve right now" has three axes (#305) — the origin mounts the
route, the model can do the request shape, and the model is resident or loadable — and the dispatcher
held the first two while the third was unreachable from it: that state lives in `routing/warmth`, which
the scheduler must not reach into. `routing/shared_backlog` said so in its own module docstring, and
every verdict it wrote was a **queue order** rather than a startability claim.

That gap blocks two builds at once, which is why it is its own ticket rather than a step inside one:

* **one fleet-wide dispatch queue (#393)**: a freed slot has to be awarded to a waiter this machine can
  *start*, not merely one its rules permit. Without a startability fact a shared queue converts idle
  slots into load storms — and the `idle_fill` rows that motivate the rewrite (91 on the sim rig, 27 on
  the live dev box, three of them timeouts at 59.5 s) are exactly the rows where a wrong choice costs
  most, because the whole appeal of filling an idle slot is that something is *ready* to go.
* **#345** (*volunteer a machine for capacity, not failover*): volunteering a machine **is** a
  load-cost decision — the machine may have to swap or evict to take the work.

Why a projection, and not a read
--------------------------------
The obvious implementation is to let the scheduler call `warmth.resident()`. It is rejected twice over.
`warmth` owns cooldowns, swap holds, probe gates and load-failure memories, and importing it would put
engine-facing behaviour behind a dispatch decision (#227 rule 4: the dispatch boundary reads facts, it
does not go and get them). It would also be a second *reader* of state the guard decides with, so two
places in `routing/` would hold a notion of residency.

So the facts move the other way, one-way, into the scheduler — the same direction the boundary already
runs, since `warmth` already calls `sched.begin_probe` / `end_probe` (warmth.py:732, 781) to tell the
scheduler what it learned. `warmth` calls `note_*` here at the handful of points where its own state
actually moves, carrying the **deadline** it holds alongside the claim. That is what makes this a
projection rather than a cache with its own expiry policy: a mirror entry's deadline is the same
`warm_valid_s` / `warm_cooldown_s` / `model_swap_cooldown_s` clock the guard itself holds, so it cannot
outlive the claim it mirrors, which is the acceptance bar this ticket sets. When something moves that the
mirror cannot see, the honest fallback is `unknown`, which degrades a decision toward "we cannot say"
rather than toward a false "ready".

Seven states, and why *unknown* is one of them
--------------------------------------------
`resident` — proven by a served request, a probe that answered, or the engine's own `LOADED`; or the
model is in flight on this machine right now (the third residency source #333's guard decides with,
which lives in the scheduler and therefore needs no mirroring).
`loading` — the engine says it is bringing the model up, or a warm probe is in flight for it. #333 rule
16 makes this admit nothing: *a model mid-warm-up grants nothing, not even a free slot*.
`loadable` — positively known **not** resident: the engine reported `not-loaded`, or a single-model
swap pushed it out. A load is possible; `est_load_ms` says roughly what it costs.
`held` — not resident, and #333's ping-pong guard currently refuses to load it back; `retry_after_s` is
the rest of the hold. Distinct from a refusal on evidence, because the two end for different reasons.
`quiet` — not resident, and this machine's resident model has served something inside
`model_lease_idle_release_s`, so the router will not push it out yet (#400). Unlike `held` the deadline
moves: every time the resident model serves, the quiet period restarts, because the fact the state
mirrors is "this machine has been busy on something else for less than the period", not "the router
decided once, for N seconds". It is the one state here whose wait is *not* a refusal — a caller held by
`quiet` is queued on that machine, and the dispatcher declines the pair until the deadline passes.
`refused` — #312's load-failure memory: this machine failed to bring this model up inside its window,
and a queue must not pay the same doomed attempt twice.
`unknown` — no fact at all. On an **opaque** engine that #375 left unknown (vLLM, llama.cpp, hosted
OpenAI-compatible: no load state to read, and no ruled licence to infer one) this is the permanent state
until a probe or a served dispatch. For oMLX and LM Studio a served dispatch leaves an inferred resident
(#375's answer: "the model this machine last served is resident until something else loaded"), so `unknown`
there means nothing has been served here yet. `unknown` is deliberately not folded into `loadable`: a load
is the expensive answer, and #66's rule holds in this file's own vocabulary — absence is a state, not a zero.

What it deliberately does not carry
-----------------------------------
**#333's swap *rate* cap** (`model_swap_cooldown_max_swaps` per `model_swap_cooldown_window_s`) is a
per-machine budget, not a per-(machine, model) fact: it says this machine has already swapped four
times, not that *this model* cannot come up. Putting it in a per-model state would be a lie of
composition — a model that is already resident pays no cap at all. It stays where it is decided
(`warmth.swap_guard_holds`, consulted by the candidate walk), and a dispatcher that needs it asks there.
Recording it here would also mean the projection owning a decision, which is the thing the boundary
above exists to prevent.

Same for capacity: `headroom` and `queue_full` remain the scheduler's own admission arithmetic. This
module answers only "could this machine *begin* this model", which is orthogonal to "does it have a
free slot to do it in".
"""
from __future__ import annotations

import math
import statistics
import time
from collections import deque
from dataclasses import dataclass, field

# The vocabulary, in the order a request meets these facts. Stored verbatim in
# `RequestLog.backlog_alt_startable`, so the strings here are a wire format: renaming one is a data
# migration for every row already written, not a code edit.
START_RESIDENT = "resident"
"""Proven warm, reported `LOADED` by the engine, or in flight on this machine right now."""
START_LOADING = "loading"
"""Being brought up: the engine reports a load, or #103's warm probe is in flight for it."""
START_LOADABLE = "loadable"
"""Known not resident, with nothing refusing the load: bringing it up is possible and costs `est_load_ms`."""
START_HELD = "held"
"""Not resident, and #333's ping-pong guard refuses to load it back until `retry_after_s` runs out."""
START_QUIET = "quiet"
"""Not resident, and this machine's resident model is still inside its claim on this box — it served
something inside `model_lease_idle_release_s`, or its `model_lease_s` has not run out — so the router will
not push it out for this model yet (#400, bounded by #478). The wait is a queue wait rather than a refusal,
which is why it is its own state and not folded into `held`: the two end for different reasons — `held`
expires on a cooldown the router chose once at the swap, `quiet` runs out at
`min(lease taken + model_lease_s, the resident's last serve + model_lease_idle_release_s)`. Serving the
resident pushes that deadline back, but only up to the lease: the grace renews, the lease does not."""
START_REFUSED = "refused"
"""#312: this machine failed to load this model inside its window; asking again now repeats the failure."""
START_UNKNOWN = "unknown"
"""No fact. On an opaque engine this is the normal state, and it must never be read as `loadable`."""

START_STATES: tuple[str, ...] = (
    START_RESIDENT, START_LOADING, START_LOADABLE, START_HELD, START_QUIET, START_REFUSED,
    START_UNKNOWN,
)

# How many observed load times a pair remembers. Five is enough to damp one slow outlier — a load
# that pays a swap into an engine already holding something runs longer than the next load into the
# room that eviction freed — while staying small enough that a stale figure ages out in minutes.
_MAX_COST_SAMPLES = 5


@dataclass(frozen=True)
class Startability:
    """What the router can say about starting one model on one machine, right now.

    `est_load_ms` is the median of this (machine, model) pair's own observed load times, or None when
    this machine has never been seen to bring this model up. None is a real answer and not a zero:
    #334's pre-warm prices a load from the pair's own `warm_gate_ms` history for the same reason —
    a figure invented from a fleet average is a guess about a machine that may be slower or faster
    than every other one in the fleet.

    `retry_after_s` is set on `held` and `refused`, where the wait has a known end. On `loading` it is
    None on purpose: the router does not know how much of the engine's load is left, and a client told
    to come back in N seconds when N was invented is the lie #362 exists to remove.
    """

    state: str
    est_load_ms: int | None = None
    retry_after_s: int | None = None

    @property
    def can_begin_now(self) -> bool:
        """Would serving this request here start immediately, with no load paid?

        `loadable` is deliberately **not** included. Rule 9's own wording is the reason — *"the
        alternative to queueing behind a warm server is paying a load, and a load dwarfs generation
        speed"* — so a dispatcher that treats loadable as ready is the dispatcher #9/#103 were written
        against. A caller that wants to pay the load asks about `state` and `est_load_ms` explicitly.
        """
        return self.state == START_RESIDENT


# One shared answer for "no fact", so a read that finds nothing allocates nothing on the dispatch path.
UNKNOWN = Startability(START_UNKNOWN)


@dataclass
class _Fact:
    """One mirrored claim. `until` is the deadline warmth holds on its own side, not a policy here."""

    state: str
    until: float | None = None


@dataclass
class _Pair:
    """Everything the mirror knows about one (machine, model) pair.

    `loads` is kept across state changes on purpose: the time a load took stays useful when the model
    is later evicted, which is exactly the moment #393's award order and #345's volunteer decision need
    a cost figure. Only `invalidate` (the machine's learned state was cleared wholesale) discards it.
    """

    fact: _Fact | None = None
    loads: deque[int] = field(default_factory=lambda: deque(maxlen=_MAX_COST_SAMPLES))


class LoadStateMirror:
    """The scheduler-side projection of `warmth`'s per-(machine, model) state. One-way: warmth writes,
    the dispatcher reads. Nothing here is consulted on the request path more often than the dispatcher
    already runs, and no read touches the engine, the database, or `warmth`.

    Held by `SchedulerRegistry` rather than by one `ServerScheduler`, for the reason #366 recorded the
    hard way: residency used to be learnable only from an admission, so a machine nobody routed to had
    no engine fact at all, and the guard drew the wrong conclusion from the silence. The scheduler
    objects are created on first admission; a projection hung off them would reproduce that blind spot
    for exactly the idle machines #393's idle-fill question is about.
    """

    def __init__(self) -> None:
        self._by_server: dict[int, dict[str, _Pair]] = {}

    # -- the one-way writes, all of them called from warmth where its own state moves ----------------
    def note(self, server_id: int, model: str, state: str, *, until: float | None = None) -> None:
        """Mirror one claim, carrying the deadline warmth holds with it.

        `until` may be None, which means warmth holds no expiry on the claim — an engine that reports
        `LOADED` keeps saying so until it says otherwise, and the mirror must not expire it earlier or
        it would under-claim against the guard it mirrors.

        One rule binds here rather than at each call site: **a live `held` or `quiet` is not lifted by a
        claim that the model is merely absent.** #333's hold and #400's quiet period are both router
        decisions ("not worth paying that swap yet"), while `loadable` is an engine fact ("it is not in
        there"), and the second does not undo the first — the model leaving the engine is what both were
        written about. The guard's own `clear_held` / `clear_quiet` are the only things that end them,
        plus expiry and `invalidate`. A claim of `resident` or `loading` does override either, because
        that is the engine saying the swap already happened, which is exactly when
        `warmth.swap_guard_holds` clears them too.
        """
        if not model or state not in START_STATES:
            return  # a state this module does not know is a caller bug; silence is safer than a guess
        pair = self._pair(server_id, model)
        if state == START_LOADABLE:
            live = self.claim(server_id, model)
            if live is not None and live.state in (START_HELD, START_QUIET):
                return
        pair.fact = _Fact(state, until)

    def note_absent(self, server_id: int, model: str) -> None:
        """The machine no longer holds `model`, and nothing currently refuses a load for it."""
        self.note(server_id, model, START_LOADABLE)

    def clear_held(self, server_id: int, model: str) -> None:
        """#333's hold no longer binds this pair: demote `held` and only `held`.

        Narrow on purpose. The guard clears its hold when a model proves resident, when a load would
        evict nothing, or when a waiter has waited as long as the hold — in the first two cases the
        pair's real state is already recorded by another write, and overwriting it with `unknown`
        because a hold ended would lose a fact to tidy the mirror.
        """
        self._clear_state(server_id, model, START_HELD)

    def clear_quiet(self, server_id: int, model: str) -> None:
        """#400's quiet period no longer binds this pair: demote `quiet` and only `quiet`.

        The mirror of `clear_held`, and separate from it rather than shared, because the two are written
        by different rules and a caller that means "the cooldown is over" must not release a quiet wait
        it knows nothing about.
        """
        self._clear_state(server_id, model, START_QUIET)

    def forget(self, server_id: int, model: str) -> None:
        """No claim survives: the honest answer becomes `unknown`. Cost history is kept (#334)."""
        pair = self._pairs(server_id).get(model)
        if pair is not None:
            pair.fact = None

    def replace(self, server_id: int, states: dict[str, tuple[str, float | None]]) -> None:
        """Rewrite this machine's residency facts from one whole engine read.

        Whole-map semantics matter: `warmth.resident()` answers from the current map, so a model that
        was `LOADED` last cycle and is simply *absent* from this one must stop reading as resident.
        Updating only the models present would keep a departed model resident forever. A pair the new
        read says nothing about keeps its cost history and loses its claim. Every write goes through
        `note`, so the rule that an absence does not lift a #333 hold binds here too.
        """
        pairs = self._pairs(server_id)
        for model, (state, until) in states.items():
            self.note(server_id, model, state, until=until)
        known = set(states)
        for model, pair in pairs.items():
            if model not in known and pair.fact is not None and pair.fact.state in (
                START_RESIDENT, START_LOADING
            ):
                pair.fact = None  # the engine no longer claims it; do not keep the claim ourselves

    def note_load_ms(self, server_id: int, model: str, ms: int) -> None:
        """Record how long a load this machine actually paid took, for the pair's own price.

        Only loads are recorded, never warm hits: folding ~0 ms admissions into the estimate would drive
        the median toward zero and make every cold choice look cheap, which is the mistake that makes
        #334's pre-warm price a load from `warm_gate_ms` rows rather than from a request average.
        """
        if not model or ms < 0:
            return
        self._pair(server_id, model).loads.append(ms)

    def invalidate(self, server_id: int) -> None:
        """Drop this machine's whole projection, mirroring `warmth.invalidate_server` (#132).

        A rediscovered server may sit behind a restarted engine holding nothing, and a `resident` claim
        kept across that is precisely #132's stale flag in a new place. The cost history goes with it:
        a load time from an engine that restarted is a fact about the old process.
        """
        self._by_server.pop(server_id, None)

    def reset(self) -> None:
        """Test/shutdown hook: drop everything."""
        self._by_server.clear()

    # -- the read side --------------------------------------------------------------------------------
    def claim(self, server_id: int, model: str, *, now: float | None = None) -> _Fact | None:
        """The mirrored claim for one pair, lazily expired exactly as warmth expires its own.

        Lazy and read-time, so a projection nobody consults costs nothing and an entry is never
        refreshed by a read it does not deserve.
        """
        pairs = self._by_server.get(server_id)
        if not pairs:
            return None
        pair = pairs.get(model)
        if pair is None or pair.fact is None:
            return None
        until = pair.fact.until
        if until is not None and until <= (now if now is not None else time.monotonic()):
            pair.fact = None  # the deadline warmth held has run out; the claim is no longer held
            return None
        return pair.fact

    def est_load_ms(self, server_id: int, model: str) -> int | None:
        """Median observed load time for this exact pair, or None when it has never been seen to load."""
        pairs = self._by_server.get(server_id)
        pair = pairs.get(model) if pairs else None
        if pair is None or not pair.loads:
            return None
        return int(statistics.median(pair.loads))

    def snapshot(self, server_id: int) -> dict[str, str]:
        """This machine's states as plain strings — for the queue view and for tests.

        A read with no policy attached: it never expires, never invents, and returns an empty dict for
        a machine it knows nothing about. A caller that cannot distinguish "cold" from "never looked"
        asks `claim()` for the specific pair, because an empty dict read as "all unloaded" is exactly
        the silence #366 misread.
        """
        now = time.monotonic()
        out: dict[str, str] = {}
        for model, pair in self._by_server.get(server_id, {}).items():
            fact = pair.fact
            if fact is not None and (fact.until is None or fact.until > now):
                out[model] = fact.state
        return out

    def held_claims(self, server_id: int) -> dict[str, float]:
        """This machine's live `held` claims as `model → deadline` (#333, read for the dispatcher since #499).

        The award-side mirror of `quiet_claims`, and deliberately narrower: a claim with no deadline is
        not reported, because the dispatcher's whole job with this read is to wait *until* something. A
        deadline-less `held` has no producer — warmth writes it only with `model_swap_cooldown_s`
        computed — so returning one would mean inventing a horizon here for a fact the guard never set
        (#66), and a caller that armed no wake for it would idle a machine with a waiter standing there.
        """
        now = time.monotonic()
        out: dict[str, float] = {}
        for model, pair in self._by_server.get(server_id, {}).items():
            fact = pair.fact
            if fact is not None and fact.state == START_HELD and fact.until is not None and fact.until > now:
                out[model] = fact.until
        return out

    def quiet_claims(self, server_id: int) -> dict[str, float | None]:
        """This machine's live `quiet` claims as `model → deadline` (#400).

        Read-side for the guard, which has to *extend* the deadlines it finds, so the expiry travels with
        the model rather than being re-derived by a caller that cannot see `_Fact`. Empty in the common
        case: nobody is being held away from most machines most of the time.
        """
        now = time.monotonic()
        out: dict[str, float | None] = {}
        for model, pair in self._by_server.get(server_id, {}).items():
            fact = pair.fact
            if fact is not None and fact.state == START_QUIET and (
                    fact.until is None or fact.until > now
            ):
                out[model] = fact.until
        return out

    def _clear_state(self, server_id: int, model: str, state: str) -> None:
        """Drop this pair's claim, and only when it *is* `state`."""
        pair = self._pairs(server_id).get(model)
        if pair is not None and pair.fact is not None and pair.fact.state == state:
            pair.fact = None

    def _pairs(self, server_id: int) -> dict[str, _Pair]:
        return self._by_server.setdefault(server_id, {})

    def _pair(self, server_id: int, model: str) -> _Pair:
        """The one record for a pair, created on first write.

        Separate from `claim`'s read path on purpose: a read for an unknown pair allocates nothing, so
        a dispatcher polling a machine it has never seen cannot grow the projection.
        """
        return self._pairs(server_id).setdefault(model, _Pair())


def retry_after_s(until: float | None, *, now: float | None = None) -> int | None:
    """Seconds until a mirrored deadline, floored at 1 — the #362 discipline.

    None when there is no deadline, because "we do not know how long" is a different message from
    "any second now", and a client told to come back in 0 seconds re-enters the same refusal.
    """
    if until is None:
        return None
    left = until - (now if now is not None else time.monotonic())
    return max(1, math.ceil(left))
