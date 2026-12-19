"""#876: a walk that arrives at a full machine walks **on**, it does not join that machine's line.

Design ruling (maintainer, 2026-12-19, option A, #876 comment 27090), quoted because the wording is the
spec and the build has to be answerable to it:

    if theres a free machine, a new request should hit it, unless theres some residency pinning

    unless theres some kind of compelling reason to hold it for a server, then it makes no sense to wait

SPEC-Q2 already says *"a request is queued only where no eligible candidate can begin it this instant"*,
and since #314 the router has honoured it by reordering the candidates **before the first grab**
(`_prefer_startable`). #870 measured what the gap between those two instants costs: two arrivals scored in
the same instant both see the same free slot, both rank the same machine first, one takes it, and the other
joins that machine's queue for 903 ms while a second machine sits with a scheduler it was never given. Six
stacked rounds in forty-four. The order was true when it was built and false by the time it was walked, and
nothing re-read it. So #876 re-reads it at the one instant the answer is acted on: after the grab fails and
before the line is joined (`proxy/router.py::_park_is_owed_elsewhere`, with `routing/scheduler.py::
acquire_slot` raising `StartableElsewhere`).

**Why these tests are here rather than beside #314's.** Two files already witness SPEC-Q2 and neither can
hold this rule:

* `tests/test_start_now_admission.py` measures the predicate and the sort. A sort is a statement about a
  list built before the walk, so it cannot express "the order said this machine, and the machine says no".
* `tests/test_design_start_now.py` measures the same rule on booted engines, and its claim 5 does reach the
  new code end to end — but only with arrivals that race, because staleness is a timing fact and #226 rules
  that a rig may not assume one. So the parts of #876 that are *decisions* — what counts as headroom, which
  candidate may be stepped past, which caller is never asked — are pinned here, where each clause has its
  own mutation.

What the queue does with a *park* is not this file's subject: `tests/test_key_waiting_bound.py`,
`tests/test_client_cancel.py` and `tests/test_request_patience.py` own the depth bounds, the disconnect
watch and the patience ceiling. Every test below that parks a waiter does so to show the fall-through did
**not** happen — and those are the ones that matter most, because SPEC-Q2's other half is *"a busy candidate
stays a fallback"*. The ruling is "step past when you can, park when you cannot", not "never queue", and
`tests/test_design_start_now.py`'s claim 3 keeps the mutation that turns this into a refusal red.
"""
from __future__ import annotations

import asyncio
import contextlib
import time

from buncha_ai.config import get_settings
from buncha_ai.models import ConnectMode, ModelStatus, Server, ServerModel
from buncha_ai.proxy.errors import OpenAIAPIError
from buncha_ai.proxy.route_gaps import route_gaps
from buncha_ai.proxy.router import Choice, _held_for_this_pair, _park_is_owed_elsewhere
from buncha_ai.routing.conversation import ConvIdentity
from buncha_ai.routing.residency import residency_planner
from buncha_ai.routing.scheduler import (
    ResidencyStand,
    StartableElsewhere,
    acquire_slot,
    scheduler_registry,
)

PATH = "/v1/chat/completions"
MODEL = "m876"


# --------------------------------------------------------------------------- fixtures
def _server(server_id: int, *, residency: bool = False) -> Server:
    """An unpersisted row: both readers here consult only `id`, which is what the registry keys on."""
    return Server(
        id=server_id, owner_id=1, name=f"spread-{server_id}", connect_mode=ConnectMode.direct,
        engine_url="http://127.0.0.1:9", max_concurrent=1, residency_enabled=residency,
    )


def _row(server_id: int, status: ModelStatus = ModelStatus.ready) -> ServerModel:
    return ServerModel(server_id=server_id, model_id=MODEL, status=status)


def _choice(server_id: int, *, status: ModelStatus = ModelStatus.ready, residency: bool = False) -> Choice:
    return Choice(_server(server_id, residency=residency), MODEL, _row(server_id, status))


