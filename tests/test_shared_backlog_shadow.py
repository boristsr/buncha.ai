"""Shared-backlog shadow (#315): what one fleet-wide queue would have dispatched, acting on nothing.

The maintainer's target design (§12) is **one queue of waiters**, each carrying an allowed-server rule,
dispatched to machines as they become available. Today a waiter is bound to the machine it happened to
ask first, and four mechanisms are special cases of that binding: the machine-local candidate set,
SPEC-P1's owner rung (#494), #98's same-model batch, and #154's family preference. #315's
acceptance bar is *"no rank's wait grows past today's equivalent"* — a claim only live rows can support,
so this phase computes the counterfactual beside the real one and records the difference.

What the shadow keeps is machine capability (#98's gate, #103's probe window) and what it drops is queue
shape (heap locality, the owner rung, the batch order, the family preference), which is why each verdict
names the one removal that made the two picks differ instead of reporting a blended disagreement.

Coverage: the verdict vocabulary and the reason each one names, `same` as the measurable baseline, the
counterfactual's own eligibility rules (#98's gate, #103's window, the allowed-server rule, a residency
hold owed to the machine being asked — #606 — and an unknown rule never being a candidate — #66),
`idle_fill` booked on the *passed-over* waiter and riding its `queue_timeout` refusal row, the first
verdict winning, routing being identical with the switch on and off, the five ledger columns including
staying NULL when nothing was asked, the migration's round trip, and the knob's placement.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import itertools
import os
import time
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

from buncha_ai import settings_catalog
from buncha_ai.auth.keys import anonymous_principal
from buncha_ai.config import Settings, get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.models import ConnectMode, RequestLog, Server, ShareScope, utcnow
from buncha_ai.monitor import analytics
from buncha_ai.proxy.errors import OpenAIAPIError
from buncha_ai.proxy.router import _record_refusal
from buncha_ai.routing.log_writer import flush_logs
from buncha_ai.routing.scheduler import (
    QueueEntry,
    QueueRefusal,
    ResidencyStand,
    ServerScheduler,
    acquire_slot,
    scheduler_registry,
)
from buncha_ai.routing.shared_backlog import (
    REASON_FAMILY,
    REASON_MODEL_BATCH,
    REASON_ORDER,
    REASON_OWNER,
    VERDICT_AFFINITY,
    VERDICT_BATCH,
    VERDICT_CROSS_SERVER,
    VERDICT_IDLE_FILL,
    VERDICT_OWNER_PASS,
    VERDICT_SAME,
    VERDICTS,
    BacklogPick,
    BacklogShadow,
    decide,
)
from buncha_ai.routing.startability import START_RESIDENT
from buncha_ai.settings_runtime import RUNTIME_SETTINGS

_SEQ = itertools.count(1)

VERSIONS_DIR = os.path.abspath(
    os.path.join(__file__, "..", "..", "packages", "router", "alembic", "versions")
)
BACKLOG_REVISION_FILE = "b4d7e1c9a2f6_shared_backlog_shadow_columns.py"

# The five #315's own revision adds. `backlog_alt_startable` is #397's, in #397's revision: a round trip
# of this one must not find it, and `test_a_database_written_before_the_columns_upgrades_to_rows_that_read_null`
# would otherwise be asserting a column this migration never writes.
SHARED_BACKLOG_COLUMNS = ("backlog_verdict", "backlog_alt_rank", "backlog_alt_wait_ms",
                          "backlog_alt_model", "backlog_alt_count")

BACKLOG_COLUMNS = (*SHARED_BACKLOG_COLUMNS, "backlog_alt_startable")


@contextlib.contextmanager
def _settings(**overrides):
    """Override live settings on the cached instance (restored afterwards)."""
    s = get_settings()
    prev = {k: getattr(s, k) for k in overrides}
    for k, v in overrides.items():
        setattr(s, k, v)
    try:
        yield
    finally:
        for k, v in prev.items():
            setattr(s, k, v)


def _server_row(server_id: int, *, slots: int = 1, single_model: bool = False,
                owner_id: int = 1) -> Server:
    """A row for `scheduler_registry.get`, aimed at a dead engine: nothing here makes an engine call."""
    return Server(id=server_id, owner_id=owner_id, name=f"sb-{server_id}",
                  connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:59997",
                  max_concurrent=slots, single_model_mode=single_model, share_scope=ShareScope.owner)


@contextlib.contextmanager
def _fleet(*rows: Server):
    """Schedulers registered for exactly the servers a test uses, cleared afterwards."""
    scheduler_registry.clear()
    for row in rows:
        scheduler_registry.get(row)
    try:
        yield
    finally:
        scheduler_registry.clear()


def _peek(server_id: int) -> ServerScheduler:
    sched = scheduler_registry.peek(server_id)
    assert sched is not None, "the test never registered this machine"
    return sched


def _push(sched: ServerScheduler, *, rank: int, model: str = "m", user_id: int | None = 2,
          family: str = "", waited_s: float = 1.0,
          allowed: frozenset[int] = frozenset()) -> QueueEntry:
    """A live waiter parked on this machine, back-dated — the same idiom as #344's parked waiter,
    because a wait established by sleeping would depend on how loaded the test machine is (#226).

    Attaches to the fleet queue without going through `enqueue`, which would immediately dispatch:
    these cases want a waiter standing still while they ask what a slot *would* have been given."""
    entry = QueueEntry(rank=rank, enqueue_time=time.monotonic() - waited_s, seq=next(_SEQ),
                       future=asyncio.get_running_loop().create_future(), user_id=user_id,
                       model=model, family=family, allowed=allowed)
    entry.server_id = sched.server_id
    sched.wait_queue.put(entry)
    sched.queued += 1
    return entry


def _pick(entry: QueueEntry, *, waited_s: float = 5.0) -> BacklogPick:
    return BacklogPick(seq=entry.seq, rank=entry.rank, waited_s=waited_s, model=entry.model)


def _stub(rank: int, seq: int, *, model: str = "m") -> QueueEntry:
    """A waiter for the pure planner, with no event loop: `decide` reads only rank, seq, model."""
    return QueueEntry(rank=rank, enqueue_time=0.0, seq=seq, future=None, model=model)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- the verdict vocabulary
def test_the_verdict_vocabulary_is_the_set_the_ledger_column_holds():
    """Six answers, each naming one removal — a row has to say *why* the queues differ (#315's design)."""
    assert VERDICTS == (VERDICT_SAME, VERDICT_OWNER_PASS, VERDICT_BATCH, VERDICT_AFFINITY,
                        VERDICT_CROSS_SERVER, VERDICT_IDLE_FILL)
    assert len(set(VERDICTS)) == len(VERDICTS), "two verdicts naming one rule is a report nobody can read"


def test_an_empty_fleet_backlog_is_no_question_rather_than_a_verdict():
    """Nothing waiting anywhere means nothing was held up: NULL, not `same` (#66)."""
    assert decide(actual=_pick(_stub(1, 1)), alt=None, alt_count=0, reason=REASON_ORDER) is None


def test_the_two_queues_agreeing_is_recorded_as_same_with_no_alternative():
    """`same` is the baseline that makes "measured, found nothing" readable at all, and it invents no
    alternative to describe: all five alt fields stay NULL (#66).

    The fifth is #397's `alt_startable`, and it is the one that needed saying out loud. A reader could
    argue the machine's ability to *begin* the winner's model is a fact regardless of whether the two
    queues agreed — and it is a fact, but not a fact about an alternative, which is what these five
    columns describe. `decide` is the only place the vocabulary is applied, so the null is asserted on
    the call that passes a state in: the dispatcher does have one to hand at that moment
    (`scheduler.py`'s `alt.startability.state`), and it must not reach the row.
    """
    winner = _stub(4, 7)
    shadow = decide(actual=_pick(winner), alt=_pick(winner), alt_count=0, reason=REASON_ORDER,
                    alt_startable=START_RESIDENT)
    assert shadow is not None and shadow.verdict == VERDICT_SAME
    assert (shadow.alt_rank, shadow.alt_wait_ms, shadow.alt_model, shadow.alt_count,
            shadow.alt_startable) == (None, None, None, None, None)


@pytest.mark.parametrize(("reason", "verdict"), [
    (REASON_OWNER, VERDICT_OWNER_PASS),
    (REASON_MODEL_BATCH, VERDICT_BATCH),
    (REASON_FAMILY, VERDICT_AFFINITY),
    (REASON_ORDER, VERDICT_CROSS_SERVER),
])
def test_each_dispatcher_reason_names_the_rule_whose_removal_made_the_difference(reason, verdict):
    """The reason is reported from the branch the dispatcher took, so the evidence separates the four
    policy questions #315's design removes rather than counting them as one disagreement. `alt_rank`
    says whether the preferred waiter beat this one on rank, which is the difference between the
    ticket's two acceptance questions."""
    winner = _stub(9, 2)
    other = _stub(1, 1, model="other")
    shadow = decide(actual=_pick(winner, waited_s=2.0), alt=_pick(other, waited_s=1.5),
                    alt_count=3, reason=reason)
    assert shadow is not None and shadow.verdict == verdict
    assert shadow.alt_rank == 1 and shadow.alt_wait_ms == 1500
    assert shadow.alt_model == "other" and shadow.alt_count == 3


def test_a_slot_this_servers_queue_could_not_fill_is_booked_on_the_missed_waiter():
    """`idle_fill` has no winner row to carry it, so the alt fields describe the *row's own* request —
    the waiter that was entitled to a slot that went unused — and the count of what else was there."""
    missed = _stub(3, 4, model="chat-x")
    shadow = decide(actual=None, alt=_pick(missed, waited_s=7.0), alt_count=1, reason=REASON_ORDER)
    assert shadow is not None and shadow.verdict == VERDICT_IDLE_FILL
    assert shadow.alt_rank == 3 and shadow.alt_wait_ms == 7000 and shadow.alt_model == "chat-x"
    assert shadow.alt_count == 1, "how much else was available is part of what the verdict means"


def test_a_waiter_that_has_never_waited_prices_no_wait():
    """A negative wait is a clock bug rather than a fact, so the field floors at zero; and a
    model-agnostic waiter names no model rather than an empty string (#66)."""
    waiter = _stub(1, 1, model="")
    shadow = decide(actual=None, alt=_pick(waiter, waited_s=-4.0), alt_count=0, reason=REASON_ORDER)
    assert shadow is not None and shadow.alt_wait_ms == 0
    assert shadow.alt_model is None


# --------------------------------------------------------------------------- the counterfactual's own rules
def test_a_pick_looks_across_every_queue_and_orders_by_plain_priority():
    """One fleet-wide queue: the best-ranked waiter anywhere whose rule permits this machine wins, even
    when it is sitting in another machine's heap. `alt_count` counts the *other* candidates, because on
    the row of the request it describes the interesting number is how much else was available."""
    async def _go() -> None:
        with _fleet(_server_row(1), _server_row(2)):
            s1, s2 = _peek(1), _peek(2)
            here = _push(s1, rank=5, allowed=frozenset({1}))
            away = _push(s2, rank=1, allowed=frozenset({1, 2}))
            also = _push(s2, rank=2, allowed=frozenset({1}))
            picked = scheduler_registry.shared_backlog_pick(1)
            assert picked is not None
            best, others = picked.entry, picked.others
            assert best.seq == away.seq, "plain global order, not this machine's heap order"
            assert others == 2, f"{here.seq} and {also.seq} were candidates for this machine too"
            assert best.seq != here.seq

    asyncio.run(_go())


def test_a_pick_keeps_the_machines_admission_rules():
    """#98's model gate and #103's probe window are capability, so the counterfactual agrees with them:
    which models are admissible at all can never show up as a difference between the two picks."""
    async def _go() -> None:
        with _fleet(_server_row(1, single_model=True), _server_row(2, single_model=True)):
            s1, s2 = _peek(1), _peek(2)
            s1._occupy("resident")                       # busy on one model
            resident = _push(s2, rank=1, model="resident", allowed=frozenset({1}))
            _push(s2, rank=0, model="other", allowed=frozenset({1}))
            picked = scheduler_registry.shared_backlog_pick(1)
            assert picked is not None and picked.entry.seq == resident.seq, "#98's gate is kept"

        with _fleet(_server_row(1), _server_row(2)):
            s1, s2 = _peek(1), _peek(2)
            s1.begin_probe("warming")
            _push(s2, rank=1, model="warming", allowed=frozenset({1}))
            live = _push(s2, rank=9, model="ready", allowed=frozenset({1}))
            picked = scheduler_registry.shared_backlog_pick(1)
            assert picked is not None and picked.entry.seq == live.seq, \
                "#103's window is part of 'can this machine serve this waiter now'"

    asyncio.run(_go())


def test_a_pick_drops_queue_shape_including_the_owner_rung():
    """SPEC-P1's owner rung is a queue-shape rule, so a global queue ranks instead: the owner's waiter
    does not win the counterfactual on ownership (#494 lifted it one rung, and one rung is still a
    privilege a plain `rank` order does not carry)."""
    async def _go() -> None:
        with _fleet(_server_row(1)):
            s1 = _peek(1)
            owner = _push(s1, rank=9, user_id=1, allowed=frozenset({1}))
            shared = _push(s1, rank=1, user_id=2, allowed=frozenset({1}))
            picked = scheduler_registry.shared_backlog_pick(1)
            assert picked is not None and picked.entry.seq == shared.seq, \
                "a global queue ranks, and does not rank ownership"
            assert owner.seq != shared.seq

    asyncio.run(_go())


def test_a_waiter_with_no_allowed_rule_is_never_a_candidate():
    """An unknown rule is neither an exclusion nor a guess (#66): inventing eligibility would put a
    machine in the counterfactual that §4 had ruled out for that request. Realtime turns (#270) record
    no rule, which is why they stay out of the counterfactual — asserted here on the only reader of it."""
    async def _go() -> None:
        with _fleet(_server_row(1), _server_row(2)):
            s2 = _peek(2)
            _push(s2, rank=1, allowed=frozenset())       # no rule recorded: not a candidate
            _push(s2, rank=9, allowed=frozenset({2}))    # permitted on another machine only
            assert scheduler_registry.shared_backlog_pick(1) is None, \
                "nothing reachable on this machine is not a verdict"

            granted = _push(s2, rank=0, allowed=frozenset({1}))
            granted.future.set_result(True)              # already handed a slot: no longer waiting
            gone = _push(s2, rank=0, allowed=frozenset({1}))
            gone.cancelled = True                        # #169: departed, still sitting in the heap
            assert scheduler_registry.shared_backlog_pick(1) is None, \
                "a granted or departed waiter is not being held up"

        with _fleet(_server_row(1)):
            scheduler_registry.fail_server(1, ConnectionError("gone"))
            assert scheduler_registry.shared_backlog_pick(1) is None, \
                "a closed machine dispatches nothing, counterfactually included"

    asyncio.run(_go())


# --------------------------------------------------------------------------- the dispatcher books the verdict
def test_a_granted_wait_records_that_the_two_queues_agree():
    """The common case has to be recordable at all, or a report cannot tell "the shadow ran and found
    nothing" from "the shadow never ran"."""
    async def _go() -> None:
        row = _server_row(1)
        with _fleet(row):
            sched = _peek(1)
            slot = await acquire_slot(row, user_id=2, rank=50, model="m")
            waiter = _push(sched, rank=1, allowed=frozenset({1}))
            assert waiter.shadow is None, "nothing has freed a slot yet"
            slot.release()
            assert waiter.shadow is not None and waiter.shadow.verdict == VERDICT_SAME
            assert waiter.shadow.alt_rank is None

    asyncio.run(_go())


def test_the_owners_rung_is_named_on_the_winners_row():
    """SPEC-P1's rung, read from a real freed slot: the owner's waiter takes the slot a global queue
    would rank for a stranger, so the row says which rule filled it (#315's reason, #494's ladder).

    Both waiters are candidates for machine 1 — #497 made the award fleet-wide, so a waiter parked on
    machine 2 whose rule covers machine 1 competes here — and both sit in the ladder's upper band, which
    isolates the one field that separates them: the owner flag. The counterfactual ranks on plain rank
    with no ownership in it, so it still prefers rank 2, and that disagreement is what `owner_pass` means.
    """
    async def _go() -> None:
        row1, row2 = _server_row(1), _server_row(2)
        with _fleet(row1, row2):
            s1, s2 = _peek(1), _peek(2)
            slot = await acquire_slot(row1, user_id=2, rank=50, model="m")
            owner = _push(s1, rank=5, user_id=1, allowed=frozenset({1}))
            away = _push(s2, rank=2, user_id=2, allowed=frozenset({1, 2}))
            slot.release()
            assert owner.future.done() and not away.future.done(), \
                "the owner's rung decides the award; the stranger stays queued"
            assert owner.shadow is not None and owner.shadow.verdict == VERDICT_OWNER_PASS
            assert owner.shadow.alt_rank == 2, "the other waiter beat the owner on rank, not arrival"
            assert s2.queued == 1, "a waiter nobody awarded still counts on the machine that parked it"

    asyncio.run(_go())


def test_the_fleet_award_makes_the_two_queues_agree_on_the_winners_row():
    """#497: the better-ranked waiter parked on another machine now takes this machine's freed slot, so
    the award and the counterfactual name the same request and the winner's row reads `same`.

    Before the award was fleet-wide this exact configuration booked `cross_server` on the local waiter —
    that verdict described a machine that could not see the fleet's line. It is gone, and with it the
    row's alt fields: `same` invents no alternative (#66). The waiter that lost carries nothing, because
    a fleet award passing it over is competition inside one queue, not a machine being kept from it.
    """
    async def _go() -> None:
        row3, row4 = _server_row(3), _server_row(4)
        with _fleet(row3, row4):
            s3, s4 = _peek(3), _peek(4)
            slot = await acquire_slot(row3, user_id=2, rank=50, model="m")
            here = _push(s3, rank=5, user_id=2, allowed=frozenset({3}))
            away = _push(s4, rank=2, user_id=2, allowed=frozenset({3, 4}))
            slot.release()
            assert away.future.done() and not here.future.done(), \
                "SPEC-Q1: the slot went to the better-ranked waiter the fleet queue prefers"
            assert away.shadow is not None and away.shadow.verdict == VERDICT_SAME
            assert away.shadow.alt_rank is None, "`same` describes no alternative"
            assert here.shadow is None, "a waiter passed inside the fleet queue carries no verdict"
            assert s4.queued == 0 and s3.queued == 1, "the depth follows the waiter, not the award"

    asyncio.run(_go())


def test_a_busy_engines_batch_order_is_counted_apart_from_its_gate():
    """#98 keeps the gate and drops the *order*: a busy host handed the slot to the model it is
    batching, ahead of a better-ranked waiter for another model already in flight on it."""
    async def _go() -> None:
        with _fleet(_server_row(1, slots=3, single_model=True), _server_row(2, single_model=True)):
            s1, s2 = _peek(1), _peek(2)
            s1._occupy("x")
            s1._occupy("y")
            s1.current_model = "x"                       # both models in flight, x is the batch
            batched = _push(s1, rank=5, model="x", allowed=frozenset({1}))
            _push(s2, rank=1, model="y", allowed=frozenset({1}))
            s1._dispatch_next()
            assert batched.future.done(), "the batch still dispatches as it does today"
            assert batched.shadow is not None and batched.shadow.verdict == VERDICT_BATCH
            assert batched.shadow.alt_model == "y"

    asyncio.run(_go())


def test_the_family_preference_is_reported_as_the_starvation_trade_it_is():
    """#154 deferred the global queue's pick at a drain point: the churn-versus-fairness question,
    recorded as a rank difference and priced by nothing here."""
    async def _go() -> None:
        with _fleet(_server_row(1, single_model=True), _server_row(2, single_model=True)):
            s1 = _peek(1)
            s1.last_family = "chat"                      # this host just served a chat batch
            _push(s1, rank=1, model="embed-a", family="embed", allowed=frozenset({1}))
            preferred = _push(s1, rank=5, model="chat-a", family="chat", allowed=frozenset({1}))
            s1._dispatch_next()
            assert preferred.future.done(), "#154's preference still acts as it does today"
            assert preferred.shadow is not None and preferred.shadow.verdict == VERDICT_AFFINITY
            assert preferred.shadow.alt_rank == 1

    asyncio.run(_go())


def test_an_idle_machine_now_serves_the_waiter_the_fleet_queue_prefers():
    """#497 removed the under-utilisation #315 existed to measure: a slot freed on an idle machine goes to
    the entitled waiter wherever it parked, so the pass-over it used to book is gone.

    `idle_fill` stays in the vocabulary because rows written before #497 carry it and the ledger column
    still holds it; what no longer exists is a producer. The verdict this configuration now writes is
    `same` — the award and the counterfactual name the same waiter — and the waiter's own wait still
    rides the row, which is the number #315's acceptance bar was built to compare.
    """
    async def _go() -> None:
        with _fleet(_server_row(1), _server_row(2)):
            s1, s2 = _peek(1), _peek(2)
            entitled = _push(s2, rank=1, waited_s=9.0, allowed=frozenset({1, 2}))
            s1._dispatch_next()
            assert s1.active == 1, "the idle machine took the waiter it was allowed to serve"
            assert s2.queued == 0, "and freed the depth it was holding on machine 2 (#497)"
            assert entitled.future.done() and entitled.shadow is not None
            assert entitled.shadow.verdict == VERDICT_SAME
            assert entitled.shadow.alt_rank is None, "`same` names no alternative (#66)"

    asyncio.run(_go())


def test_a_machine_that_cannot_start_the_model_books_no_queue_shape_verdict():
    """The remaining empty slot is a *capability* fact, and the counterfactual knows it too.

    #315's shadow keeps machine capability (#98's gate, #103's probe window, #400's quiet period) and drops
    only queue shape, so a machine held mid-load declines the waiter in both queues and nothing is booked.
    Before #497 this configuration wrote `idle_fill` because the machine's own queue could not fill the
    slot; with the award fleet-wide the pop and the counterfactual decline the same waiter for the same
    reason, which is why `idle_fill` has no producer left — the slot is empty because the engine cannot
    start the model, not because a queue was in the wrong place.
    """
    async def _go() -> None:
        with _fleet(_server_row(1), _server_row(2)):
            s2 = _peek(2)
            s1 = _peek(1)
            s1.begin_probe("warming")                    # #103: no slot may go to this model yet
            entitled = _push(s2, rank=1, waited_s=9.0, model="warming", allowed=frozenset({1, 2}))
            s1._dispatch_next()
            assert s1.active == 0, "a machine mid-load grants nothing"
            assert not entitled.future.done()
            assert entitled.shadow is None, (
                "a capability hold is not a queue-shape disagreement (#315 keeps capability in both "
                "queues); booking `idle_fill` here would blame the queue for the engine")
            assert s2.queued == 1

    asyncio.run(_go())


def test_a_caller_parked_paying_a_hold_here_books_no_idle_fill():
    """#606: the residency hold the pops screen out is a screen the counterfactual applies too.

    `router.example` booked `idle_fill` on **343 of 990** evaluated awards in 24 h, 342 of them naming a model
    resident on the very machine being asked — the conversation a residency hold is about, not capacity
    that went unused. The shape is this one: the caller is in the fleet's line and *cannot* be given the
    slot yet (#473 item 1), and #473's price bound makes the machine decline to hold that slot for longer
    than one served turn (`owes_s` past `conv_residency_grace_s`, no runtime EWMA to price it against).
    The pop therefore returns nothing — while the counterfactual, which asked only `allowed` and
    `_may_take`, still named that same caller. So the row of the caller the machine is deliberately
    waiting for recorded a slot going unused *elsewhere in the fleet*: the opposite sign of what happened.

    Screening it makes the two picks decline the same waiter for the same reason, which is what #497 had
    already ruled for a capability hold.
    """
    async def _go() -> None:
        with _fleet(_server_row(1), _server_row(2)):
            s1 = _peek(1)
            now = time.monotonic()
            parked = _push(s1, rank=1, waited_s=9.0, allowed=frozenset({1, 2}))
            parked.stand = ResidencyStand(server_id=1, arrived_at=now, until=now + 30.0,
                                          cap_at=now + 30.0)
            assert s1._stand_head() is None, "one slot for 30 s costs more than a turn: the price bound"

            s1._dispatch_next()
            assert s1.active == 0, "the machine served nothing"
            assert not parked.future.done(), "and the parked caller is still parked (#473 item 1)"
            assert parked.shadow is None, (
                "its row must not claim a slot it was refused elsewhere in the fleet: the machine it is "
                "paying at chose not to hold, and no award was missed")
            assert s1.queued == 1, "a held waiter still counts as depth on the machine holding it"

    asyncio.run(_go())


def test_a_rival_that_took_a_held_turn_books_same_not_cross_server():
    """The same screen's other face: the row of the request that *won* the turn.

    When the machine declines to hold its next slot for the parked caller — #473's price bound, the hold is
    worth at most one served turn — the pop skips the held waiter and grants the turn to whoever is next,
    however much worse their rank. Before #606 the counterfactual still named the parked caller as what the
    fleet queue would have handed this machine, the two picks differed, the reason was plain order, and the
    winner's row booked `cross_server`: a verdict that means "a better-ranked waiter was sitting in
    **another machine's** queue". It was sitting in *this* machine's queue, parked there on purpose by the
    residency rule, and the winner's own row blamed queue shape for a wait the machine chose. That is how
    the small `cross_server` counts in a current window are made.

    With the screen applied the two picks name the same waiter, so the row reads `same` and invents no
    alternative (#66) — and the parked caller carries no verdict either, because a machine that declined
    to hold its own slot did not pass it over in a queue.
    """
    async def _go() -> None:
        row1, row2 = _server_row(1), _server_row(2)
        with _fleet(row1, row2):
            s1, s2 = _peek(1), _peek(2)
            now = time.monotonic()
            slot = await acquire_slot(row1, user_id=2, rank=50, model="m")
            parked = _push(s1, rank=1, waited_s=9.0, allowed=frozenset({1, 2}))
            parked.stand = ResidencyStand(server_id=1, arrived_at=now, until=now + 30.0,
                                          cap_at=now + 30.0)
            rival = _push(s2, rank=5, waited_s=1.0, allowed=frozenset({1, 2}))
            assert s1._stand_head() is None, "the price bound yields the turn to the worse-ranked rival"

            slot.release()
            assert rival.future.done(), "the held waiter is skipped by every pop, not by this screen"
            assert not parked.future.done(), "the hold still holds on machine 1"
            assert rival.shadow is not None and rival.shadow.verdict == VERDICT_SAME, \
                "the winner and the counterfactual name the same waiter"
            assert rival.shadow.alt_rank is None, "`same` names no alternative (#66)"
            assert parked.shadow is None, "the parked caller was not passed over by any queue"

    asyncio.run(_go())


def test_the_verdict_the_award_booked_is_the_one_that_stands():
    """A waiter marked at the dispatch that granted it is not re-marked by a later dispatch elsewhere:
    the first thing one queue did with this request is the fact worth reading.

    Under #497 the awarding machine and the parking machine can differ, so two dispatches can now touch one
    waiter's row — machine 2 freeing its own slot after machine 1 had already served that waiter. The
    first-verdict-wins rule in `_note_backlog_shadow` is what keeps the row describing the award it won.
    """
    async def _go() -> None:
        with _fleet(_server_row(1), _server_row(2)):
            s1, s2 = _peek(1), _peek(2)
            owner = _push(s2, rank=5, user_id=1, waited_s=4.0, allowed=frozenset({1, 2}))
            _push(s2, rank=2, user_id=2, waited_s=4.0, allowed=frozenset({1}))
            s1._dispatch_next()                          # machine 1 awards the owner on its rung
            first = owner.shadow
            assert first is not None and first.verdict == VERDICT_OWNER_PASS
            s2._dispatch_next()                          # the parking machine re-runs its dispatcher
            s1._dispatch_next()
            assert owner.shadow is first, "re-marking would report the last dispatch, not the award"

    asyncio.run(_go())


def test_the_switch_off_asks_nothing_and_records_nothing():
    """Off is not a different answer — it is no question, so `QueueEntry.shadow` stays None and the
    columns stay NULL, which reads *not evaluated* rather than *the two queues agree* (#66). The award
    itself is unaffected: #497's fleet pick runs identically either way."""
    async def _go() -> None:
        row = _server_row(1)
        with _settings(backlog_shadow_enabled=False), _fleet(row, _server_row(2)):
            s1, s2 = _peek(1), _peek(2)
            slot = await acquire_slot(row, user_id=2, rank=50, model="m")
            winner = _push(s2, rank=1, allowed=frozenset({1}))
            _push(s1, rank=5, allowed=frozenset({1}))
            slot.release()
            assert winner.future.done(), "the fleet queue dispatches with the shadow off too"
            assert winner.shadow is None
            s1._dispatch_next()
            assert winner.shadow is None

    asyncio.run(_go())


def test_routing_is_identical_with_the_shadow_on_and_off():
    """The phase's acceptance condition on the dispatch path: who takes each freed slot, how many slots
    are granted, and how many waiters remain, are the same either way — the verdict is a record."""
    async def _scenario(*, shadow: bool) -> tuple[int, int, bool]:
        row = _server_row(1)
        with _settings(backlog_shadow_enabled=shadow), _fleet(row):
            sched = _peek(1)
            slot = await acquire_slot(row, user_id=2, rank=50, model="m")
            owner = _push(sched, rank=9, user_id=1, allowed=frozenset({1}))
            _push(sched, rank=1, user_id=2, allowed=frozenset({1}))
            _push(sched, rank=5, user_id=2, allowed=frozenset({1}))
            slot.release()
            granted = (sched.active, sched.queued, owner.future.done())
            sched.release("m")
            return (granted[0], sched.queued, owner.future.done())

    on, off = asyncio.run(_scenario(shadow=True)), asyncio.run(_scenario(shadow=False))
    # The ladder, not the owner pass (#494): two slots freed, and both went to the strangers' ranks 1
    # and 5 — Owner Low is the bottom rung, so the owner's rank-9 waiter is still queued. What the
    # assertion is really about is that the shadow moved nothing: the two runs agree.
    assert on == off == (1, 1, False), "the shadow on and off dispatch identically"


# --------------------------------------------------------------------------- the verdict reaches the caller
@pytest.mark.slow  # long set (#354): >= 1 s measured — this wait runs out on a real queue timer
def test_a_wait_that_ran_out_with_every_allowed_machine_busy_carries_no_verdict():
    """`queue_timeout` still answers the client exactly as before; what changed is what it can say.

    The verdict used to ride this refusal because machine 11 had freed a slot its own queue could not
    fill — `idle_fill` naming the machine that let an entitled waiter starve (#315's whole reason to
    exist). #497 removed that producer: machine 11 now serves the waiter machine 12 parked, so the only
    way a wait runs out is that **every** machine the request was allowed to use stayed busy, which is a
    capacity fact and not a disagreement between two queues. The row therefore reads *not evaluated*
    (#66) rather than inventing a counterfactual that would have answered it.
    """
    async def _go() -> None:
        row1, row2 = _server_row(11), _server_row(12)
        with _settings(queue_wait_timeout_s=1.5), _fleet(row1, row2):
            held_here = await acquire_slot(row1, user_id=2, rank=50, model="m")
            held_there = await acquire_slot(row2, user_id=2, rank=50, model="m")
            waiting = asyncio.create_task(
                acquire_slot(row2, user_id=2, rank=50, model="m", allowed=frozenset({11, 12}))
            )
            await asyncio.sleep(0.1)                     # parked on 12, allowed on both
            with pytest.raises(OpenAIAPIError) as exc:
                await waiting
            assert exc.value.status == 504 and exc.value.code == "queue_timeout"
            assert getattr(exc.value, "shadow", "absent") == "absent", (
                "both allowed machines stayed busy all the way to the deadline: there is no award the "
                "two queues disagree about, so the refusal is the plain 504, not a #315 `QueueRefusal`")
            assert exc.value.to_response().status_code == 504, "the client-facing answer is unchanged"
            assert exc.value.to_anthropic_response().status_code == 500, \
                "#312's relay on the other door: 504 collapses to api_error there, as any router 5xx does"
            held_here.release()
            held_there.release()

    asyncio.run(_go())


def test_a_granted_wait_carries_its_verdict_on_the_slot():
    """The served row keeps the fact #315's acceptance bar needs: who the shared backlog preferred over
    this request, and how long that one had already waited — the two waits it compares.

    Machine 13 freed its slot and handed it to the owner's waiter on SPEC-P1's rung, while one fleet-wide
    queue ordering on plain rank would have served the stranger parked on machine 14 — the award is
    fleet-wide since #497, so the two queues now disagree about *who*, which is what the row says.
    """
    async def _go() -> None:
        row1, row2 = _server_row(13), _server_row(14)
        # A short wait cap: if the award goes to the wrong waiter this test should say so in seconds,
        # not after the 600 s default runs out (#409) and looks like a hang.
        with _settings(queue_wait_timeout_s=2.0), _fleet(row1, row2):
            s2 = _peek(14)
            held = await acquire_slot(row1, user_id=2, rank=50, model="m")
            _push(s2, rank=2, user_id=2, waited_s=6.0, allowed=frozenset({13, 14}))
            waiting = asyncio.create_task(
                acquire_slot(row1, user_id=1, rank=5, model="m", allowed=frozenset({13}))
            )
            await asyncio.sleep(0.1)
            held.release()
            slot = await waiting
            assert slot.shadow is not None and slot.shadow.verdict == VERDICT_OWNER_PASS
            assert slot.shadow.alt_rank == 2 and slot.shadow.alt_wait_ms >= 6000, \
                "the plain-rank queue preferred the stranger that had already waited 6 s"
            assert slot.shadow.alt_count == 1, "one other waiter was eligible on this machine"
            assert slot.server_id == 13, "the grant is machine 13's capacity"
            assert s2.queued == 1, "the waiter nobody awarded still counts where it parked"

    asyncio.run(_go())


def test_a_non_blocking_grab_and_a_queue_full_ask_nothing():
    """Nothing was held up in either case, so neither carries a verdict: a slot taken without queueing,
    and a refusal issued before anything was enqueued, are both *not evaluated* (#66)."""
    async def _go() -> None:
        row = _server_row(15)
        with _settings(queue_global_depth=1), _fleet(row):
            sched = _peek(15)
            held = await acquire_slot(row, user_id=2, rank=50, model="m")
            assert held.shadow is None
            _push(sched, rank=1, allowed=frozenset({15}))
            with pytest.raises(Exception) as exc:
                await acquire_slot(row, user_id=2, rank=9, model="m", allowed=frozenset({15}))
            assert not isinstance(exc.value, QueueRefusal)
            assert getattr(exc.value, "shadow", "absent") == "absent"
            held.release()

    asyncio.run(_go())


# --------------------------------------------------------------------------- the ledger columns
async def _rows(model: str) -> list[RequestLog]:
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model)
        )).all()
    return list(rows)


