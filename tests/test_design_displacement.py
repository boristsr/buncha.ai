"""**SPEC-F4** — at a full queue, rank says *whose* place an arrival takes (#513).

These are design tests. They assert what the maintainer ruled on 2026-11-29, recorded on #513, in answer
to their own question — *"what happens if a high-priority request comes in but the queue is filled with
low-priority requests? Shouldn't the new request be allowed to evict the lowest ranked low priority?"* —
which the ruling turned into five build rules:

* displacement happens **in the queue only**. Nothing running is ever terminated for a higher-ranked
  arrival: the no-preemption rule at the top of `routing/scheduler.py` is untouched, and SPEC-Q4's
  message-in-flight protection with it.
* The waiter displaced is the **lowest-ranked** one in that machine's line, and the arrival must
  **outrank** it. #386 ruling 2 authorises a stranger's `Other High` outranking an `Owner Low`; it does
  not authorise widening an owner's claim, and the ownership rules are unchanged.
* The displaced waiter goes **back to the tail and keeps waiting**, rather than being refused.
* It is bounded by the patience rule, so a permanently-low-rank caller ends in a visible
  `504 queue_timeout` rather than breathing in the line forever.
* **Every displacement is counted** into the ledger, so a livelock is visible instead of inferred.

Measured at the scheduler rather than over HTTP, as `tests/test_design_queue_shape.py` measures the
queue's shape: the decision under test belongs to the admission bound, and a client, a socket and an
engine would only blur it. The machinery is the production one — `scheduler_registry`, the one fleet
`WaitQueue` (#393), `acquire_slot` — so a green run here is a statement about the shipped dispatcher.
The live half of the same ruling is `scripts/queue_guard.py`'s `SPEC-F4` check, which reads the counts
out of a running fleet's ledger, and no simulated run stands in for it: the bound is only reached under
real offered load.

Waiters are real `acquire_slot` calls against a one-slot machine held by `try_acquire`, so the refusal
channel, the depth credit and the grant all behave as they do in production. Ranks are the §9 table's
(`routing/priority.py`): `high`-key traffic is 1–3, `medium` 4–6, `low` 7–9, keyless 10; the ladder's
bands split at rank 7 and ownership lifts a request one rung *inside* a band and never out of it
(SPEC-P1), which is why "lowest-ranked" below is always a ladder comparison and never a subtraction.

Not to be confused with #352's *displacement shadow* (`flip_*` columns, `routing/displacement.py`),
which is about a residency pin being displaced between two candidate machines. This is about a place in
the queue.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import uuid
from datetime import timedelta

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Column, Integer, MetaData, String, Table, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateTable
from sqlmodel import select

from llm_router import settings_catalog
from llm_router.auth.keys import anonymous_principal
from llm_router.config import get_settings
from llm_router.db import get_session_factory
from llm_router.models import RequestLog, utcnow
from llm_router.monitor import analytics
from llm_router.proxy.errors import OpenAIAPIError
from llm_router.proxy.router import _displacement_fields, _record_refusal
from llm_router.routing.log_writer import flush_logs
from llm_router.routing.priority import ladder_band
from llm_router.routing.scheduler import (
    QueueDisplacement,
    QueueRefusal,
    ResidencyStand,
    acquire_slot,
    scheduler_registry,
)
from llm_router.settings_runtime import RUNTIME_SETTINGS
from sim_fleet import (
    admin_id,
    bare_server,
    drop_waiters,
    park_waiter,
    patched_settings,
    wait_scheduler,
)

pytestmark = pytest.mark.slow

VERSIONS_DIR = os.path.abspath(
    os.path.join(__file__, "..", "..", "packages", "router", "alembic", "versions")
)
DISPLACEMENT_REVISION_FILE = "d7a4c9f2e8b3_queue_displacement_columns.py"

# The three #513 adds. `queue_displacements` is what this request's admission took from somebody else;
# `queue_times_displaced` is how many times this request was itself sent back to the tail;
# `queue_pushed_by_rank` is the rank of the arrival that last pushed it.
DISPLACEMENT_COLUMNS = ("queue_displacements", "queue_times_displaced", "queue_pushed_by_rank")


def _uid() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture(autouse=True)
def _drop_test_machines():
    """Every machine this file built is retired, so a later test's server id starts clean."""
    built: list[int] = []
    yield built
    for server_id in built:
        scheduler_registry.drop(server_id)


