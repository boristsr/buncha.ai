"""Priced eviction of a resident model (#344, #165's Phase 3) — a decision that never acts.

The maintainer's answer on #313 makes Phase 3 a rule rather than an option: *"a load may evict an
unused model, as long as it doesn't violate any of our thrash prevention cooldown timers. Thrash
prevention is both for prefill cache, but also model thrashing."* Two halves follow from that, and
this file pins both:

* **unused is a list of conditions, not a feeling** — nothing in flight on the resident, no live pin
  on it, no waiter wanting it (#314's queue), and outside #165's residency window;
* **the swap is priced before it is made** — what the pushed-out conversation pays rebuilding its
  prefix, against the waiting on that machine the load removes, at the same 2× ratio the thrash report
  enforces a residency hold by.

Like #165's residency shadow and #352's displacement shadow, this phase records and does not act:
the verdict rides the request-log row, and routing is identical with the switch on and off. That is
the point of the phase — #344's acting commit needs rows from a live fleet before anyone spends a
cache on purpose.

Coverage: the verdict vocabulary and the order the conditions are tested in, the price and its
boundary, `unknown` when there is no measurement to price with (never a guessed chain size, #66),
the two new reads the price needs (`ServerScheduler.wait_facts`, `PinTable.holds`), the residency
horizon being one rule read from both ends, and the columns end to end through the proxy — on the
attempt that made a swap, on the refusal #333's cooldown produced, and NULL when the switch is off.
"""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import time
import uuid
from datetime import timedelta

import pytest

import test_warm_guard as wg  # the JIT-engine harness, reused rather than copied
from buncha_ai import settings_catalog
from buncha_ai.auth.keys import anonymous_principal
from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.models import utcnow
from buncha_ai.monitor import analytics
from buncha_ai.proxy.router import _record_refusal
from buncha_ai.routing import warmth
from buncha_ai.routing.conversation import ConvIdentity
from buncha_ai.routing.pins import pin_table
from buncha_ai.routing.residency import (
    VERDICT_COOLDOWN,
    VERDICT_COSTLY,
    VERDICT_EVICT,
    VERDICT_INFLIGHT,
    VERDICT_PINNED,
    VERDICT_UNKNOWN,
    VERDICT_WANTED,
    VERDICT_WINDOW,
    residency_planner,
)
from buncha_ai.routing.scheduler import QueueEntry, scheduler_registry
from buncha_ai.settings_runtime import RUNTIME_SETTINGS

# Long set (#354): the end-to-end cases below boot a router against a JIT engine whose loads are real
# seconds, so the file's measured cost is the router's own timers.
pytestmark = pytest.mark.slow

_seq = itertools.count(1)

# The knobs the price is read from, pinned to round numbers so an assertion states the arithmetic
# rather than a default: 40k canonical chars at 250 ms/kchar is a 10 000 ms rebuild.
PRICE = {
    "model_evict_shadow_enabled": True,
    "conv_telemetry_enabled": True,
    "conv_shadow_enabled": False,
    "conv_residency_floor_chars": 1_000,
    "conv_residency_window_s": 60,
    "conv_residency_deficit_turns": 0,
    "conv_residency_hold_cap_s": 300,
    "conv_prefill_ms_per_kchar": 250.0,
    "conv_ttl_s": 1_800,
}

# A resident dispatched at 1 000 s and completed at 1 001 s is protected until 1 061 s (60 s horizon,
# no deficit turns), so this is "past the window": the point where the price is worth asking. Every
# unit test below passes its own clock, because `time.monotonic()` is this machine's uptime and a
# freshly booted container would otherwise make the window read as still running (#226).
PAST = 1_101.5


@contextlib.contextmanager
def _planner(**overrides):
    """Planner state isolated to one test, with the pricing knobs pinned to given values."""
    residency_planner.clear()
    s = get_settings()
    merged = {**PRICE, **overrides}
    prev = {k: getattr(s, k) for k in merged}
    for k, v in merged.items():
        setattr(s, k, v)
    try:
        yield
    finally:
        for k, v in prev.items():
            setattr(s, k, v)
    residency_planner.clear()