def test_a_refusal_row_can_carry_the_verdict_that_ended_the_wait():
    """The recorder is where the five columns land on a refusal row — the verdict beside the wait it
    describes — and a refusal that never waited writes nothing."""
    uid = uuid.uuid4().hex[:8]
    model = f"sb-refuse-{uid}"
    shadow = BacklogShadow(VERDICT_IDLE_FILL, 4, 4_200, "chat-x", 2)

    async def _go() -> None:
        principal = anonymous_principal("127.0.0.1")
        _record_refusal(principal, model, None, status=504, error_class="queue_timeout",
                        request_priority=None, streamed=False, queue_wait_ms=60_000,
                        backlog_shadow=shadow)
        _record_refusal(principal, model, None, status=503, error_class="queue_full",
                        request_priority=None, streamed=False)
        rows = await _rows(model)
        timed_out = next(r for r in rows if r.error_class == "queue_timeout")
        full = next(r for r in rows if r.error_class == "queue_full")
        assert timed_out.server_id is None, "#133's refusal semantics are untouched"
        assert timed_out.backlog_verdict == VERDICT_IDLE_FILL
        assert timed_out.backlog_alt_rank == 4 and timed_out.backlog_alt_wait_ms == 4_200
        assert timed_out.backlog_alt_model == "chat-x" and timed_out.backlog_alt_count == 2
        assert timed_out.queue_wait_ms == 60_000
        for column in BACKLOG_COLUMNS:
            assert getattr(full, column) is None, f"{column} written where nothing was weighed (#66)"

    asyncio.run(_go())


