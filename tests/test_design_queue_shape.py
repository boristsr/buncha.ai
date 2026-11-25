"""**SPEC-Q1** and **SPEC-R1** — the shape of the queue, and when it says no.

These are design tests (#467). They do not describe what the router does today; they describe what
the maintainer ruled, and they stay red (here: expected-failure) until the router does it. The
distinction matters because the rest of `tests/` mostly photographs current behaviour, so a green
run of that suite is not evidence the system is right.

Ruled on 2026-11-25 (#386 comment 14113):

* **SPEC-Q1** — "*one global queue feeding machines as slots free up*". #393 already ruled the other
  half and built it: the waiters live in **one** queue for the whole fleet (`WaitQueue`, and
  `docs/routing.md:198` — "One queue for the fleet; the selection is per-machine"). What is missing
  is the feeding: which machine a parked waiter is a candidate for.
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

from llm_router.config import get_settings
from llm_router.routing.scheduler import scheduler_registry
from sim_fleet import admin_id, bare_server, drop_waiters, park_waiter, patched_settings, wait_scheduler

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
@pytest.mark.xfail(strict=False, reason=(
    "SPEC-Q1 (#386 comment 14113, ruling 1): one queue should feed the machines as their slots free "
    "up. The queue is already fleet-wide (#393) but the award is not: `ServerScheduler._pop_next` "
    "selects with `where=_is_here`, so a freed slot only ever sees waiters parked on its own machine, "
    "and `fleet_wide_queue_enabled` — the switch the ruling would be read as turning on — changes the "
    "comparing key only, not the candidate set. Measured: the waiter stayed parked while a second "
    "machine's slot sat empty."))
async def test_a_slot_freed_on_any_machine_is_awarded_to_the_waiter_the_fleet_queue_prefers():
    """A waiter parked behind a busy machine is eligible for another machine's freed slot.

    The design in one sentence: there is one line, so standing at the front of it means standing at
    the front of it — not waiting for the particular machine you happened to walk up to.
    """
    uid = _uid()
    admin = await admin_id()
    busy = await bare_server(admin, f"specq1-busy-{uid}", max_concurrent=1)
    idle = await bare_server(admin, f"specq1-idle-{uid}", max_concurrent=1)
    sched_busy = scheduler_registry.get(busy)
    sched_idle = scheduler_registry.get(idle)
    # #393's half of the ruling, asserted before the half that is missing: if the queue were no
    # longer one, this file's premise would be stale and the test would be lying about something else.
    assert sched_busy.wait_queue is sched_idle.wait_queue, "#393's single queue is gone"

    with patched_settings(fleet_wide_queue_enabled=True):  # the ruled award order, switched on
        assert sched_busy.try_acquire("m"), "first grab of a free slot must succeed"
        assert sched_idle.try_acquire("m"), "first grab of a free slot must succeed"
        waiter = await park_waiter(busy, user_id=admin, rank=2, model="m", tag="front-of-line")
        await wait_scheduler(busy.id, lambda s: s.queued == 1, message="waiter parked")

        sched_idle.release("m")  # an engine frees elsewhere in the fleet
        try:
            got = await asyncio.wait_for(asyncio.shield(waiter.outcome), timeout=1.0)
            assert got == "granted", f"expected a grant, got the refusal {got!r}"
        finally:
            await drop_waiters(waiter)


# --------------------------------------------------------------------------- SPEC-R1
@pytest.mark.xfail(strict=False, reason=(
    "SPEC-R1 (#386 comment 14113, ruling 6): refusal should be the fleet bound — `queue_global_depth` "
    "256 — while `queue_per_server_factor × max_concurrent` is ruled not to make sense once one queue "
    "feeds the machines. Today `acquire_slot` refuses on whichever cap is hit first, so a single "
    "one-slot machine turns callers away at 10 waiting while the fleet bound still has 246 slots of "
    "room. Measured per-machine factor and global depth are both in the failure text."))
async def test_a_caller_is_turned_away_only_when_the_fleet_bound_is_reached():
    """One saturated machine must not refuse at its own share of a fleet-wide waiting room."""
    uid = _uid()
    admin = await admin_id()
    server = await bare_server(admin, f"specr1-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(server)
    settings = get_settings()
    per_machine = settings.queue_per_server_factor * server.max_concurrent

    assert sched.try_acquire("m")
    parked = []
    for i in range(per_machine):  # fill the machine's own share, exactly to today's cap
        parked.append(await park_waiter(server, user_id=admin, rank=5, model="m", tag=f"w{i}"))
    await wait_scheduler(server.id, lambda s: s.queued == per_machine, message="queue filled to the cap")

    # The one arrival that answers the question: the fleet is nowhere near its bound.
    extra = await park_waiter(server, user_id=admin, rank=5, model="m", tag="one-too-many")
    try:
        got = await asyncio.wait_for(asyncio.shield(extra.outcome), timeout=1.0)
        global_depth = scheduler_registry.global_queued()
        assert got == "granted", (
            f"SPEC-R1: refused at {global_depth} waiting fleet-wide against `queue_global_depth`="
            f"{settings.queue_global_depth}; the per-machine cap `queue_per_server_factor"
            f"({settings.queue_per_server_factor}) × max_concurrent({server.max_concurrent})`="
            f"{per_machine} is what answered. Design: only the fleet bound refuses."
        )
    finally:
        await drop_waiters(extra, *parked)
