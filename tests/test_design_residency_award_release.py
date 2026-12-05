"""**SPEC-H4** — a residency hold belongs to the machine that will dispatch (#572).

Design test (#510, #572): the ruling is the specification, and a red test here means the router does not
do what was asked, not that a test got stale.

Ruled in `docs/routing-principles.md`:

    A residency hold belongs to the machine that will dispatch, so when the fleet's queue hands a waiter a
    slot on a different box, the hold is asked again of that box: the slot is given back before the wait and
    the caller stands in the new machine's queue, at its own arrival, until the hold ends — one re-ask per
    request, inside one hold ceiling.

**Decides:** a virtual pool and a direct `server/model` spelling are held the same way — which machine serves
decides the ask, not how the model was named. — #531, #532

#531 built the *re-ask* and #532 built the *record*. What neither built was the end of a hold the award
moved, and that is the half #572 closes. A `ResidencyStand` binds one machine (`stand.server_id`), and
`ServerScheduler._stand_owed` is deliberately blind to it on every other machine: a stand owed to box A says
nothing about box B's pair, so B has always been free to award the same waiter (SPEC-Q1's fleet award). The
caller, though, could not take the grant. It was inside `_await_residency_hold`, in `proxy/router.py`, and it
paid the rest of A's hold before it ever reached `acquire_slot`'s await of the slot — while B's slot sat
occupied and idle, because B had already popped this waiter out of the line.

Measured on `router.example` over the 24 h of the new build (2026-12-04, 3,101 rows): 163 rows paid a residency hold,
8,909 s in total, and 4,562 s of that — 51 % — was paid against `box-anon` by requests the award then
served on `box-anon` or the 3090. On 37 of those rows no machine was ever re-asked, because the box that
granted them runs no residency at all, so #531's correction had nothing to correct: the wait was simply
finished, and then thrown away. That is the cost this file's first test forbids.

Two readings, and the second is the one that keeps the first honest. #572 is plumbing under a ruling that
already exists, so it must not become a way to pay less for a hold that *is* defending the machine that will
serve: SPEC-F2's stand still binds its box, and `_stand_head` still refuses to hand a freed slot to
lower-ranked traffic while the best candidate for it is mid-hold **there**. The control asserts that a grant
by the box the hold is about leaves the stand untouched.

The last two tests are #587's witnesses for the halves of the same ruling the release did not settle. A
caller the award re-homes is sent back through the queue with the stand the re-ask produced, and SPEC-H4
says that re-entry takes **its own arrival** — the first test pins that the place it waited for survives
the move, measured against a stranger that joined the line in between. The re-entry is also a normal
admission, so #342's per-credential bound and #393's fleet bound still answer it: the second test pins that
a held caller is refused at the door rather than let back in on the strength of a hold it has already paid,
which is the refusal `proxy/router.py` treats as #314's hop to the next candidate.

Measured at the scheduler rather than over HTTP, as `tests/test_design_queue_shape.py` measures the queue's
shape: the release is a fact about the line and the award, and a client and an engine would only blur it. The
machinery is the production one — `scheduler_registry`, the fleet `WaitQueue` (#393), `acquire_slot` — so a
green run here is a statement about the shipped dispatcher. The caller-side half (the hold-await returning
`residency_declined_by: award-elsewhere`, and `queue_wait_ms` measured from the grant) is the request-level
witness `tests/test_residency_profile_rehome.py::test_a_hold_the_award_moves_off_its_box_ends_at_the_grant`,
because those are facts about a row, and a row only exists over HTTP.
"""
from __future__ import annotations

import asyncio
import time
import uuid

import pytest

from buncha_ai.routing.scheduler import ResidencyStand, scheduler_registry
from sim_fleet import admin_id, bare_server, drop_waiters, park_waiter, patched_settings, wait_scheduler

pytestmark = pytest.mark.slow


def _uid() -> str:
    return uuid.uuid4().hex[:6]


