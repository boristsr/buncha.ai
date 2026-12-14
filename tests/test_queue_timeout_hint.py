"""#805: the wait that ran out tells the caller how long the line is.

#730's measurement is the reason. One caller retried six times over 29 minutes; every attempt waited
**exactly 300.0 s** — the caller's own patience, not the router's 600 s ceiling from #409 — and hung up
with nothing started, while each retry re-joined the fleet line at the back (SPEC-Q1's single order). What
that caller was never given, in any of the six, was a number. A `503 queue_full` has carried #362's drain
estimate since #362; the refusal that ends the *longest* wait a caller can pay — `504 queue_timeout` —
carried nothing, so the only policy available to a polite client was to retry at once and pay it again.

The ruling of 2026-12-14 (option C) chooses visibility over queue-jumping: nobody is moved in the line,
and the refusal that ends a wait now carries the same projection a depth refusal publishes — the waiters
still ahead, times this machine's measured mean served time, clamped to the queue's own patience — and
carries **nothing** when nothing was measured to project from, which is #642's rule for a hint whose clock
is not the one holding you.

Three things the ruling depends on and a rig can get wrong:

* the number comes from `queue_full_hint` read on the **fleet** line (`global_queued()`) after the
  timed-out caller has left it — the depth a retry would rejoin behind, not the depth that was here when
  it arrived. SPEC-R1's lesson, one level up: reading the box you stood on answers the floor while the
  waiters are elsewhere;
* absence rather than #362's 1-second floor when the machine has no served-time sample, or when this
  caller was the whole line — `Retry-After: 1` at the end of a five-minute wait is the invitation #338
  accepted;
* the header reaches both doors and the realtime turn, and `499 client_cancelled` — the refusal for a
  caller that is gone — still says nothing.

The waits here are real. #805 is about a timer, and a rig that fakes the timeout tests the fake; and
`queue_wait_timeout_s` is both the wait and the hint's ceiling, so a case that wants a number above the
floor has to pay past two seconds. That is why the file is in the long set.
"""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import math
import time

import pytest

import test_refusal_log as rl
from buncha_ai.models import ConnectMode, Server
from buncha_ai.proxy.errors import OpenAIAPIError
from buncha_ai.proxy.realtime import _send_error
from buncha_ai.routing.metrics import metrics_registry
from buncha_ai.routing.scheduler import QueueEntry, acquire_slot, queue_full_hint, scheduler_registry

# Long set (#354): each case waits out a real `queue_wait_timeout_s`, which is also the hint's ceiling,
# so the arithmetic cannot be pinned from the floor and the wait has to be paid.
pytestmark = pytest.mark.slow

_SEQ = itertools.count(9_805_000)


@contextlib.contextmanager
def _busy_server(server_id: int, *, mean_ms: float | None, slots: int = 1):
    """A scratch machine with every slot taken, plus whatever served-time memory the case wants.

    The shape #805's refusal is made of: a full machine, so an arrival queues instead of grabbing a slot,
    and a latency sample or its absence, which decides whether the router has anything to project. Ids are
    high and both registries are dropped afterwards — a leftover entry would hand its counters to another
    module's server id, and `global_queued()` counts every scheduler in the process.
    """
    server = Server(
        id=server_id, owner_id=1, name=f"to805-{server_id}", connect_mode=ConnectMode.direct,
        engine_url="http://127.0.0.1:9", max_concurrent=slots,
    )
    sched = scheduler_registry.get(server)
    sched.active = slots
    if mean_ms is not None:
        metrics_registry.get(server_id).ewma_latency_ms = mean_ms
    try:
        yield server, sched
    finally:
        scheduler_registry.drop(server.id)  # type: ignore[arg-type]
        metrics_registry.drop(server_id)


def _push(sched, *, rank: int = 50, model: str = "m", waited_s: float = 1.0) -> QueueEntry:
    """A waiter standing still on this machine, back-dated — the same idiom as #315's and #344's.

    Straight onto the fleet queue rather than through `enqueue`, which would try to dispatch it: these
    cases want waiters that simply *are* the depth the timed-out caller's hint is measured against.
    """
    entry = QueueEntry(
        rank=rank, enqueue_time=time.monotonic() - waited_s, seq=next(_SEQ),
        future=asyncio.get_running_loop().create_future(), user_id=2, model=model, family="",
        allowed=frozenset(),
    )
    entry.server_id = sched.server_id
    sched.wait_queue.put(entry)
    sched.queued += 1
    return entry


async def _timed_out(server) -> OpenAIAPIError:
    """Run one arrival to the queue's own deadline and hand back the refusal it raised."""
    with pytest.raises(OpenAIAPIError) as exc:
        await acquire_slot(server, user_id=2, rank=50, model="m")
    assert exc.value.status == 504 and exc.value.code == "queue_timeout", exc.value.code
    return exc.value


