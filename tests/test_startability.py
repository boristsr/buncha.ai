"""Startability (#397): can this machine begin model M now, and what would that cost.

The dispatcher could always ask a machine whether its **own admission rules** permit a waiter
(#98's same-model gate, #103's probe window, through `ServerScheduler._may_take`). It could never ask
the question in front of that one — is the model resident here, or how long would bringing it up
take — because that state lives in `routing/warmth` and #227 rule 4 keeps the dispatch boundary from
going and fetching facts. #315's shadow therefore wrote reachability claims: an `idle_fill` row could
not tell an under-used machine from one that was idle for a reason.

#397 closes the gap with a **projection**, not a second reader: `warmth` pushes its per-(machine,
model) claims into `LoadStateMirror`, carrying the deadline it holds on its own side, and the
dispatcher reads only through `SchedulerRegistry.startability`. That direction is the whole design —
the acceptance bar is that **the mirror cannot outlive the claim it mirrors**, and it holds because
the copy is bounded by the original's expiry rather than by a policy of its own.

Coverage: the six-state vocabulary and `unknown` never being folded into `loadable` (#375 parked, #66
"absence is a zero"); the mirrored deadline being the same clock warmth holds; the scheduler's own
state outranking the mirror for a model in flight or mid-probe (rule 16 grants nothing); whole-map
replacement, so a model the engine stopped naming stops reading as resident (#366); the swap hold and
the load-failure memory arriving as two states that end for different reasons; the mirror never being
**more** optimistic than the guard it mirrors; the pair's own load-cost median and a warm hit pricing
nothing; a model-agnostic waiter being not-a-question; that an absence claim never lifts a ping-pong
hold; the shadow recording startability without ever filtering on it; the ledger column staying
nullable; and the import-layering rule that keeps the scheduler side from reaching into `warmth`.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import itertools
import pathlib
import re
import time

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.engine import make_url

from buncha_ai import models
from buncha_ai.config import get_settings
from buncha_ai.models import ConnectMode, Server, ShareScope
from buncha_ai.proxy.engine_state import LOADED, LOADING, NOT_LOADED
from buncha_ai.routing import warmth
from buncha_ai.routing.scheduler import QueueEntry, scheduler_registry
from buncha_ai.routing.shared_backlog import (
    REASON_ORDER,
    VERDICT_IDLE_FILL,
    BacklogPick,
    BacklogShadow,
    decide,
)
from buncha_ai.routing.startability import (
    START_HELD,
    START_LOADABLE,
    START_LOADING,
    START_QUIET,
    START_REFUSED,
    START_RESIDENT,
    START_STATES,
    START_UNKNOWN,
    LoadStateMirror,
    retry_after_s,
)

ROUTING_DIR = pathlib.Path(
    pathlib.Path(__file__).resolve().parent.parent,
    "packages", "router", "src", "buncha_ai", "routing",
)

REVISION_FILE = pathlib.Path(
    pathlib.Path(__file__).resolve().parent.parent,
    "packages", "router", "alembic", "versions",
    "c7a4f1d8e2b9_startability_shadow_column.py",
)

_SEQ = itertools.count(7000)

# Any line that brings `warmth` into a scheduler-side module. The prose may name it — the reason this
# file exists is that the two hold different halves of one question — but an import may not.
_IMPORTS_WARMTH = re.compile(r"^\s*(?:from|import)\s+[.\w]*warmth", re.M)
_IMPORTS_ANYTHING = re.compile(r"^\s*(?:from|import)\s+", re.M)
_ALLOWED_LEAF_IMPORTS = (
    "from __future__ import annotations",
    "import math", "import statistics", "import time",
    "from collections", "from dataclasses",
)


@contextlib.contextmanager
def _settings(**overrides):
    """Override live settings on the cached instance (restored afterwards)."""
    s = get_settings()
    prev = {k: getattr(s, k) for k in overrides}
    for k, v in overrides.items():
        setattr(s, k, v)
    try:
        yield
    finally:
        for k, v in prev.items():
            setattr(s, k, v)


@contextlib.contextmanager
def _clean():
    """Empty warmth *and* its projection for the duration of a test.

    Both, always, in the same breath: the mirror is a projection of warmth's state, so a test that
    cleared one and not the other could read a residency claim its source no longer holds — exactly the
    drift this ticket's acceptance bar forbids.
    """
    warmth.reset()
    scheduler_registry.clear()
    try:
        yield
    finally:
        warmth.reset()
        scheduler_registry.clear()


def _server_row(server_id: int, *, slots: int = 1, single_model: bool = False) -> Server:
    """A row for `scheduler_registry.get`, aimed at a dead engine: nothing here makes an engine call."""
    return Server(id=server_id, owner_id=1, name=f"st-{server_id}",
                  connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:59997",
                  max_concurrent=slots, single_model_mode=single_model, share_scope=ShareScope.owner)


def _mirror() -> LoadStateMirror:
    return scheduler_registry.load_states


def _start(server_id: int, model: str):
    return scheduler_registry.startability(server_id, model)


def _push(sched, *, rank: int, model: str = "m", allowed: frozenset[int],
          waited_s: float = 5.0) -> QueueEntry:
    """A live waiter parked on this machine, back-dated — the same idiom as #315's, so the measured
    wait does not depend on how loaded the test machine is (#226)."""
    entry = QueueEntry(rank=rank, enqueue_time=time.monotonic() - waited_s, seq=next(_SEQ),
                       future=asyncio.get_running_loop().create_future(), user_id=2,
                       model=model, family="", allowed=allowed)
    entry.server_id = sched.server_id
    sched.wait_queue.put(entry)
    sched.queued += 1
    return entry


# --------------------------------------------------------------------------- the vocabulary
def test_the_state_vocabulary_is_the_set_the_ledger_column_holds():
    """Seven states, and each one is something a dispatcher can act on differently.

    Stored verbatim in `RequestLog.backlog_alt_startable`, so this is a wire format: a row has to be
    readable years later without the code that wrote it. #400 added `quiet`, which is why the list is
    asserted as a literal rather than a length: adding a state is a wire-format decision, and this line
    is where it has to be made deliberately.
    """
    assert START_STATES == (
        START_RESIDENT, START_LOADING, START_LOADABLE, START_HELD, START_QUIET, START_REFUSED,
        START_UNKNOWN)
    assert len(set(START_STATES)) == len(START_STATES)


def test_a_state_this_module_does_not_know_is_refused_rather_than_guessed():
    """A caller passing a word the projection does not have is a bug, and inventing a state for it is
    how a typo becomes a routing decision (#66)."""
    with _clean():
        _mirror().note(701, "m", "definitely-resident-i-think")
        assert _start(701, "m").state == START_UNKNOWN


def test_no_fact_is_unknown_and_never_loadable():
    """#375 is parked with the maintainer on whether an engine's last-served model counts as residency.
    Folding `unknown` into `loadable` would answer that question by accident, and would tell #393's
    award order that an unprobed opaque engine is one cheap load away from serving."""
    with _clean():
        assert _start(702, "m").state == START_UNKNOWN
        assert _start(702, "m").can_begin_now is False


def test_an_opaque_engine_teaches_the_projection_nothing():
    """The same read that teaches #333's guard nothing (scope 4) must teach the mirror nothing: vLLM,
    oMLX, llama.cpp and hosted OpenAI-compatible publish no load state, so `None` is not a map of cold
    models."""
    with _clean():
        warmth.note_native_residency(703, None)
        assert _start(703, "m").state == START_UNKNOWN


# --------------------------------------------------------------------------- the acceptance bar
def test_a_warm_proof_is_mirrored_with_the_deadline_warmth_holds():
    """The mechanism behind "cannot outlive": the copy is not given its own expiry, it is handed the
    one the guard already holds."""
    with _clean(), _settings(warm_valid_s=120.0):
        warmth._confirm(704, "m", False)
        assert _mirror().claim(704, "m").until == warmth._warm[(704, "m")]
        assert _start(704, "m").state == START_RESIDENT


@pytest.mark.slow  # long set (#354): >= 1 s measured — this is the ticket's own acceptance bar, so it
# is read against the wall clock rather than a rewound one: `warm_valid_s` is floored at 1.0 s by
# `_confirm`, and no shorter proof of "cannot outlive" is honest.
def test_the_projection_expires_when_the_warm_proof_does():
    """Both readers flip at the same instant: when the warm window runs out, `resident()` says no and
    the dispatcher says `unknown`. A mirror that kept the claim would be a machine the router believed
    warm after its own proof had stopped meaning anything."""
    with _clean(), _settings(warm_valid_s=1.0):
        warmth._confirm(705, "m", False)
        assert warmth.resident(705, "m") is True and _start(705, "m").state == START_RESIDENT
        time.sleep(1.05)
        assert warmth.resident(705, "m") is False
        assert _start(705, "m").state == START_UNKNOWN


def test_a_demoted_model_stops_claiming_residency_in_both_readers():
    """The withdrawal case, which is the one a projection can genuinely lag on: Tier 3 pops the warm
    flag outright, so the claim ends before its deadline does. Both readers must agree the model is
    not there — and the mirror may not go on offering the machine as a resident home."""
    with _clean():
        warmth.note_native_residency(706, {"m": LOADED})
        assert _start(706, "m").state == START_RESIDENT
        warmth.demote(706, "m")
        assert warmth.resident(706, "m") is False
        assert _start(706, "m").state == START_LOADABLE, "not resident, and nothing refusing a load"


def test_a_mirrored_deadline_that_has_run_out_is_no_claim():
    """Lazy, read-time expiry — and the entry is dropped rather than left to be re-asked every time,
    so a projection nobody consults costs nothing and an entry is never refreshed by a read it does not
    deserve."""
    with _clean():
        _mirror().note(706, "m", START_RESIDENT, until=time.monotonic() - 1.0)
        assert _start(706, "m").state == START_UNKNOWN
        assert _mirror().snapshot(706) == {}


def test_an_engines_own_loaded_claim_carries_no_deadline():
    """An engine that reports `LOADED` keeps saying so until it says otherwise, and `resident()` asks
    it without an expiry. Giving the mirror a shorter life would make it under-claim against the guard
    it mirrors — a projection may be more cautious than its source, never less."""
    with _clean():
        warmth.note_native_residency(707, {"m": LOADED})
        assert _mirror().claim(707, "m").until is None
        assert _start(707, "m").state == START_RESIDENT


# --------------------------------------------------------------------------- the scheduler's own facts
def test_a_model_in_flight_here_is_resident_whatever_the_mirror_says():
    """The third residency source #333's guard decides with lives in the scheduler, so it needs no
    mirroring — and it outranks a mirror that has since expired or been refused."""
    with _clean():
        scheduler_registry.get(_server_row(708)).active_by_model["m"] = 1
        _mirror().note(708, "m", START_REFUSED, until=time.monotonic() + 30.0)
        assert _start(708, "m").state == START_RESIDENT
        assert _start(708, "m").can_begin_now is True


def test_a_probe_in_flight_is_loading_and_grants_nothing():
    """#333 rule 16: *a model mid-warm-up grants nothing, not even a free slot*. The warm probe runs
    under the gate, so `probing` is the router's own fact that a load is being paid here — and a stale
    resident claim must not outrank it."""
    with _clean():
        sched = scheduler_registry.get(_server_row(709, single_model=True))
        _mirror().note(709, "m", START_RESIDENT, until=time.monotonic() + 30.0)
        sched.begin_probe("m")
        state = _start(709, "m")
        assert state.state == START_LOADING and state.can_begin_now is False
        assert state.retry_after_s is None, "we do not know how much of the load is left (#362)"
        sched.end_probe("m")
        assert _start(709, "m").state == START_RESIDENT


def test_a_machine_with_no_scheduler_is_asked_rather_than_skipped():
    """#366's blind spot, kept closed: schedulers are created on a machine's first admission, so a
    projection hung off one would be silent for exactly the idle machines an idle-fill decision wants
    to place work on. A health-cycle read alone has to reach the dispatcher."""
    with _clean():
        assert scheduler_registry.peek(710) is None, "this machine has never been admitted to"
        warmth.note_native_residency(710, {"m": LOADED})
        assert _start(710, "m").state == START_RESIDENT


def test_a_model_agnostic_waiter_is_not_a_question():
    """A capability endpoint or a pre-#98 caller names no model, so there is nothing to be startable
    *for*: `unknown` with no cost, never the resident claim this machine's other model would earn."""
    with _clean():
        warmth._confirm(711, "chat", False)
        assert _start(711, "").state == START_UNKNOWN
        assert _start(711, "").est_load_ms is None


# --------------------------------------------------------------------------- whole-map semantics
def test_a_native_read_that_stops_naming_a_model_stops_it_being_resident():
    """`resident()` answers from the current map, so a model `LOADED` last cycle and simply *absent*
    now must stop reading as resident here too. Updating only the models present would keep a departed
    model startable forever — the lie #226 was written for."""
    with _clean():
        warmth.note_native_residency(712, {"a": LOADED, "b": NOT_LOADED})
        assert _start(712, "a").state == START_RESIDENT
        assert _start(712, "b").state == START_LOADABLE
        assert _start(712, "c").state == START_UNKNOWN

        warmth.note_native_residency(712, {"b": LOADED})
        assert _start(712, "a").state == START_UNKNOWN, "the engine no longer claims it"
        assert _start(712, "b").state == START_RESIDENT


def test_an_engine_reporting_a_load_is_reported_as_loading():
    """The engine's own `loading` is a different fact from ours: an external client, or a load that
    outlived its probe — either way nothing may be admitted for that model."""
    with _clean():
        warmth.note_native_residency(713, {"m": LOADING})
        assert _start(713, "m").state == START_LOADING


def test_a_model_the_router_saw_leave_is_positively_loadable():
    """#226's correction is an observation, not an absence: the router watched this departure, so "not
    here, and nothing refusing a load" is a fact. With the ping-pong hold off, so that only the
    departure is being tested — the hold on top of it is the next test's subject."""
    with _clean(), _settings(model_swap_cooldown_s=0.0):
        warmth.note_native_residency(714, {"a": LOADED, "b": LOADED})
        warmth._confirm(714, "b", True)  # serving b pushed a out on a single-model engine
        assert _start(714, "b").state == START_RESIDENT
        assert _start(714, "a").state == START_LOADABLE


# --------------------------------------------------------------------------- the two refusals
def test_a_swap_hold_arrives_as_held_with_the_rest_of_the_hold():
    """A model under #333's ping-pong guard is not startable *even though it is merely absent*: the
    router has decided not to pay that swap yet. Distinct from `loadable`, or #393's award order would
    pick the one model this machine has just refused to reload."""
    with _clean(), _settings(model_swap_cooldown_s=60.0):
        warmth._confirm(715, "a", True)
        warmth._confirm(715, "b", True)
        state = _start(715, "a")
        assert state.state == START_HELD and state.can_begin_now is False
        assert 1 <= state.retry_after_s <= 60, "the hint is the rest of the hold, never a guess (#362)"


def test_a_load_failure_arrives_as_refused_and_forgetting_it_is_not_a_claim():
    """#312's memory is a refusal on evidence, which ends for a different reason than a hold does: one
    ends when the engine is asked again and answers, the other when its window runs out. And dropping
    the memory on a fact held elsewhere (`ServerModel.status` says resident, #312's "the memory ends on
    evidence") must not put a claim into the mirror that it never observed."""
    with _clean(), _settings(warm_cooldown_s=30.0):
        warmth.record_load_failure(716, "m", cause="probe_failed", latency_ms=4_000, probe=500)
        state = _start(716, "m")
        assert state.state == START_REFUSED and 1 <= state.retry_after_s <= 30

        warmth.forget_load_failure(716, "m")
        assert _start(716, "m").state == START_UNKNOWN, "the refusal is gone; that is not a warm claim"


def test_the_mirror_is_never_more_optimistic_than_the_guard_it_mirrors():
    """`invalidate_server` (#132) deliberately keeps #333's swap memories across a reconnect: an engine
    that only lost the network still holds the same model. So the projection has to keep the holds with
    them, or it would offer a swap the guard refuses — the one direction a projection may never drift."""
    with _clean(), _settings(model_swap_cooldown_s=60.0):
        warmth._confirm(717, "a", True)
        warmth._confirm(717, "b", True)
        warmth.invalidate_server(717)
        assert warmth.resident(717, "b") is False
        assert _start(717, "b").state == START_UNKNOWN, "the residency belief went with it"
        assert _start(717, "a").state == START_HELD, "and the hold the guard kept is kept here too"


def test_an_observed_departure_does_not_lift_a_ping_pong_hold():
    """The rule that makes `held` a router decision rather than an engine reading: `loadable` says "it
    is not in there", which is the very thing the hold was written about, so it cannot undo it.

    A model can go absent again while held — the engine evicted it itself, or a later health read simply
    stopped naming it — and if either fact demoted the state to `loadable`, #393's award order would
    find the machine free to reload exactly what #333's guard is still refusing to reload. `clear_held`,
    expiry and `invalidate` are the only ways down."""
    with _clean(), _settings(model_swap_cooldown_s=60.0):
        warmth._confirm(731, "a", True)
        warmth._confirm(731, "b", True)
        assert _start(731, "a").state == START_HELD

        _mirror().note_absent(731, "a")
        assert _start(731, "a").state == START_HELD, "an engine fact does not reverse a router decision"

        # And the same departure arriving as a whole-map read rather than a single note.
        warmth.note_native_residency(731, {"b": LOADED, "a": NOT_LOADED})
        assert _start(731, "b").state == START_RESIDENT, "the read still lands for what it does say"
        assert _start(731, "a").state == START_HELD

        # The engine overriding the hold itself is the one absence-shaped fact that may lift it: that is
        # the swap having already happened, which is when `swap_guard_holds` clears the guard too.
        warmth.note_native_residency(731, {"b": LOADED, "a": LOADED})
        assert _start(731, "a").state == START_RESIDENT


def test_a_released_hold_does_not_erase_a_residency_fact():
    """The guard clears a hold when the model proves resident, when a load would evict nothing, or when
    a waiter has waited as long as the hold. In two of those three the pair's real state is already
    recorded elsewhere, so `clear_held` demotes `held` and only `held`."""
    with _clean():
        now = time.monotonic()
        mirror = _mirror()
        mirror.note(718, "a", START_HELD, until=now + 30.0)
        mirror.clear_held(718, "a")
        assert _start(718, "a").state == START_UNKNOWN
        mirror.note(718, "a", START_RESIDENT, until=now + 30.0)
        mirror.clear_held(718, "a")
        assert _start(718, "a").state == START_RESIDENT, "a fact lost to tidy the mirror is a worse mirror"


# --------------------------------------------------------------------------- the quiet period (#400)
def test_a_quiet_hold_arrives_as_quiet_with_the_rest_of_the_wait():
    """#400's state, as the dispatcher sees it: the model is not resident and is *not* merely loadable,
    because this machine's resident model has served something inside the period. `retry_after_s` is the
    rest of that wait, so #393's award order and the shadow row can tell "free to load" from "loadable
    but the router is not asking yet" — which is the whole difference between filling a slot and paying a
    swap into a machine someone else is using."""
    with _clean(), _settings(model_lease_idle_release_s=10.0):
        server = _server_row(741, single_model=True)
        warmth._confirm(741, "a", True)
        assert warmth.swap_guard_holds(server, "b") == (warmth.QUIET_REASON, 10)
        state = _start(741, "b")
        assert state.state == START_QUIET and state.can_begin_now is False
        assert 1 <= state.retry_after_s <= 10, "the hint is the rest of the wait, never a guess (#362)"
        # The model that *has* been serving is untouched: the rule defers pushing it out, it does not
        # make it unstartable on the machine it is resident on.
        assert _start(741, "a").state == START_RESIDENT
        # And another serve pushes the wait the dispatcher reads back out to a full period. This is the
        # only place `quiet` differs from every other state in the projection: its deadline is measured
        # from the last thing the machine served, so a model with steady traffic never loses its machine
        # to the first window that happens to expire.
        _mirror().note(741, "b", START_QUIET, until=time.monotonic() + 3.0)
        warmth._confirm(741, "a", True)
        moved = _start(741, "b")
        assert moved.state == START_QUIET and moved.retry_after_s >= 9, \
            "the serve re-stamped the wait, it did not let it run down"


def test_an_absence_does_not_lift_a_quiet_hold():
    """Same rule as the ping-pong hold, and for the same reason: `loadable` is the engine saying "it is
    not in there", and that is the state a quiet period was written *about*."""
    with _clean():
        now = time.monotonic()
        mirror = _mirror()
        mirror.note(742, "b", START_QUIET, until=now + 10.0)
        mirror.note_absent(742, "b")
        assert _start(742, "b").state == START_QUIET, "an engine fact does not reverse a router decision"
        mirror.note(742, "b", START_RESIDENT, until=now + 30.0)
        assert _start(742, "b").state == START_RESIDENT, "the engine having loaded it is the one that can"


def test_quiet_and_held_are_cleared_apart():
    """Two rules, two releases. A caller that means "the ping-pong cooldown is over" must not silently
    release a quiet wait it knows nothing about, and vice versa."""
    with _clean():
        now = time.monotonic()
        mirror = _mirror()
        mirror.note(743, "m", START_QUIET, until=now + 10.0)
        mirror.clear_held(743, "m")
        assert _start(743, "m").state == START_QUIET
        mirror.clear_quiet(743, "m")
        assert _start(743, "m").state == START_UNKNOWN

        mirror.note(743, "m", START_HELD, until=now + 60.0)
        mirror.clear_quiet(743, "m")
        assert _start(743, "m").state == START_HELD


def test_quiet_claims_carry_their_deadline_because_the_guard_has_to_move_them():
    """The guard re-stamps a quiet deadline every time the resident model serves, so the read it needs is
    `model → deadline`, not `model → state`: a caller that has to ask the expiry separately would be
    guessing it from a clock it cannot see. Expired claims are absent rather than reported."""
    with _clean():
        now = time.monotonic()
        mirror = _mirror()
        mirror.note(744, "a", START_QUIET, until=now + 10.0)
        mirror.note(744, "b", START_HELD, until=now + 60.0)
        mirror.note(744, "c", START_QUIET, until=now - 1.0)
        claims = mirror.quiet_claims(744)
        assert list(claims) == ["a"], "live quiet only: neither the ping-pong hold nor an expired claim"
        assert claims["a"] is not None and claims["a"] > now

        moved = mirror.quiet_claims(744)
        assert list(moved) == ["a"], "live quiet only: neither the ping-pong hold nor an expired claim"
        assert moved["a"] is not None and moved["a"] > now
        # Re-stating the claim is how the guard moves it (a serve calls `note` with a fresh deadline),
        # so that is what the fixture does — and the neighbour's #333 hold is untouched by it.
        mirror.note(744, "a", START_QUIET, until=now + 20.0)
        assert _start(744, "a").retry_after_s >= 19, "the deadline the dispatcher reads moved"
        assert _start(744, "b").state == START_HELD, "re-stating a quiet clock does not touch #333's"


def test_the_mirror_is_never_more_optimistic_than_the_quiet_rule_it_mirrors():
    """`invalidate_server` keeps #333's swap memories across a reconnect, and #400's `_served_at` with
    them: a machine that only lost the network is still the machine that was busy seconds ago. So the
    projection has to keep the quiet claim too, or it would offer the swap the guard still refuses."""
    with _clean(), _settings(model_lease_idle_release_s=10.0):
        server = _server_row(745, single_model=True)
        warmth._confirm(745, "a", True)
        assert warmth.swap_guard_holds(server, "b") == (warmth.QUIET_REASON, 10)
        warmth.invalidate_server(745)
        assert warmth.resident(745, "a") is False, "the residency belief went with everything else"
        assert _start(745, "b").state == START_QUIET, "and the wait the guard still holds is held here"


# --------------------------------------------------------------------------- what a load costs
def test_the_load_price_is_this_pairs_own_median():
    """#334's pre-warm prices a load from the pair's own `warm_gate_ms` history rather than a fleet
    average, and for the same reason: a figure invented from an average is a guess about a machine that
    may be slower or faster than every other one. A slow first load into an engine that already holds
    something is damped rather than dominating."""
    with _clean():
        for ms in (2_000, 2_100, 2_200, 2_300, 9_000):
            _mirror().note_load_ms(719, "m", ms)
        assert _start(719, "m").est_load_ms == 2_200
        assert _start(719, "m").state == START_UNKNOWN, "a price is not a claim that it is here"


def test_the_cost_history_is_small_and_this_machines_own():
    """Five samples: enough to damp one outlier, small enough that a stale figure ages out in minutes.
    And another machine's load times are not this machine's price."""
    with _clean():
        for ms in (1_000, 1_000, 1_000, 1_000, 1_000, 60_000):
            _mirror().note_load_ms(720, "m", ms)
        assert _mirror().est_load_ms(720, "m") == 1_000
        assert _mirror().est_load_ms(721, "m") is None


def test_a_warm_admission_prices_no_load():
    """Only loads are recorded, never warm hits: folding ~0 ms admissions into the estimate drives the
    median toward zero and makes every cold choice look cheap, which is the mistake that makes #334
    price a load from `warm_gate_ms` rows rather than from a request average."""
    with _clean():
        for _ in range(5):
            warmth._confirm(722, "m", False)
        assert _mirror().est_load_ms(722, "m") is None
        assert _start(722, "m").state == START_RESIDENT


def test_a_cost_survives_a_forgotten_claim_and_not_a_restarted_engine():
    """The time a load took stays useful when the model is later evicted — which is exactly the moment
    #393's award order and #345's volunteer act need a price — so `forget` (the claim is gone) keeps it
    and `invalidate` (the machine's whole learned state was cleared) drops it: a load time from an
    engine that restarted is a fact about the old process."""
    with _clean(), _settings(model_swap_cooldown_s=0.0):
        _mirror().note_load_ms(723, "m", 5_000)
        warmth.note_native_residency(723, {"m": LOADED})
        _mirror().forget(723, "m")
        assert _start(723, "m").state == START_UNKNOWN
        assert _mirror().est_load_ms(723, "m") == 5_000, "the price outlives the claim"
        warmth.invalidate_server(723)
        assert _mirror().est_load_ms(723, "m") is None


# --------------------------------------------------------------------------- lifetime
def test_the_projection_moves_when_warmth_is_reset():
    """A projection has no independent lifetime to preserve."""
    with _clean():
        warmth.note_native_residency(724, {"m": LOADED})
        assert _start(724, "m").state == START_RESIDENT
        warmth.reset()
        assert _start(724, "m").state == START_UNKNOWN


def test_a_dropped_server_is_no_longer_a_candidate():
    """A deleted server's mirrored residency is a fact about a machine that no longer exists."""
    with _clean():
        warmth.note_native_residency(725, {"m": LOADED})
        scheduler_registry.drop(725)
        assert _start(725, "m").state == START_UNKNOWN


def test_the_snapshot_expires_and_the_retry_hint_floors_at_one():
    """The read a dashboard uses must not invent: expired states drop out, and a deadline in the past
    is never a `Retry-After` of 0 — a client told to come back in no seconds re-enters the same
    refusal."""
    with _clean():
        now = time.monotonic()
        mirror = _mirror()
        mirror.note(726, "hot", START_RESIDENT, until=now + 30.0)
        mirror.note(726, "cold", START_RESIDENT, until=now - 30.0)
        assert mirror.snapshot(726) == {"hot": START_RESIDENT}
        assert retry_after_s(None) is None
        assert retry_after_s(now - 30.0) == 1


# --------------------------------------------------------------------------- recorded, never acted on
def test_a_verdict_carries_what_the_machine_could_have_begun():
    """The one question #315 could ask and not answer: rule-level reachability and "ready to run" are
    different facts, and on `idle_fill` they are the difference between under-use and a machine idle
    for a reason. Null when nothing was asked, and on every row written before #397."""
    other = BacklogPick(seq=1, rank=1, waited_s=5.0, model="other")
    plain = decide(actual=None, alt=other, alt_count=1, reason=REASON_ORDER)
    assert plain is not None and plain.verdict == VERDICT_IDLE_FILL
    assert plain.alt_startable is None, "#66: an unasked question is not a state"
    asked = decide(actual=None, alt=other, alt_count=1, reason=REASON_ORDER,
                   alt_startable=START_LOADABLE)
    assert asked is not None and asked.alt_startable == START_LOADABLE


def test_the_startability_report_never_changes_the_verdict():
    """The pick the verdict describes is the pick #315 defined, so rows written before #397 and rows
    written after it read in the same histogram — and a shadow that filtered on startability would be a
    routing change wearing a measurement's clothes."""
    winner = BacklogPick(seq=2, rank=9, waited_s=1.0, model="m")
    other = BacklogPick(seq=1, rank=1, waited_s=5.0, model="other")
    fields = ("verdict", "alt_rank", "alt_wait_ms", "alt_model", "alt_count")
    base = decide(actual=winner, alt=other, alt_count=3, reason=REASON_ORDER)
    assert base is not None
    for state in START_STATES:
        with_state = decide(actual=winner, alt=other, alt_count=3, reason=REASON_ORDER,
                            alt_startable=state)
        assert with_state is not None
        assert [getattr(base, f) for f in fields] == [getattr(with_state, f) for f in fields]
        assert with_state.alt_startable == state


def test_a_pick_for_a_machine_that_refused_the_model_is_still_a_pick():
    """Integration over the real counterfactual: `shared_backlog_pick` keeps #98's gate and #103's
    window and drops queue shape — it does **not** drop machines the load state disfavours, or the
    shadow would stop measuring the rule it is meant to isolate."""
    async def _go() -> None:
        with _clean():
            scheduler_registry.get(_server_row(727))
            there = scheduler_registry.get(_server_row(728))
            _push(there, rank=1, model="m", allowed=frozenset({727}))
            _mirror().note(727, "m", START_REFUSED, until=time.monotonic() + 30.0)
            picked = scheduler_registry.shared_backlog_pick(727)
            assert picked is not None, "refusing the load is the measurement, not the filter"
            assert picked.startability.state == START_REFUSED
            assert picked.others == 0

    asyncio.run(_go())


def test_a_pick_reports_what_this_machine_could_have_begun():
    """The other half of the same row: `resident` here is what turns an `idle_fill` verdict from a
    tautology into a finding about a slot that went unused while something runnable sat elsewhere."""
    async def _go() -> None:
        with _clean():
            scheduler_registry.get(_server_row(729))
            there = scheduler_registry.get(_server_row(730))
            _push(there, rank=1, model="m", allowed=frozenset({729}))
            warmth.note_native_residency(729, {"m": LOADED})
            picked = scheduler_registry.shared_backlog_pick(729)
            assert picked is not None and picked.startability.state == START_RESIDENT
            assert picked.startability.can_begin_now is True

    asyncio.run(_go())


def test_the_verdict_carries_its_startability_into_the_row_shape():
    """A shadow row is the evidence #393's acceptance bar is read from; the field has to survive as far
    as the recorder, which is where the six columns are written from one place."""
    shadow = BacklogShadow(VERDICT_IDLE_FILL, 4, 4_200, "chat-x", 2, START_RESIDENT)
    assert shadow.alt_startable == START_RESIDENT
    assert BacklogShadow(VERDICT_IDLE_FILL, 4, 4_200, "chat-x", 2).alt_startable is None


def test_the_column_is_nullable_with_no_default():
    """Rows already written were compared by a router that could not see load state. A value filled in
    afterwards would be a claim nobody made at the dispatch boundary (#66)."""
    column = models.RequestLog.__table__.columns["backlog_alt_startable"]
    assert column.nullable is True
    assert column.default is None and column.server_default is None


def test_a_database_written_before_the_column_upgrades_to_rows_that_read_null(tmp_path):
    """Round trip on the revision's own operation, the same shape as #315's and #344's: an old row reads
    NULL — *no comparison was made* — a new row can store a state string, and the downgrade drops the
    one column without touching the five it sits on top of."""
    spec = importlib.util.spec_from_file_location("startability_migration", str(REVISION_FILE))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'startability.db'}"))
    legacy = sa.Table("requestlog", sa.MetaData(),
                      sa.Column("id", sa.Integer, primary_key=True),
                      sa.Column("model_requested", sa.String, nullable=False),
                      sa.Column("backlog_verdict", sa.String, nullable=True))
    with engine.begin() as conn:
        conn.execute(sa.schema.CreateTable(legacy))
        conn.execute(legacy.insert().values(id=1, model_requested="old/row"))

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()
        columns = {c["name"]: c for c in sa.inspect(conn).get_columns("requestlog")}
        assert columns["backlog_alt_startable"]["nullable"] is True
        assert conn.execute(sa.text(
            "SELECT backlog_alt_startable FROM requestlog WHERE id = 1")).all() == [(None,)], \
            "a pre-#397 row read back as a startability claim"
        conn.execute(sa.text(
            "INSERT INTO requestlog (id, model_requested, backlog_alt_startable)"
            " VALUES (2, 'new/row', 'resident')"))
        conn.commit()
        assert conn.execute(sa.text(
            "SELECT backlog_alt_startable FROM requestlog WHERE id = 2")).all() == [("resident",)]

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        conn.commit()
        left = {c["name"] for c in sa.inspect(conn).get_columns("requestlog")}
        assert "backlog_alt_startable" not in left, "downgrade left a column the code no longer reads"
        assert "backlog_verdict" in left, "#315's measurement is untouched by #397's downgrade"


