"""#499: #333's swap guard binds #497's fleet award, and waits rather than refuses (SPEC-M3).

The asymmetry in one sentence: the candidate walk asks `warmth.swap_guard_holds` **before** it takes a
slot, and the dispatcher never asked it at all. Before #497 that asymmetry was mostly invisible, because a
freed slot only ever saw waiters parked on its own machine — arrivals the walk had already screened. #497
made the award search the whole fleet queue, so a slot freed on machine A can now be handed to a waiter
that parked on B for a model A does not hold: **a swap A's own guard would have declined, committed
without A's guard being asked.**

The ruling of 2026-12-14 (option A) says the guard joins the award, and says *how*: a waiter that wins a
slot on a held pair **waits for the hold**, which is #400's quiet-period treatment at the same point —
never a refusal (#165) — and #333's starvation floor carries across, so the guard cannot starve a waiter
that has already paid the hold in waiting.

Two boundaries these tests hold in place:

* **Only the ping-pong hold reaches here.** `held` is the state #397's projection keeps; #333's *rate* cap
  is a budget across models with no per-pair claim, so there is nothing for the dispatcher to read, and
  reading a counter the mirror does not hold would be a second notion of the guard.
* **The waiter is never popped and then refused.** A pop commits: a waiter lifted out of the queue with no
  grant behind it is a caller whose future nothing can resolve, and `fail_all` at a drain cannot fail an
  entry that is no longer in the queue. So the hold is applied *inside* the selection, exactly as #400's
  quiet period and #103's probe window are.

Measured against the projection, because that is the sanctioned door: `routing/warmth` owns the rule that
*produces* a hold, and its tests are in `tests/test_warm_guard.py`.
"""
from __future__ import annotations

import asyncio
import time
import uuid

import pytest

from buncha_ai.models import ConnectMode, Server
from buncha_ai.routing.scheduler import QueueEntry, ServerScheduler, scheduler_registry
from buncha_ai.routing.startability import START_HELD

DEAD_ENGINE = "http://127.0.0.1:59999"


