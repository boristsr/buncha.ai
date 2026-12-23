"""#556 option A: the engine trip, and what it changes in ranking and in the load measures.

The ordering half — a machine the router is avoiding sorts behind every candidate it is not — landed
first (35242a2), for the one fact the health cycle writes: #32's offline-backoff window. This file covers
the second fact the ruling asked for, the one the health cycle does not always produce, and the "rides
along where free" half: a machine being avoided is not credited with free slots either. Since #1111 the
trip is also a hard dispatch exclusion (sole candidate included), while the ordering half still keeps the
machine in the pool so reachability remains one reading for every consumer.

The gap in one line: a machine that answers `GET /v1/models` and fails every inference request is
**healthy by probe and useless by traffic**. #32's window never opens, the badge stays `online`, and
`any` ranks it first because its slot frees itself in a tenth of a second — which is #556's measured hour
(205 dispatches, 150 failures, ranked first on every one, no admission refusal naming the machine)
surviving the window fix.

The trip's rules, each pinned below:

* **Three consecutive counted failures**, and a counted success — or a successful discovery/health probe
  — clears it. Fewer than three would exile a healthy machine on one dropped stream; not clearing on
  success would keep one exiled after it recovered.
* **`count=False` is not a fault** (§7). An upstream 4xx is the client's payload; letting it trip a
  machine would let one caller's typo move traffic off a healthy host.
* **The hold is a deadline, and it escalates per trip rather than per failure.** An expired trip is a
  machine nobody retried, and the next request's dispatch *is* its re-test — so the trip must expire
  rather than wait for a success a hard-excluded machine would never receive (#1111).

`routing/reachability.py` holds why this is not startability's `refused`.
"""
from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest

from buncha_ai.models import (
    ConnectMode,
    KeyPriority,
    ModelStatus,
    NodeType,
    Server,
    ServerModel,
    VirtualStrategy,
)
from buncha_ai.routing import metrics as metrics_mod
from buncha_ai.routing.metrics import metrics_registry
from buncha_ai.routing.reachability import BACKOFF, TRIP, unreachable_reason
from buncha_ai.routing.scheduler import scheduler_registry
from buncha_ai.routing.scoring import _headroom, rank_candidates
from buncha_ai.routing.virtual import _headroom_ratio, order_pool

# The module's own tuning, read from the source rather than hard-coded: a retune has to make these tests
# say something different, deliberately, instead of leaving them asserting a number nothing uses.
TRIP_FAILURES = metrics_mod._TRIP_FAILURES
TRIP_HOLD_S = metrics_mod._TRIP_HOLD_S
TRIP_HOLD_MAX_S = metrics_mod._TRIP_HOLD_MAX_S


@pytest.fixture(autouse=True)
def _clean_registries():
    """Every test here reads per-server runtime state, and that state is process-wide.

    Without the clear, the fourth test's server 1 inherits the first one's error window, its streak and
    its trip deadline, and an assertion about "three failures trip it" passes or fails on the order the
    file happens to run in. Same reason `tests/test_routing_units.py` clears the same registries.
    """
    metrics_registry.clear()
    scheduler_registry.clear()
    yield
    metrics_registry.clear()
    scheduler_registry.clear()


def _down() -> datetime:
    """A backoff window that is open right now, which is what the health cycle writes after a failed probe."""
    return datetime.now(UTC) + timedelta(seconds=64)


def _mk(
    server_id: int,
    *,
    max_concurrent: int = 1,
    active: int = 0,
    status: ModelStatus = ModelStatus.ready,
    tps: float | None = None,
    backoff_until: datetime | None = None,
) -> tuple[Server, ServerModel]:
    server = Server(
        id=server_id, owner_id=1, name=f"s{server_id}", connect_mode=ConnectMode.direct,
        engine_url=f"http://engine.invalid/{server_id}", node_type=NodeType.auto,
        max_concurrent=max_concurrent, backoff_until=backoff_until,
    )
    sm = ServerModel(server_id=server_id, model_id="m", status=status)
    if tps is not None:
        metrics_registry.get(server_id).update(latency_ms=100.0, tps=tps, ok=True)
    scheduler_registry.get(server).active = active
    return server, sm


def _fail(server_id: int, times: int, *, count: bool = True, latency_ms: float | None = None) -> None:
    """Counted engine-side failures, as `_record_failure` records them (§7's fault).

    Latency is not sampled by default: `update` folds it into the EWMA whatever `ok` says, and a test
    that cares which term moved the ranking cannot afford an unrelated term moving too. The physical-model
    test below is the one place that wants a sample, and it passes none by accident.
    """
    rt = metrics_registry.get(server_id)
    for _ in range(times):
        rt.update(latency_ms=latency_ms, ok=False, count=count)


