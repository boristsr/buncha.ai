"""**SPEC-P1** and **SPEC-P2** — who the queue puts first.

Design tests (#467): the rulings are the specification, and a red test here means the router does not
do what was asked, not that a test got stale.

Ruled on 2026-11-25 (#386 comment 14113, ruling 2), superseding both earlier statements — §11's
"owner first on their own machine" and #393's rank-first order:

    **Owner High > Owner Medium > Other High > Other Medium > Owner Low > Other Low**

i.e. ownership pulls a request up **one tier**, and no further: an owner's Medium request outranks a
stranger's High one, and an owner's Low request does not outrank a stranger's Medium one. The ladder is
`ServerScheduler._ladder_order`, built here on 2026-11-26 (#494) as `(band, owner, rank, arrival, seq)`
— one key rather than a branch, with the band boundary (`priority.LOW_TIER_RANK`) splitting the upper
two tiers from the bottom one. The two orders it replaced were wrong in mirror-image ways: §6.2's owner
pass put **every** owner ahead of **every** stranger, so an owner's Low beat a stranger's High, and
#393's rank-first order let a stranger's Medium beat an owner's Low **and** a stranger's High beat an
owner's Medium.

**SPEC-P2** is the other half of the file — the key's tier bounds where its traffic sits (#402), and
inside that tier the priority the caller asks for orders it. It is built, so it is worth guarding
regardless: a passing control keeps this file about the ladder rather than about the queue being broken.

Scheduler level, as in `tests/test_design_queue_shape.py`: the ranks handed to `acquire_slot` are the
ones `routing/priority.py` derives from a key tier with the default `medium` request priority
(high → 2, medium → 5, low → 8), so the test speaks the same numbers the shipped admission path
would. See `tests/sim_fleet.py`.
"""
from __future__ import annotations

import uuid

import pytest

from llm_router.routing.priority import ANONYMOUS_RANK
from llm_router.routing.scheduler import scheduler_registry
from sim_fleet import admin_id, bare_server, create_user, drop_waiters, granted_in_order, park_waiter

pytestmark = pytest.mark.slow

# The ranks #402's table gives each key tier at the default request priority. Named here so the
# ladder below reads as tiers, not as magic integers.
HIGH, MEDIUM, LOW = 2, 5, 8

# #208's keyless tier: one past the bottom credentialed rank, in the ladder's bottom band, and
# never carrying the owner flag because it has no account to match. `priority.ANONYMOUS_RANK`,
# cited through the import rather than restated, so a change to the rank table fails here.
KEYLESS = ANONYMOUS_RANK

# Ruled on 2026-11-25 (#386 comment 14113, ruling 2), in the order a freed slot should be awarded.
RULED_LADDER = ["owner-high", "owner-medium", "other-high", "other-medium", "owner-low", "other-low"]


def _uid() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture(autouse=True)
def _drop_test_machines():
    built: list[int] = []
    yield built
    for server_id in built:
        scheduler_registry.drop(server_id)