# --------------------------------------------------------------------------- the read an operator can make
def test_the_published_snapshot_answers_every_pair_the_machine_has_a_fact_for():
    """#470: `backlog_alt_startable` said `unknown` for 100 % of the fleet's idle-fill cases, and an
    operator had no way to ask whether the projection held nothing for the pair or the shadow had
    asked about another machine. The read publishes the whole claim map per machine, so the two are
    distinguishable from outside the box."""
    with _clean():
        assert scheduler_registry.startability_snapshot(730) == {}, (
            "a machine the projection has never seen reads empty, not a fabricated claim per model"
        )
        _mirror().note(730, "hot", START_RESIDENT)
        _mirror().note(730, "cold", START_LOADABLE)
        snapshot = scheduler_registry.startability_snapshot(730)
        assert snapshot == {
            "cold": {"state": START_LOADABLE, "est_load_ms": None, "retry_after_s": None},
            "hot": {"state": START_RESIDENT, "est_load_ms": None, "retry_after_s": None},
        }


def test_the_snapshot_carries_the_price_and_the_wait_end_of_a_claim():
    """`unknown` priced nothing; a state without its cost and its deadline prices almost nothing. #393's
    award order reads `est_load_ms` and `retry_after_s` from the same object, so the published read has
    to carry them or an operator is comparing a different question than the dispatcher answered.

    A pair that holds only a cost history stays out of the map: #375's "absence is not a state" holds on
    this read too, so `est_load_ms` travels with a claim and never appears as a bare price for a model
    the machine makes no residency statement about.
    """
    with _clean():
        now = time.monotonic()
        _mirror().note(731, "cold", START_LOADABLE)
        _mirror().note_load_ms(731, "cold", 4_000)
        _mirror().note_load_ms(731, "cold", 6_000)
        _mirror().note(731, "held-model", START_HELD, until=now + 30.0)
        _mirror().note_load_ms(731, "history-only", 2_500)
        snapshot = scheduler_registry.startability_snapshot(731)
        assert snapshot["cold"] == {"state": START_LOADABLE, "est_load_ms": 5_000,
                                   "retry_after_s": None}
        held = snapshot["held-model"]
        assert held["state"] == START_HELD
        assert held["retry_after_s"] is not None and held["retry_after_s"] >= 1
        assert "history-only" not in snapshot, "a cost history was published as if it were a claim"
        assert _start(731, "history-only").state == START_UNKNOWN