@contextlib.contextmanager
def _scratch(server: Server, *, busy: bool = False):
    """A live scheduler for a machine that does not exist, dropped afterwards.

    The ids come from a block no other test uses (990 200–990 230; #314's file takes 990 000–990 060), and
    the last test in this file is the guard that nothing leaked out of it.
    """
    sched = scheduler_registry.get(server)
    if busy:
        sched.active = 1  # at `max_concurrent`: no grab succeeds here, and nothing is enqueued either
    try:
        yield sched
    finally:
        scheduler_registry.drop(server.id)  # type: ignore[arg-type]


def _conv(conv_id: str) -> ConvIdentity:
    return ConvIdentity(conversation_id=conv_id, turn_no=2, prefix_blocks=1, chain_chars=4096)


# --------------------------------------------------------------------------- the predicate
def test_only_the_candidates_still_ahead_are_asked_and_the_last_machine_always_parks():
    """The walk reads **forward**. That one word is what keeps this rule from eating the fleet.

    A fall-through that could look backwards has no last machine to park on: every candidate would decline
    in favour of one already passed, and the request would leave the walk with nowhere to wait, which is a
    `queue_full` where SPEC-Q2 promises a queue. `tests/test_design_start_now.py`'s claim 3 keeps the
    filter-instead-of-reorder mutation red; this keeps its cousin — a spread that could cycle — red.
    """
    busy, idle = 990_201, 990_202
    with _scratch(_server(busy), busy=True), _scratch(_server(idle)):
        choices = [_choice(busy), _choice(idle)]

        # Standing in front of `busy`, with `idle` still ahead on the walk: step past.
        assert _park_is_owed_elsewhere(None, choices, 0, PATH, choices[0]) is True

        # Standing in front of `idle`, the last candidate: park, even though the fleet is half empty. The
        # final machine is where a request that has nowhere to start belongs.
        assert _park_is_owed_elsewhere(None, choices, 1, PATH, choices[1]) is False

        # Reversed list, same facts: what decides is the position, not the machine.
        back = [_choice(idle), _choice(busy)]
        assert _park_is_owed_elsewhere(None, back, 1, PATH, back[1]) is False, (
            "the spread looked backwards: the idle machine it would walk on to was already passed, so "
            "this request would leave the walk with no machine left to park on"
        )


def test_headroom_means_a_machine_that_can_begin_now_not_a_slot_anywhere():
    """The spread's headroom read is `_startable_flags`, the *same* function the order was built from.

    Two rejections, each of which would make the rule worse than the one it replaces:

    * a **cold** machine is not headroom, because the alternative to waiting is a model load and #314's
      premise is that a load dwarfs generation speed. This is what keeps #475 (what is a warm box worth
      waiting for?) out of #876: a spread never lands on a machine that has to load or swap, so nothing here
      prices a wait against a re-prefill.
    * a machine **#233's route memory** has ruled out is not headroom either: the walk is going to
      `continue` past it, so spending a fall-through on it buys a refusal instead of a start.
    """
    busy, cold, gapped, idle = 990_203, 990_204, 990_205, 990_206
    with _scratch(_server(busy), busy=True), _scratch(_server(cold)), _scratch(_server(gapped)), \
            _scratch(_server(idle)):
        asked = _choice(busy)
        route_gaps.note(gapped, PATH)
        try:
            assert _park_is_owed_elsewhere(None, [asked, _choice(cold, status=ModelStatus.unloaded)],
                                           0, PATH, asked) is False, (
                "a machine that would have to load the model was counted as headroom: #314's cold rule and "
                "#475's unpriced trade both say a spread may not buy a load with a caller's latency"
            )
            assert _park_is_owed_elsewhere(None, [asked, _choice(gapped)], 0, PATH, asked) is False, (
                "a machine this origin already answered 404 on was counted as headroom"
            )
            # Control: the same rig with a machine that really can begin now. Without it, both assertions
            # above could be passing because the predicate says False for everything.
            assert _park_is_owed_elsewhere(None, [asked, _choice(idle)], 0, PATH, asked) is True
        finally:
            route_gaps.forget(gapped)