def _entry(sched, *, rank: int, user_id: int | None):
    """The live queue entry a parked waiter is standing as, found by the two facts that rank it.

    Ranks are distinct within a test on purpose: the queue is ordered by (band, owner, rank, arrival,
    seq) and a lookup that had to disambiguate two identical rungs would be asserting on arrival order
    it did not intend to test.
    """
    found = [e for e in sched.wait_queue.waiting()
             if e.rank == rank and e.user_id == user_id]
    assert len(found) == 1, (
        f"expected exactly one live waiter at rank {rank} for account {user_id}, found {len(found)}")
    return found[0]


async def _rows(model: str) -> list[RequestLog]:
    """The ledger rows one model wrote, after the writer's batch has landed."""
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model)
        )).all()
    return list(rows)


# --------------------------------------------------------------------------- the ruled mechanism
async def test_an_arrival_that_outranks_the_weakest_waiter_is_admitted_and_the_weakest_keeps_waiting():
    """SPEC-F4's ruling in one move: the place is taken, the victim is re-queued, nobody is refused.

    This is the case the maintainer's question describes — a queue full of traffic that could all be
    `low`, and an urgent arrival that today gets `503 queue_full` while all of them keep their places.
    The arrival must enter, and the waiter whose place it took must still be standing there: the
    ruling's second half (*"re-queued, not refused"*) is the half a mechanism that simply dropped a
    waiter would get wrong in the loud direction.
    """
    uid = _uid()
    admin = await admin_id()
    server = await bare_server(admin, f"specf4-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(server)
    assert sched.try_acquire("m"), "first grab of a free slot must succeed"

    with patched_settings(queue_displacement_enabled=True):
        # `low`-tier traffic from a stranger: the bottom rung of the credentialed ladder.
        weakest = await park_waiter(server, user_id=2, rank=9, tag="weakest", model="m")
        ahead = await park_waiter(server, user_id=2, rank=8, tag="ahead", model="m")
        await wait_scheduler(server.id, lambda s: s.queued == 2, message="two waiters parked")

        depth = scheduler_registry.global_queued()
        with patched_settings(queue_global_depth=depth):
            urgent = await park_waiter(server, user_id=2, rank=1, tag="urgent", model="m")
            await wait_scheduler(server.id, lambda s: s.queued == 3,
                                 message="urgent arrival admitted past the bound")
            assert not urgent.outcome.done(), (
                "SPEC-F4: a rank-1 arrival was refused at the fleet depth bound while a `low`-tier "
                f"waiter stood in this machine's line — admission still answers rank-blind ({depth} "
                "waiting against `queue_global_depth` = the current line)")

        victim = _entry(sched, rank=9, user_id=2)
        assert victim.displaced_times == 1, (
            "the lowest-ranked waiter was not the one whose place was taken")
        assert victim.pushed_by_rank == 1, (
            "the victim cannot say which rank pushed it, so the ledger could not show the push ran "
            "down the ladder")
        assert _entry(sched, rank=8, user_id=2).displaced_times == 0, (
            "a waiter the arrival outranks less strongly was displaced instead of the weakest")
        assert not weakest.outcome.done() and not ahead.outcome.done(), (
            "SPEC-F4: a displaced waiter was refused rather than re-queued — the ruling forbids this "
            "outright, because it turns 'the queue is full' into 'your wait was wasted'")
        assert sched.active == 1, (
            "SPEC-F4: making room cost something that was already running — displacement is a queue "
            "operation only, and §11's no-preemption rule is untouched by it")

        await drop_waiters(urgent, ahead, weakest)


async def test_the_place_taken_goes_to_the_arrival_the_ladder_ranks_above_it():
    """An `Owner Low` outranks an `Other Low`, so it is the stranger that loses its place (#386 ruling 2).

    The comparison has to be the ladder's, not the rank number's, and this is the case that tells them
    apart: ranks 7 (`low` tier, a stranger) and 8 (`low` tier, the machine's own account) are numerically
    7-beats-8, and the ladder puts the owner first *inside* the bottom band. So an owner's rank-8
    arrival may take a stranger's rank-7 place, and a rank-8 stranger may not — which is SPEC-P1's
    one-rung lift acting at admission rather than only at the award.
    """
    uid = _uid()
    admin = await admin_id()
    server = await bare_server(admin, f"specf4-rung-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(server)
    assert sched.try_acquire("m")

    with patched_settings(queue_displacement_enabled=True):
        stranger = await park_waiter(server, user_id=2, rank=7, tag="stranger", model="m")
        owned = await park_waiter(server, user_id=admin, rank=7, tag="owner", model="m")
        await wait_scheduler(server.id, lambda s: s.queued == 2, message="two low waiters parked")
        assert ladder_band(7) == ladder_band(8) == 1, "this test's premise is one band"

        depth = scheduler_registry.global_queued()
        with patched_settings(queue_global_depth=depth):
            arrival = await park_waiter(server, user_id=admin, rank=8, tag="owner-arrival",
                                        model="m")
            await wait_scheduler(server.id, lambda s: s.queued == 3,
                                 message="an owner's rank-8 arrival admitted past the bound")
            assert not arrival.outcome.done(), (
                "SPEC-P1 via SPEC-F4: the machine's own `low` arrival was refused at the bound while "
                "a stranger's `low` held a place it does not outrank on the ladder")

        stranger_entry = _entry(sched, rank=7, user_id=2)
        owned_entry = _entry(sched, rank=7, user_id=admin)
        assert stranger_entry.displaced_times == 1 and stranger_entry.pushed_by_rank == 8, (
            "the stranger's `low` is the lowest-ranked waiter on this machine's line and should have "
            "lost its place to the owner's arrival")
        assert owned_entry.displaced_times == 0, (
            "the owner's `low` sits above a stranger's `low` inside the band, so it is not the "
            "weakest here — taking its place instead would reverse SPEC-P1's lift")

        await drop_waiters(arrival, stranger, owned)


async def test_a_rank_number_alone_never_buys_a_place():
    """A stranger's rank 8 cannot displace anything in this line, so the arrival is refused (#386 ruling 2).

    The companion to the test above, and the one that keeps the mechanism from becoming a way for any
    newcomer to push a queue back: the arrival must **outrank** its victim on the ladder, and here it
    outranks nobody — the line's weakest is an owner's rank 8, and a stranger's rank 8 sits below it.
    """
    uid = _uid()
    admin = await admin_id()
    server = await bare_server(admin, f"specf4-nobuy-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(server)
    assert sched.try_acquire("m")

    with patched_settings(queue_displacement_enabled=True):
        owned = await park_waiter(server, user_id=admin, rank=8, tag="owner", model="m")
        await wait_scheduler(server.id, lambda s: s.queued == 1)
        depth = scheduler_registry.global_queued()
        with patched_settings(queue_global_depth=depth):
            stranger = await park_waiter(server, user_id=2, rank=8, tag="stranger", model="m")
            got = await asyncio.wait_for(stranger.outcome, timeout=2.0)
            assert got == (503, "queue_full"), (
                f"SPEC-F4: an arrival that outranks nobody on this machine's line was admitted "
                f"anyway ({got!r}) at {depth} waiting against `queue_global_depth` = the line")

        assert _entry(sched, rank=8, user_id=admin).displaced_times == 0, (
            "the refusal still took somebody's place")
        await drop_waiters(owned)


async def test_the_arrivals_own_place_is_counted_against_itself():
    """The direction the pushing request's row carries: it took one place, and its slot says so.

    The ledger needs both directions and they arrive on different channels — the victim learns its
    `times_displaced` at the moment it is re-queued, and the arrival learns what its admission cost on
    the `Slot` it eventually wins. This is the arrival's half.
    """
    uid = _uid()
    admin = await admin_id()
    server = await bare_server(admin, f"specf4-slot-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(server)
    assert sched.try_acquire("m")

    with patched_settings(queue_displacement_enabled=True):
        weakest = await park_waiter(server, user_id=2, rank=9, tag="weakest", model="m")
        await wait_scheduler(server.id, lambda s: s.queued == 1)
        depth = scheduler_registry.global_queued()

        async def _urgent() -> object:
            with patched_settings(queue_global_depth=depth):
                slot = await acquire_slot(server, admin, 1, model="m")
                # Hold the slot the way an engine does, so the grant is a fact the test can read.
                await asyncio.sleep(0.05)
                return slot

        task = asyncio.ensure_future(_urgent())
        try:
            await wait_scheduler(server.id, lambda s: s.queued == 2,
                                 message="urgent arrival admitted into the line")
            sched.release("m")
            slot = await asyncio.wait_for(task, timeout=2.0)

            assert slot.displacement == QueueDisplacement(displacements=1, times_displaced=0,
                                                          pushed_by_rank=None), (
                "SPEC-F4: the admission that took a place does not say so on its slot, so the taking "
                "direction cannot be counted in the ledger")
            slot.release()
            assert await weakest.result() == "granted", (
                "the displaced waiter must still be served once a slot frees — being pushed back is "
                "not being dropped")
        finally:
            await drop_waiters(weakest)


# --------------------------------------------------------------------------- the two exclusions
async def test_a_waiter_paying_a_hold_on_this_machine_is_not_a_victim():
    """SPEC-F2 (#473 item 1) outranks SPEC-F4 here: a stand is a place the machine already owes.

    The stand is the acting half of "waiting for a warm machine must not cost a High caller its rank".
    Spending a machine's residency commitment to make room for an arrival would undo a protection with a
    measured history (#441's pathological hold, #446's contention finding) in order to serve a request
    the stand is already ranked ahead of. So the line's weakest *displaceable* waiter is taken, and the
    stand-owed one keeps its place even though it is numerically the worst on the ladder.
    """
    uid = _uid()
    admin = await admin_id()
    server = await bare_server(admin, f"specf4-stand-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(server)
    assert sched.try_acquire("m")

    now = asyncio.get_running_loop().time()
    owed = ResidencyStand(server_id=server.id, arrived_at=now, until=now + 30.0)
    with patched_settings(queue_displacement_enabled=True):
        held = await park_waiter(server, user_id=2, rank=9, tag="stand-owed", model="m",
                                 stand=owed)
        rival = await park_waiter(server, user_id=2, rank=8, tag="rival", model="m")
        await wait_scheduler(server.id, lambda s: s.queued == 2, message="both parked")
        assert sched._stand_owed(_entry(sched, rank=9, user_id=2)), (
            "the premise is gone: this waiter is not paying a hold on this machine")

        depth = scheduler_registry.global_queued()
        with patched_settings(queue_global_depth=depth):
            urgent = await park_waiter(server, user_id=2, rank=1, tag="urgent", model="m")
            await wait_scheduler(server.id, lambda s: s.queued == 3,
                                 message="urgent arrival admitted")

        assert _entry(sched, rank=8, user_id=2).displaced_times == 1, (
            "SPEC-F4 took a place, but not from the displaceable waiter")
        assert _entry(sched, rank=9, user_id=2).displaced_times == 0, (
            "SPEC-F2 via SPEC-F4: the arrival spent a residency hold this machine owes in order to "
            "enter the line")
        await drop_waiters(urgent, rival, held)


async def test_a_waiter_on_the_same_rung_is_not_a_victim_though_it_asked_first():
    """SPEC-P1's "inside a rung, arrival decides" is what stops this being jump-the-queue.

    `_ladder_order` puts arrival time *inside* a rung and calls it fair competition — the same
    comparison `_outranked_by_stand` and `outranking_waiters` make. An arrival may take a place from a
    waiter it outranks on the ladder and from nobody else; otherwise the newest caller in a band would
    push everyone standing there back, which is the effect the ruling's own wording rejects ("evicting
    the longest-waiting must not act as a jump-the-queue for whoever arrived last").
    """
    uid = _uid()
    admin = await admin_id()
    server = await bare_server(admin, f"specf4-rung2-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(server)
    assert sched.try_acquire("m")

    with patched_settings(queue_displacement_enabled=True):
        first = await park_waiter(server, user_id=2, rank=5, tag="first", model="m")
        await wait_scheduler(server.id, lambda s: s.queued == 1)
        depth = scheduler_registry.global_queued()
        with patched_settings(queue_global_depth=depth):
            newcomer = await park_waiter(server, user_id=2, rank=5, tag="newcomer", model="m")
            got = await asyncio.wait_for(newcomer.outcome, timeout=2.0)
            assert got == (503, "queue_full"), (
                f"SPEC-F4: a same-rung newcomer took a place ({got!r}) — arrival inside a rung is fair "
                "competition, and this mechanism must not reorder it")

        assert _entry(sched, rank=5, user_id=2).displaced_times == 0, (
            "the refusal still displaced somebody")
        await drop_waiters(first)


async def test_the_per_key_bound_is_never_displaced_across_another_callers_place():
    """#342's bound bounds one credential's share of the line, so pushing another's waiter out of it
    would make the fleet's depth serve one caller.

    The per-key check runs before the fleet bound, and nothing here outranks it: a caller whose own line
    is full spends none of the fleet's, whether or not somebody else's waiter happens to sit below it on
    the ladder.
    """
    uid = _uid()
    admin = await admin_id()
    server = await bare_server(admin, f"specf4-key-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(server)
    assert sched.try_acquire("m")

    key = 4172
    with patched_settings(queue_displacement_enabled=True, queue_per_key_depth=1):
        own_line = await park_waiter(server, user_id=2, rank=9, tag="own-line", model="m",
                                     key_id=key)
        await wait_scheduler(server.id, lambda s: s.queued == 1)
        with patched_settings(queue_global_depth=1):
            pusher = await park_waiter(server, user_id=2, rank=1, tag="pusher", model="m",
                                       key_id=key)
            got = await asyncio.wait_for(pusher.outcome, timeout=2.0)
            assert got == (503, "queue_full"), (
                f"#342's bound must answer first and unchanged; got {got!r}")
        assert _entry(sched, rank=9, user_id=2).displaced_times == 0, (
            "a caller refused at its own per-key bound still took another credential's place")
        await drop_waiters(own_line)


# --------------------------------------------------------------------------- what the ruling keeps bound
async def test_the_fleet_line_grows_by_the_arrival_and_keeps_the_displaced_waiter_there():
    """The consequence the ruling accepts: a displacement releases no depth credit.

    Nothing is removed from the fleet's line, so `queued` does not drop and the arrival adds its own
    place on top — `global_queued()` therefore sits **above** `queue_global_depth` by exactly the number
    of waiters currently displaced. That is the honest reading: `queued` is what #362's `Retry-After`,
    #344's eviction price and #314's startability all read, and all three want the waiters that are
    really there. What the cap now bounds is how many waiters an arrival may **join** without outranking
    one of them; what keeps the displaced population finite is #342's per-key depth and patience.
    """
    uid = _uid()
    admin = await admin_id()
    server = await bare_server(admin, f"specf4-depth-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(server)
    assert sched.try_acquire("m")

    with patched_settings(queue_displacement_enabled=True, queue_global_depth=1):
        weakest = await park_waiter(server, user_id=2, rank=9, tag="weakest", model="m")
        assert scheduler_registry.global_queued() == 1
        urgent = await park_waiter(server, user_id=2, rank=1, tag="urgent", model="m")
        await wait_scheduler(server.id, lambda s: s.queued == 2)

        assert scheduler_registry.global_queued() == 2, (
            "a displacement released a depth credit: something in the line is no longer counted, and "
            "the readers of `queued` (#362's hint, #344's price, #314's startability) would be wrong")
        assert sched.queued == 2, (
            "the machine's own drain count moved, which is the per-machine fact those readers want")
        assert not urgent.outcome.done() and not weakest.outcome.done(), (
            "neither waiter was refused: the line is over its cap and still holding everyone in it")
        await drop_waiters(urgent, weakest)


async def test_a_waiter_pushed_repeatedly_ends_in_a_visible_timeout_carrying_its_counts():
    """The bound the ruling asks for: a caller that keeps being pushed times out, and says how often.

    Displacement cannot extend a wait — the caller is suspended on the same future with
    `queue_wait_timeout_s` fixed when it parked, and only `enqueue_time` and `seq` change. So the
    worst a permanently-low-rank caller gets is the refusal it would have got anyway, plus the count
    that makes a livelock visible instead of inferred.
    """
    uid = _uid()
    admin = await admin_id()
    server = await bare_server(admin, f"specf4-live-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(server)
    assert sched.try_acquire("m")

    async def _low() -> object:
        try:
            return await acquire_slot(server, 2, 9, model="m")
        except OpenAIAPIError as exc:
            return exc

    with patched_settings(queue_displacement_enabled=True, queue_global_depth=1,
                          queue_wait_timeout_s=0.6):
        victim = asyncio.ensure_future(_low())
        await wait_scheduler(server.id, lambda s: s.queued == 1, message="low waiter parked")
        pushers = []
        try:
            for i in range(2):
                pushers.append(await park_waiter(server, user_id=2, rank=1 + i,
                                                 tag=f"pusher{i}", model="m"))
                await wait_scheduler(server.id, lambda s, n=i: s.queued == 2 + n,
                                     message=f"pusher{i} admitted")
            got = await asyncio.wait_for(victim, timeout=5.0)
        finally:
            await drop_waiters(*pushers)
        assert isinstance(got, QueueRefusal), (
            f"a displaced waiter's terminal refusal is not the channel that can carry its counts: {got!r}")
        assert (got.status, got.code) == (504, "queue_timeout"), (
            f"SPEC-F4: a repeatedly-displaced waiter ended {got.status}/{got.code}; patience is the "
            "bound the ruling names, and it must stay terminal")
        assert got.displacement is not None and got.displacement.times_displaced >= 2, (
            f"the row that would record this wait cannot say how often the caller was pushed: "
            f"{got.displacement!r}")
        assert got.displacement.pushed_by_rank in (1, 2), (
            "the rank that last pushed it is missing, so the ledger could not show the pushes ran "
            "down the ladder")
        assert got.displacement.displacements == 0, (
            "the victim took no place of its own; a zero here is a fact, not an unasked question")


# --------------------------------------------------------------------------- the knob
async def test_the_switch_off_is_the_rollback_and_refuses_whatever_arrives_next():
    """Off restores the flat refusal exactly — the pre-rule behaviour, not a partial displacement.

    The default is on because the ruling's complaint was that the *wrong* request got the refusal; a
    default-off mechanism would leave that shipped. This is the handle for the day the trade turns out
    to be wrong, so the off state has to be the old one and nothing else.
    """
    uid = _uid()
    admin = await admin_id()
    server = await bare_server(admin, f"specf4-off-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(server)
    assert sched.try_acquire("m")

    with patched_settings(queue_displacement_enabled=False, queue_global_depth=1):
        weakest = await park_waiter(server, user_id=2, rank=9, tag="weakest", model="m")
        await wait_scheduler(server.id, lambda s: s.queued == 1)
        urgent = await park_waiter(server, user_id=2, rank=1, tag="urgent", model="m")
        got = await asyncio.wait_for(urgent.outcome, timeout=2.0)
        assert got == (503, "queue_full"), (
            f"with displacement off the bound must answer exactly as it did before the rule; got {got!r}")
        assert _entry(sched, rank=9, user_id=2).displaced_times == 0, (
            "the switch is off and something was still displaced")
        assert scheduler_registry.global_queued() == 1, (
            "a refused arrival added a place to the line it was refused from")
        await drop_waiters(weakest)


def test_the_switch_is_runtime_editable_visible_and_default_on():
    """On by default, and **not** demoted, because it changes who gets refused rather than recording it.

    Every shadow beside it measures a counterfactual and acts on nothing, so their kill switches live in
    the Advanced tier. This one sits on the Queueing card with `queue_global_depth`, which is the knob it
    changes the meaning of: an operator deciding the trade is wrong has to be able to reach it.
    """
    assert RUNTIME_SETTINGS["queue_displacement_enabled"] == (bool, None, None)
    assert get_settings().queue_displacement_enabled is True
    assert "queue_displacement_enabled" not in settings_catalog.ADVANCED_KEYS
    queueing = next(g for g in settings_catalog.ROUTING_GROUPS if g[0] == "queueing")
    assert "queue_displacement_enabled" in queueing[3]
    assert "queue_global_depth" in queueing[3], (
        "the rule is about what the fleet depth bound means, so it belongs on the card with it"
    )
    assert settings_catalog.SETTING_LABELS["queue_displacement_enabled"]
    assert settings_catalog.SETTING_MEANINGS["queue_displacement_enabled"]


# --------------------------------------------------------------------------- the ledger
def test_the_ledger_columns_are_nullable_with_no_default():
    """A request that took a free slot, or queued below the bound, was never asked either question.

    Writing 0 would make "not asked" and "asked and nothing happened" the same number, and the second is
    the one an operator cares about: a column of zeros would read as a fleet that never displaced anyone
    rather than a fleet that never reached its bound (#66).
    """
    for name in DISPLACEMENT_COLUMNS:
        column = RequestLog.__table__.columns[name]
        assert column.nullable is True, name
        assert column.default is None and column.server_default is None, name


def test_no_displacement_maps_all_three_fields_to_none_in_one_place():
    """Both recorders render through one helper, so a served row and a refusal row cannot disagree
    about which columns an ordinary wait leaves blank."""
    assert _displacement_fields(None) == {
        "queue_displacements": None, "queue_times_displaced": None,
        "queue_pushed_by_rank": None}
    taken = QueueDisplacement(displacements=1, times_displaced=0, pushed_by_rank=None)
    assert _displacement_fields(taken) == {"queue_displacements": 1, "queue_times_displaced": 0,
                                          "queue_pushed_by_rank": None}
    pushed = QueueDisplacement(displacements=0, times_displaced=3, pushed_by_rank=1)
    assert _displacement_fields(pushed) == {"queue_displacements": 0, "queue_times_displaced": 3,
                                           "queue_pushed_by_rank": 1}, (
        "a zero in one direction is a real fact next to a count in the other")


def test_a_refusal_row_can_carry_the_displacement_that_ended_the_wait():
    """The recorder is where the three columns land beside the wait they describe.

    Only a refusal that **waited** can carry them, which is the same rule #315's verdict follows: a
    `queue_full` answered at the door never met the line, so writing zeros for it would be inventing a
    displacement nobody weighed.
    """
    uid = uuid.uuid4().hex[:8]
    model = f"specf4-refuse-{uid}"

    async def _go() -> None:
        principal = anonymous_principal("127.0.0.1")
        _record_refusal(principal, model, None, status=504, error_class="queue_timeout",
                        request_priority=None, streamed=False, queue_wait_ms=600_000,
                        displacement=QueueDisplacement(displacements=0, times_displaced=4,
                                                       pushed_by_rank=1))
        _record_refusal(principal, model, None, status=503, error_class="queue_full",
                        request_priority=None, streamed=False)
        rows = await _rows(model)
        timed_out = next(r for r in rows if r.error_class == "queue_timeout")
        refused_at_door = next(r for r in rows if r.error_class == "queue_full")
        assert timed_out.server_id is None, "#133's refusal semantics are untouched"
        assert timed_out.queue_displacements == 0
        assert timed_out.queue_times_displaced == 4
        assert timed_out.queue_pushed_by_rank == 1, (
            "the row cannot show which rank pushed it, so no reader can tell a push down the ladder "
            "from one within a rung")
        for column in DISPLACEMENT_COLUMNS:
            assert getattr(refused_at_door, column) is None, (
                f"{column} written where nothing was weighed (#66)")

    asyncio.run(_go())


def test_the_requests_listing_carries_the_three_fields():
    """`scripts/queue_guard.py`'s live SPEC-F4 check reads these through this endpoint, so a rank and
    two counts that never leave the database are a check that reports `nodata` forever.

    A rank is not an identity: unlike the machine a chain left, it carries no second account's routing
    map, so it is on the listing for another account's row too (#206).
    """
    uid = uuid.uuid4().hex[:8]
    model = f"specf4-list-{uid}"

    async def _go() -> None:
        principal = anonymous_principal("127.0.0.1")
        _record_refusal(principal, model, None, status=504, error_class="queue_timeout",
                        request_priority=None, streamed=False, queue_wait_ms=900,
                        displacement=QueueDisplacement(displacements=0, times_displaced=2,
                                                       pushed_by_rank=3))
        await flush_logs()
        factory = get_session_factory()
        async with factory() as session:
            listed = await analytics.recent_requests(
                session, since=utcnow() - timedelta(hours=1), limit=200)
        row = next(r for r in listed if r["model"] == model)
        assert row["queue_displacements"] == 0
        assert row["queue_times_displaced"] == 2
        assert row["queue_pushed_by_rank"] == 3
        assert row["queue_wait_ms"] == 900, (
            "the counts belong beside the wait they happened during")

    asyncio.run(_go())


# --------------------------------------------------------------------------- the migration
def _revision_module():
    spec = importlib.util.spec_from_file_location(
        "queue_displacement_migration", os.path.join(VERSIONS_DIR, DISPLACEMENT_REVISION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_database_written_before_the_columns_upgrades_to_rows_that_read_null(tmp_path):
    """Round trip on the revision's own operation: an old row reads NULL — *the question was never
    asked* — and a new row can store a meaningful zero in either direction (#66). Downgrade drops all
    three, because the mechanism behind them would still be writing places nobody records."""
    module = _revision_module()
    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'displacement.db'}"))
    legacy = Table("requestlog", MetaData(),
                   Column("id", Integer, primary_key=True),
                   Column("model_requested", String, nullable=False),
                   Column("status", Integer, nullable=False))
    with engine.begin() as conn:
        conn.execute(CreateTable(legacy))
        conn.execute(legacy.insert().values(id=1, model_requested="old/row", status=200))

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()
        columns = {c["name"]: c for c in inspect(conn).get_columns("requestlog")}
        for name in DISPLACEMENT_COLUMNS:
            assert name in columns and columns[name]["nullable"] is True, name
        assert conn.execute(sa.text(
            "SELECT queue_displacements, queue_times_displaced, queue_pushed_by_rank "
            "FROM requestlog WHERE id = 1"
        )).all() == [(None, None, None)], "a pre-#513 row read back as a count"
        conn.execute(sa.text(
            "INSERT INTO requestlog (id, model_requested, status, queue_displacements,"
            " queue_times_displaced, queue_pushed_by_rank)"
            " VALUES (2, 'new/row', 504, 1, 0, 1)"
        ))
        conn.commit()
        assert conn.execute(sa.text(
            "SELECT queue_displacements, queue_times_displaced FROM requestlog WHERE id = 2"
        )).all() == [(1, 0)], "a zero in one direction is not distinguishable from an unasked question"

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        conn.commit()
        left = {c["name"] for c in inspect(conn).get_columns("requestlog")}
        assert not (left & set(DISPLACEMENT_COLUMNS)), (
            "downgrade left a column the code no longer reads")