def test_the_snapshot_ranks_the_same_three_sources_as_the_dispatch_read():
    """The published read is `startability()` per pair, not a second reader of the mirrors — which is
    the rule that keeps an operator's picture from drifting away from the decision. A model in flight
    is resident though the mirror holds no claim for it, and a model mid-probe is loading though nobody
    has noted anything."""
    with _clean():
        sched = scheduler_registry.get(_server_row(732))
        sched._occupy("in-flight", "")
        sched.begin_probe("warming")
        _mirror().note(732, "noted", START_RESIDENT)
        snapshot = scheduler_registry.startability_snapshot(732)
        assert snapshot["in-flight"]["state"] == START_RESIDENT
        assert snapshot["warming"]["state"] == START_LOADING
        assert snapshot["noted"]["state"] == START_RESIDENT
        for model, fact in snapshot.items():
            answer = _start(732, model)
            assert fact == {"state": answer.state, "est_load_ms": answer.est_load_ms,
                            "retry_after_s": answer.retry_after_s}, model


def test_an_expired_claim_leaves_the_snapshot_rather_than_reading_as_a_state():
    """A claim whose deadline has passed is no claim, and it must not linger in the published map as
    `resident` — that is the drift the acceptance bar is about, only on the read an operator trusts most."""
    with _clean():
        now = time.monotonic()
        _mirror().note(733, "was-hot", START_RESIDENT, until=now - 1.0)
        _mirror().note(733, "still-hot", START_RESIDENT, until=now + 60.0)
        snapshot = scheduler_registry.startability_snapshot(733)
        assert list(snapshot) == ["still-hot"]