async def test_a_hold_ends_when_the_award_serves_the_caller_elsewhere() -> None:
    """SPEC-H4's released half: a slot granted on another box ends this caller's hold at that instant.

    The shape in one sentence: the caller is parked at the residency box, its hold is owed there, and the
    fleet's queue hands it the other box's freed slot — so the pair it is waiting for will not serve it, and
    the seconds it goes on paying defend nothing. The release is what #572 adds; the award that moves it is
    #497's, and the stand that makes the place worth holding is #473 item 1's.
    """
    uid = _uid()
    admin = await admin_id()
    residency_box = await bare_server(admin, f"h4-held-{uid}", max_concurrent=1)
    serve_box = await bare_server(admin, f"h4-serve-{uid}", max_concurrent=1)
    sched_held = scheduler_registry.get(residency_box)
    sched_serve = scheduler_registry.get(serve_box)

    assert sched_held.try_acquire("m"), "the residency box must be busy for this shape"
    assert sched_serve.try_acquire("m"), "the serving box must have a slot to free"

    now = time.monotonic()
    # A hold with most of its figure still in front of it: this is the population the measurement found, not
    # a wait that was about to end by itself. `wake` is what `proxy/router.py` builds for its own hold-await;
    # here the test holds the stand so it can read the stamp the granting machine writes.
    stand = ResidencyStand(server_id=residency_box.id, arrived_at=now,
                           until=now + 30.0, cap_at=now + 30.0,
                           reask_at=now + 0.25, wake=asyncio.Event())
    caller = await park_waiter(residency_box, user_id=admin, rank=2, model="m",
                               allowed=frozenset({residency_box.id, serve_box.id}),
                               tag="held-caller", stand=stand)
    await wait_scheduler(residency_box.id, lambda s: s.queued == 1, message="held caller parked")
    assert stand.granted_elsewhere_at is None, "a stand is stamped only when something moves its caller"

    sched_serve.release("m")  # an engine frees on a machine this waiter is allowed on
    try:
        assert await caller.result(timeout=2.0) == "granted", (
            "SPEC-Q1's award did not reach a waiter whose stand binds another machine: "
            "`_stand_owed` is machine-local by ruling, so this waiter was eligible here")
        # The fact the caller's hold-await acts on, written by the machine that dispatched.
        assert stand.granted_elsewhere_at is not None, (
            "#572: the granting machine did not name the instant this caller may leave, so its hold-await "
            "pays the rest of a wait for a pair that will not serve it")
        assert stand.wake.is_set(), (
            "#572: the release was a fact on the stand but not a signal, so the caller learns it at its next "
            "poll slice instead of at the grant")
        # The hold is not opened or shortened by the award: it still binds the box it was priced against, and
        # only the caller's own hold-await decides what it was worth. `open` stays False here because opening
        # it would make this waiter a candidate for the residency box's next turn as well.
        assert stand.server_id == residency_box.id, "the award moved the caller; it did not move the hold"
        assert not stand.open, "the stand is released by its holder, not by the machine that served"
        assert sched_serve.active == 1, "the slot that freed is the one this caller was granted"
        # The residency box stops holding a place for a waiter that is no longer in the line: its rank
        # reservation goes away because the waiter left, which is the only way A's next turn can be served
        # to somebody else rather than reserved for a caller that has gone.
        await wait_scheduler(residency_box.id, lambda s: s.queued == 0, timeout=2.0,
                             message="the residency box still counts a place for a waiter the award moved")
    finally:
        await drop_waiters(caller)


