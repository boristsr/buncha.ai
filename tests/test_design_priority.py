"""**SPEC-P1** and **SPEC-P2** — who the queue puts first.

Design tests (#467): the rulings are the specification, and a red test here means the router does not
do what was asked, not that a test got stale.

Ruled on 2026-11-25 (#386 comment 14113, ruling 2), superseding both earlier statements — §11's
"owner first on their own machine" and #393's rank-first order:

    **Owner High > Owner Medium > Other High > Other Medium > Owner Low > Other Low**

i.e. ownership pulls a request up **one tier**, and no further: an owner's Medium request outranks a
stranger's High one, and an owner's Low request does not outrank a stranger's Medium one. Neither of
the two orders in the code produces that ladder:

* `ServerScheduler._owner_order` (the shipped default, `fleet_wide_queue_enabled = false`) puts
  **every** owner ahead of **every** stranger — Owner High, Owner Medium, Owner Low, Other High,
  Other Medium, Other Low — so an owner's Low request beats a stranger's High one.
* `ServerScheduler._ruled_order` (behind the switch) is rank-first with ownership as a tie-break
  inside equal rank, which is the mirror error: a stranger's Medium beats an owner's Low, but a
  stranger's High also beats an owner's Medium.

**SPEC-P2** is the half that *is* built and worth guarding regardless — the key's tier bounds where
its traffic sits (#402), and inside that tier the priority the caller asks for orders it. A design
test that passes is the control that keeps this file about the missing ladder rather than about the
queue being broken.

Scheduler level, as in `tests/test_design_queue_shape.py`: the ranks handed to `acquire_slot` are the
ones `routing/priority.py` derives from a key tier with the default `medium` request priority
(high → 2, medium → 5, low → 8), so the test speaks the same numbers the shipped admission path
would. See `tests/sim_fleet.py`.
"""
from __future__ import annotations

import uuid

import pytest

from llm_router.routing.scheduler import scheduler_registry
from sim_fleet import admin_id, bare_server, create_user, drop_waiters, granted_in_order, park_waiter

pytestmark = pytest.mark.slow

# The ranks #402's table gives each key tier at the default request priority. Named here so the
# ladder below reads as tiers, not as magic integers.
HIGH, MEDIUM, LOW = 2, 5, 8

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
@pytest.mark.xfail(strict=False, reason=(
    "SPEC-P1 (#386 comment 14113, ruling 2): the ladder is Owner High > Owner Medium > Other High > "
    "Other Medium > Owner Low > Other Low. The shipped `_owner_order` puts all three owner requests "
    "ahead of all three strangers (so Other High is served fourth, not third); `_ruled_order` behind "
    "`fleet_wide_queue_enabled` puts Other High first and leaves Other Medium ahead of Owner Low. "
    "Measured grant order is in the failure text."))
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
            f"SPEC-P1: awarded {order}; the ruled ladder is {RULED_LADDER}. "
            f"Owner pass in force: fleet_wide_queue_enabled read as shipped."
        )
    finally:
        await drop_waiters(*waiters)