def test_the_published_snapshot_is_always_a_dict_never_none():
    """#470: the value an operator reads has to be countable.

    `None` on a live row would mean "not measured", which is the same answer the absence of the
    column gave for 73 idle-fill rows and is the finding #470 was written to remove. An empty map is
    the positive statement — the projection holds no claim for this machine — and the guard's SPEC-Q1
    check reads it as one, distinguishing it from a machine whose map is populated.
    """
    with _clean():
        for server_id in (734, 735):
            snapshot = scheduler_registry.startability_snapshot(server_id)
            assert isinstance(snapshot, dict)
            assert snapshot == {}


# --------------------------------------------------------------------------- the layering rule
def test_the_scheduler_side_never_imports_warmth():
    """The whole reason #397 is a projection rather than a read.

    `warmth` owns cooldowns, swap holds, probe gates and load-failure memories; importing it from the
    dispatch side would put engine-facing behaviour behind a dispatch decision (#227 rule 4: this
    boundary reads facts, it does not go and fetch them) and would leave two places in `routing/`
    holding a notion of residency. The direction that *is* allowed — warmth pushing what it learned —
    is guarded by behaviour above, not here.
    """
    for name in ("scheduler.py", "startability.py", "shared_backlog.py"):
        source = (ROUTING_DIR / name).read_text(encoding="utf-8")
        assert _IMPORTS_WARMTH.search(source) is None, f"{name} reaches into warmth"