def _conv(conv_id: str, chain_chars: int) -> ConvIdentity:
    return ConvIdentity(conversation_id=conv_id, turn_no=1, prefix_blocks=0, chain_chars=chain_chars)


async def _resident(server_id: int, model: str, conv_id: str, chars: int, *,
                    at: float = 1_000.0) -> None:
    """Put a conversation of `chars` on this pair and finish it, so it is *resident* — the same two
    calls the request path makes when a turn is served."""
    residency_planner.note_dispatch(server_id, model, _conv(conv_id, chars), now=at)
    residency_planner.note_completion(server_id, model, conv_id, ok=True, latency_ms=1_000,
                                      now=at + 1.0)


def _facts(**overrides) -> dict:
    """The caller-gathered facts of a candidate that is otherwise clean: one rival, nothing waiting,
    no guard holding. Each test overrides the one condition it is about."""
    return {
        "rival_inflight": 0,
        "rival_pinned": False,
        "rival_waiters": 0,
        "wanted_waiters": 0,
        "wanted_waited_s": 0.0,
        "cooldown": "",
        **overrides,
    }


# --------------------------------------------------------------------------- the knobs themselves
def test_the_eviction_knob_is_runtime_editable_and_lives_on_the_residency_card():
    """A shadow that acts on nothing is not a first-week knob, and it belongs with the shadow that
    weighs the same cache from the other end (#344 sits on #165's card, not a new one)."""
    assert "model_evict_shadow_enabled" in RUNTIME_SETTINGS
    assert "model_evict_shadow_enabled" in settings_catalog.ADVANCED_KEYS
    residency = next(g for g in settings_catalog.ROUTING_GROUPS if g[0] == "residency")
    assert "model_evict_shadow_enabled" in residency[3]
    assert "conv_prefill_ms_per_kchar" in residency[3], (
        "the eviction price shares #165's prefill rate, so the two must be tuned together"
    )
    assert settings_catalog.SETTING_MEANINGS["model_evict_shadow_enabled"], (
        "the reference needs a meaning line for the new field (#106)"
    )


# --------------------------------------------------------------------------- off asks nothing
def test_off_asks_nothing_and_prices_nothing():
    """Off is not a different answer — it is no question, which is why the columns stay NULL (#66)."""
    with _planner(model_evict_shadow_enabled=False):
        assert residency_planner.evict_verdict(7, "other", now=1_000.0, **_facts()) is None


# --------------------------------------------------------------------------- "unused" is four conditions
def test_a_resident_still_in_flight_is_not_unused():
    with _planner():
        asyncio.run(_resident(7, "big", "conv-a", 40_000))
        d = residency_planner.evict_verdict(7, "big", now=PAST, **_facts(
            rival_inflight=2, wanted_waiters=3, wanted_waited_s=4.0))
        assert d is not None and d.verdict == VERDICT_INFLIGHT and d.rival == "big"
        # A condition that fails never reaches the weighing, so no price is recorded — but the
        # queueing is a fact independent of the price, so it is kept: this is the row that says
        # "three requests waited while a turn was running here".
        assert d.cost_ms is None
        assert d.saved_ms == 4_000 and d.waiters == 3


def test_a_live_pin_makes_a_resident_not_free():
    """§6.4: a pin is a preference, not a guarantee — but a client pinned here expects this cache."""
    with _planner():
        asyncio.run(_resident(7, "big", "conv-a", 40_000))
        d = residency_planner.evict_verdict(7, "big", now=PAST, **_facts(rival_pinned=True))
        assert d is not None and d.verdict == VERDICT_PINNED


def test_a_waiter_that_wants_the_resident_makes_it_used():
    """#314's queue is the second half of "unused": a model someone is queued for is not spare."""
    with _planner():
        asyncio.run(_resident(7, "big", "conv-a", 40_000))
        d = residency_planner.evict_verdict(7, "big", now=PAST, **_facts(rival_waiters=1))
        assert d is not None and d.verdict == VERDICT_WANTED


