"""Phase 6 unit tests: priority rank table, scoring, pins, virtual resolution,
and the slot scheduler (SPEC-P1's ladder, FIFO, queue caps)."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from itertools import pairwise

import pytest

from buncha_ai.config import Settings, get_settings
from buncha_ai.models import (
    ConnectMode,
    KeyPriority,
    ModelStatus,
    NodeType,
    Server,
    ServerModel,
    VirtualStrategy,
)
from buncha_ai.proxy.errors import OpenAIAPIError
from buncha_ai.routing.metrics import metrics_registry
from buncha_ai.routing.pins import pin_table
from buncha_ai.routing.priority import ANONYMOUS_RANK, parse_request_priority, priority_rank
from buncha_ai.routing.scheduler import QueueEntry, ServerScheduler, acquire_slot, scheduler_registry
from buncha_ai.routing.scoring import rank_candidates
from buncha_ai.routing.virtual import order_pool
from buncha_ai.settings_runtime import RETIRED_SETTING_NAMES, RETIRED_SLICE_REPLIES, RUNTIME_SETTINGS


@pytest.fixture(autouse=True)
def _clean_registries():
    metrics_registry.clear()
    scheduler_registry.clear()
    pin_table.clear()
    yield
    metrics_registry.clear()
    scheduler_registry.clear()
    pin_table.clear()


def _mk(
    server_id: int,
    *,
    node_type: NodeType = NodeType.auto,
    max_concurrent: int = 1,
    active: int = 0,
    status: ModelStatus = ModelStatus.ready,
    tps: float | None = None,
    lat: float | None = None,
    ok: bool = True,
    cost_in: float = 0.0,
    backoff_until: datetime | None = None,
) -> tuple[Server, ServerModel]:
    server = Server(
        id=server_id, owner_id=1, name=f"s{server_id}", connect_mode=ConnectMode.direct,
        engine_url=f"http://engine.invalid/{server_id}", node_type=node_type,
        max_concurrent=max_concurrent, backoff_until=backoff_until,
    )
    sm = ServerModel(server_id=server_id, model_id="m", status=status, cost_in_per_mtok=cost_in)
    if tps is not None or lat is not None or not ok:
        metrics_registry.get(server_id).update(latency_ms=lat, tps=tps, ok=ok)
    scheduler_registry.get(server).active = active
    return server, sm


# --------------------------------------------------------------------------- §9 rank table
def test_rank_table_all_nine_levels():
    # Tier-major since #402: the key's tier picks the block of three, the header the place in it.
    assert priority_rank(KeyPriority.high, KeyPriority.high) == 1
    assert priority_rank(KeyPriority.high, KeyPriority.medium) == 2
    assert priority_rank(KeyPriority.high, KeyPriority.low) == 3
    assert priority_rank(KeyPriority.medium, KeyPriority.high) == 4
    assert priority_rank(KeyPriority.medium, KeyPriority.medium) == 5
    assert priority_rank(KeyPriority.medium, KeyPriority.low) == 6
    assert priority_rank(KeyPriority.low, KeyPriority.high) == 7
    assert priority_rank(KeyPriority.low, KeyPriority.medium) == 8
    assert priority_rank(KeyPriority.low, KeyPriority.low) == 9


def test_rank_high_key_beats_all_low_key():
    """#402's point in one line: the credential decides, and every high-tier rank beats every low-tier one.

    Before the clamp these two blocks overlapped — a low key asking loudly reached 5, ahead of a high key
    that asked for `low` at 6 — so a caller could mint urgency their credential had not issued.
    """
    for req in KeyPriority.high, KeyPriority.medium, KeyPriority.low:
        assert priority_rank(KeyPriority.high, req) < priority_rank(KeyPriority.low, KeyPriority.high)
        assert priority_rank(KeyPriority.high, req) < priority_rank(KeyPriority.low, KeyPriority.medium)
        assert priority_rank(KeyPriority.high, req) < priority_rank(KeyPriority.low, KeyPriority.low)


def test_rank_request_priority_dominates_within_key():
    for key in (KeyPriority.high, KeyPriority.medium, KeyPriority.low):
        assert priority_rank(key, KeyPriority.high) < priority_rank(key, KeyPriority.medium)
        assert priority_rank(key, KeyPriority.medium) < priority_rank(key, KeyPriority.low)


def test_rank_never_exceeds_the_key_tier():
    """The clamp the maintainer ruled on #402, stated as the property rather than as a table.

    *min(key_priority, request_priority) so a request can never exceed a keys priority* — with rank
    inverted (lower dispatches first) that is "the front of your tier is the most urgent you can be".
    The header still orders inside the tier, which is the amendment that keeps "this one can wait"
    distinguishable from "this one is urgent", so the property is about crossing tiers and not about
    the header losing its voice: every rank of a higher tier beats every rank of a lower one, whatever
    either asks for.
    """
    tiers = [KeyPriority.high, KeyPriority.medium, KeyPriority.low]
    for above, below in pairwise(tiers):
        for req_a in tiers:
            for req_b in tiers:
                assert priority_rank(above, req_a) < priority_rank(below, req_b)
    # The headline case the old cross-product table got backwards.
    assert priority_rank(KeyPriority.high, KeyPriority.low) < priority_rank(KeyPriority.low, KeyPriority.high)


def test_parse_request_priority():
    assert parse_request_priority(None) == KeyPriority.medium
    assert parse_request_priority("high") == KeyPriority.high
    assert parse_request_priority(" LOW ") == KeyPriority.low
    assert parse_request_priority("bogus") == KeyPriority.medium


def test_parse_request_priority_refuses_the_keyless_tier():
    """`anonymous` on `x-priority` is just another unrecognised value (#208).

    The keyless tier is the queue position of a request with *no* credential, so a client that
    presents one must not be able to ask for it: that would let a key-holder demote themselves into
    the tier behind every credentialed request, or — if the tier were ever read as a privilege —
    claim a rank no key can hold. The tier is derived from the principal, never from a header, so
    both spellings of it (the raw value and the enum member, which a caller can reach through the
    OpenAPI schema) resolve to `medium` like any other unknown value.
    """
    assert parse_request_priority("anonymous") == KeyPriority.medium
    assert parse_request_priority(" ANONYMOUS ") == KeyPriority.medium
    assert parse_request_priority(KeyPriority.anonymous) == KeyPriority.medium


def test_the_rank_table_is_total_over_the_priority_model():
    """Every member pair resolves, so `priority_rank` cannot raise at admission (#208).

    The credentialed range is still exactly 1..9; the members' cross product is bigger now that
    `KeyPriority` models the keyless tier, and the four key-side and three request-side anonymous
    pairs all land on `ANONYMOUS_RANK`. A `ClientKey.priority` set to `anonymous` by a direct
    database edit therefore degrades to the keyless queue position instead of failing to load —
    which is the whole reason the tier is a model member rather than a constant outside the table.
    """
    ranks = {
        priority_rank(key, request)
        for key in KeyPriority
        for request in KeyPriority
    }
    assert ranks == set(range(1, 10)) | {ANONYMOUS_RANK}
    for key in KeyPriority:
        for request in KeyPriority:
            if key is KeyPriority.anonymous or request is KeyPriority.anonymous:
                assert priority_rank(key, request) == ANONYMOUS_RANK
            else:
                assert priority_rank(key, request) <= 9


# --------------------------------------------------------------------------- §6.3 scoring
def test_scoring_warm_beats_cold_even_if_cold_is_faster():
    warm, warm_sm = _mk(1, status=ModelStatus.ready, tps=1.0)
    cold, cold_sm = _mk(2, status=ModelStatus.loading, tps=100.0)
    ranked = rank_candidates([(cold, cold_sm), (warm, warm_sm)], KeyPriority.medium)
    assert ranked[0].server.id == 1  # warm tier is the primary sort key


def test_scoring_prefers_headroom_when_otherwise_equal():
    busy, busy_sm = _mk(1, max_concurrent=1, active=1)
    free, free_sm = _mk(2, max_concurrent=1, active=0)
    ranked = rank_candidates([(busy, busy_sm), (free, free_sm)], KeyPriority.medium)
    assert ranked[0].server.id == 2


def test_scoring_high_priority_prefers_fast_node():
    fast, fast_sm = _mk(1, node_type=NodeType.fast)
    slow, slow_sm = _mk(2, node_type=NodeType.slow)
    ranked = rank_candidates([(slow, slow_sm), (fast, fast_sm)], KeyPriority.high)
    assert ranked[0].server.id == 1


def test_scoring_low_priority_prefers_slow_node_with_headroom():
    fast, fast_sm = _mk(1, node_type=NodeType.fast, active=0)
    slow, slow_sm = _mk(2, node_type=NodeType.slow, active=0)
    ranked = rank_candidates([(fast, fast_sm), (slow, slow_sm)], KeyPriority.low)
    assert ranked[0].server.id == 2


def test_scoring_auto_node_inferred_from_throughput():
    # auto node with high EWMA tps behaves like a fast node for a high-priority request.
    auto_fast, auto_fast_sm = _mk(1, node_type=NodeType.auto, tps=100.0)
    slow, slow_sm = _mk(2, node_type=NodeType.slow, tps=1.0)
    ranked = rank_candidates([(slow, slow_sm), (auto_fast, auto_fast_sm)], KeyPriority.high)
    assert ranked[0].server.id == 1


def test_scoring_penalizes_error_rate():
    good, good_sm = _mk(1, ok=True, tps=10.0)
    bad, bad_sm = _mk(2, ok=False, tps=10.0)
    ranked = rank_candidates([(bad, bad_sm), (good, good_sm)], KeyPriority.medium)
    assert ranked[0].server.id == 1


# --------------------------------------------------------------------------- §6.5 virtual models
def test_virtual_any_prefers_least_loaded():
    busy, busy_sm = _mk(1, max_concurrent=1, active=1)
    free, free_sm = _mk(2, max_concurrent=1, active=0)
    ordered = order_pool([(busy, busy_sm), (free, free_sm)], VirtualStrategy.any)
    assert ordered[0][0].id == 2


def test_virtual_best_preserves_pool_order():
    a, a_sm = _mk(1, tps=1.0)
    b, b_sm = _mk(2, tps=100.0)
    ordered = order_pool([(a, a_sm), (b, b_sm)], VirtualStrategy.preferred_order)
    assert [s.id for s, _ in ordered] == [1, 2]  # admin pool order wins


def test_virtual_fastest_prefers_throughput():
    slow, slow_sm = _mk(1, tps=10.0)
    fast, fast_sm = _mk(2, tps=100.0)
    ordered = order_pool([(slow, slow_sm), (fast, fast_sm)], VirtualStrategy.fastest)
    assert ordered[0][0].id == 2


def test_virtual_fastest_cost_tiebreaker():
    pricey, pricey_sm = _mk(1, tps=50.0, cost_in=10.0)
    cheap, cheap_sm = _mk(2, tps=50.0, cost_in=0.1)
    ordered = order_pool([(pricey, pricey_sm), (cheap, cheap_sm)], VirtualStrategy.fastest)
    assert ordered[0][0].id == 2


# ------------------------------------------------------------------ §6.5 / #556 unreachable candidates
def _down() -> datetime:
    """A backoff window that is open right now — what the health cycle writes after a failed probe."""
    return datetime.now(UTC) + timedelta(seconds=64)


def test_virtual_any_ranks_an_unreachable_machine_last_though_it_looks_idle():
    """#556's exact shape: the dead machine is the *least loaded* one in the pool.

    Every failed attempt released its slot in about a tenth of a second, so `_headroom_ratio`
    reported it perfectly free while the healthy boxes were saturated behind a one-slot engine, and
    `any` means least-loaded first. With `_MAX_ATTEMPTS = 2` that cost one of two dispatch attempts
    on every request before failover.
    """
    dead, dead_sm = _mk(1, max_concurrent=1, active=0, backoff_until=_down())
    busy, busy_sm = _mk(2, max_concurrent=1, active=1)
    ordered = order_pool([(dead, dead_sm), (busy, busy_sm)], VirtualStrategy.any)
    assert [s.id for s, _ in ordered] == [2, 1], (
        "a machine inside its offline-backoff window ranked ahead of one the router can reach")


def test_virtual_fastest_ranks_an_unreachable_machine_below_its_own_stale_ewma():
    """The throughput half of #556: a failed attempt folds its latency into the EWMA but never
    clears `ewma_tps`, so `fastest` keeps ranking by the pre-outage figure forever."""
    dead, dead_sm = _mk(1, tps=100.0, backoff_until=_down())
    slow, slow_sm = _mk(2, tps=10.0)
    ordered = order_pool([(dead, dead_sm), (slow, slow_sm)], VirtualStrategy.fastest)
    assert [s.id for s, _ in ordered] == [2, 1]


def test_virtual_reachability_outranks_the_warm_tier():
    """Warmth is a claim about an engine's memory, and an engine that is not answering cannot keep it.

    All 150 failed rows in #556's window carried `model_status=ready`: the stored verdict survived
    the outage because nothing had proved otherwise, which is why the warm tier did not separate the
    dead machine from the healthy ones. Capability still leads — that is a fact about the surface,
    not about whether anyone is home.
    """
    warm_dead, warm_dead_sm = _mk(1, status=ModelStatus.ready, backoff_until=_down())
    cold_live, cold_live_sm = _mk(2, status=ModelStatus.unloaded)
    ordered = order_pool([(warm_dead, warm_dead_sm), (cold_live, cold_live_sm)],
                         VirtualStrategy.any)
    assert [s.id for s, _ in ordered] == [2, 1]


def test_virtual_a_closed_backoff_window_costs_nothing():
    """The ordering yields to the same window the refusal yields to — no permanent exile.

    A machine whose window has passed is probed again and may have recovered, and #32's rule is that
    the backoff persists only "until the server becomes healthy again". Ranking it last after that
    point would be routing on a fact that stopped being true, which is the complaint #556 makes
    about the terms it replaces.
    """
    recovered, recovered_sm = _mk(
        2, max_concurrent=1, active=0,
        backoff_until=datetime.now(UTC) - timedelta(seconds=1))
    busy, busy_sm = _mk(1, max_concurrent=1, active=1)
    ordered = order_pool([(busy, busy_sm), (recovered, recovered_sm)], VirtualStrategy.any)
    assert [s.id for s, _ in ordered] == [2, 1]


def test_virtual_best_and_custom_step_over_a_machine_being_avoided():
    """#557 option B: an owner orders the machines that can answer, not the ones being avoided.

    Ruled 2026-12-13 after #556's measured hour: a `custom` profile whose first entry was unreachable
    sent every request there for 65 minutes, each one spending one of its two dispatch attempts
    (`_MAX_ATTEMPTS`) learning what the health cycle already knew. The owner's ordering decides who is
    tried first; it decides among machines that can answer.
    """
    dead, dead_sm = _mk(1, backoff_until=_down())
    live, live_sm = _mk(2)
    for strategy in (VirtualStrategy.preferred_order, VirtualStrategy.custom):
        assert [s.id for s, _ in order_pool([(dead, dead_sm), (live, live_sm)], strategy)] == [2, 1]


def test_virtual_best_and_custom_keep_the_order_everywhere_else():
    """The step-over is the only thing `preferred_order`/`custom` lose, and it is stable.

    Without stability the change would be a re-ranking wearing a ruling's clothes: the owner wrote an
    order, and everything the router still believes in has to come back in exactly that order, with
    the stepped-over machines behind it in theirs.
    """
    first, first_sm = _mk(1)
    dead, dead_sm = _mk(2, backoff_until=_down())
    third, third_sm = _mk(3)
    fourth, fourth_sm = _mk(4, backoff_until=_down())
    for strategy in (VirtualStrategy.preferred_order, VirtualStrategy.custom):
        ordered = order_pool([(first, first_sm), (dead, dead_sm), (third, third_sm),
                              (fourth, fourth_sm)], strategy)
        assert [s.id for s, _ in ordered] == [1, 3, 2, 4]


def test_virtual_best_and_custom_never_empties_a_pool_of_avoided_machines():
    """Everyone being unreachable changes nothing: the owner's order is all the router has left.

    This is the demote-does-not-delete rule, on the side of the split where dropping a candidate is
    most tempting. Eligibility's exclusion removes a candidate and answers the #32 refusal; this layer
    may not, or a fleet-wide outage becomes a refusal with no machine left to probe the recovery.
    """
    first, first_sm = _mk(1, backoff_until=_down())
    second, second_sm = _mk(2, backoff_until=_down())
    for strategy in (VirtualStrategy.preferred_order, VirtualStrategy.custom):
        assert [s.id for s, _ in order_pool([(second, second_sm), (first, first_sm)], strategy)] == [2, 1]


def test_virtual_best_and_custom_serve_again_when_the_window_closes():
    """A window that has passed is a fact that stopped being true — for the owner's order too.

    Same rule as `any` above: #32's backoff lasts until the server is healthy again, so ranking the
    machine last after its window expired would route on a dead fact. The owner gets their first
    entry back without waiting for anything but the clock.
    """
    recovered, recovered_sm = _mk(
        1, backoff_until=datetime.now(UTC) - timedelta(seconds=1))
    live, live_sm = _mk(2)
    for strategy in (VirtualStrategy.preferred_order, VirtualStrategy.custom):
        assert [s.id for s, _ in order_pool([(recovered, recovered_sm), (live, live_sm)], strategy)] == [1, 2]


# --------------------------------------------------------------------------- §6.4 pins
async def test_pin_set_get_and_invalidate():
    # The key is a conversation id (#868); the unit is what `invalidate_server` and the TTL act on.
    pin_table.set(conversation_id="conv-a", model="m", server_id=42, ttl_s=600)
    assert pin_table.get("conv-a", "m") == 42
    pin_table.invalidate_server(42)
    assert pin_table.get("conv-a", "m") is None


async def test_pin_expiry():
    pin_table.set(conversation_id="conv-b", model="m", server_id=43, ttl_s=0)
    assert pin_table.get("conv-b", "m") is None


# --------------------------------------------------------------------------- §6.2 scheduler
async def test_scheduler_awards_by_the_ruled_ladder():
    """SPEC-P1 (#494): the four waiters §6.2's owner pass and #393's rank-first order disagreed about,
    awarded in the order the ruling writes down.

    The same four waiters read three ways: the owner pass would award `[100, 100, 200, 200]` (every
    owner first, so an owner's rank-9 beats a stranger's rank-1); the superseded rank-first order would
    award ranks `[1, 2, 5, 9]` (so a stranger's rank-2 beat the owner's rank-5, and the owner's rank-5
    never lifted past it). The ladder puts the owner's Medium — rank 5, the top of its band — ahead of
    every stranger's rank-1 and rank-2, and sends the owner's rank-9 to the bottom of the line, where a
    stranger's rank-2 belongs ahead of it.
    """
    sched = ServerScheduler(server_id=1, owner_id=100, max_concurrent=1)
    assert sched.try_acquire()  # one active slot

    loop = asyncio.get_running_loop()

    def entry(rank: int, user_id: int) -> QueueEntry:
        return QueueEntry(rank=rank, enqueue_time=0.0, seq=rank, future=loop.create_future(), user_id=user_id)

    shared_hi = entry(1, 200)   # shared, highest priority
    owner_lo = entry(9, 100)    # owner, lowest priority
    owner_mid = entry(5, 100)   # owner, mid priority
    shared_lo = entry(2, 200)   # shared, low priority
    for e in (shared_hi, owner_lo, owner_mid, shared_lo):
        sched.enqueue(e)

    granted: list[QueueEntry] = []
    for _ in range(4):
        sched.release()
        for e in (shared_hi, owner_lo, owner_mid, shared_lo):
            if e.future.done() and e not in granted:
                granted.append(e)

    # Owner Medium, then the strangers in rank order, then the owner's Low: one rung up, no further.
    assert [e.user_id for e in granted] == [100, 200, 200, 100]
    assert [e.rank for e in granted] == [5, 1, 2, 9]


async def test_ladder_ownership_is_the_tie_break_inside_a_rung():
    """Ownership decides inside one rung, which is the whole privilege the ladder leaves.

    Same rank, the owner's parked *later*: the rung ties, so the owner flag decides, and arrival does
    not override it — arrival is the field after ownership in the ladder key, not before it.
    """
    sched = ServerScheduler(server_id=2, owner_id=100, max_concurrent=1)
    assert sched.try_acquire()
    loop = asyncio.get_running_loop()

    stranger = QueueEntry(rank=4, enqueue_time=0.0, seq=1, future=loop.create_future(), user_id=200)
    owner = QueueEntry(rank=4, enqueue_time=1.0, seq=2, future=loop.create_future(), user_id=100)
    sched.enqueue(stranger)
    sched.enqueue(owner)

    sched.release()

    assert owner.future.done() and not stranger.future.done()


async def test_ladder_cannot_reach_a_model_this_machine_cannot_start():
    """SPEC-P1's invariant, tested rather than asserted in the docstring: the ladder reorders **within**
    what a machine may take, and never reaches past a capability gate to get more.

    #103's probe window is the clearest gate to test this on, because it blocks a waiter whose model
    this machine is *currently bringing up* — exactly the case an owner's rung would be tempting to
    override, and exactly the request the engine would refuse (#103's swap window).
    """
    sched = ServerScheduler(server_id=3, owner_id=100, max_concurrent=1)
    assert sched.try_acquire("X")
    sched.begin_probe("Y")  # Y is mid-warm-up: grants for it are blocked (#103)
    loop = asyncio.get_running_loop()

    owner_y = QueueEntry(rank=1, enqueue_time=0.0, seq=1, future=loop.create_future(),
                         user_id=100, model="Y")
    stranger_x = QueueEntry(rank=9, enqueue_time=1.0, seq=2, future=loop.create_future(),
                            user_id=200, model="X")
    sched.enqueue(owner_y)
    sched.enqueue(stranger_x)

    sched.release("X")  # a slot frees while the server is still busy on X

    # #98's busy gate sends the slot to the in-flight model's waiter, rank 9 or not; the owner's
    # best-ranked request stays queued because this machine cannot start its model at all.
    assert stranger_x.future.done() and not owner_y.future.done()


async def test_outranking_waiters_follows_the_ladder():
    """#352's displacement counter describes the line the request is *really* in on the ladder.

    Two waiters and the same asking rank from two accounts, so the answer is the rung and nothing else.
    The owner's rank-6 request waits behind neither: the stranger's rank-1 waiter is on a lower rung
    than the owner's Medium (#386 ruling 2), and the owner's own rank-9 waiter is on a lower band. A
    stranger asking rank 6 is behind that rank-1 waiter — same band, same account status, better rank —
    which is the case the retired rank-first order got right and the owner pass got wrong.
    """
    sched = ServerScheduler(server_id=4, owner_id=100, max_concurrent=1)
    loop = asyncio.get_running_loop()

    def entry(rank: int, user_id: int, seq: int) -> QueueEntry:
        return QueueEntry(rank=rank, enqueue_time=0.0, seq=seq, future=loop.create_future(),
                           user_id=user_id)

    owner_behind = entry(9, 100, 1)    # the owner's waiter, in the bottom band
    stranger_ahead = entry(1, 200, 2)  # a stranger's waiter, top of the same band as the request
    sched.active = 1  # saturated: enqueue parks both rather than dispatching either
    sched.enqueue(owner_behind)
    sched.enqueue(stranger_ahead)

    assert sched.outranking_waiters(rank=6, user_id=100) == 0  # Owner Medium is above both
    assert sched.outranking_waiters(rank=6, user_id=200) == 1  # rank 1 is ahead of this stranger's 6


async def test_the_retired_award_switch_is_gone():
    """The retirement's guard: the switch that chose between the two superseded orders must not come back.

    `fleet_wide_queue_enabled` (#393) selected §6.2's owner pass or #393's rank-first order, and SPEC-P1
    replaced both with one ladder, so neither order — and no switch between them — should exist. A field
    reappearing here would mean an order came back that nothing rules.
    """
    assert "fleet_wide_queue_enabled" not in Settings.model_fields
    assert "fleet_wide_queue_enabled" not in RUNTIME_SETTINGS


async def test_the_retired_per_machine_waiting_cap_is_gone():
    """SPEC-R1's guard: the per-machine waiting cap must not come back either.

    `queue_per_server_factor` refused `503 queue_full` once a machine held `factor × max_concurrent`
    waiters. #497 made a waiter any machine's to award, so that depth stopped being a fact about the
    request and became an artifact of which box the caller walked up to — a one-slot machine turned
    callers away at 10 waiting while the fleet's line still had 246 places. #393 comment 14939 ruled it
    retired on 2026-11-27. A field or a runtime key reappearing here would be that refusal coming back,
    and the design test that now proves the fleet bound alone answers would go red beside it.
    """
    assert "queue_per_server_factor" not in Settings.model_fields
    assert "queue_per_server_factor" not in RUNTIME_SETTINGS
    # The scheduler kept `queued` for what it is — a fact about this machine's drain, read by #362's
    # `Retry-After`, #344's eviction price and #314's startability — but not as a gate on admission.
    assert not hasattr(ServerScheduler, "queue_full")


async def test_the_retired_slice_reply_cap_is_gone():
    """#664's guard: a reply count must not be able to end a residency run again.

    `conv_residency_slice_replies` (#480) was the upper half of *"8 replies or 60 seconds, whichever
    first"*. The maintainer's ruling on #664 makes the yield an AND of the window and
    `conv_residency_min_replies`, and says a fast run keeps its whole window — *"if you can get
    20 replies in 60 seconds, good for you. You still got the 60 seconds"* — so a field that bounds a run
    by replies must not return. It is retired the way #494's award switch and SPEC-R1's per-machine cap
    were: no field, no card, no write, and a stored row read at boot and logged as `setting_retired`
    rather than dropped in silence, because an operator who had tuned that number down to shorten a
    machine's slices has to learn the knob no longer shortens anything.
    """
    assert RETIRED_SLICE_REPLIES == "conv_residency_slice_replies"
    assert "conv_residency_slice_replies" not in Settings.model_fields
    assert "conv_residency_slice_replies" not in RUNTIME_SETTINGS
    assert RETIRED_SLICE_REPLIES in RETIRED_SETTING_NAMES, (
        "a stored row on the retired name has to be read at boot and said out loud; without this the "
        "override reaches `load_runtime_settings` as an unknown key instead")


async def test_scheduler_no_preemption_and_release_grants_next():
    sched = ServerScheduler(server_id=2, owner_id=1, max_concurrent=1)
    assert sched.try_acquire()
    loop = asyncio.get_running_loop()
    waiter = QueueEntry(rank=1, enqueue_time=0.0, seq=0, future=loop.create_future(), user_id=2)
    sched.enqueue(waiter)
    assert not waiter.future.done()
    sched.release()  # freeing the slot hands it straight to the queued waiter
    assert waiter.future.done()
    assert sched.active == 1  # the slot was handed off, not left idle


async def test_acquire_slot_queue_full_returns_503():
    server = Server(id=3, owner_id=1, name="s3", connect_mode=ConnectMode.direct,
                    engine_url="http://engine.invalid/3", max_concurrent=1)
    sched = scheduler_registry.get(server)
    sched.active = 1
    sched.queued = get_settings().queue_global_depth  # at the fleet bound (SPEC-R1 retired the per-machine cap)

    with pytest.raises(OpenAIAPIError) as exc:
        await acquire_slot(server, user_id=2, rank=4)
    assert exc.value.status == 503
    assert exc.value.code == "queue_full"


async def test_acquire_slot_timeout_returns_504(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "queue_wait_timeout_s", 0.1)
    server = Server(id=4, owner_id=1, name="s4", connect_mode=ConnectMode.direct,
                    engine_url="http://engine.invalid/4", max_concurrent=1)
    scheduler_registry.get(server).active = 1  # saturated, but queue not full

    with pytest.raises(OpenAIAPIError) as exc:
        await acquire_slot(server, user_id=2, rank=4)
    assert exc.value.status == 504
    assert exc.value.code == "queue_timeout"