def test_startability_is_a_leaf():
    """A leaf is what makes the projection safe to hang off the registry: no module-level cycle, and no
    way for a later edit to smuggle I/O onto the dispatch path by way of an import. `math`,
    `statistics`, `time`, `collections` and `dataclasses` are the whole list."""
    source = (ROUTING_DIR / "startability.py").read_text(encoding="utf-8")
    body = source.split('"""', 2)[2]
    imports = [line.strip() for line in body.splitlines() if _IMPORTS_ANYTHING.match(line)]
    assert imports, "the guard itself must not be vacuous"
    assert all(line.startswith(_ALLOWED_LEAF_IMPORTS) for line in imports), imports


# --------------------------------------------------------------------------- the word keeps its meaning
_SRC = ROUTING_DIR.parent

# The callee is matched rather than assumed: since #672 the flip line's level is chosen at the call
# (`log.info` when the verdict weighed something, `log.debug` for the case the fleet produces on every
# pinned request), so the call sits behind a local name. What this guard protects is the key names on
# the line, which no level choice can fix, so it must not be coupled to the level.
_LOG_CALL = re.compile(r'(?P<callee>log\.(?:info|debug|warning)|report)\(\s*'
                       r'"(?P<event>pin_flip_shadow|shared_backlog_shadow)"'
                       r'(?P<args>.*?)\)\n', re.S)