def test_a_residency_window_still_running_protects_the_resident():
    """Inside #165's window the resident is not free to push out — and that works with *only* this
    shadow switched on, which is why the planner records the pair for either shadow (#344)."""
    with _planner(conv_shadow_enabled=False, model_evict_shadow_enabled=True):
        asyncio.run(_resident(7, "big", "conv-a", 40_000))
        assert residency_planner.protection_left_ms(7, "big", now=1_005.0) > 0
        d = residency_planner.evict_verdict(7, "big", now=1_005.0, **_facts())
        assert d is not None and d.verdict == VERDICT_WINDOW
        # Past the horizon fair interleaving resumes, which is also the answer here: the resident is
        # now evictable, and this time there is a price to weigh.
        later = residency_planner.evict_verdict(7, "big", now=PAST, **_facts())
        assert later is not None and later.verdict == VERDICT_COSTLY
        assert later.cost_ms == 10_000  # 40 000 canonical chars at 250 ms/kchar


def test_the_window_and_the_hold_are_one_horizon_read_from_two_ends():
    """`decide` (#165's hold) and `protection_left_ms` (#344's condition) must flip at the same instant.

    Two copies of the horizon would drift the moment one of the three residency settings moved, and
    the drift would be invisible: one shadow would keep protecting a model the other was pricing.
    """
    with _planner(**{**PRICE, "conv_shadow_enabled": True, "conv_residency_window_s": 20}):
        asyncio.run(_resident(7, "big", "conv-a", 40_000, at=1_000.0))  # completes at 1_001.0
        # Horizon = 20 s from the completion, i.e. until 1_021.0 — one side of each boundary.
        assert residency_planner.decide(7, "big", _conv("other", 100), now=1_020.5).eligible
        assert residency_planner.protection_left_ms(7, "big", now=1_020.5) > 0
        assert not residency_planner.decide(7, "big", _conv("other", 100), now=1_021.5).eligible
        assert residency_planner.protection_left_ms(7, "big", now=1_021.5) is None


def test_below_the_residency_floor_a_resident_is_not_protected():
    """§3's floor: below it a lost prefix is cheap to rebuild, so eviction may price the model."""
    with _planner(conv_residency_floor_chars=10_000):
        asyncio.run(_resident(7, "small", "conv-a", 2_000))
        assert residency_planner.protection_left_ms(7, "small", now=1_001.5) is None
        d = residency_planner.evict_verdict(7, "small", now=1_001.5, **_facts())
        assert d is not None and d.verdict == VERDICT_COSTLY
        assert d.cost_ms == 500  # 2 000 chars at 250 ms/kchar, priced despite the floor


def test_the_thrash_cooldown_is_a_condition_not_a_preference():
    """#313's answer makes #333's timer a hard stop: a clear win on price still does not swap."""
    with _planner():
        asyncio.run(_resident(7, "big", "conv-a", 40_000))
        # 40 000 ms of waiting would evict it outright; a ping-pong hold says not yet.
        d = residency_planner.evict_verdict(7, "big", now=PAST, **_facts(
            cooldown="ping_pong", wanted_waiters=5, wanted_waited_s=40.0))
        assert d is not None and d.verdict == VERDICT_COOLDOWN
        assert d.cost_ms is None, "the swap was never weighed, so no price is claimed (#66)"
        assert d.saved_ms == 40_000 and d.waiters == 5


def test_an_idle_resident_past_the_resumability_window_is_gone_not_protected():
    """Same rule as the Phase-1 identity: idle past `conv_ttl_s` the cache is gone physically, so
    there is nothing to defend and nothing to price either (#66 — no invented chain size)."""
    with _planner(conv_ttl_s=10):
        asyncio.run(_resident(7, "big", "conv-a", 40_000, at=1_000.0))
        assert residency_planner.protection_left_ms(7, "big", now=1_012.0) is None
        d = residency_planner.evict_verdict(7, "big", now=1_012.0, **_facts())
        assert d is not None and d.verdict == VERDICT_UNKNOWN and d.cost_ms is None
        assert (7, "big") not in residency_planner._pairs, "the state is dropped, not kept warm"