def _serve_ok(server_id: int, times: int, *, tps: float = 30.0) -> None:
    """A clean run of successes.

    Two reasons to seed these: a machine that has mostly served looks like a fleet member rather than a
    window of nothing but failures, and it keeps `error_rate_1h` near zero so the trip — not the score's
    error term — is what the assertions are measuring.
    """
    rt = metrics_registry.get(server_id)
    for _ in range(times):
        rt.update(latency_ms=50.0, tps=tps, ok=True)


# --------------------------------------------------------------------------- what trips it
def test_three_counted_failures_trip_and_two_do_not():
    """The threshold, both sides of it."""
    dead, _ = _mk(1)
    _fail(1, TRIP_FAILURES - 1)
    assert not metrics_registry.get(1).engine_tripped(), (
        "one dropped stream is a normal event on a working fleet")
    assert unreachable_reason(dead) is None

    _fail(1, 1)
    assert metrics_registry.get(1).engine_tripped()
    assert unreachable_reason(dead) == TRIP


def test_a_counted_success_clears_the_trip():
    """The machine served again, so the trip stops being a fact about it."""
    dead, _ = _mk(1)
    _fail(1, TRIP_FAILURES)
    assert unreachable_reason(dead) == TRIP
    _serve_ok(1, 1)
    assert unreachable_reason(dead) is None
    assert metrics_registry.get(1).trip_cycles == 0, "the escalation must reset with the trip"


def test_a_successful_probe_clears_an_open_trip_but_not_an_unopened_streak():
    """A probe proves the server answers `GET /v1/models`, not that inference succeeds (#556).

    The health loop probes roughly every 60 s. Resetting an unopened failure streak on each probe
    would keep a machine that answers `/models` but fails every inference request below the three-failure
    threshold forever. It clears an already-open trip, where the breaker is the thing being released.
    """
    _mk(1)
    rt = metrics_registry.get(1)
    _fail(1, TRIP_FAILURES - 1)
    assert rt.fail_streak == TRIP_FAILURES - 1
    assert rt.clear_trip(reason="probe", reset_streak=False) is False
    assert rt.fail_streak == TRIP_FAILURES - 1, "a healthy probe erased an unopened failure streak"
    _fail(1, 1)
    assert rt.engine_tripped(), "two failures + healthy probe + one failure did not reach the trip"

    # An open trip is cleared by the probe, and that does reset the streak with the trip.
    assert rt.clear_trip(reason="probe", reset_streak=False) is True
    assert not rt.engine_tripped()
    assert rt.fail_streak == 0


def test_an_upstream_rejection_the_engine_answered_never_trips():
    """§7's line, which the trip inherits rather than redraws.

    `_record_rejection` samples the latency with `count=False`, because a client's bad payload is not the
    machine's fault. Five of those on a healthy engine is one caller with a broken client, and a trip
    here would have moved traffic off a host that was answering perfectly well.
    """
    live, _ = _mk(1)
    _fail(1, TRIP_FAILURES * 2, count=False)
    rt = metrics_registry.get(1)
    assert rt.fail_streak == 0
    assert not rt.engine_tripped()
    assert unreachable_reason(live) is None


def test_the_trip_needs_no_probe_failure_no_degraded_mark_and_no_backoff_window():
    """The machine this exists for is `online` by every instrument the router already reads.

    It answers `GET /models`, so the health cycle is content and #32's window stays closed; its model
    rows still say `ready` (#556's 150 failures all carried `model_status=ready`); the only thing that
    knows it is useless is the request path.
    """
    live, _ = _mk(1)
    assert unreachable_reason(live) is None
    _fail(1, TRIP_FAILURES)
    assert unreachable_reason(live) == TRIP


def test_the_backoff_window_is_named_rather_than_the_trip():
    """Both facts at once read as the older, externally-bounded one.

    Ordering does not care which, but a log line and an operator do, and the two windows end for
    different reasons: #32's closes on the next successful health probe, the trip closes on the next
    served request.
    """
    both, _ = _mk(1, backoff_until=_down())
    _fail(1, TRIP_FAILURES)
    assert unreachable_reason(both) == BACKOFF


