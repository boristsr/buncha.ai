"""The rotation lease #381 Phase 1 records and never acts on.

#381 asks a question about a **machine** rather than about a request: when one engine's traffic
interleaves across models, which of those models the machine is being kept on, and who waits while it is.
Half of the rule is already live — #400's `model_lease_idle_release_s` is the grace, and it restarts on
every serve — and the half that is missing is the half that *ends* a burst: a per-machine rotation
ceiling. This phase ships no ceiling, because the maintainer ruled on 2026-11-18 that a hand-over costs
*swap time plus the prefill cache it discards* and the second term had never been measured anywhere. So
the shadow measures the four facts a ceiling has to be chosen from and acts on none of them.

Like the three shadows beside it — #344's eviction price, #315's shared backlog, #352's displacement —
this one records and does not act: the verdict rides the request-log row, and routing is identical with
the switch on and off. That is the point of the phase. The acting commit needs rows a live fleet
produced, and the fleet is a container nobody can shell into, so the shadow is on by default rather than
behind a click on a page nobody has opened.

Coverage, in the order the ledger needs it: the verdict vocabulary and the order the conditions are
tested in, the two populations that are easy to confuse (`burst` against `cooldown`, `rotation` against
both), whose waiting each verdict spends, the absence cases that must stay NULL (#66), the refusal the
columns exist for, and the two read surfaces that make any of it visible from a browser.
"""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import time
import uuid

import test_warm_guard as wg  # the harness, reused rather than copied
from llm_router import settings_catalog
from llm_router.auth.keys import anonymous_principal
from llm_router.config import get_settings
from llm_router.models import ConnectMode, Server, ShareScope
from llm_router.proxy.engines.base import LOADED
from llm_router.proxy.router import _record_refusal
from llm_router.routing import lease, warmth
from llm_router.routing.scheduler import QueueEntry, scheduler_registry
from llm_router.settings_runtime import RUNTIME_SETTINGS

_seq = itertools.count(1)

# The knobs the verdict is read from, pinned to round numbers so an assertion states the arithmetic
# rather than a default: a 10 s quiet period is the shipped one, and 0 s is the fleet that has none.
LEASE = {
    "lease_shadow_enabled": True,
    "warm_guard_enabled": True,
    "model_lease_idle_release_s": 10.0,
    "model_swap_cooldown_s": 60.0,
    "model_swap_cooldown_window_s": 300,
    "model_swap_cooldown_max_swaps": 4,
}


@contextlib.contextmanager
def _lease(**overrides):
    """Settings isolated to one test, with the grace pinned to a round number.

    `warmth`'s own state is reset here too: every case below is a statement about one machine, and a
    machine a previous test left warm would answer with the wrong burst.
    """
    warmth.reset()
    scheduler_registry.clear()
    s = get_settings()
    merged = {**LEASE, **overrides}
    prev = {k: getattr(s, k) for k in merged}
    for k, v in merged.items():
        setattr(s, k, v)
    try:
        yield
    finally:
        for k, v in prev.items():
            setattr(s, k, v)
    warmth.reset()
    scheduler_registry.clear()


def _server_row(server_id: int, *, single_model: bool = True) -> Server:
    """An in-memory server row: `lease_verdict` reads the machine, not the database."""
    return Server(id=server_id, owner_id=1, name=f"lease-{server_id}",
                  connect_mode=ConnectMode.direct, engine_url=wg.DEAD_ENGINE, max_concurrent=1,
                  single_model_mode=single_model, share_scope=ShareScope.owner)


def _served(server_id: int, model: str) -> None:
    """Prove `model` resident on this machine by serving it — the admission the router itself makes."""
    warmth.confirm(server_id, model, True)


def _swapped(server_id: int, old: str, new: str) -> None:
    """Make this machine change hands for real: serve `old`, then serve `new` on the same single-model
    engine, which is the one thing that lets `old` go and books it in #381's rotation clock."""
    _served(server_id, old)
    _served(server_id, new)


def _park_waiter(server_id: int, model: str, waited_s: float) -> None:
    """A real waiter on this machine, back-dated — the same idiom #344's price uses, because a wait
    established by sleeping depends on how loaded the test machine is (#226)."""
    async def _go() -> None:
        sched = scheduler_registry.get(_server_row(server_id))
        entry = QueueEntry(
            rank=1, enqueue_time=time.monotonic() - waited_s, seq=next(_seq),
            future=asyncio.get_running_loop().create_future(), model=model,
        )
        entry.server_id = sched.server_id
        sched.wait_queue.put(entry)

    asyncio.run(_go())