def test_the_requests_listing_carries_the_six_fields():
    """The shadow period is read through this endpoint (#344's shape): the verdict beside the wait it
    was measured against, so `backlog_alt_wait_ms` and `queue_wait_ms` can be compared per row — and
    beside #397's `backlog_alt_startable`, which is what makes an `idle_fill` row say whether the
    machine was under-used or idle for a reason."""
    uid = uuid.uuid4().hex[:8]
    model = f"sb-list-{uid}"

    async def _go() -> None:
        principal = anonymous_principal("127.0.0.1")
        _record_refusal(principal, model, None, status=504, error_class="queue_timeout",
                        request_priority=None, streamed=False, queue_wait_ms=3_000,
                        backlog_shadow=BacklogShadow(VERDICT_OWNER_PASS, 2, 900, None, 0, "loadable"))
        await flush_logs()
        factory = get_session_factory()
        async with factory() as session:
            listed = await analytics.recent_requests(
                session, since=utcnow() - timedelta(hours=1), limit=200)
        row = next(r for r in listed if r["model"] == model)
        assert row["backlog_verdict"] == VERDICT_OWNER_PASS
        assert row["backlog_alt_rank"] == 2 and row["backlog_alt_wait_ms"] == 900
        assert row["backlog_alt_model"] is None and row["backlog_alt_count"] == 0
        assert row["backlog_alt_startable"] == "loadable", "#397: could this machine have begun it?"
        assert row["queue_wait_ms"] == 3_000
        assert row["anonymous"] is True, "#208: a keyless row is nobody's identity, so never masked"

    asyncio.run(_go())