# --------------------------------------------------------------------------- the price
def test_the_queue_decides_and_the_ratio_is_the_thrash_report_s():
    """`evict` at exactly 2× the rebuild cost, `costly` one millisecond under it.

    `_ENFORCE_RATIO` in `monitor/thrash.py` is the ratio that makes a residency hold worth enforcing;
    Phase 3 spends a cache instead of holding one, so the same bar is the honest comparison and one
    fleet number is easier to defend than two.
    """
    with _planner():
        asyncio.run(_resident(7, "big", "conv-a", 40_000))  # cost 10 000 ms
        at_ratio = residency_planner.evict_verdict(7, "big", now=PAST, **_facts(
            wanted_waited_s=20.0, wanted_waiters=2))
        assert at_ratio is not None and at_ratio.verdict == VERDICT_EVICT
        assert at_ratio.cost_ms == 10_000 and at_ratio.saved_ms == 20_000
        assert at_ratio.waiters == 2
        under = residency_planner.evict_verdict(7, "big", now=PAST, **_facts(
            wanted_waited_s=19.999, wanted_waiters=2))
        assert under is not None and under.verdict == VERDICT_COSTLY
        assert under.saved_ms == 19_999, "the sum is truncated, not rounded up into a win"


def test_the_wait_is_the_whole_cohort_not_the_oldest_waiter():
    """Two requests waiting 10 s each remove 20 s of queueing between them; that is what the swap buys.

    One caller waiting the same 10 s does not clear the price of a 40 000-char prefix, so the cohort's
    size is part of the answer and not just its milliseconds — which is why `waiters` is a column.
    """
    with _planner():
        asyncio.run(_resident(7, "big", "conv-a", 40_000))  # cost 10 000 ms
        alone = residency_planner.evict_verdict(7, "big", now=PAST, **_facts(
            wanted_waited_s=10.0, wanted_waiters=1))
        assert alone is not None and alone.verdict == VERDICT_COSTLY
        assert alone.saved_ms == 10_000 and alone.waiters == 1
        cohort = residency_planner.evict_verdict(7, "big", now=PAST, **_facts(
            wanted_waited_s=20.0, wanted_waiters=2))
        assert cohort is not None and cohort.verdict == VERDICT_EVICT
        assert cohort.saved_ms == 20_000 and cohort.waiters == 2


def test_a_swap_with_nobody_waiting_is_costly_and_a_swap_that_saves_nothing_is_still_priced():
    """`saved_ms == 0` is a real answer, not an absent one: the row says the machine was worth keeping."""
    with _planner():
        asyncio.run(_resident(7, "big", "conv-a", 40_000))
        d = residency_planner.evict_verdict(7, "big", now=PAST, **_facts())
        assert d is not None and d.verdict == VERDICT_COSTLY
        assert d.saved_ms == 0 and d.waiters == 0
        assert d.cost_ms == 10_000


def test_no_measurement_prices_nothing():
    """Telemetry off, or this pair has never served a chain: there is no size to rebuild, so the
    price is `unknown` and no guess is written into the ledger (#66)."""
    with _planner(conv_telemetry_enabled=False, conv_shadow_enabled=False):
        # Nothing recorded: the request path cannot tell the planner about a chain it never
        # fingerprinted, and a queue full of waiters does not manufacture a chain size.
        d = residency_planner.evict_verdict(7, "big", now=1_000.0, **_facts(
            wanted_waiters=4, wanted_waited_s=9.0))
        assert d is not None and d.verdict == VERDICT_UNKNOWN and d.cost_ms is None
        assert d.saved_ms == 9_000 and d.waiters == 4
    with _planner():
        # A resident with an empty chain (a non-chat turn, or a body that canonicalized to nothing).
        residency_planner.note_dispatch(7, "big", _conv("conv-a", 0), now=1_000.0)
        d = residency_planner.evict_verdict(7, "big", now=1_000.5, **_facts())
        assert d is not None and d.verdict == VERDICT_UNKNOWN and d.cost_ms is None
        assert d.saved_ms == 0, "the queue fact is still recorded alongside an unpriced swap"


def test_the_verdict_vocabulary_is_the_set_the_ledger_column_holds():
    """Every verdict is a string the docs name, and each one says *why* — a row that only recorded
    "no swap" would leave an operator reading a machine's silence."""
    assert {
        VERDICT_EVICT, VERDICT_COSTLY, VERDICT_COOLDOWN, VERDICT_UNKNOWN, VERDICT_WINDOW,
        VERDICT_WANTED, VERDICT_PINNED, VERDICT_INFLIGHT,
    } == {
        "evict", "costly", "cooldown", "unknown", "window", "wanted", "pinned", "inflight"
    }


