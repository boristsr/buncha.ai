"""**SPEC-Q1** and **SPEC-R1** — the shape of the queue, and when it says no.

These are design tests (#467). They do not describe what the router does today; they describe what
the maintainer ruled, and they stay red (here: expected-failure) until the router does it. The
distinction matters because the rest of `tests/` mostly photographs current behaviour, so a green
run of that suite is not evidence the system is right.

Ruled on 2026-11-25 (#386 comment 14113):

* **SPEC-Q1** — "*one global queue feeding machines as slots free up*". #393 ruled and built one half:
  the waiters live in **one** queue for the whole fleet (`WaitQueue`). #497 built the feeding, so the
  award searches that queue for any waiter whose allowed-machine rule covers the machine whose slot
  freed (`ServerScheduler._may_award`). What is asserted here is therefore shipped behaviour, with the
  three controls that keep it honest: an excluded machine never takes the slot, a waiter with no rule
  stays where it parked (#66), and the depth and the slot go back to the right machines.
* **SPEC-R1** — "*`queue_global_depth` 256 is the right knob; the per-machine cap doesn't make sense
  in the context of 1)*". So a refusal should mean the **fleet** ran out of admitted waiting room,
  not that one machine's share of it did.

Both are measured at the scheduler rather than over HTTP: award order and the refusal decision live
in `routing/scheduler.py`, and adding a client, a worker and a socket would blur exactly the thing
being asserted. The machinery is the real one — `scheduler_registry`, `WaitQueue`, `acquire_slot` —
so a green run here is a statement about the shipped dispatcher. See `tests/sim_fleet.py`.
"""
from __future__ import annotations

import asyncio
import uuid

import pytest

from buncha_ai.routing.scheduler import scheduler_registry
from sim_fleet import (
    Waiter,
    admin_id,
    bare_server,
    drop_waiters,
    park_waiter,
    patched_settings,
    wait_scheduler,
)

pytestmark = pytest.mark.slow


def _uid() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture(autouse=True)
def _drop_test_machines():
    """Every machine this file built is retired, so a later test's server id starts clean."""
    built: list[int] = []
    yield built
    for server_id in built:
        scheduler_registry.drop(server_id)


# --------------------------------------------------------------------------- SPEC-Q1
async def test_a_slot_freed_on_any_machine_is_awarded_to_the_waiter_the_fleet_queue_prefers():
    """A waiter parked behind a busy machine is eligible for another machine's freed slot.

    The design in one sentence: there is one line, so standing at the front of it means standing at
    the front of it — not waiting for the particular machine you happened to walk up to. Both waiters
    name both machines as allowed, which is exactly what §4 eligibility hands `acquire_slot` for a
    request with two candidates; the slot that frees on the idle machine must go to the better-ranked
    one no matter which box it stood behind. #494 built the order this asserts on, #497 the feeding.
    """
    uid = _uid()
    admin = await admin_id()
    busy = await bare_server(admin, f"specq1-busy-{uid}", max_concurrent=1)
    idle = await bare_server(admin, f"specq1-idle-{uid}", max_concurrent=1)
    sched_busy = scheduler_registry.get(busy)
    sched_idle = scheduler_registry.get(idle)
    # #393's half of the ruling, asserted before the half that was missing: if the queue were no
    # longer one, this file's premise would be stale and the test would be lying about something else.
    assert sched_busy.wait_queue is sched_idle.wait_queue, "#393's single queue is gone"

    assert sched_busy.try_acquire("m"), "first grab of a free slot must succeed"
    assert sched_idle.try_acquire("m"), "first grab of a free slot must succeed"
    both = frozenset({busy.id, idle.id})
    front = await park_waiter(busy, user_id=admin, rank=2, model="m", allowed=both, tag="front")
    behind = await park_waiter(idle, user_id=admin, rank=7, model="m", allowed=both, tag="behind")
    await wait_scheduler(busy.id, lambda s: s.queued == 1, message="front waiter parked")
    await wait_scheduler(idle.id, lambda s: s.queued == 1, message="behind waiter parked")

    sched_idle.release("m")  # an engine frees elsewhere in the fleet
    try:
        assert await front.result(timeout=1.0) == "granted", (
            "SPEC-Q1: the slot freed on the idle machine was not offered to the waiter standing at the "
            "front of the fleet's queue — the selection is still confined to the machine it parked on")
        assert not behind.outcome_settled(), (
            "the award ignored the fleet order: the waiter standing on the machine that freed the slot "
            "should lose to the better-ranked one that is merely allowed here")
        assert sched_idle.active == 1, "the granted waiter runs on the machine that freed the slot"
        await front.release()
        assert await behind.result(timeout=1.0) == "granted", (
            "the machine's own waiter must still be served by its next free slot")
    finally:
        await drop_waiters(front, behind)


