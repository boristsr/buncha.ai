"""**#697: `max_concurrent: 0` means the router puts no ceiling on that machine.**

The maintainer's rule, from the 2026-12-11 feedback dump: *"concurrency 0 should mean unlimited
although most providers have some limit, like deepseek is 2500."* What that changes is one comparison
and everything that reads it. Before it, `0` was refused by the schema doors and the scheduler clamped
anything non-positive to **1 slot** — so the value an operator reaches for to say "do not throttle my
box" was the value that throttled it hardest, and the only way to get an uncapped machine was to lie
with `64`.

Two halves, and only the first is the feature:

* **No count, no queue against it.** An uncapped machine never fails a slot grab *on the count*, so
  nothing enqueues against that row, and the provider's own limit is left to the provider rather than
  emulated with a number this router would have to guess. What still holds the machine back is every
  rule that was never about the count: #98's single-model gate, #103's warm-probe window, #400's quiet
  period, and #473's residency stand. Those are facts about the engine, and "unlimited" is not a claim
  about the engine.
* **The number keeps meaning the same thing on every surface that writes or reads it.** `inf` is what
  `headroom()` answers, because a sentinel like `10**9` eventually reads as full; the ratio readers in
  `scoring`/`virtual` must not divide by the zero; the admin's reduce-only rule (#141 C3) has to compare
  *meanings*, since a plain `>` puts 0 below every cap and would let an administrator open a machine its
  owner capped; `GET /model-capacity`'s sum has no answer, so it is `null`; and a config document that
  says `-1` must not import, because a non-positive cap is no longer something a later clamp rescues.

The suite is deliberately mostly unit-level: these are decisions inside one module, and the scheduler
answers them without an engine, a database, or a clock. The surfaces that need a live app are in the
files that already own them — `test_form_numeric_fields.py` (the card posts `0`),
`test_server_authority.py` (the widening rule), `test_model_capacity.py` (the `null` sum),
`test_config_entry_values.py` (the import door).
"""
from __future__ import annotations

import asyncio
import math
import time

import pytest
from pydantic import ValidationError

from buncha_ai.models import ConnectMode, NodeType, Server, ShareScope
from buncha_ai.routing import scoring, virtual
from buncha_ai.routing.scheduler import QueueEntry, SchedulerRegistry, ServerScheduler
from buncha_ai.schemas.admin import MAX_CONCURRENT_CEILING, ServerCreate, ServerUpdate

MODEL = "test-model"


def _server_row(cap: int, *, server_id: int = 771) -> Server:
    """An unsaved row with an id, which is all `SchedulerRegistry.get` and the ratio readers read."""
    return Server(
        id=server_id, owner_id=7, name=f"cap-{cap}-{server_id}", connect_mode=ConnectMode.direct,
        engine_url="http://127.0.0.1:59997", max_concurrent=cap, node_type=NodeType.auto,
        share_scope=ShareScope.owner,
    )


def _waiter(loop: asyncio.AbstractEventLoop, seq: int, *, model: str = MODEL,
            allowed: frozenset[int] = frozenset()) -> QueueEntry:
    return QueueEntry(rank=5, enqueue_time=time.monotonic(), seq=seq,
                      future=loop.create_future(), model=model, allowed=allowed)


# --------------------------------------------------------------------------- the doors
@pytest.mark.parametrize("cap", [0, 1, 64, MAX_CONCURRENT_CEILING])
def test_the_doors_accept_every_cap_in_the_range(cap: int):
    """`0` was the value this surface refused with `Input should be greater than or equal to 1`.

    The top is the constant, not 64: #995 raised the ceiling so a metered cloud provider could be capped
    at the concurrency it publishes, and the value that used to be the ceiling is now just a number in the
    middle of the range.
    """
    assert ServerCreate(name="box", connect_mode=ConnectMode.direct,
                        engine_url="http://127.0.0.1:59997", max_concurrent=cap).max_concurrent == cap
    assert ServerUpdate(owned_by_caller=True, max_concurrent=cap).max_concurrent == cap


@pytest.mark.parametrize("cap", [-1, -5, MAX_CONCURRENT_CEILING + 1])
def test_the_doors_still_refuse_what_is_outside_the_range(cap: int):
    """The floor moved to 0; it did not disappear.

    It matters more now than it did: the scheduler no longer clamps a non-positive value to 1, so a
    stored `-5` is *no ceiling* — the widest thing the field can say. Refusing it at the door is the
    only place left where that can be caught. The top is read from the constant for the same reason the
    accept list is: #995 moved it, and a literal one row below the value that moved is a test that keeps
    passing while proving nothing.
    """
    with pytest.raises(ValidationError):
        ServerCreate(name="box", connect_mode=ConnectMode.direct,
                     engine_url="http://127.0.0.1:59997", max_concurrent=cap)
    with pytest.raises(ValidationError):
        ServerUpdate(owned_by_caller=True, max_concurrent=cap)