# --------------------------------------------------------------------------- the knob itself
def test_the_lease_switch_is_runtime_editable_and_lives_on_the_warm_card():
    """A shadow with no ceiling is not a first-week knob, but it does belong on the card that owns the
    grace it measures (#381's ruling): the quiet period and the measurement of the quiet period have to
    be on one screen, or a reader works out why a machine is being held from two pages."""
    assert "lease_shadow_enabled" in RUNTIME_SETTINGS
    assert "lease_shadow_enabled" in settings_catalog.ADVANCED_KEYS
    warm = next(g for g in settings_catalog.ROUTING_GROUPS if g[0] == "warm")
    assert "lease_shadow_enabled" in warm[3]
    assert "model_lease_idle_release_s" in warm[3], (
        "the grace and the shadow that measures it share a card, which is the whole point"
    )
    assert settings_catalog.SETTING_MEANINGS["lease_shadow_enabled"], (
        "the reference needs a meaning line for the new field (#106)"
    )


def test_the_shadow_is_on_by_default():
    """#381's ruling on 2026-11-18, and the only shadow in this fleet that defaults on.

    The others default off because each answers a question an operator might reasonably not want asked
    about their traffic. This one answers the question the next routing decision has to be priced from,
    and the fleet it must be priced from runs in a container nobody can shell into: a measurement that
    waits for someone to click a switch in a UI they have never opened is a measurement that does not
    happen. The kill switch exists for the operator who wants it off; it does not have to be touched.
    """
    assert get_settings().lease_shadow_enabled is True


# --------------------------------------------------------------------------- off, and the other no-questions
def test_off_asks_nothing():
    """Off is not a different answer, it is no question: every column stays NULL (#66)."""
    _served(11, "resident-a")
    with _lease(lease_shadow_enabled=False):
        assert lease.lease_verdict(_server_row(11), "wanted-b", "") is None


def test_a_host_that_really_holds_several_models_asks_nothing():
    """A multi-model engine loads the wanted model alongside the rest, so there is no hand-over to
    lease. The same scope #333's guard keeps, so the two never disagree about whether a swap is
    contemplated at all."""
    _served(12, "resident-a")
    with _lease():
        assert lease.lease_verdict(_server_row(12, single_model=False), "wanted-b", "") is None


def test_a_model_already_here_and_a_machine_holding_nothing_both_ask_nothing():
    """Two more no-questions: a load that evicts nothing has no lease to grant, and a first load on an
    empty engine is not a change of hands."""
    with _lease():
        _served(13, "resident-a")
        assert lease.lease_verdict(_server_row(13), "resident-a", "") is None
        assert lease.lease_verdict(_server_row(14), "wanted-b", "") is None


def test_a_machine_never_queued_on_reports_its_owner_but_no_waiting():
    """A machine this router has never queued on has no queue to *report*, which is a different fact
    from an empty one (#66) — so the owner and the verdict are recorded and the two wait columns stay
    NULL rather than claiming "nothing is waiting" from a fact this process does not have."""
    with _lease():
        _served(15, "resident-a")
        d = lease.lease_verdict(_server_row(15), "wanted-b", "")
        assert d is not None and d.owner == "resident-a"
        assert d.waiters is None and d.wait_ms is None


def test_a_resident_this_process_never_served_is_unknown_not_granted():
    """Residency learned from an engine read, with no admission behind it, is what a router that just
    restarted looks like. The grace half of the rule has nothing to read, so the row says `unknown`
    rather than granting a hand-over it never evaluated — and spends nobody's waiting, because a rule
    that cannot lean has not cost anyone anything."""
    with _lease():
        warmth.note_native_residency(16, {"resident-a": LOADED})
        _park_waiter(16, "wanted-b", 7.0)
        d = lease.lease_verdict(_server_row(16), "wanted-b", "")
        assert d is not None and d.verdict == lease.VERDICT_UNKNOWN
        assert d.owner == "resident-a"
        assert d.waiters is None and d.wait_ms is None
        assert d.hold_ms is None


# --------------------------------------------------------------------------- the grace half
def test_an_open_burst_holds_the_machine_and_says_for_why():
    """The rule and today's guard pointing the same way: the resident served inside the quiet period,
    the guard is holding the swap for exactly that reason, and the caller waits the remainder."""
    with _lease():
        _served(17, "resident-a")
        _park_waiter(17, "wanted-b", 7.0)
        d = lease.lease_verdict(_server_row(17), "wanted-b", warmth.QUIET_REASON,
                                now=time.monotonic() + 4.0)
        assert d is not None and d.verdict == lease.VERDICT_BURST
        assert d.owner == "resident-a"
        # 10 s of grace, 4 s of it run: the remainder is what this caller would wait.
        assert 5_000 <= d.hold_ms <= 6_100
        # Held, so the waiting spent is the cohort wanting the model the answer declines — not the
        # resident's queue.
        assert d.waiters == 1 and d.wait_ms >= 10_000