# --------------------------------------------------------------------------- the two new reads
def _server_row(server_id: int):
    """An in-memory server row: `wait_facts` reads the machine, not the database."""
    from buncha_ai.models import ConnectMode, Server, ShareScope

    return Server(id=server_id, owner_id=1, name=f"evict-{server_id}",
                  connect_mode=ConnectMode.direct, engine_url=wg.DEAD_ENGINE, max_concurrent=1,
                  single_model_mode=True, share_scope=ShareScope.owner)


def test_wait_facts_counts_this_servers_live_waiters_for_one_model():
    """The per-server projection of #314's reader: summed wait, live entries only."""
    async def _go() -> None:
        sched = scheduler_registry.get(_server_row(71))
        now = time.monotonic()

        def push(model: str, waited_s: float, *, cancelled: bool = False,
                 granted: bool = False) -> None:
            entry = QueueEntry(rank=1, enqueue_time=now - waited_s, seq=next(_seq),
                               future=asyncio.get_running_loop().create_future(), model=model)
            entry.cancelled = cancelled
            if granted:
                entry.future.set_result(None)  # granted: no longer waiting
            entry.server_id = sched.server_id
            sched.wait_queue.put(entry)

        push("wanted", 5.0)
        push("wanted", 3.0)
        push("other", 90.0)                     # a different model is not this swap's queue
        push("wanted", 60.0, cancelled=True)    # #169: departed, still in the heap
        push("wanted", 60.0, granted=True)      # already admitted
        count, waited = sched.wait_facts("wanted", now=now)
        assert count == 2 and waited == pytest.approx(8.0)
        count, waited = sched.wait_facts("other", now=now)
        assert count == 1 and waited == pytest.approx(90.0)
        assert sched.wait_facts("nothing-queued", now=now) == (0, 0.0)
        scheduler_registry.clear()

    asyncio.run(_go())


def test_a_pin_holds_a_server_for_its_own_model_and_nothing_else():
    """`holds` answers about the machine, so it scans live pins rather than looking one up."""
    async def _go() -> None:
        pin_table.clear()
        # Two different conversations (#868), because `holds` is about the machine and the model: the
        # point of the test survives the re-key precisely because the scan cannot use the key any more.
        pin_table.set(conversation_id="conv-big-1", model="big", server_id=71, ttl_s=600)
        assert pin_table.holds(71, "big") is True
        assert pin_table.holds(71, "other") is False      # another model's pin says nothing here
        assert pin_table.holds(72, "big") is False        # another machine's pin either
        pin_table.set(conversation_id="conv-expired-2", model="expired", server_id=71, ttl_s=-1)
        assert pin_table.holds(71, "expired") is False, "expired reads absent, not held"
        pin_table.clear()

    asyncio.run(_go())


def test_residency_is_one_fact_read_by_the_guard_and_the_shadow_alike():
    """`resident` / `resident_rivals` are the guard's own residency answer, exposed for #344.

    If the shadow had its own notion of residency it could price a swap on a machine #333 believes
    is already holding the wanted model — which is a cost claimed for an act that was never needed.
    """
    warmth.reset()
    try:
        warmth.confirm(91, "resident-a", True)  # single-model: this load pushed nothing out yet
        assert warmth.resident(91, "resident-a") is True
        assert warmth.resident(91, "wanted-b") is False
        assert warmth.resident_rivals(91, "wanted-b") == ["resident-a"]
        assert warmth.resident_rivals(91, "resident-a") == []  # asking for the resident evicts nothing
    finally:
        warmth.reset()