def _uniq(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


#: Every machine this file registers. Scheduler and mirror state are process-wide, so a test that
#: leaves a `held` claim behind would hold a later test's machine off a model it never swapped.
_BUILT: list[int] = []


@pytest.fixture(autouse=True)
def _drop_test_machines():
    """Undo the machines this file registered, newest test first.

    `drop` is the registry's own teardown and takes the mirrored residency with it
    (`SchedulerRegistry.drop` invalidates the load-state mirror), which is what #366's blind spot —
    an idle machine keeping its facts — makes necessary here rather than optional.
    """
    start = len(_BUILT)
    yield _BUILT[start:]
    for server_id in reversed(_BUILT[start:]):
        scheduler_registry.drop(server_id)
    del _BUILT[start:]


def _machine(server_id: int, *, single: bool = True) -> Server:
    """A detached `Server` row registered as a real machine (no DB row needed).

    Registered, not just built: #497's award only exists through `scheduler_registry`, which owns the one
    fleet `WaitQueue` the two machines above share. A `ServerScheduler` constructed by hand gets a queue
    of its own and cannot reproduce the case this ticket is about.
    """
    server = Server(
        id=server_id, owner_id=100, name=_uniq("award"), connect_mode=ConnectMode.tunnel,
        engine_url=DEAD_ENGINE, max_concurrent=1, single_model_mode=single,
    )
    scheduler_registry.get(server)
    _BUILT.append(server_id)
    return server


def _sched(server_id: int) -> ServerScheduler:
    sched = scheduler_registry.peek(server_id)
    assert sched is not None
    return sched


def _entry(rank: int, model: str, user_id: int = 200, *, family: str = "",
           enqueue_time: float | None = None) -> QueueEntry:
    return QueueEntry(
        rank=rank, enqueue_time=time.monotonic() if enqueue_time is None else enqueue_time,
        seq=rank, future=asyncio.get_running_loop().create_future(),
        user_id=user_id, model=model, family=family,
    )


def hold(server_id: int, model: str, left_s: float) -> None:
    """Note a #333 `held` claim on the mirror, as `warmth` writes it after a swap.

    A plain helper rather than a fixture, because the claims are cleared by the autouse drop below:
    `invalidate` is what a real machine gets when its engine is rediscovered, and it is the honest
    teardown for a test that wrote facts the mirror would otherwise keep for the whole process.
    """
    scheduler_registry.load_states.note(
        server_id, model, START_HELD, until=time.monotonic() + left_s)


# --------------------------------------------------------------------------- the read
async def test_a_held_pair_is_the_only_reason_the_read_is_not_empty():
    """The dispatcher's read, and its two boring cases.

    No claim means no work: the common path must not pay a queue scan for a machine that has not swapped.
    A claim on another machine is not this machine's fact — the guard is per (machine, model), and #397's
    mirror is held by the registry for every machine the fleet has ever routed to.
    """
    a, b = 99101, 99102
    _machine(a), _machine(b)
    assert _sched(a).guard_holds() == {}
    hold(a, "Y", 30.0)
    assert set(_sched(a).guard_holds()) == {"Y"}
    assert _sched(b).guard_holds() == {}, "a hold on A must not decline B's award"


async def test_the_read_carries_the_hold_that_is_left_and_nothing_else():
    """An expired claim stops being a fact about the machine the moment it expires."""
    a = 99103
    _machine(a)
    hold(a, "Y", -1.0)  # already over: the mirror prunes, and the dispatcher must not wait for it
    assert _sched(a).guard_holds() == {}


# --------------------------------------------------------------------------- the arrival grabs
async def test_an_arrival_does_not_walk_into_a_swap_the_machine_refuses():
    """The non-blocking grab at admission is an award too.

    `acquire_slot` tries `try_acquire` before it queues anything, so a hold that bound only the drain
    would let a freshly arrived request take the slot that a queued one was just refused — the same
    commit-without-asking, with the two callers distinguished by nothing but arrival order. #400's quiet
    period has been in this predicate since it landed; #333's hold joins it for that reason, and the
    caller is not lost: the grab declines and the caller queues, where the hold's deadline wakes it.
    """
    a = 99114
    _machine(a)
    hold(a, "Y", 30.0)
    assert not _sched(a).try_acquire("Y"), "the arrival took the swap the guard refuses"
    assert _sched(a).active == 0


async def test_a_grab_for_another_model_is_not_the_held_pairs_business():
    """The pair is the unit on the arrival path too, or a hold idles a whole machine."""
    a = 99115
    _machine(a)
    hold(a, "Y", 30.0)
    assert _sched(a).try_acquire("X")
    assert _sched(a).current_model == "X"


# --------------------------------------------------------------------------- the award declines
async def test_a_freed_slot_is_not_handed_to_a_swap_the_guard_would_decline():
    """The ticket's shape, at the instant it matters.

    One-slot single-model machine, idle, with a waiter for a model the guard is holding off. The old
    behaviour was to take the waiter and swap: that is the row #499 measured. The new one leaves the slot
    empty and the waiter queued, which is also what keeps the waiter answerable — a pop with no grant
    behind it is a caller nothing can resolve afterwards.
    """
    a = 99104
    _machine(a)
    hold(a, "Y", 30.0)          # the guard spoke first, as it does on a real swap
    waiter = _entry(3, "Y")
    _sched(a).enqueue(waiter)

    _sched(a)._dispatch_next()
    assert not waiter.future.done(), "the award committed the swap the walk would have declined"
    assert _sched(a).active == 0
    assert [e.model for e in _sched(a).wait_queue.waiting(a)] == ["Y"], (
        "the waiter was popped out of the queue and then refused, which leaves a future nothing can settle")


async def test_a_hold_binds_one_pair_and_not_the_machine():
    """The pair is the unit, as it is in the walk.

    Without this, a single ping-pong hold would idle a machine that has another model's waiter standing
    in front of it — a worse outcome than the swap, and not what #333 ever said.
    """
    a = 99105
    _machine(a)
    hold(a, "Y", 30.0)
    held_waiter = _entry(1, "Y")   # better rank, and held
    free_waiter = _entry(9, "X")   # worse rank, and startable
    _sched(a).enqueue(held_waiter)
    _sched(a).enqueue(free_waiter)

    _sched(a)._dispatch_next()
    assert not held_waiter.future.done()
    assert free_waiter.future.done() and free_waiter.future.result() is True
    assert _sched(a).active == 1 and _sched(a).current_model == "X"


async def test_the_fleet_award_asks_the_granting_machines_guard():
    """The half #497 created: the guard belongs to the machine **freeing the slot**.

    A waiter parked on B, allowed on both, for a model A is holding off and B is not. B cannot take it
    either — B is busy on another model, which is #98's gate, not #333's — so the case is clean: A's freed
    slot must stay empty, and B's must take the waiter as soon as B drains. Read the hold from the parking
    machine and both halves move the wrong way; read it fleet-wide and A stops awarding anything.
    """
    a, b = 99106, 99107
    _machine(a), _machine(b)
    hold(a, "Y", 30.0)
    assert _sched(b).try_acquire("Z"), "B is busy on Z, so #98 rather than #333 is what stops it here"
    waiter = _entry(3, "Y")
    waiter.allowed = frozenset({a, b})
    _sched(b).enqueue(waiter)          # parked on B, which is why B's queue depth counted it

    assert _sched(a).try_acquire("X")  # a request in flight on A, so the release is a real award
    _sched(a).release("X")
    assert not waiter.future.done(), "A awarded a swap its own guard refuses"
    assert waiter.granted_by == 0, "a grant that never happened must not name a machine"

    _sched(b).release("Z")             # B drains, and the same waiter is now startable somewhere
    assert waiter.future.done() and waiter.future.result() is True, (
        "B held the same waiter off a model it has no hold on: the read came from the wrong machine")
    assert waiter.granted_by == b, "the grant names the machine that freed the slot (#497)"


# --------------------------------------------------------------------------- the starvation floor
async def test_a_waiter_that_has_waited_the_hold_out_is_awarded_anyway():
    """#333's floor, carried across as the ruling required.

    The waiter parked **elsewhere** is the one this is about: it has already waited longer than the hold
    has left to run, so refusing it again buys the resident model nothing this caller has not already paid
    for. #165's rule — a guard must never become the refusal — is why the floor is part of the guard rather
    than an addition to it. B cannot serve it (busy on Z), so the only way this waiter can be answered is
    the hold on A giving way.
    """
    a, b = 99108, 99109
    _machine(a), _machine(b)
    hold(a, "Y", 20.0)                                              # 20 s of hold left…
    assert _sched(b).try_acquire("Z")
    waiter = _entry(3, "Y", enqueue_time=time.monotonic() - 40.0)    # …against 40 s of waiting
    waiter.allowed = frozenset({a, b})
    _sched(b).enqueue(waiter)

    assert _sched(a).guard_holds() == {}, "the floor did not lift the hold for this pair"
    assert _sched(a).try_acquire("X")
    _sched(a).release("X")
    assert waiter.future.done() and waiter.future.result() is True, (
        "a waiter that had waited the hold out was still held off the swap")
    assert waiter.granted_by == a


async def test_the_floor_is_the_hold_left_to_run_not_the_whole_cooldown():
    """The comparison the guard already makes, unchanged.

    `model_swap_cooldown_s` is 60 s and a waiter could spend ten minutes in the queue, so a floor against
    the whole cooldown would be a floor that never fires on one shape and fires early on another. #478
    asks whether the remaining hold or the whole cooldown is the right quantity; this reads the same
    quantity the walk reads so that the two cannot answer the same question differently, and takes
    neither side of #478.
    """
    a = 99110
    _machine(a)
    hold(a, "Y", 20.0)                                             # 20 s of hold…
    waiter = _entry(3, "Y", enqueue_time=time.monotonic() - 5.0)    # …against 5 s of waiting
    _sched(a).enqueue(waiter)
    assert set(_sched(a).guard_holds()) == {"Y"}


# --------------------------------------------------------------------------- the hold is a wait, not a refusal
async def test_an_idle_machine_holds_a_timer_for_the_hold_it_is_waiting_on():
    """#400's remedy, extended: a held machine at its drain point has no next event.

    Nothing in flight to release, nobody arriving to enqueue, and a one-slot engine will not drain
    itself. So the deadline has to wake the dispatcher, or the waiter sleeps to `queue_wait_timeout_s`
    for a hold that ended seconds ago. This is the trap #499 walks the ping-pong hold into, and it is the
    same trap #400 found, so it gets the same one handle.
    """
    a = 99111
    _machine(a)
    hold(a, "Y", 0.4)
    waiter = _entry(3, "Y")
    _sched(a).enqueue(waiter)
    try:
        _sched(a)._dispatch_next()
        assert not waiter.future.done()
        assert _sched(a)._wake is not None, (
            "the machine went idle on a deadline with no timer for it: the guard has become the refusal")
        assert not _sched(a)._wake.cancelled(), "a replaced handle that was already cancelled waits nothing"
    finally:
        _sched(a).cancel_wake()


@pytest.mark.slow
async def test_the_waiter_is_granted_when_the_hold_runs_out_without_anything_else_happening():
    """End to end at the scheduler: wait, expire, dispatch. Nothing else touches the machine.

    Waits on a real clock, hence `slow` — the quick-set equivalent above asserts the timer is armed and
    sized, which is the mechanism; this one asserts the timer does the job.
    """
    a = 99112
    _machine(a)
    hold(a, "Y", 0.3)
    waiter = _entry(3, "Y")
    _sched(a).enqueue(waiter)
    try:
        _sched(a)._dispatch_next()
        assert not waiter.future.done()
        # The hold is 0.3 s; 3 s of patience says "the timer never fired", not "the machine was slow".
        try:
            won = await asyncio.wait_for(waiter.future, timeout=3.0)
        except TimeoutError:
            pytest.fail("the hold ran out and nothing dispatched: the armed wake did not do its job")
        assert won is True
    finally:
        _sched(a).cancel_wake()


async def test_the_read_still_ignores_the_rate_cap_because_the_projection_has_no_claim_for_it():
    """The boundary #499 leaves open, pinned so the next person finds it rather than rediscovers it.

    #333 has two axes. The ping-pong hold is a per-pair state the mirror keeps; the rate cap is a count of
    swaps in a window with no pair attached, so the projection carries nothing for a dispatcher to read,
    and a rate that bound an award would need a claim warmth never writes. The walk still applies both
    axes; the award applies the one that exists as a fact.
    """
    a = 99113
    _machine(a)
    sched = _sched(a)
    hold(a, "Y", 30.0)
    assert set(sched.guard_holds()) == {"Y"}
    assert sched.guard_holds()["Y"] <= 30.0, "the read carries seconds, not the whole cooldown"