# --------------------------------------------------------------------------- how long it holds
def test_the_hold_doubles_per_trip_and_caps():
    """A machine that keeps failing costs probes at a widening interval, not one per request.

    Escalating per *trip* rather than per failure is what stops a burst reaching the cap in a handful of
    requests: #556's hour had 30 failures land within 0.1 s of each other under one key, and a hold
    extended once per failure would have made that burst the machine's sentence.
    """
    _mk(1)
    rt = metrics_registry.get(1)

    before = time.monotonic()
    _fail(1, TRIP_FAILURES)
    assert rt.trip_cycles == 1
    assert rt.trip_until is not None
    assert TRIP_HOLD_S <= rt.trip_until - before < TRIP_HOLD_S + 1.0

    # A storm while tripped neither extends nor escalates: the deadline already says how long the router
    # will not put this machine first.
    deadline = rt.trip_until
    _fail(1, 10)
    assert rt.trip_until == deadline
    assert rt.trip_cycles == 1

    # Let the deadline pass, and the next failure opens a fresh trip — twice as long. (The clock is put
    # in the past rather than nudged: the hold is the thing under test, so the only fair way to end one
    # is to say it ended.)
    rt.trip_until = time.monotonic() - 1.0
    before = time.monotonic()
    _fail(1, 1)
    assert rt.trip_cycles == 2
    assert rt.trip_until is not None
    assert TRIP_HOLD_S * 2 <= rt.trip_until - before < TRIP_HOLD_S * 2 + 1.0

    # And it saturates at the horizon #32's cap gives a health-cycle backoff.
    for _ in range(12):
        rt.trip_until = time.monotonic() - 1.0
        _fail(1, 1)
    assert rt.trip_until is not None
    assert rt.trip_until - time.monotonic() <= TRIP_HOLD_MAX_S + 1.0


def test_an_expired_trip_is_a_machine_nobody_retried_not_a_clean_bill():
    """The hard exclusion yields to the deadline, and that expiry *is* the re-test.

    Clearing the trip only on a success would exile a machine permanently: a tripped candidate is
    skipped by dispatch, so on a pool with capacity elsewhere it may never be tried again, and nothing
    but its own traffic would learn it recovered. A successful probe also clears it; the deadline is
    what guarantees the re-test even when no probe arrives.
    """
    dead, _ = _mk(1)
    rt = metrics_registry.get(1)
    _fail(1, TRIP_FAILURES)
    assert rt.engine_tripped()
    assert rt.trip_until is not None
    rt.trip_until = time.monotonic() - 1.0
    assert not rt.engine_tripped()
    assert unreachable_reason(dead) is None


# --------------------------------------------------------------------------- what it changes
def test_a_tripped_machine_sorts_last_though_it_looks_idle():
    """The ordering half, for the fact #32's window does not carry.

    Identical in every respect to the backoff-window case 35242a2 pinned, except that no probe failed —
    which is the point: the fix cannot rely on the health cycle noticing, because on the measured fleet
    it never did.
    """
    dead, dead_sm = _mk(1, max_concurrent=1, active=0)
    busy, busy_sm = _mk(2, max_concurrent=1, active=1)
    _serve_ok(2, 5)
    _fail(1, TRIP_FAILURES)
    assert order_pool([(dead, dead_sm), (busy, busy_sm)], VirtualStrategy.any) == [
        (busy, busy_sm), (dead, dead_sm)]


def test_a_tripped_machine_sorts_below_its_own_stale_ewma():
    """`fastest` too, in the same pass: a failed attempt never clears `ewma_tps`."""
    dead, dead_sm = _mk(1, tps=100.0)
    slow, slow_sm = _mk(2, tps=10.0)
    _fail(1, TRIP_FAILURES)
    assert order_pool([(dead, dead_sm), (slow, slow_sm)], VirtualStrategy.fastest) == [
        (slow, slow_sm), (dead, dead_sm)]


def test_best_and_custom_step_over_a_tripped_machine():
    """#557 option B on the trip half: an owner orders the machines that can answer.

    #556's outage is precisely this shape — the machine answered the probe, so #32's window never
    opened and it was the dispatch path that learned it was useless — and the profile that ate it was
    `custom`, whose order was returned unchanged. So the hour the first test of this file describes
    continued on every ordered pool: one of two attempts spent per request, for 65 minutes. One
    reading answers both strategies: `routing/reachability.py`.
    """
    dead, dead_sm = _mk(1)
    live, live_sm = _mk(2)
    _fail(1, TRIP_FAILURES)
    for strategy in (VirtualStrategy.preferred_order, VirtualStrategy.custom):
        assert order_pool([(dead, dead_sm), (live, live_sm)], strategy) == [
            (live, live_sm), (dead, dead_sm)]