# --------------------------------------------------------------------------- a refusal that is not about a swap
def test_a_refusal_that_is_not_about_a_swap_records_no_verdict():
    """The columns ride the refusals a swap decision produced, and nothing else (#66).

    `model_warming` means a load is already running and `queue_full` is a slot problem an eviction
    cannot fix, so those call sites pass nothing: a verdict there would describe an act the refusal
    is not about. Asserted on the recorder, because the walk reaches these refusals on paths the
    end-to-end cases above do not take.
    """
    uid = uuid.uuid4().hex[:8]
    model = f"ev-na-{uid}"

    async def _go() -> None:
        principal = anonymous_principal("127.0.0.1")
        _record_refusal(principal, model, None, status=503, error_class="model_warming",
                        request_priority=None, streamed=False)
        _record_refusal(principal, model, None, status=503, error_class="model_swap_cooldown",
                        request_priority=None, streamed=False,
                        shadow_evict_verdict=VERDICT_COOLDOWN,
                        shadow_evict_model="other", shadow_evict_saved_ms=5_000,
                        shadow_evict_waiters=1)
        rows = await wg._log_rows(model)
        warming = [r for r in rows if r.error_class == "model_warming"]
        cooldown = [r for r in rows if r.error_class == "model_swap_cooldown"]
        assert len(warming) == 1 and len(cooldown) == 1
        for column in ("shadow_evict_verdict", "shadow_evict_model", "shadow_evict_cost_ms",
                       "shadow_evict_saved_ms", "shadow_evict_waiters"):
            assert getattr(warming[0], column) is None, column
        assert cooldown[0].shadow_evict_verdict == VERDICT_COOLDOWN
        assert cooldown[0].shadow_evict_model == "other"
        assert cooldown[0].shadow_evict_cost_ms is None, "a held swap never reached the weighing"
        assert cooldown[0].shadow_evict_saved_ms == 5_000

    asyncio.run(_go())


# --------------------------------------------------------------------------- end to end through the proxy
async def _boot_jit(loads: dict[str, float], events: list) -> tuple:
    """A single-model server on an opaque JIT engine, booted with the shadow on (#344's default)."""
    return await wg._boot(wg._make_jit_engine(loads, events, kind="opaque"))


def test_the_swap_it_made_is_priced_on_the_row():
    """The attempt that *did* swap records what it spent and what it removed — the row #344's acting
    commit will be judged by, written by a router that changed nothing about the dispatch."""
    uid = uuid.uuid4().hex[:8]
    keep, swap = f"ev-keep-{uid}", f"ev-swap-{uid}"
    events: list = []

    async def _go() -> tuple[list, list]:
        engine, router, key, sid, client = await _boot_jit({keep: 0.3, swap: 0.3}, events)
        try:
            # #478 raised #400's window to the ruled 60 s, which would hold this second request in the
            # queue past the client's patience and leave the row this test reads unwritten: the case here
            # is a swap that *happened*, so the grace is set to 1 s — short enough that the starvation
            # floor (#333's rule, same one this hold yields to) releases it. The shipped default is what
            # `tests/test_docs_currency.py` pins, not this test.
            with wg._settings(model_lease_idle_release_s=1.0):
                assert (await wg._chat(client, key, keep)).status_code == 200
                # Pins are a preference (§6.4), and an hour of TTL is what makes them absent; clearing
                # them is how this test gets to the case the price is meant to be read on.
                pin_table.clear()
                _park_waiter(_live_scheduler(sid), swap, 10.0)
                assert (await wg._chat(client, key, swap)).status_code == 200
            rows = await wg._log_rows(swap)
            factory = get_session_factory()
            async with factory() as session:
                listed = await analytics.recent_requests(
                    session, since=utcnow() - timedelta(hours=1), limit=50)
            return rows, listed
        finally:
            await wg._teardown(client, engine, router)

    rows, listed = asyncio.run(_go())
    served = [r for r in rows if r.server_id is not None and r.error_class is None]
    assert served, "the swap was served"
    row = served[0]
    assert row.shadow_evict_verdict == VERDICT_EVICT
    assert row.shadow_evict_model == keep
    assert row.shadow_evict_cost_ms is not None and row.shadow_evict_cost_ms > 0
    assert row.shadow_evict_saved_ms >= 10_000  # the parked waiter's 10 s, give or take the loop
    assert row.shadow_evict_waiters == 1
    # The requests listing is how an operator reads this during the shadow period (#344): the verdict
    # and its two numbers come through beside the queue wait they were weighed against.
    verdict_rows = [r for r in listed if r["model"] == swap and r["shadow_evict_verdict"] is not None]
    assert verdict_rows, "GET /analytics/requests carries the eviction verdict"
    assert verdict_rows[0]["shadow_evict_model"] == keep
    assert verdict_rows[0]["shadow_evict_saved_ms"] == row.shadow_evict_saved_ms
    assert verdict_rows[0]["shadow_evict_waiters"] == 1
    # Nothing acted on beyond what the router already does: one engine attempt, a normal 200.
    assert [kind for (model, kind, _status) in events if model == swap] == ["probe", "real"]