async def test_a_hold_still_binds_the_machine_that_is_going_to_serve() -> None:
    """The control, and the reason the first test is not a licence to pay less: SPEC-F2's hold is untouched.

    Same stand, same rank, one difference — the machine that frees the slot **is** the machine the hold is
    about. Then the hold is worth having, `_stand_owed` is true, the pops must skip this waiter while the
    hold is owed, and `_stand_head` holds the freed slot for it rather than serving lower-ranked traffic out
    of turn. Nothing is stamped, and the grant comes when the hold ends.
    """
    uid = _uid()
    admin = await admin_id()
    box = await bare_server(admin, f"h4-binds-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(box)
    assert sched.try_acquire("m"), "the box must be busy while its own caller waits"

    now = time.monotonic()
    stand = ResidencyStand(server_id=box.id, arrived_at=now, until=now + 0.4,
                           cap_at=now + 30.0, reask_at=now + 0.25, wake=asyncio.Event())
    caller = await park_waiter(box, user_id=admin, rank=2, model="m",
                               allowed=frozenset({box.id}), tag="own-holder", stand=stand)
    await wait_scheduler(box.id, lambda s: s.queued == 1, message="holder parked at its own box")

    sched.release("m")  # the box the hold is about frees its slot
    await asyncio.sleep(0.05)  # a dispatch would have run by now
    assert not caller.outcome_settled(), (
        "SPEC-F2: the machine whose own residency hold this waiter is paying gave the freed turn away while "
        "the hold was still owed")
    assert sched.active == 0, "the slot is held for the holder rather than occupied out of turn"
    assert stand.granted_elsewhere_at is None, (
        "#572's release fired on the machine the hold is about: the release is for a caller the award moved, "
        "not for every caller that happens to be granted")

    # What the caller's own hold-await does when its re-ask finds the pair free: open the stand, name the
    # instant it opened, and re-run the dispatcher, because nothing else will notice (#473 item 1's
    # `redispatch`).
    stand.open = True
    stand.opened_at = time.monotonic()
    sched.redispatch()
    try:
        assert await caller.result(timeout=2.0) == "granted", (
            "the held caller did not get the turn its own box reserved for it when its hold ended")
        assert stand.granted_elsewhere_at is None, "the reservation was honoured, not released"
        assert sched.active == 1, "the box that owes the turn is the box that serves it"
    finally:
        await drop_waiters(caller)


def _stand_entry(sched, stand: ResidencyStand):
    """The live queue entry a parked waiter is standing as, found by the stand it carries."""
    found = [e for e in sched.wait_queue.waiting() if e.stand is stand]
    assert len(found) == 1, f"expected one waiter standing as this stand, found {len(found)}"
    return found[0]


async def test_a_reheld_caller_re_enters_the_line_at_the_arrival_it_asked_at() -> None:
    """SPEC-H4's "at its own arrival" half, measured at the line (#587 item 2).

    The re-ask sends the caller back through `acquire_slot` with a stand, and the ruling says that re-entry
    takes the arrival the hold began at — not the instant the hold ended. `routing/scheduler.py` reads
    `stand.arrived_at` into `enqueue_time` for exactly this reason. Measured against a stranger that joined
    the line in between, on the same rung, the two readings give opposite winners: timed by its arrival the
    re-entering caller is first; timed by the clock it arrives last, and the stranger takes the turn.

    This is the fact the live 24 h read of 2026-12-05 is full of — 208 paid holds, 161 of them overtaken at
    least once while they waited — and the existing witnesses only prove the *first* admission keeps its
    arrival. A hold that also costs a caller its place in the line is a hold charged twice, which is what
    #570's cost question and #438's pricing question both need settled before they can be answered.
    """
    uid = _uid()
    admin = await admin_id()
    box = await bare_server(admin, f"h4-reenter-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(box)
    assert sched.try_acquire("m"), "the residency box must be busy for a re-entry to have to queue"

    # A stranger arrived at this box while our caller was still being moved and held elsewhere. Same rung,
    # so arrival alone decides between them.
    stranger = await park_waiter(box, user_id=admin, rank=2, model="m",
                                 allowed=frozenset({box.id}), tag="later-stranger")
    await wait_scheduler(box.id, lambda s: s.queued == 1, message="stranger parked at the residency box")
    [ahead] = [e for e in sched.wait_queue.waiting() if e.stand is None]

    # The caller arrived five seconds before that stranger — that is the arrival its first ask saw — and is
    # only now coming back into the line, still owing the hold.
    now = time.monotonic()
    stand = ResidencyStand(server_id=box.id, arrived_at=ahead.enqueue_time - 5.0,
                           until=now + 0.4, cap_at=now + 30.0, reask_at=now + 0.25,
                           wake=asyncio.Event())
    held = await park_waiter(box, user_id=admin, rank=2, model="m",
                             allowed=frozenset({box.id}), tag="re-entering", stand=stand)
    await wait_scheduler(box.id, lambda s: s.queued == 2, message="both standing at the residency box")

    entry = _stand_entry(sched, stand)
    assert entry.enqueue_time == stand.arrived_at, (
        f"#473 item 1 / SPEC-H4: the re-entry was timed by the clock ({entry.enqueue_time:.3f}) instead "
        f"of by the arrival the hold began at ({stand.arrived_at:.3f}), so a caller the award moved lost "
        "the place it had already waited for")

    sched.release("m")  # the box the hold is about frees its slot
    await asyncio.sleep(0.05)
    assert not stranger.outcome_settled(), (
        "SPEC-F2 handed the freed turn to a stranger that arrived later, because the re-entering holder "
        "was ranked by the instant it re-entered rather than by when it asked")
    assert sched.active == 0, "the slot is the holder's turn, not somebody else's"
    assert stand.granted_elsewhere_at is None, "this is the box the hold is about, so #572 does not apply"

    stand.open = True
    stand.opened_at = time.monotonic()
    sched.redispatch()
    try:
        assert await held.result(timeout=2.0) == "granted", (
            "the holder kept the place on the ladder and then did not get the turn it was holding for")
        assert not stranger.outcome_settled(), "the stranger took a turn that belonged to the holder"
    finally:
        await drop_waiters(stranger, held)


async def test_a_residency_reentry_is_still_an_admission_and_the_depth_bound_answers_it() -> None:
    """#342 bounds the re-entry too: a held caller is refused at the door, not let back in (#587 item 4).

    SPEC-H4 gives the re-entry a place in the queue, and the depth bounds are asked of every arrival that
    has to wait (#393's fleet line, #342's share of it). A stand is a claim on a *pair*, not a guarantee of
    a place in the line, and #439's premise is that a hold spends no engine capacity — so a caller whose own
    credential has filled its line is refused exactly as an ordinary arrival is, and `proxy/router.py`
    turns that refusal into #314's hop to the next candidate rather than an answer. A re-entry that quietly
    took a place would make one caller's hold cost depth the whole fleet is bounded by.

    The shape is the re-entry itself: the slot has been given back, the hold is owed, and the caller comes
    back to the box with its stand. The box is busy, the key's other waiter is standing there, and the
    bound is one.
    """
    uid = _uid()
    admin = await admin_id()
    box = await bare_server(admin, f"h4-rebind-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(box)
    assert sched.try_acquire("m"), "the residency box must be busy for the caller to re-enter a queue"

    key = 4751
    with patched_settings(queue_per_key_depth=1):
        own_line = await park_waiter(box, user_id=admin, rank=4, model="m",
                                     allowed=frozenset({box.id}), key_id=key, tag="same-key")
        await wait_scheduler(box.id, lambda s: s.queued == 1, message="the key's own waiter parked")

        now = time.monotonic()
        stand = ResidencyStand(server_id=box.id, arrived_at=now, until=now + 30.0,
                               cap_at=now + 30.0, reask_at=now + 0.25, wake=asyncio.Event())
        reentry = await park_waiter(box, user_id=admin, rank=2, model="m",
                                    allowed=frozenset({box.id}), key_id=key, stand=stand,
                                    tag="re-entry")
        assert await reentry.result(timeout=2.0) == (503, "queue_full"), (
            "#342's bound did not answer the residency re-entry: a caller held a place in the fleet's "
            "line on the strength of a hold it had already paid, which is #342's defect wearing "
            "SPEC-H4's coat")

    assert not own_line.outcome_settled(), "the refusal still took the same credential's other place"
    assert sched.queued == 1, "the refused re-entry left an entry in the line"
    assert sched.active == 1, "a refused re-entry spent the box's slot as well"