# --------------------------------------------------------------------------- the count itself
def test_a_machine_with_no_ceiling_never_refuses_a_grab_on_the_count():
    sched = ServerScheduler(11, 1, 0)
    assert sched.unlimited and sched.max_concurrent == 0
    assert all(sched.try_acquire(MODEL) for _ in range(64))
    assert sched.active == 64
    # `inf` rather than a large sentinel: every reader asks `> 0`, and a sentinel is a number that
    # some future caller could compare, sum, or divide — and one day fill.
    assert sched.headroom(MODEL) == math.inf


def test_a_capped_machine_still_refuses_at_its_cap():
    """The control: this is a new meaning for one value, not a disabled mechanism."""
    sched = ServerScheduler(12, 1, 2)
    assert not sched.unlimited
    assert sched.try_acquire(MODEL) and sched.try_acquire(MODEL)
    assert not sched.try_acquire(MODEL)
    assert sched.headroom(MODEL) == 0


def test_the_engine_gates_still_hold_on_an_uncapped_machine():
    """Unlimited is about the count. Everything else in a grab is about the engine, and stays."""
    single = ServerScheduler(13, 1, 0, single_model_mode=True)
    assert single.try_acquire("model-a")
    assert not single.try_acquire("model-b")  # #98: one model's worth of concurrency, however many
    assert single.headroom("model-b") == 0    # ...and the scorer still ranks it behind a real slot
    assert single.try_acquire("model-a")

    warming = ServerScheduler(14, 1, 0)
    warming.begin_probe(MODEL)
    assert not warming.try_acquire(MODEL)     # #103: mid-load is not a free slot at any cap


def test_an_uncapped_machine_grants_its_whole_line_in_one_pass():
    """A freed slot used to end the dispatch loop. With no cap the loop runs to an empty queue.

    Five waiters that arrived while the machine was busy are granted together — the same batch shape
    a drained single-model host already produces, reached here by having no count to stop at.
    """
    async def _go() -> None:
        sched = ServerScheduler(15, 1, 0)
        loop = asyncio.get_running_loop()
        entries = [_waiter(loop, i) for i in range(5)]
        for entry in entries:
            sched.enqueue(entry)
        assert all(e.future.done() and e.future.result() is True for e in entries)
        assert (sched.active, sched.queued) == (5, 0)

    asyncio.run(_go())


# --------------------------------------------------------------------------- the readers
def test_the_registry_stores_the_cap_it_is_given_and_follows_a_live_edit():
    """A stored 0 must survive both paths: the first scheduler built for a machine, and the re-read."""
    registry = SchedulerRegistry()
    row = _server_row(4, server_id=781)
    assert registry.get(row).max_concurrent == 4
    row.max_concurrent = 0
    assert registry.get(row).max_concurrent == 0  # the edit path, not just the create path
    assert registry.get(row).unlimited

    fresh = SchedulerRegistry()
    assert fresh.get(_server_row(0, server_id=782)).max_concurrent == 0


def test_scheduling_ratios_read_no_ceiling_as_room_and_never_divide_by_it(monkeypatch):
    """`free / max_concurrent` is the one expression in the scoring path that a 0 breaks loudly."""
    unlimited = ServerScheduler(16, 1, 0)
    for _ in range(3):
        unlimited.try_acquire(MODEL)
    monkeypatch.setattr(scoring.scheduler_registry, "peek", lambda _sid: unlimited)
    monkeypatch.setattr(virtual.scheduler_registry, "peek", lambda _sid: unlimited)
    row = _server_row(0, server_id=783)

    # Full-ness is a fraction of a ceiling that does not exist, so an uncapped machine is the emptiest
    # one in the pool — which is the honest ranking: it can take the request whatever is on it.
    assert scoring._headroom(row, MODEL) == (1.0, 3)
    assert virtual._headroom_ratio(row, MODEL) == 1.0

    # #98's gate still answers for it: unlimited says nothing about which model may start.
    gated = ServerScheduler(17, 1, 0, single_model_mode=True)
    gated.try_acquire("other-model")
    monkeypatch.setattr(scoring.scheduler_registry, "peek", lambda _sid: gated)
    monkeypatch.setattr(virtual.scheduler_registry, "peek", lambda _sid: gated)
    assert scoring._headroom(row, MODEL)[0] == 0.0
    assert virtual._headroom_ratio(row, MODEL) == 0.0


def test_a_machine_with_no_scheduler_is_still_assumed_free(monkeypatch):
    """The old `or not sched.max_concurrent` guard read "no scheduler" and "cap 0" as one answer.

    They are now two, and the first still means assume room — otherwise a machine on its very first
    request, before any scheduler exists for it, would score as full.
    """
    monkeypatch.setattr(scoring.scheduler_registry, "peek", lambda _sid: None)
    monkeypatch.setattr(virtual.scheduler_registry, "peek", lambda _sid: None)
    row = _server_row(0, server_id=784)
    assert scoring._headroom(row, MODEL) == (1.0, 0)
    assert virtual._headroom_ratio(row, MODEL) == 1.0