async def test_a_machine_the_waiters_rule_excludes_is_never_awarded_its_slot():
    """`allowed` is a bound, not a hint: an excluded machine leaves the waiter where it is.

    Without this control the fleet award would be "any slot anywhere", which eligibility has actually
    ruled out for the request — a `previous_response_id` turn or a `<server>/` prefix resolves to one
    machine (§6.8) and must not be served by a second box that never mounted its chain.
    """
    uid = _uid()
    admin = await admin_id()
    busy = await bare_server(admin, f"specq1-excl-busy-{uid}", max_concurrent=1)
    idle = await bare_server(admin, f"specq1-excl-idle-{uid}", max_concurrent=1)
    sched_busy = scheduler_registry.get(busy)
    sched_idle = scheduler_registry.get(idle)

    assert sched_busy.try_acquire("m")
    assert sched_idle.try_acquire("m")
    waiter = await park_waiter(busy, user_id=admin, rank=2, model="m",
                               allowed=frozenset({busy.id}), tag="busy-only")
    await wait_scheduler(busy.id, lambda s: s.queued == 1, message="waiter parked")

    sched_idle.release("m")
    try:
        await asyncio.sleep(0.05)  # a dispatch would have run by now
        assert not waiter.outcome_settled(), (
            "a machine outside the waiter's allowed set took its slot: SPEC-Q1's award is gated on "
            "eligibility, not on availability")
        assert sched_idle.active == 0, "the excluded machine must not have occupied its freed slot"
        assert sched_busy.queued == 1, "the waiter is still waiting where it parked"
    finally:
        await drop_waiters(waiter)


async def test_a_waiter_that_recorded_no_allowed_rule_stays_on_the_machine_it_parked():
    """#66: an unknown rule is neither an exclusion nor a guess, so the local binding stands.

    `realtime.py` and every hand-built waiter pass no allowed set. Treating that as "eligible
    everywhere" would put machines in the award that eligibility never spoke about, which is the same
    reason the shared-backlog shadow skips these waiters rather than counting them (#315).
    """
    uid = _uid()
    admin = await admin_id()
    busy = await bare_server(admin, f"specq1-norule-busy-{uid}", max_concurrent=1)
    idle = await bare_server(admin, f"specq1-norule-idle-{uid}", max_concurrent=1)
    sched_busy = scheduler_registry.get(busy)
    sched_idle = scheduler_registry.get(idle)

    assert sched_busy.try_acquire("m")
    assert sched_idle.try_acquire("m")
    waiter = await park_waiter(busy, user_id=admin, rank=2, model="m", tag="no-rule")
    await wait_scheduler(busy.id, lambda s: s.queued == 1, message="waiter parked")

    sched_idle.release("m")
    try:
        await asyncio.sleep(0.05)
        assert not waiter.outcome_settled(), (
            "an empty allowed set was read as 'eligible everywhere' rather than 'no rule recorded'")
        assert sched_idle.active == 0
        assert sched_busy.queued == 1
    finally:
        await drop_waiters(waiter)