# --------------------------------------------------------------------------- the migration
def _revision_module():
    spec = importlib.util.spec_from_file_location(
        "backlog_shadow_migration", os.path.join(VERSIONS_DIR, BACKLOG_REVISION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_database_written_before_the_columns_upgrades_to_rows_that_read_null(tmp_path):
    """Round trip on the revision's own operation: an old row reads NULL — *no comparison was made* —
    and a new row can store a meaningful zero rank and zero wait (#66). Downgrade drops all five."""
    module = _revision_module()
    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'backlog.db'}"))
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
        for name in SHARED_BACKLOG_COLUMNS:
            assert name in columns and columns[name]["nullable"] is True, name
        assert "backlog_alt_startable" not in columns, \
            "#397's column belongs to #397's revision, not this one"
        assert conn.execute(sa.text(
            "SELECT backlog_verdict, backlog_alt_rank FROM requestlog WHERE id = 1"
        )).all() == [(None, None)], "a pre-#315 row read back as a verdict"
        conn.execute(sa.text(
            "INSERT INTO requestlog (id, model_requested, status, backlog_verdict,"
            " backlog_alt_rank, backlog_alt_wait_ms, backlog_alt_count)"
            " VALUES (2, 'new/row', 504, 'idle_fill', 0, 0, 0)"
        ))
        conn.commit()
        assert conn.execute(sa.text(
            "SELECT backlog_alt_rank, backlog_alt_wait_ms FROM requestlog WHERE id = 2"
        )).all() == [(0, 0)], "a zero wait is distinguishable from an unasked question"

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        conn.commit()
        left = {c["name"] for c in inspect(conn).get_columns("requestlog")}
        assert not (left & set(BACKLOG_COLUMNS)), "downgrade left a column the code no longer reads"


# --------------------------------------------------------------------------- the knob
def test_the_knob_is_runtime_editable_and_demoted_like_the_other_shadows():
    """A switch for an instrument that acts on nothing is not a first-week knob (#251's tier), and it
    belongs on the queueing card because its subject is the queue itself."""
    assert "backlog_shadow_enabled" in RUNTIME_SETTINGS
    assert "backlog_shadow_enabled" in settings_catalog.ADVANCED_KEYS
    assert Settings.model_fields["backlog_shadow_enabled"].default is True, \
        "the shadow must accrue by default: the acting half needs evidence, not a guess"
    queueing = next(g for g in settings_catalog.ROUTING_GROUPS if g[0] == "queueing")
    assert "backlog_shadow_enabled" in queueing[3]
    assert settings_catalog.SETTING_MEANINGS["backlog_shadow_enabled"]