def test_a_pair_this_conversation_is_warm_for_is_the_one_compelling_reason_to_wait():
    """The ruling's "unless", read as residency and as nothing else.

    `resident_conv` is the read #446's `pair_waiters` exclusion already makes, so "whose machine is this"
    has one answer in the codebase. Both sides are pinned, because a hold-back with no boundary is the old
    stacking with better manners: our own conversation is a reason to wait, **another caller's** warm pair
    is #475's unpriced trade and never was one — the machine a score ranks first is almost always warm for
    somebody, which is exactly why the stacking this ticket removes was so common.
    """
    ours, other = 990_207, 990_208
    settings = get_settings()
    previous = (settings.conv_residency_enabled, settings.conv_residency_floor_chars)
    residency_planner.clear()
    settings.conv_residency_enabled = True
    settings.conv_residency_floor_chars = 64
    try:
        residency_planner.note_dispatch(ours, MODEL, _conv("conv-ours"))
        warm = _choice(ours, residency=True)

        assert _held_for_this_pair(_conv("conv-ours"), warm) is True
        assert _held_for_this_pair(_conv("conv-someone-else"), warm) is False, (
            "a machine warm for another caller is not a reason to hold this one out of an idle machine"
        )
        assert _held_for_this_pair(None, warm) is False, (
            "a request with no conversation identity defends nobody's prefix"
        )
        assert _held_for_this_pair(_conv("conv-ours"), _choice(ours)) is False, (
            "a machine with residency switched off defends nothing, so it cannot owe anybody a wait"
        )

        with _scratch(_server(ours), busy=True), _scratch(_server(other)):
            choices = [warm, _choice(other)]
            assert _park_is_owed_elsewhere(_conv("conv-ours"), choices, 0, PATH, warm) is False, (
                "the spread walked away from the pair this conversation is warm for, with an idle machine "
                "still ahead — the ruling's 'unless theres some residency pinning'"
            )
            assert _park_is_owed_elsewhere(_conv("conv-theirs"), choices, 0, PATH, warm) is True, (
                "another caller's warm pair held this request out of an idle machine: that trade is #475, "
                "ruled to stay unpriced"
            )
    finally:
        settings.conv_residency_enabled, settings.conv_residency_floor_chars = previous
        residency_planner.clear()


# --------------------------------------------------------------------------- the queue's side
async def _park(server: Server, **kw) -> tuple[str, object]:
    """Run `acquire_slot` against a saturated machine and report how it ended.

    The three outcomes reachable at the park point, told apart by the caller rather than by side effects:
    `("declined", server_id)`, `("slot", None)`, `("refused", status)`.
    """
    try:
        slot = await acquire_slot(server, None, 50, model=MODEL, **kw)
    except StartableElsewhere as spread:
        return ("declined", spread.server_id)
    except OpenAIAPIError as exc:
        return ("refused", exc.status)
    slot.release()
    return ("slot", None)


async def _answered(server: Server, **kw) -> tuple[str, object]:
    """`_park`, with a ceiling: a park point that neither declines nor serves is a defect, not a wait.

    Without this the pre-#876 behaviour reads as a hung suite rather than as a red test — the mutation this
    file exists to catch is precisely "the caller joined the line", and a line nobody drains never returns.
    """
    try:
        return await asyncio.wait_for(_park(server, **kw), timeout=5.0)
    except TimeoutError:
        raise AssertionError(
            "the park point answered nothing: the caller joined the line of a machine that could not "
            "begin its request while another candidate could — which is the stacking #876 rules out"
        ) from None


async def _queued(sched) -> None:
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if sched.queued == 1:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"the waiter never reached the queue (queued={sched.queued})")