def test_the_swap_the_cooldown_refused_is_priced_on_the_refusal():
    """#333's refusal is the row #344 exists to read: a machine left on its model while the queue
    wanted another. The verdict says which condition stopped it, and the waiting is on the same row."""
    uid = uuid.uuid4().hex[:8]
    keep, swap = f"ev-hold-keep-{uid}", f"ev-hold-swap-{uid}"
    events: list = []

    async def _go() -> list:
        engine, router, key, sid, client = await _boot_jit({keep: 0.3, swap: 0.3}, events)
        try:
            # The hold this test prices is armed by a swap, so the swap has to happen now: #400's quiet
            # clock would hold this second request in the queue for its period first. The refusal below
            # is #333's ping-pong hold, which the guard reports ahead of the quiet period either way.
            with wg._settings(model_lease_idle_release_s=0.0):
                assert (await wg._chat(client, key, keep)).status_code == 200
                assert (await wg._chat(client, key, swap)).status_code == 200  # the swap that arms it
            pin_table.clear()
            # 5 s of waiting is far below #333's 60 s hold, so the starvation floor does not release
            # it (#314's yield is for a caller that has been waiting out the hold, not one that just
            # arrived). The parked waiter wants `keep`, so the resident `swap` stays unused.
            _park_waiter(_live_scheduler(sid), keep, 5.0)
            assert (await wg._chat(client, key, keep)).status_code == 503
            return await wg._log_rows(keep)
        finally:
            await wg._teardown(client, engine, router)

    rows = asyncio.run(_go())
    refusal = [r for r in rows if r.error_class == "model_swap_cooldown"]
    assert len(refusal) == 1
    assert refusal[0].server_id is None, "#133: a refusal is the router's decision, not a server's"
    assert refusal[0].shadow_evict_verdict == VERDICT_COOLDOWN
    assert refusal[0].shadow_evict_model == swap
    assert refusal[0].shadow_evict_cost_ms is None, "the timer stopped it before any weighing (#66)"
    assert refusal[0].shadow_evict_saved_ms >= 5_000 and refusal[0].shadow_evict_waiters == 1
    assert refusal[0].shadow_conv_eligible is None, "the residency shadow is a separate switch"


def test_a_swap_the_quiet_period_deferred_is_priced_not_labelled_a_refusal():
    """#400's quiet period defers a swap, so #344's ledger must not record it as a refused one.

    `shadow_evict_verdict` is the column the maintainer reads to decide eviction policy, and
    `cooldown` there means "no price was taken, because #333 declined the swap". On this row the router
    goes on to queue the request and pay the eviction, so the row must carry the price, not #333's veto:
    the shadow is handed the guard's reason only when that reason *is* a refusal. Which guard held the
    swap stays on the log line, where naming it helps and mislabelling nothing.
    """
    uid = uuid.uuid4().hex[:8]
    keep, swap = f"ev-quiet-keep-{uid}", f"ev-quiet-swap-{uid}"
    events: list = []

    async def _go() -> list:
        engine, router, key, _sid, client = await _boot_jit({keep: 0.3, swap: 0.3}, events)
        try:
            # `model_swap_cooldown_s: 0` so nothing else in #333 has a say: the only guard that may
            # act on this second request is the quiet period, which is 1 s rather than the shipped 10
            # so the test states the rule without paying it.
            with wg._settings(model_lease_idle_release_s=1.0, model_swap_cooldown_s=0.0):
                assert (await wg._chat(client, key, keep)).status_code == 200
                pin_table.clear()
                assert (await wg._chat(client, key, swap)).status_code == 200
            return await wg._log_rows(swap)
        finally:
            await wg._teardown(client, engine, router)

    rows = asyncio.run(_go())
    served = [r for r in rows if r.server_id is not None and r.error_class is None]
    assert served, "the swap is served, one quiet period later"
    assert served[0].queue_wait_ms is not None and served[0].queue_wait_ms >= 800, \
        "it waited in the router's own queue, which is the whole of #400's ruling"
    assert served[0].shadow_evict_verdict != VERDICT_COOLDOWN, \
        "a deferred swap carries a price, not #333's veto"
    assert served[0].shadow_evict_model == keep, "the model it nearly pushed out is still the one priced"