def test_a_closed_burst_hands_the_machine_over_and_spends_the_residents_cohort():
    """The other side of the same grace: with the period run out the rule agrees with the guard, and the
    waiting it spends is now the model being pushed out. `hold_ms` is NULL because nothing is being
    held, which is not the same as a hold of zero."""
    with _lease():
        _served(18, "resident-a")
        _park_waiter(18, "resident-a", 12.0)
        d = lease.lease_verdict(_server_row(18), "wanted-b", "", now=time.monotonic() + 11.0)
        assert d is not None and d.verdict == lease.VERDICT_GRANTED
        assert d.owner == "resident-a"
        assert d.hold_ms is None
        assert d.waiters == 1 and d.wait_ms >= 12_000


def test_a_burst_the_guard_released_by_somebodys_wait_is_counted_apart():
    """#400's starvation floor is the only route the guard has to letting an open burst go, and it is a
    different act from the rule releasing it. A ceiling exists to make that decision by rule rather than
    by somebody already suffering, so these rows are the population a ceiling *replaces*, and they must
    not be counted as the rule agreeing."""
    with _lease():
        _served(19, "resident-a")
        d = lease.lease_verdict(_server_row(19), "wanted-b", "", now=time.monotonic() + 3.0)
        assert d is not None and d.verdict == lease.VERDICT_RELEASED
        assert d.hold_ms is not None, "the burst was still open when the floor let it go"


def test_a_guard_off_router_holds_rather_than_reporting_a_release():
    """`warm_guard_enabled` off means "route exactly as before #103": no swap was ever held, so nothing
    was released. The rule would still have held the machine, and saying `burst` rather than `released`
    is what keeps the digest's `released` count a fact about the starvation floor."""
    with _lease(warm_guard_enabled=False):
        _served(20, "resident-a")
        d = lease.lease_verdict(_server_row(20), "wanted-b", "", now=time.monotonic() + 3.0)
        assert d is not None and d.verdict == lease.VERDICT_BURST


def test_a_quiet_period_of_zero_still_hands_over():
    """The fleet that turns the grace off has no burst open or closed, and the rule says `granted`
    rather than inventing one. This is also the shape the tests in `test_warm_guard.py` run with, so
    the verdict on those machines has to be the honest one."""
    with _lease(model_lease_idle_release_s=0.0):
        _served(21, "resident-a")
        d = lease.lease_verdict(_server_row(21), "wanted-b", "")
        assert d is not None and d.verdict == lease.VERDICT_GRANTED
        assert d.hold_ms is None


# --------------------------------------------------------------------------- the rotation clock
def test_being_asked_back_to_what_the_last_swap_dropped_is_rotation():
    """The shape the ceiling exists to break, named as itself: serve A, swap to B, and be asked for A
    again. The machine is not going forward, it is going back, and `age_ms` is the interval between the
    two swaps — the number #381's default must sit above. No authored threshold recognises it, which is
    why the phase could ship the finding without shipping a number."""
    with _lease():
        _swapped(22, "model-a", "model-b")
        d = lease.lease_verdict(_server_row(22), "model-a", "", now=time.monotonic() + 2.0)
        assert d is not None and d.verdict == lease.VERDICT_ROTATION
        assert d.owner == "model-b", "the machine is being asked to leave the model it holds"
        assert 1_000 <= d.age_ms <= 3_500, "the rotation clock reads since the swap that dropped A"


def test_rotation_outranks_the_guards_own_reason():
    """The precedence that makes the ceiling findable. On the shipped defaults a swap back inside
    `model_swap_cooldown_s` is refused by #333's ping-pong hold, so recording these rows as `cooldown`
    would hide every ping-pong interval inside a verdict about a different mechanism — and the
    distribution the ceiling is chosen from would be empty by construction. #333's own reason still
    rides the log line."""
    with _lease():
        _swapped(23, "model-a", "model-b")
        d = lease.lease_verdict(_server_row(23), "model-a", "ping_pong", now=time.monotonic() + 2.0)
        assert d is not None and d.verdict == lease.VERDICT_ROTATION
        assert d.hold_ms is not None, "the burst was still open under the hold"