async def test_a_wait_that_ran_out_publishes_the_drain_a_retry_would_face() -> None:
    """One waiter still ahead, 1.5 s recently held per request here → `Retry-After: 2`, not silence.

    The point of the ruling in one assertion: the caller that has just paid `queue_wait_timeout_s` is the
    caller most entitled to know what is in front of it. The arithmetic is #362's, unchanged — what #805
    changes is which refusals publish it.
    """
    mean_ms = 1500.0
    with _busy_server(9801, mean_ms=mean_ms) as (server, sched), rl._settings(
        queue_wait_timeout_s=2.5,  # int(2.5) = 2, so 2 is the largest honest number this case can show
    ):
        _push(sched)
        err = await _timed_out(server)
    assert err.headers == {"retry-after": str(math.ceil(1 * mean_ms / 1000))}, err.headers


async def test_the_number_is_the_shared_projection_read_after_the_caller_left_the_line() -> None:
    """The header and `queue_full_hint` are one fact, so the two refusals cannot drift apart.

    Asserted against a fresh read of the helper *after* the refusal, which is also the proof the hint is
    taken after `cancel_waiter` — the half that matters. A retry joins at the back of the line, so the
    depth in front of it is what is left standing, not what stood there when it arrived.
    """
    with _busy_server(9802, mean_ms=1500.0) as (server, sched), rl._settings(
        queue_wait_timeout_s=2.5
    ):
        _push(sched)
        err = await _timed_out(server)
        expected, measured = queue_full_hint(sched, depth_ahead=scheduler_registry.global_queued())
    assert measured is True
    assert err.headers == {"retry-after": str(expected)}


async def test_the_hint_counts_the_fleet_line_not_the_box_the_wait_ended_on() -> None:
    """SPEC-R1's lesson, onto the timeout refusal: the box this caller stood on may have an empty queue.

    Box A holds this caller alone; box B carries the four waiters. When A's caller leaves, A's own depth is
    0 — which `queue_full_hint` answers with the 1-second floor — while the line it would rejoin behind
    holds four. The header has to name the line, not the box.
    """
    mean_ms, far_depth = 750.0, 4
    with _busy_server(9803, mean_ms=mean_ms) as (server, sched), _busy_server(
        9804, mean_ms=mean_ms
    ) as (_other, far), rl._settings(queue_wait_timeout_s=3.0):
        for _ in range(far_depth):
            _push(far)
        err = await _timed_out(server)
    assert sched.queued == 0, "the timed-out caller is out of the count its hint is measured against"
    assert err.headers == {"retry-after": str(math.ceil(far_depth * mean_ms / 1000))}, err.headers


async def test_a_machine_with_no_served_sample_says_nothing_rather_than_one_second() -> None:
    """#642's rule, onto the timeout: absence, not the floor, when nothing was measured.

    `queue_full_hint` answers `(1, False)` for a machine that has never served a request. At a depth
    refusal #362 still publishes that 1, because it is the floor the old hardcoded value always gave; at
    the end of a whole `queue_wait_timeout_s` it is a different message entirely — "come back in a second"
    to a caller that has just spent five minutes being told to come back later. #338's storm is what
    happens when clients obey numbers like that, so this refusal says nothing instead.
    """
    with _busy_server(9805, mean_ms=None) as (server, sched), rl._settings(queue_wait_timeout_s=2.0):
        _push(sched)  # a real line ahead: the absence here is the missing sample, not an empty queue
        err = await _timed_out(server)
    assert err.headers in (None, {}), err.headers


async def test_a_caller_that_hung_up_gets_no_hint_because_there_is_no_one_to_hear_it() -> None:
    """#169's `499` stays headerless: the wait ended because the caller left, not because the line spoke.

    Named here because the two raise sites sit six lines apart in `acquire_slot`, and the difference
    between them is the entire reason one publishes a number and the other does not.
    """
    async def _gone() -> bool:
        return True

    with _busy_server(9806, mean_ms=1500.0) as (server, sched), rl._settings(
        queue_wait_timeout_s=10.0, client_disconnect_poll_s=0.05
    ):
        _push(sched)
        with pytest.raises(OpenAIAPIError) as exc:
            await acquire_slot(server, user_id=2, rank=50, model="m", disconnect_check=_gone)
    assert exc.value.status == 499 and exc.value.code == "client_cancelled"
    assert exc.value.headers in (None, {}), exc.value.headers


async def test_the_hint_reaches_both_doors_and_the_realtime_turn() -> None:
    """The Messages wire relays it (#312's rule) and a realtime turn gets it as `error.retry_after`.

    Neither door needed a change: both render `OpenAIAPIError.headers`. The realtime half is worth
    asserting anyway, because that door *translates* the header into a JSON field rather than relaying it,
    and a translation is where a wire detail gets lost.
    """
    with _busy_server(9807, mean_ms=1500.0) as (server, sched), rl._settings(
        queue_wait_timeout_s=2.5
    ):
        _push(sched)
        err = await _timed_out(server)

    hint = err.headers["retry-after"]
    assert err.to_response().headers["retry-after"] == hint
    assert err.to_anthropic_response().headers["retry-after"] == hint, \
        "#312: a client on the other wire is told the same wait"

    sent: list[dict] = []

    class _Socket:
        async def send_json(self, payload: dict) -> None:
            sent.append(payload)

    class _Session:
        websocket = _Socket()

    await _send_error(_Session(), err)  # type: ignore[arg-type]
    assert sent[0]["type"] == "error"
    assert sent[0]["error"]["code"] == "queue_timeout"
    assert sent[0]["error"]["retry_after"] == hint, "the turn's answer carries the same number"