async def test_a_fleet_award_frees_the_depth_of_the_parking_machine_and_returns_its_slot():
    """The bookkeeping a cross-machine award must get right: whose queue it emptied, whose slot it holds.

    Two separate accounts, both wrong if the code assumes the admitting machine: `queued` is what
    `queue_full()` and #362's `Retry-After` read, so it follows the waiter's parking machine; the slot is
    the granting machine's capacity, so `release()` goes back there or that machine's slot stays spent
    forever and its own waiters are never dispatched.
    """
    uid = _uid()
    admin = await admin_id()
    busy = await bare_server(admin, f"specq1-acct-busy-{uid}", max_concurrent=1)
    idle = await bare_server(admin, f"specq1-acct-idle-{uid}", max_concurrent=1)
    sched_busy = scheduler_registry.get(busy)
    sched_idle = scheduler_registry.get(idle)

    assert sched_busy.try_acquire("m")
    assert sched_idle.try_acquire("m")
    waiter = await park_waiter(busy, user_id=admin, rank=2, model="m",
                               allowed=frozenset({busy.id, idle.id}), tag="parked-at-busy")
    await wait_scheduler(busy.id, lambda s: s.queued == 1, message="waiter parked")

    sched_idle.release("m")
    try:
        await waiter.hold_slot()
        assert sched_busy.queued == 0, (
            "machine A still counts a waiter machine B served, so its queue_full() refuses at a depth "
            "nobody occupies")
        assert scheduler_registry.global_queued() == 0
        assert sched_idle.active == 1, "the grant occupies the machine that freed the slot"
        assert sched_busy.active == 1, "and not the machine the caller walked up to"
        await waiter.release()
        assert sched_idle.active == 0, "the slot went back to the machine that granted it"
        assert sched_busy.active == 1, "the busy machine's own in-flight request is untouched"
    finally:
        await drop_waiters(waiter)