def test_a_tripped_machine_is_stepped_over_by_an_owners_order_and_not_dropped():
    """The ordering keeps the tripped machine in the pool; dispatch does the hard exclusion (#1111).

    A pool whose only machine has tripped still names it in ordering — reachability remains a ranking
    fact for consumers like the shadow/step-over — while the dispatch walk refuses it before any
    attempt, sole candidate included. That split keeps the pool shape stable and puts the breaker's
    refusal in the one place that counts attempts.
    """
    dead, dead_sm = _mk(1)
    _fail(1, TRIP_FAILURES * 2)
    for strategy in (VirtualStrategy.preferred_order, VirtualStrategy.custom):
        assert order_pool([(dead, dead_sm)], strategy) == [(dead, dead_sm)]


def test_the_trip_demotes_a_candidate_it_does_not_delete_it():
    """Ordering keeps a tripped machine in the pool; the #1111 hard skip happens at dispatch.

    #553's ruling and #556 answer an outage at two layers. Eligibility's exclusion *removes* the candidate
    (`proxy/eligibility.py::_is_live`), while the ordering layer keeps it last so a pool shape stays
    stable. Since #1111 dispatch refuses an open trip before its slot (sole candidate included), so the
    ordering test below pins only what `order_pool` returns, not that a tripped machine will be tried.
    """
    dead, dead_sm = _mk(1)
    _fail(1, TRIP_FAILURES * 2)
    ordered = order_pool([(dead, dead_sm)], VirtualStrategy.any)
    assert ordered == [(dead, dead_sm)], (
        "the ordering took a candidate out of the pool; that is eligibility's act, not this one")


# --------------------------------------------------------------------------- the load measures
def test_a_tripped_machine_is_credited_no_headroom():
    """Option B, taken because it is the same fact rather than a second one.

    The measured shape: every failed attempt released its slot in ~0.1 s, so headroom on the corpse read
    1.0 — the emptiest machine in the pool — while the healthy boxes were genuinely saturated behind a
    one-slot engine. `order_pool` hides this, because its reachability term already sorted the machine
    last; it matters wherever load is a weighted term, which is `scoring.py`.
    """
    idle, _ = _mk(1, max_concurrent=4, active=0)
    sched = scheduler_registry.get(idle)
    assert _headroom_ratio(idle, "m") == 1.0
    _fail(1, TRIP_FAILURES)
    assert _headroom_ratio(idle, "m") == 0.0
    # `active` still travels, so a reader of the tuple sees the machine's real load and not a faked one.
    assert _headroom(idle, "m") == (0.0, sched.active)


def test_the_physical_model_walk_also_moves_the_tripped_machine_behind():
    """The direct model id path, where the load term is the whole argument.

    `any` and `fastest` get a tier, which a tripped machine loses outright. `rank_candidates` has no such
    tier — it scores — so what pins option B here is the score itself, with a control: the same two rows,
    identical on every term the trip does not touch (throughput, latency, error rate kept near zero), and
    the only thing separating them is room to start. Un-tripped the idle machine outscores the saturated
    one; tripped it does not.
    """
    idle, idle_sm = _mk(1, max_concurrent=4, active=0)
    busy, busy_sm = _mk(2, max_concurrent=4, active=4)
    _serve_ok(1, 40)
    _serve_ok(2, 40)

    untripped = {x.server.id: x for x in rank_candidates(
        [(idle, idle_sm), (busy, busy_sm)], request_priority=KeyPriority.medium)}
    assert untripped[1].score > untripped[2].score, (
        "the fixture no longer separates the two machines on headroom alone, so the assertion below "
        "would be measuring nothing")

    _fail(1, TRIP_FAILURES)
    tripped = {x.server.id: x for x in rank_candidates(
        [(idle, idle_sm), (busy, busy_sm)], request_priority=KeyPriority.medium)}
    assert tripped[1].score < tripped[2].score, (
        "a tripped machine still outscores a saturated one; its free slots are being credited")
    # The gap is the load term the gate zeroed, and only that: every other term the two share is equal,
    # so a machine that lost its room lost exactly `score_w_load`.
    assert (untripped[1].score - untripped[2].score) - (tripped[1].score - tripped[2].score) \
        > 0.15, "the load term did not move by the whole weight it was worth"