_ALT_STARTABLE_COLUMN = re.compile(r"^\s*(\w*alt_startable):\s*([^=]+)=\s*None", re.M)


def _shadow_log_args(path: pathlib.Path, event: str) -> str:
    """The argument list of one shadow's log line, comments removed.

    A guard that reads source has to read the *code*, or an explanatory comment about the very thing it
    forbids trips it.
    """
    for match in _LOG_CALL.finditer(path.read_text(encoding="utf-8")):
        if match.group("event") != event:
            continue
        args = match.group("args")
        return "\n".join(line for line in args.splitlines() if not line.strip().startswith("#"))
    raise AssertionError(f'{path.name} no longer writes the "{event}" line the guard reads')


def test_alt_startable_names_a_state_and_never_a_count():
    """#619: the state vocabulary is a word, so it cannot also be the name of a number.

    `alt_startable` is one of `START_STATES` in the ledger's `backlog_alt_startable` and
    `chain_alt_startable` columns, and in `shared_backlog_shadow`'s log line. #352's `pin_flip_shadow`
    line grew an `alt_startable=<int>` — its own count of alternates — because the local variable was
    already called `alt_count` and the key was named after it. Nobody reads those two lines side by side
    today; the day someone greps `alt_startable=` to compare the shadows, `2` arrives looking like a
    verdict about what a machine could begin, and `2` is not in the vocabulary at all.
    """
    flip = _shadow_log_args(_SRC / "proxy" / "router.py", "pin_flip_shadow")
    assert "alt_startable=" not in flip, "the flip line is logging its count as a startability state"
    assert "alt_startable_count=" in flip, "the flip line no longer names its count as a count"

    backlog = _shadow_log_args(ROUTING_DIR / "scheduler.py", "shared_backlog_shadow")
    assert re.search(r"alt_startable=\w*\.alt_startable", backlog), (
        "the backlog line is no longer logging the state it is named for")
    assert "alt_others=" in backlog, "the backlog line's count lost the name that says it is a count"

    # The same rule on the columns, which is where the word is actually read back (#397's cross-tab).
    models = (_SRC / "models.py").read_text(encoding="utf-8")
    columns = _ALT_STARTABLE_COLUMN.findall(models)
    assert columns, "the guard itself must not be vacuous"
    for name, annotation in columns:
        assert annotation.strip().startswith("str"), f"{name}: {annotation.strip()} — a state is a string"
    assert "alt_startable: int" not in models