def test_a_swap_forward_under_the_guard_is_cooldown_not_rotation():
    """The control on the test above: a refused swap to a model the machine never dropped is #333
    refusing for its own reason, and says so. `hold_ms` still rides the row, because the burst the rule
    would have run is a fact about the machine independent of who refused."""
    with _lease():
        _swapped(24, "model-a", "model-b")
        _served(24, "model-c")  # the machine has since moved somewhere else entirely
        d = lease.lease_verdict(_server_row(24), "model-a", "ping_pong", now=time.monotonic() + 2.0)
        assert d is not None and d.verdict == lease.VERDICT_COOLDOWN
        assert d.owner == "model-c"
        assert d.hold_ms is not None, "C was served a moment ago: #333 refused a swap during an open burst"


def test_the_rotation_clock_reads_past_the_rate_window():
    """A machine nobody has swapped in an hour has been on one model for an hour, and the ceiling is
    being chosen against that. #333's own counter prunes to `model_swap_cooldown_window_s` because it is
    counting a rate; a clock that pruned with it would report a quiet machine as one that has never
    rotated, which is the opposite of what the shadow is asking."""
    with _lease():
        _swapped(25, "model-a", "model-b")
        assert warmth.last_swap_s(25) is not None
        d = lease.lease_verdict(_server_row(25), "wanted-c", "", now=time.monotonic() + 4_000.0)
        assert d is not None and d.verdict == lease.VERDICT_GRANTED
        assert d.age_ms >= 4_000_000


def test_a_machine_that_has_never_swapped_has_no_clock():
    """Three facts, not two: never served (unknown), served and no swap yet (NULL clock), swapped
    (number). A freshly booted router must not look like a machine that has been holding one model for
    a very long time."""
    with _lease():
        _served(26, "resident-a")
        assert warmth.last_swap_s(26) is None
        d = lease.lease_verdict(_server_row(26), "wanted-b", "")
        assert d is not None and d.age_ms is None


# --------------------------------------------------------------------------- the vocabulary
def test_the_verdict_vocabulary_is_the_set_the_ledger_column_holds():
    """Six names, each saying both what the rule would do and whether today's guard agrees. A row that
    only recorded "no swap" would leave an operator reading a machine's silence."""
    assert lease.LEASE_VERDICTS == ("burst", "rotation", "released", "granted", "cooldown", "unknown")
    assert set(lease.LEASE_VERDICTS) >= lease.HELD_VERDICTS
    assert frozenset({"burst", "rotation", "released", "cooldown"}) == lease.HELD_VERDICTS


def test_a_refusal_that_is_not_about_a_swap_records_no_lease():
    """The columns ride the refusals a swap decision produced, and nothing else (#66). A `queue_full`
    is a slot problem no lease can fix and `model_warming` promises a load that is already running, so
    those call sites pass nothing: a verdict there would describe an act the refusal is not about."""
    uid = uuid.uuid4().hex[:8]
    model = f"lease-na-{uid}"

    async def _go() -> None:
        principal = anonymous_principal("127.0.0.1")
        _record_refusal(principal, model, None, status=503, error_class="queue_full",
                        request_priority=None, streamed=False)
        _record_refusal(principal, model, None, status=503, error_class="model_swap_cooldown",
                        request_priority=None, streamed=False,
                        shadow_lease_verdict=lease.VERDICT_ROTATION,
                        shadow_lease_owner="model-b", shadow_lease_hold_ms=8_000,
                        shadow_lease_wait_ms=5_000, shadow_lease_waiters=2)
        rows = await wg._log_rows(model)
        full = [r for r in rows if r.error_class == "queue_full"]
        held = [r for r in rows if r.error_class == "model_swap_cooldown"]
        assert len(full) == 1 and len(held) == 1
        for column in ("shadow_lease_verdict", "shadow_lease_owner", "shadow_lease_hold_ms",
                       "shadow_lease_wait_ms", "shadow_lease_waiters", "shadow_lease_age_ms"):
            assert getattr(full[0], column) is None, column
        assert held[0].shadow_lease_verdict == lease.VERDICT_ROTATION
        assert held[0].shadow_lease_owner == "model-b"
        assert held[0].shadow_lease_hold_ms == 8_000
        assert held[0].shadow_lease_wait_ms == 5_000
        assert held[0].shadow_lease_waiters == 2
        assert held[0].shadow_lease_age_ms is None, "not recorded by this caller (#66), never 0"

    asyncio.run(_go())