def test_the_swap_with_nothing_measured_reports_unknown_not_a_guess():
    """Conversation telemetry off means there is no chain size to rebuild: the row says `unknown`
    rather than a price invented from a default (#66), and the swap is still served normally."""
    uid = uuid.uuid4().hex[:8]
    keep, swap = f"ev-off-keep-{uid}", f"ev-off-swap-{uid}"
    events: list = []

    async def _go() -> list:
        engine, router, key, _sid, client = await _boot_jit({keep: 0.3, swap: 0.3}, events)
        try:
            # `model_lease_idle_release_s=0`: this test is about the price being unknown, and #400's
            # clock would defer this immediately-successive swap before any price is taken — the row
            # would then say `cooldown`, which is true but is not the fact under test. The quiet case
            # has its own test.
            with wg._settings(conv_telemetry_enabled=False, model_lease_idle_release_s=0.0):
                assert (await wg._chat(client, key, keep)).status_code == 200
                pin_table.clear()
                assert (await wg._chat(client, key, swap)).status_code == 200
            return await wg._log_rows(swap)
        finally:
            await wg._teardown(client, engine, router)

    rows = asyncio.run(_go())
    served = [r for r in rows if r.server_id is not None and r.error_class is None]
    assert served, "the swap was served with telemetry off"
    assert served[0].shadow_evict_verdict == VERDICT_UNKNOWN
    assert served[0].shadow_evict_model == keep, "the rival is a residency fact, not a telemetry one"
    assert served[0].shadow_evict_cost_ms is None
    assert served[0].conv_chain_chars is None, "the instrument itself is off, so nothing was fingerprinted"


def test_the_switch_off_leaves_the_five_columns_empty_and_the_answer_identical():
    """Off costs no question and no verdict: NULL on every row, which reads *not evaluated* rather
    than *nothing worth evicting* (#66), and the same two swaps are served exactly as before."""
    uid = uuid.uuid4().hex[:8]
    keep, swap = f"ev-none-keep-{uid}", f"ev-none-swap-{uid}"
    events: list = []

    async def _go() -> list:
        engine, router, key, _sid, client = await _boot_jit({keep: 0.3, swap: 0.3}, events)
        try:
            # `model_lease_idle_release_s: 0` for the same reason as the test above: "served exactly as
            # before" is the claim, and #400 would make the second request wait out its period first —
            # still a 200, but not the before-answer this row is being compared against.
            with wg._settings(model_evict_shadow_enabled=False, model_lease_idle_release_s=0.0):
                assert (await wg._chat(client, key, keep)).status_code == 200
                assert (await wg._chat(client, key, swap)).status_code == 200
            return await wg._log_rows(swap)
        finally:
            await wg._teardown(client, engine, router)

    rows = asyncio.run(_go())
    assert rows, "the swap is still served with the shadow off"
    for row in rows:
        assert row.status == 200
        assert row.shadow_evict_verdict is None
        assert row.shadow_evict_model is None
        assert row.shadow_evict_cost_ms is None
        assert row.shadow_evict_saved_ms is None
        assert row.shadow_evict_waiters is None


# --------------------------------------------------------------------------- small helpers
def _live_scheduler(server_id: int):
    """The scheduler the router already has for this server (it registered it when the request arrived)."""
    sched = scheduler_registry.peek(server_id)
    assert sched is not None, "the served request should have registered it"
    return sched


def _park_waiter(sched, model: str, waited_s: float) -> None:
    """A real waiter on this machine, back-dated — the same idiom as #333's starvation floor test,
    because a wait established by sleeping would depend on how loaded the test machine is (#226)."""
    entry = QueueEntry(
        rank=1, enqueue_time=time.monotonic() - waited_s, seq=next(_seq),
        future=asyncio.get_running_loop().create_future(), model=model,
    )
    entry.server_id = sched.server_id
    sched.wait_queue.put(entry)