async def test_a_full_machine_a_later_candidate_can_beat_is_stepped_past():
    """The queue's half of the ruling: declining to join a line is not the same as being refused.

    `acquire_slot` raises rather than returning a code, and that is the mechanism rather than a style
    choice: joining the line happens at one point, so a return value is a question every present and future
    caller has to remember to ask *before* it enqueues, and one that forgot is a silent return to the
    stacking. A raise cannot be forgotten. What the assertions then pin is the honesty of the decline —
    nothing was taken and nobody was queued, so the next candidate is a real option and the fleet's line is
    not carrying a waiter that walked away.
    """
    sid = 990_209
    server = _server(sid)
    with _scratch(server, busy=True) as sched:
        assert await _answered(server, startable_elsewhere=lambda: True) == ("declined", sid), (
            "the park point did not decline a caller it was told could start elsewhere"
        )
        assert sched.queued == 0 and scheduler_registry.global_queued() == 0, (
            "declining a park still left a place in the line: the request was both stepped past and "
            "queued, which counts a waiter that no longer exists"
        )
        assert sched.active == 1, "the spread took a slot on its way out — a spread spends nothing"


async def test_a_park_is_kept_when_nothing_still_ahead_can_begin_it():
    """The rule is "step past when you can", not "never queue".

    With the callback answering no, the caller joins the line exactly as #314 left it, is granted when the
    slot frees, and is served. A caller that walked away from every full machine it met would end its
    request with `queue_full` in a fleet that had room for it — SPEC-Q2 forbids that, and it is what an
    over-eager reading of #876 would reintroduce.
    """
    sid = 990_210
    server = _server(sid)
    with _scratch(server, busy=True) as sched:
        waiter = asyncio.create_task(_park(server, startable_elsewhere=lambda: False))
        await _queued(sched)
        sched.release(MODEL)  # the holder finishes: the waiter is granted its place
        assert await asyncio.wait_for(waiter, timeout=5) == ("slot", None)


async def test_a_caller_that_does_not_ask_parks_exactly_as_before():
    """The other two callers of `acquire_slot` are untouched: a realtime session and a pre-warm.

    Neither passes the callback, and neither is competing for a turn — the realtime session reserved its
    slot before the conversation began (#901) and a pre-warm is loading a model, not answering a caller
    (#232). Making the question opt-in rather than default-yes is what keeps #876 out of both; this is the
    guard that it stays that way.
    """
    sid = 990_211
    server = _server(sid)
    with _scratch(server, busy=True) as sched:
        waiter = asyncio.create_task(_park(server))
        await _queued(sched)
        sched.release(MODEL)
        assert await asyncio.wait_for(waiter, timeout=5) == ("slot", None)


async def test_a_caller_already_holding_a_place_is_never_asked_to_walk_away():
    """#473's place in the line outranks #876's spread, and `stand is None` is where that is decided.

    A residency hold owed *here* is a compelling reason to wait with a ticket number: the caller earned this
    machine's turn by rank and arrival, and walking it on to an idle machine would spend the pair the hold
    was raised to protect and hand the slot it was holding to somebody below it on the ladder (SPEC-F2). So
    `acquire_slot` never asks a caller that already has a place — the residency hold-back in
    `proxy/router.py` is the walk's half of the same protection, and neither half is optional.
    """
    sid = 990_212
    server = _server(sid)
    now = time.monotonic()
    with _scratch(server, busy=True) as sched:
        task = asyncio.create_task(acquire_slot(
            server, None, 50, model=MODEL,
            stand=ResidencyStand(server_id=sid, arrived_at=now, until=now + 30.0),
            startable_elsewhere=lambda: True,
        ))
        await _queued(sched)
        task.cancel()  # a stand is not granted while the hold is owed, so there is nothing to serve here
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_the_scratch_schedulers_do_not_survive_their_tests():
    """A phantom scheduler on a real id would hand a later test a queue that does not exist."""
    for sid in range(990_200, 990_230):
        assert scheduler_registry.peek(sid) is None
