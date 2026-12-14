"""#406: a machine that stops answering must not keep the waiters it can never serve.

`fail_server` is the terminal answer for a machine that has gone away, and it has exactly two callers,
both in the tunnel path. A **direct** engine — which is every real engine on this fleet — that dies,
stops answering, or is marked `degraded` by the health loop used to leave its parked waiters in the
queue: each paid the whole `queue_wait_timeout_s` (600 s since #409) and got `504 queue_timeout`, while
machines that could have answered sat idle. A **disable** reached the same dead end and was given the
same release in #406's ruling — `tests/test_disable_cut.py` pins that half — and this file pins the
health half, `SchedulerRegistry.release_unreachable`.

Since #497 a parked waiter is not bound to the machine it parked on — `ServerScheduler._may_award` lets a
freed slot on **any** machine in the waiter's `allowed` set hand it out — so the honest fix is not
"fail them all" either. It is the distinction the queue can already make:

* a waiter whose `allowed` set names another live scheduler may still be awarded, and #386's ruling is
  that it waits until an award or its own patience ends it;
* a waiter whose only allowed machine is the one that just died has nowhere to go. Waiting is not a
  chance of being served there any more. Ending that wait cannot change who is served ahead of whom.

These tests pin `SchedulerRegistry.release_unreachable`, which decides exactly that. The counts it returns
are part of the contract: a live read cannot tell "the fix ran and released 7 waiters" from "the fix ran
and there was nobody stranded" without them.
"""
import asyncio
import functools
import time

from buncha_ai.routing.scheduler import QueueEntry, SchedulerRegistry, ServerScheduler

_seq = 0


def _in_loop(fn):
    """Run an async case on its own loop.

    A `QueueEntry` carries a future, and a future wants a loop: `asyncio.get_event_loop()` no longer hands
    one out on a thread with no running loop, so each case gets `asyncio.run`, which is what the rest of
    the suite's in-memory rigs do.
    """
    @functools.wraps(fn)
    def _wrapped():
        return asyncio.run(fn())
    return _wrapped


def _registry(*server_ids: int) -> SchedulerRegistry:
    """A registry with one live scheduler per id, wired to the fleet queue it owns.

    The schedulers are installed directly rather than through `get(Server)`: this is the queue's
    behaviour, not the model layer's, and a `Server` row would need a database to exist for.
    """
    reg = SchedulerRegistry()
    for sid in server_ids:
        reg._by_server[sid] = ServerScheduler(sid, owner_id=1, max_concurrent=1,
                                              wait_queue=reg.wait_queue)
    return reg


def _park(reg: SchedulerRegistry, server_id: int, *, allowed: frozenset[int],
          rank: int = 5) -> QueueEntry:
    """One waiter admitted against `server_id`, with the eligibility rule the request carried."""
    global _seq
    _seq += 1
    entry = QueueEntry(rank=rank, enqueue_time=time.monotonic(), seq=_seq,
                       future=asyncio.get_running_loop().create_future(), model="m-a",
                       allowed=allowed, server_id=server_id)
    reg.wait_queue.put(entry)
    sched = reg._by_server.get(server_id)
    if sched is not None:
        sched.queued += 1  # what `ServerScheduler.enqueue` does for the machine's own depth
    return entry


@_in_loop
async def test_a_waiter_with_no_other_live_machine_ends_now_instead_of_at_the_ceiling():
    """The case that costs a caller ten minutes: its only allowed machine is the one that died."""
    reg = _registry(1)
    entry = _park(reg, 1, allowed=frozenset({1}))
    reg._by_server[1].queued = 4  # three others, whatever they were allowed to use

    failed, kept = reg.release_unreachable(1, ConnectionError("server went degraded"))

    assert (failed, kept) == (1, 0)
    assert entry.cancelled is True
    assert entry.future.done() and entry.future.exception() is not None
    assert reg.wait_queue.waiting() == [], "a failed waiter must leave the queue, not sit in it"
    assert reg._by_server[1].queued == 3, (
        "the depth the failed waiter occupied has to go with it, or the machine keeps turning "
        "callers away from a line nothing is waiting in"
    )


@_in_loop
async def test_a_waiter_another_live_machine_may_still_serve_keeps_waiting():
    """#497's award still works, so this waiter's wait is not the router's to end.

    The dead machine is where it parked, but eligibility named a second machine that is still live, and
    #386's ruling is that a waiter waits until an award or its own patience ends it. Failing it here would
    be the router choosing to lose a request it could still serve.
    """
    reg = _registry(1, 2)
    entry = _park(reg, 1, allowed=frozenset({1, 2}))

    failed, kept = reg.release_unreachable(1, ConnectionError("server went degraded"))

    assert (failed, kept) == (0, 1)
    assert not entry.future.done(), "the survivor's award must still be able to reach this waiter"
    assert entry in reg.wait_queue.waiting()


@_in_loop
async def test_a_machine_marked_closed_is_not_counted_as_a_way_out():
    """`allowed` names machines eligibility approved, not machines that are still answering.

    A closed scheduler cannot dispatch anything, so counting it as the rescue would strand the waiter for
    the full ceiling with a number in the log saying somebody could have served it.
    """
    reg = _registry(1, 3)
    reg._by_server[3].closed = True
    entry = _park(reg, 1, allowed=frozenset({1, 3}))

    failed, kept = reg.release_unreachable(1, ConnectionError("server went degraded"))

    assert (failed, kept) == (1, 0)
    assert entry.future.done()


@_in_loop
async def test_a_waiter_that_recorded_no_allowed_rule_is_not_promised_a_rescue():
    """#66: an unknown rule is neither an exclusion nor a guess.

    `allowed` empty means eligibility never spoke about this request (a hand-built or pre-#315 caller), so
    inventing a survivor for it would put a machine in play that the rule may have ruled out. The terminal
    answer is the same one the tunnel path gives, which is the point: without a rule, the machine it parked
    on was its only known home.
    """
    reg = _registry(1, 2)
    entry = _park(reg, 1, allowed=frozenset())

    failed, kept = reg.release_unreachable(1, ConnectionError("tunnel closed"))

    assert (failed, kept) == (1, 0)
    assert entry.future.done()


@_in_loop
async def test_only_the_dead_machine_s_waiters_are_touched():
    """A release for machine 1 is not a fleet-wide fail, whatever else the queue holds."""
    reg = _registry(1, 2)
    doomed = _park(reg, 1, allowed=frozenset({1}))
    someone_else = _park(reg, 2, allowed=frozenset({2}))

    failed, kept = reg.release_unreachable(1, ConnectionError("server went degraded"))

    assert (failed, kept) == (1, 0)
    assert doomed.future.done()
    assert not someone_else.future.done()
    assert someone_else in reg.wait_queue.waiting()


@_in_loop
async def test_a_waiter_whose_future_is_already_resolved_is_left_alone():
    """A granted waiter has stopped waiting; `waiting()` never offers it up.

    The grant path may be part-way through handing it a slot on another machine. Touching its future here
    would be the router losing a race it had already won.
    """
    reg = _registry(1)
    entry = _park(reg, 1, allowed=frozenset({1}))
    entry.future.set_result(True)

    failed, kept = reg.release_unreachable(1, ConnectionError("server went degraded"))

    assert (failed, kept) == (0, 0)
    assert entry.future.result() is True