# --------------------------------------------------------------------------- SPEC-P2
async def test_the_key_tier_and_the_priority_asked_for_decide_order_within_one_account():
    """SPEC-P2 (#402, and the ladder's within-tier half): a higher tier is served first, and inside a
    tier the priority the caller asked for decides. Green today, and the reason it is in this file is
    that a design corpus that only contains red tests cannot tell a working mechanism from a broken
    one."""
    uid = _uid()
    admin = await admin_id()   # the machine's owner is not the question SPEC-P2 asks
    server = await bare_server(admin, f"specp2-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(server)

    assert sched.try_acquire("m")
    # Deliberately enqueued worst-first: last-in, highest-priority first, so "first come" cannot
    # accidentally produce the order the assertion wants.
    waiters = []
    for tag, rank in (("med", MEDIUM), ("low", LOW), ("high", HIGH)):
        waiters.append(await park_waiter(server, user_id=admin, rank=rank, model="m", tag=tag))
    try:
        assert sched.queued == 3
        sched.release("m")  # the held turn ends: this is the decision the test is about
        order = await granted_in_order(waiters)
        assert order == ["high", "med", "low"], order
    finally:
        await drop_waiters(*waiters)


# --------------------------------------------------------------------------- SPEC-P1
async def test_ownership_lifts_a_request_one_tier_and_no_further():
    """An owner's Medium outranks a stranger's High; an owner's Low does not outrank a stranger's Medium.

    One saturated one-slot machine owned by `owner`, with six requests queued in the order least
    favourable to the ruling, so every award is the dispatcher's choice rather than first-come.
    """
    uid = _uid()
    owner = await create_user(f"specp1-owner-{uid}")
    stranger = await create_user(f"specp1-stranger-{uid}")
    server = await bare_server(owner, f"specp1-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(server)

    assert sched.try_acquire("m")
    # Reverse of the ruled ladder, so a dispatcher that merely honoured arrival order would fail too.
    plan = [
        ("other-low", stranger, LOW),
        ("owner-low", owner, LOW),
        ("other-medium", stranger, MEDIUM),
        ("other-high", stranger, HIGH),
        ("owner-medium", owner, MEDIUM),
        ("owner-high", owner, HIGH),
    ]
    waiters = [await park_waiter(server, user_id=user, rank=rank, model="m", tag=tag)
               for tag, user, rank in plan]
    try:
        assert sched.queued == 6
        sched.release("m")  # the held turn ends: six awards follow, each one the dispatcher's choice
        order = await granted_in_order(waiters)
        assert order == RULED_LADDER, (
            f"SPEC-P1: awarded {order}; the ruled ladder is {RULED_LADDER} "
            f"(`ServerScheduler._ladder_order`, #494)."
        )
    finally:
        await drop_waiters(*waiters)


# --------------------------------------------------------------------------- SPEC-P3
async def test_a_keyless_caller_waits_behind_every_rung_the_ladder_has():
    """SPEC-P3 (#208): a request with no credential queues below **all** traffic that carries one.

    The rank table puts the keyless tier one past the bottom credentialed rank (`ANONYMOUS_RANK = 10`,
    and `priority.py` says the reason outright: "rank past 9 means a keyless request can never displace
    one that carries a key"). Whether that holds is a question about the whole ladder, so the rig queues
    all six credentialed rungs beside it — and the keyless waiter is enqueued **first**, with the
    earliest arrival in the machine's line, so the only thing that can keep it last is the ladder.

    The witnesses this adds to (`tests/test_anonymous_access.py`) answer two narrower questions: the door
    does not mint a priority for a keyless request, and `anonymous` cannot be written onto a key. Neither
    asks who a freed slot goes to when a keyless caller is standing in the queue with company.
    """
    uid = _uid()
    owner = await create_user(f"specp3-owner-{uid}")
    stranger = await create_user(f"specp3-stranger-{uid}")
    server = await bare_server(owner, f"specp3-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(server)

    assert sched.try_acquire("m")
    # Worst-first for the keyless tier: it arrives before everyone, and every rung behind it is one a
    # credentialed caller reaches. `KEYLESS` is a stranger with no account, so it cannot borrow the
    # owner flag either — the bottom band, the worst rank, no lift available.
    waiters = [await park_waiter(server, user_id=None, rank=KEYLESS, model="m", tag="keyless")]
    for tag, user, rank in (
        ("other-low", stranger, LOW),
        ("owner-low", owner, LOW),
        ("other-medium", stranger, MEDIUM),
        ("other-high", stranger, HIGH),
        ("owner-medium", owner, MEDIUM),
        ("owner-high", owner, HIGH),
    ):
        waiters.append(await park_waiter(server, user_id=user, rank=rank, model="m", tag=tag))
    try:
        assert sched.queued == 7
        sched.release("m")  # the held turn ends: seven awards, each one the dispatcher's choice
        order = await granted_in_order(waiters)
        assert order == [*RULED_LADDER, "keyless"], (
            f"SPEC-P3: awarded {order}; the keyless tier should be **last** behind the ruled ladder "
            f"{RULED_LADDER}. It arrived first, so anything but the ladder — an arrival order, a rank "
            f"table that let 10 reach a credentialed rung — puts it somewhere else in that list."
        )
    finally:
        await drop_waiters(*waiters)


async def test_a_fleet_award_does_not_lift_a_keyless_caller_past_a_credentialed_one():
    """SPEC-P3 against #497's fleet award, which postdates the ruling and is where the risk moved.

    #208 was ruled when a waiter only ever competed with the traffic parked on its own machine. #497 made
    the award search the whole fleet queue, so "waits behind all of them" now has to hold against
    strangers that parked elsewhere and are merely *allowed* here. The shape: the keyless caller stands at
    the front of the line by arrival, a credentialed low-tier stranger stands behind it, both are allowed
    on both machines, and the slot frees on the machine the **credentialed** one parked behind.

    If the award took the queue's head rather than the best-ranked candidate it may award, the keyless
    caller wins here and loses nothing in the previous test — which is why the fleet award needs its own
    assertion and cannot be inferred from the single-machine one. The freeing slot is therefore put on the
    machine the **keyless** caller parked behind: a dispatcher that still confined a freed slot to its own
    machine's waiters would award the keyless one and fail here, so the red is about the tier, not about
    where the waiter happened to stand.
    """
    uid = _uid()
    admin = await admin_id()
    keyless_box = await bare_server(admin, f"specp3-fleet-keyless-{uid}", max_concurrent=1)
    other_box = await bare_server(admin, f"specp3-fleet-other-{uid}", max_concurrent=1)
    sched_keyless = scheduler_registry.get(keyless_box)
    sched_other = scheduler_registry.get(other_box)

    assert sched_keyless.try_acquire("m")
    assert sched_other.try_acquire("m")
    both = frozenset({keyless_box.id, other_box.id})
    # The keyless caller is genuinely at the head of the fleet's single queue by arrival, and it is
    # standing on the machine whose slot is about to free.
    keyless = await park_waiter(keyless_box, user_id=None, rank=KEYLESS, model="m",
                                allowed=both, tag="keyless")
    credentialed = await park_waiter(other_box, user_id=admin, rank=LOW, model="m",
                                     allowed=both, tag="other-low")
    try:
        assert sched_keyless.queued == 1 and sched_other.queued == 1
        sched_keyless.release("m")  # the head's own machine frees a slot: the fleet's turn to choose
        assert await credentialed.result(timeout=1.0) == "granted", (
            "SPEC-P3: the slot freed on the machine the keyless caller was standing behind went to the "
            "keyless tier, ahead of a credentialed low-tier waiter that is allowed on this machine. #208 "
            "ranks the keyless tier past every credential, so a freed slot should reach the credentialed "
            "waiter wherever it parked."
        )
        assert not keyless.outcome_settled(), (
            "SPEC-P3: the fleet award handed its slot to the keyless caller at the head of the line — "
            "arrival order is the ladder's tiebreaker *inside* a rung, never a way past #208's tier")

        sched_other.release("m")  # and it is a queue, not a refusal: the wait ends when capacity does
        assert await keyless.result(timeout=1.0) == "granted", (
            "SPEC-P3 says a keyless caller queues behind keyed traffic, not that it is refused: with a "
            "slot free and nothing ahead of it, it should have been served")
    finally:
        await drop_waiters(keyless, credentialed)