# --------------------------------------------------------------------------- SPEC-R1
async def test_a_caller_is_turned_away_only_when_the_fleet_bound_is_reached():
    """One saturated machine must not refuse at its own share of a fleet-wide waiting room.

    Ruled 2026-11-25 (#386 comment 14113, ruling 6) and built 2026-11-27 (#393 comment 14939): the
    per-machine cap `queue_per_server_factor × max_concurrent` is retired, so this test drives past
    where that cap used to answer (10 on a one-slot machine) and asserts the waiters are *admitted*,
    then drives to `queue_global_depth` and asserts the refusal arrives there instead. Both halves are
    needed: admitting past the old cap without refusing anywhere would only show a missing gate, not
    the bound the ruling names.

    The waiters here are keyless, so #342's per-key bound does not answer them: that bound is about one
    credential occupying the line, and this test is about one machine.
    """
    uid = _uid()
    admin = await admin_id()
    server = await bare_server(admin, f"specr1-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(server)
    # Deeper than the retired cap ever allowed on this machine (it was 10 x 1), and shallower than the
    # fleet's 256, so the only thing that could refuse these is a per-machine gate.
    past_old_cap = 12

    assert sched.try_acquire("m")
    parked = []
    try:
        for i in range(past_old_cap):
            parked.append(await park_waiter(server, user_id=admin, rank=5, model="m", tag=f"w{i}"))
        await wait_scheduler(server.id, lambda s: s.queued == past_old_cap,
                             message="queue filled past the retired per-machine cap")
        assert not [w for w in parked if w.outcome.done()], (
            "SPEC-R1: a waiter was refused before reaching the fleet bound — a per-machine gate is "
            "still answering")

        # The fleet bound answers, and answers with the refusal class the queue already used.
        fleet_depth = scheduler_registry.global_queued()
        with patched_settings(queue_global_depth=fleet_depth):
            refused = await park_waiter(server, user_id=admin, rank=5, model="m", tag="over-bound")
            parked.append(refused)
            got = await asyncio.wait_for(refused.outcome, timeout=2.0)
            assert got == (503, "queue_full"), (
                f"SPEC-R1: at the fleet bound ({fleet_depth} waiting against "
                f"`queue_global_depth`={fleet_depth}) the arrival got {got!r}")
    finally:
        await drop_waiters(*parked)


# --------------------------------------------------------------------------- SPEC-Q3
async def test_a_timed_out_waiter_is_not_awarded_by_a_slot_that_frees_afterwards():
    """SPEC-Q3: a queue timeout is terminal, and #497 made that a fact about every machine.

    §6 ruled the timeout terminal because the caller had already paid `queue_wait_timeout_s` and a
    second queue elsewhere would double a wait the client may no longer have. That reasoning was about
    the walk. Since #497 there is a second way to break the ruling, and it lives in the queue: a timed
    out waiter is deleted **lazily** — `cancel_waiter` drops it from the depth accounting and marks it,
    but the entry stays in the shared `WaitQueue` until a selection scans past it. So the fleet award,
    which now reads that queue looking for any waiter whose allowed-set covers the machine whose slot
    just freed, is in a position to hand its slot to a caller who has already been refused.

    The shape is deliberately the worst one for the queue: the dead waiter is ranked **above** the live
    one, is allowed on the machine whose slot frees, and stays in the line after its own refusal. A
    selection that ignored the cancelled mark would pick the dead waiter first — and the assertion that
    catches it is not about the dead caller, who is already answered either way, but about the live one
    behind it, whose award the ghost would have eaten.
    """
    uid = _uid()
    admin = await admin_id()
    parked_on = await bare_server(admin, f"specq3-parked-{uid}", max_concurrent=1)
    frees = await bare_server(admin, f"specq3-frees-{uid}", max_concurrent=1)
    sched_parked = scheduler_registry.get(parked_on)
    sched_frees = scheduler_registry.get(frees)

    assert sched_parked.try_acquire("m")
    assert sched_frees.try_acquire("m")
    both = frozenset({parked_on.id, frees.id})
    dead: Waiter | None = None
    live: Waiter | None = None
    try:
        with patched_settings(queue_wait_timeout_s=0.2):
            dead = await park_waiter(parked_on, user_id=admin, rank=2, model="m",
                                     allowed=both, tag="timed-out")
            assert await dead.result(timeout=2.0) == (504, "queue_timeout"), (
                "SPEC-Q3: the wait did not end in the terminal refusal the ruling names, so the "
                "starvation question below cannot be answered")

        # The ghost is still here — `cancel_waiter` deletes lazily — and it outranks the arrival below.
        assert any(e.cancelled for e in sched_parked.wait_queue.all_entries()), (
            "the probe's premise is gone: if timed-out entries are now removed eagerly, this test is "
            "guarding a deletion that no longer needs guarding and should be rewritten or retired")
        live = await park_waiter(parked_on, user_id=admin, rank=8, model="m",
                                 allowed=both, tag="behind-a-ghost")

        sched_frees.release("m")  # a slot frees on a machine both waiters are allowed on
        assert await live.result(timeout=2.0) == "granted", (
            "SPEC-Q3: a live waiter was starved by a caller who had already been refused "
            "`queue_timeout`. The refusal leaves its entry in the shared queue until a selection scans "
            "past it, so every machine's award has to skip it — otherwise the ghost, which ranks "
            "higher, spends the award and nobody is served by it.")
        assert not dead.granted(), (
            "SPEC-Q3: a waiter refused `queue_timeout` was granted a slot afterwards. The ruling is "
            "terminal: that caller has been answered and must not be dispatched by a later free slot.")
    finally:
        await drop_waiters(*(w for w in (dead, live) if w is not None))


async def test_a_refused_waiter_stops_counting_against_the_line_it_left():
    """SPEC-Q3's other half: the terminal refusal must take its place out of the depth too.

    `queue_full` is answered from the fleet's waiting depth (SPEC-R1), and #362's `Retry-After` is
    derived from it, so a caller who has been refused and left the queue still counted is a phantom in
    the number every later caller is turned away by. `cancel_waiter` decrements the machine's `queued`;
    this asserts the fleet figure the admission path actually reads follows it, so the two bounds cannot
    disagree about who is still standing in the line.
    """
    uid = _uid()
    admin = await admin_id()
    server = await bare_server(admin, f"specq3-depth-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(server)

    assert sched.try_acquire("m")
    assert scheduler_registry.global_queued() == 0
    try:
        with patched_settings(queue_wait_timeout_s=0.2):
            dead = await park_waiter(server, user_id=admin, rank=5, model="m", tag="timed-out")
            assert await dead.result(timeout=2.0) == (504, "queue_timeout")
            assert sched.queued == 0, "the refusal left the machine's own depth counting it"
        assert scheduler_registry.global_queued() == 0, (
            "SPEC-Q3: a refused caller still counts in `global_queued()`, which is the figure "
            "`queue_full` is answered from and the figure #362's `Retry-After` drains against — a "
            "phantom wait here turns later callers away at a bound nobody occupies.")
    finally:
        await drop_waiters(dead)


# --------------------------------------------------------------------------- SPEC-Q5
async def test_one_ceiling_over_a_request_s_life_leaves_the_queue_its_own_answer():
    """**SPEC-Q5** — one ceiling bounds the sum of a request's wait, and each clock still names itself.

    Ruled on 2026-12-13 (#616 comment 23139, option A). The queue's window and the wait for an engine's
    answer never met each other, so a request's total was the **sum** of every window it paid:
    `queue_wait_timeout_s` (600 s since #409), then `tunnel_head_timeout_s` (300 s since #432), then
    #104's pause, then another head wait — about twenty minutes held on one caller's behalf with nothing
    in the build bounding the sum. One ceiling (`request_timeout_s`, 3600 s) now covers it, and the
    ruling asks three things of the queue half specifically, which is what this rig measures:

    * the ceiling is `min(queue_wait_timeout_s, what is left)`, so a patience **looser** than the
      queue's limit changes nothing — and the caller who waits the queue out is still owed
      `queue_timeout`, because the **queue** is what stopped it;
    * when the caller's own patience stops the wait the answer is `request_timeout`, since that is the
      clock that spoke. It is not `upstream_timeout`, which would blame an engine that was never
      dialled, and it carries no `Retry-After` — a retry rejoins the line at the back and pays that
      wait fresh (#642's rule for a hint that is not the clock holding you);
    * a caller with no patience left never joins the line. This is the ordering #513 forces: at the
      fleet bound a strictly higher-ranked arrival **takes the weakest waiter's place**, so an arrival
      refused a moment later would take a seat and vacate it, and the waiter it displaced paid a push
      for nobody.

    Measured at the scheduler for the same reason SPEC-Q1's award order is: the decision lives in
    `acquire_slot`, and a client in front of it would blur which clock is being asserted. The waits are
    real and scaled to tenths of a second, which is enough to separate 0.3 s from 10 s. The request-level
    half of the ruling — the sum across a wait **and** an attempt, and the boundary past an engine's
    response head — is `tests/test_request_patience.py`, which boots stub engines for exactly that.
    """
    uid = _uid()
    admin = await admin_id()
    server = await bare_server(admin, f"specq5-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(server)
    assert sched.try_acquire("m"), "the only slot must be taken before an arrival has to queue"
    victims: list[Waiter] = []
    try:
        # 1. Looser than the queue's window: the queue answers, with its own code.
        with patched_settings(queue_wait_timeout_s=0.3, request_timeout_s=30.0):
            loose = await park_waiter(server, user_id=admin, rank=5, model="m", tag="looser",
                                      patience=30.0)
            victims.append(loose)
            assert await loose.result(timeout=3.0) == (504, "queue_timeout"), (
                "SPEC-Q5: the ceiling is a minimum, so a patience of 30 s against a queue window of "
                "0.3 s must leave the queue in charge — and its refusal is `queue_timeout` with #805's "
                "drain estimate, because that caller is behind a line a retry would rejoin.")

        # 2. Tighter than the queue's window: the caller's own clock ends the wait.
        with patched_settings(queue_wait_timeout_s=10.0, request_timeout_s=0.3):
            tight = await park_waiter(server, user_id=admin, rank=5, model="m", tag="tighter",
                                      patience=0.3)
            victims.append(tight)
            assert await tight.result(timeout=3.0) == (504, "request_timeout"), (
                "SPEC-Q5: a caller whose patience expires inside the queue's window is refused by the "
                "queue with `queue_timeout`, which tells it a line it never waited for ran out. The "
                "router ended this wait, so the code has to say so.")

        # 3. Spent before arriving: refused without taking, or pushing, a place.
        with patched_settings(queue_wait_timeout_s=10.0, queue_global_depth=1,
                              queue_displacement_enabled=True):
            standing = await park_waiter(server, user_id=admin, rank=8, model="m", tag="standing")
            victims.append(standing)
            assert sched.queued == 1
            spent = await park_waiter(server, user_id=admin, rank=1, model="m", tag="spent",
                                      patience=0.0)
            victims.append(spent)
            assert await spent.result(timeout=3.0) == (504, "request_timeout"), (
                "SPEC-Q5: an arrival with no patience left was let past the fleet bound")
            victim = next(e for e in sched.wait_queue.waiting() if e.rank == 8)
            assert victim.displaced_times == 0, (
                "SPEC-Q5 with SPEC-F4: the arrival outranked the standing waiter, so admission took "
                "its place — and then refused the arrival for having no patience, leaving the waiter it "
                "pushed to have paid a displacement for nobody. Refuse an empty-handed caller first.")
            assert sched.queued == 1, (
                f"the refused caller left its own place counted in the depth ({sched.queued})")
    finally:
        await drop_waiters(*victims)
