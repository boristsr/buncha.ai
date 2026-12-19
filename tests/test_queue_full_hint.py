"""#362: `queue_full`'s `Retry-After` is the measured drain, not the constant 1.

`queue_full` is the refusal a client is meant to honour (#182), and the hardcoded 1 second made a
polite client strictly worse off than one that ignored the header: it re-issued into the *back* of a
queue whose real drain was tens of seconds. 2026-11-05 on 2080ti measured 6 152 deferrals and **4
recovered** on that hint.

The unit tests pin the arithmetic — `depth ahead × recent mean served time`, clamped to
`[1, queue_wait_timeout_s]` — and the two floors the ticket insists on: a busy slot with an empty queue
still answers 1, and a server with no served sample answers 1 rather than a fabricated number (#66).
The integration tests prove the header is the computed value on the wire, for one saturated machine and
for the fleet-wide refusal (#314's "every candidate was full"), and that #133's row shape is untouched:
one null-server refusal row, no queue wait, no coalescing.
The fleet-wide rig pins the two things that number is measured against — a served-time sample on **each**
candidate, and an arrival schedule that fixes the queue depth — because #547 showed that a rig pinning
neither answers `Retry-After: 1` under load, which is indistinguishable from the defect this module exists
to catch.
#548 then ruled what the fleet-wide refusal may average: a candidate the router has never measured is
left out of the `min`, and the 1-second floor answers only when no candidate was measured at all. So the
module has the arithmetic, the floors, the aggregation's provenance (`fleet_drain_retry_after`), and two
fleet rigs that differ in exactly one respect — the one above warms both boxes, the one at the end of the
file warms one and asks who is allowed to speak for the fleet.
"""
from __future__ import annotations

import asyncio
import contextlib
import math
import uuid

import httpx
import pytest
from sqlmodel import select

import test_refusal_log as rl
import test_start_now_admission as sta
from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.models import ConnectMode, Server, ServerModel
from buncha_ai.proxy.errors import OpenAIAPIError
from buncha_ai.routing.metrics import metrics_registry
from buncha_ai.routing.scheduler import (
    acquire_slot,
    fleet_drain_retry_after,
    queue_full_retry_after,
    scheduler_registry,
)

# Long set (#354): 15.6 s measured — the tests wait on real router timers and stub-engine latency, and the
# fleet-wide rig (#547) pays two extra engine turns to put a served-time sample on each candidate.
pytestmark = pytest.mark.slow



@contextlib.contextmanager
def _busy_server(server_id: int, *, queued: int, mean_ms: float | None, slots: int = 1):
    """A scheduler with waiters queued, plus whatever served-time memory the test wants.

    Ids are high and both registries are dropped afterwards: these are scratch machines, and a
    leftover entry would hand its counters to another module's server id.
    """
    server = Server(
        id=server_id, owner_id=1, name=f"hint-{server_id}", connect_mode=ConnectMode.direct,
        engine_url="http://127.0.0.1:9", max_concurrent=slots,
    )
    sched = scheduler_registry.get(server)
    sched.active = slots
    sched.queued = queued
    if mean_ms is not None:
        metrics_registry.get(server_id).ewma_latency_ms = mean_ms
    try:
        yield server, sched
    finally:
        scheduler_registry.drop(server.id)  # type: ignore[arg-type]
        metrics_registry.drop(server_id)


def test_a_deep_queue_answers_the_drain_ahead_of_the_caller() -> None:
    """12 waiters ahead, ~3.7 s a request has recently held a slot → 45 s, not 1."""
    with _busy_server(9701, queued=12, mean_ms=3700.0) as (_server, sched):
        hint = queue_full_retry_after(sched)
    assert hint == math.ceil(12 * 3700 / 1000) == 45
    assert hint >= 12 * 3.7  # the ticket's rule: at least depth times the mean served time


def test_the_hint_is_capped_at_the_time_the_queue_will_wait() -> None:
    """A hint longer than `queue_wait_timeout_s` tells the client to give up, so it is clamped.

    The ceiling is **pinned here rather than read off the shipped default**: #409 moved that default
    from 60 s to 600 s, and a test that asserts "the clamp is what the default is" stops testing the
    clamp the moment anyone tunes it. 40 waiters at 5 s is a 200 s drain, which exceeds the 90 s pin.
    """
    with _busy_server(9702, queued=40, mean_ms=5000.0) as (_server, sched), rl._settings(
        queue_wait_timeout_s=90.0
    ):
        hint = queue_full_retry_after(sched)
    assert hint == 90


def test_a_busy_slot_with_an_empty_queue_still_answers_the_floor() -> None:
    """The case the constant was written for: nothing is queued ahead, so 1 second is honest.

    Reached when the refusal comes from the fleet-wide cap while this machine's own queue is empty —
    the router knows nothing about this caller's wait, and must not inflate it.
    """
    with _busy_server(9703, queued=0, mean_ms=3700.0) as (_server, sched):
        assert queue_full_retry_after(sched) == 1


def test_a_server_that_has_served_nothing_answers_the_floor_not_a_guess() -> None:
    """No latency sample is not a zero-latency server (#66): the floor is the honest answer."""
    with _busy_server(9704, queued=12, mean_ms=None) as (_server, sched):
        assert queue_full_retry_after(sched) == 1
    with _busy_server(9705, queued=12, mean_ms=0.0) as (_server, sched):
        assert queue_full_retry_after(sched) == 1


# ----------------------------------------------------------------- across candidates (#548)
def test_an_unmeasured_candidate_is_left_out_of_the_fleet_min() -> None:
    """#548: a box with no served sample does not set the wait a caller is told.

    The fleet-wide refusal takes the soonest candidate drain, and while the depth is shared (SPEC-R1)
    the served-time half is each machine's own — so an unsampled box, which `queue_full_hint` answers
    with the floor, used to win every `min` it stood in. The floor stays a valid answer for the machine
    that has nothing to measure (#66); what #548 takes away is its vote.
    """
    assert fleet_drain_retry_after([(45, True), (1, False)]) == 45
    # Two measured candidates still take the earliest, exactly as before: an honest short drain from a
    # fast machine is not what this ruling is about (#547's comment 15852 lists it as case 3).
    assert fleet_drain_retry_after([(45, True), (3, True)]) == 3


def test_a_fleet_with_no_measurement_at_all_still_answers_the_floor() -> None:
    """An all-unsampled fleet is #66's case, not #548's: the floor, never an invented drain."""
    assert fleet_drain_retry_after([(1, False), (1, False)]) == 1


def test_a_refusal_that_collected_no_hint_publishes_no_header() -> None:
    """#642's absence survives the aggregation: no candidate contributed, so no number is owed.

    Named separately because both of these functions answer "what does the header say", and the empty
    list used to be indistinguishable from the floor here — `min(hints, default=1)` published `1` for a
    caller refused by its own share, whose remedy is not a wait at all.
    """
    assert fleet_drain_retry_after([]) is None


async def test_acquire_slot_carries_the_computed_hint() -> None:
    """The refusal the caller sees is built from the same counters, so the two cannot drift."""
    mean_ms, depth = 2500.0, 12
    # SPEC-R1 (#393 comment 14939) retired the per-machine cap, so the depth that refuses here is the
    # fleet's: the machine is filled to exactly `queue_global_depth` and the next arrival is refused.
    with _busy_server(9706, queued=depth, mean_ms=mean_ms) as (server, _sched), rl._settings(
        queue_global_depth=depth
    ):
        with pytest.raises(OpenAIAPIError) as exc:
            await acquire_slot(server, user_id=2, rank=4)
    assert exc.value.status == 503 and exc.value.code == "queue_full"
    assert exc.value.headers == {"retry-after": str(math.ceil(depth * mean_ms / 1000))}


def test_the_hint_survives_the_anthropic_door() -> None:
    """#312's rule: the Messages wire relays the header, so a client there is told the same wait."""
    err = OpenAIAPIError(503, "The router's queue is full; try again shortly", "rate_limit_error",
                         code="queue_full", headers={"retry-after": "45"})
    resp = err.to_anthropic_response()
    assert resp.headers["retry-after"] == "45"


# --------------------------------------------------------------------------- on the wire
async def test_a_saturated_machine_hints_its_measured_drain_not_one_second() -> None:
    """One server, one slot: after a served request, the refused arrival is told the drain.

    Same shape as #133's queue_full row test, with `queue_global_depth=1` so the queue holds one waiter
    and the third arrival is refused, and a slow engine so the recent mean served time is clearly above
    one second. (The per-machine cap once used for this was retired by SPEC-R1.) The refusal row is
    asserted unchanged: #362 changes a header, not #133.
    """
    uid = uuid.uuid4().hex[:8]
    model = f"hint362-{uid}"
    engine_port, router_port = rl._free_port(), rl._free_port()
    engine = await rl._start(rl._make_engine(model, slow_s=2.0), engine_port)
    router = await rl._start(rl.router_app, router_port)
    try:
        admin_id = await rl._admin_id()
        key = await rl._create_key(admin_id)
        server_id = await rl._create_server(admin_id, engine_port, name=f"hint362-srv-{uid}",
                                            max_concurrent=1)
        served = await rl._chat(httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}"),
                                key, model)
        assert served.status_code == 200, served.text  # seeds the server's served-time memory

        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
            async def _arrive_later() -> httpx.Response:
                await asyncio.sleep(0.2)  # while the first request still holds the slot
                return await rl._chat(client, key, model)

            async def _refused() -> httpx.Response:
                await asyncio.sleep(0.3)  # one waiter already queued, so the cap is reached
                return await rl._chat(client, key, model)

            with rl._settings(queue_global_depth=1):
                _busy, _queued, refused = await asyncio.gather(
                    rl._chat(client, key, model), _arrive_later(), _refused())
        assert _busy.status_code == 200 and _queued.status_code == 200, (_busy.text, _queued.text)
        assert refused.status_code == 503, refused.text
        assert refused.json()["error"]["code"] == "queue_full"
        hint = int(refused.headers["retry-after"])
        # By construction the refused arrival found exactly one waiter queued ahead of it, and the
        # request holding the slot spent the engine's 2 s sleep there, so the hint is that drain:
        # ceil of one waiter times at least 2 000 ms. Reading `sched.queued` here would read a
        # queue that has since drained, so the depth is pinned by the schedule, not the live counter.
        assert 2 <= hint <= 3, refused.headers.get("retry-after")
        assert hint <= int(get_settings().queue_wait_timeout_s)
    finally:
        await rl._shutdown(engine, router)

    rows = await rl._log_rows(model)
    # One row per refusal (#133), unchanged by this ticket: the seeding request, the refusal row
    # written mid-flight (null server, nothing waited), then the two served rows.
    assert rl._shape(rows) == [
        (200, None, True),      # the request that seeded this server's served-time memory
        (503, "queue_full", False),
        (200, None, True),
        (200, None, True),
    ], rl._shape(rows)
    refusal = next(r for r in rows if r.server_id is None)
    assert not refusal.queue_wait_ms
    assert [r.server_id for r in rows if r.server_id is not None] == [server_id] * 3


async def _advertised_model(server_id: int) -> str:
    """The model id one server advertises, read back from the ledger.

    A request for the virtual profile may run on either machine, so it cannot put a served-latency sample on
    a machine the test *chose*; asking a box by the model only it advertises is the only way to do that, and
    #547's fleet-wide assertion needs a sample on both candidates before it can say anything about their
    drains.
    """
    async with get_session_factory()() as session:
        row = (await session.exec(select(ServerModel).where(ServerModel.server_id == server_id))).first()
    assert row is not None, f"server {server_id} advertises no model, so the rig cannot warm it"
    return row.model_id


async def test_the_fleet_wide_refusal_repeats_the_soonest_candidate_drain() -> None:
    """#314's final refusal (every candidate full) used to answer 1 whatever the machines were doing.

    The refusal takes the `min` over the candidates that were full, and #547's flake was that `min` answering
    `1` for a reason the rig had nothing to say about. Both of #547's causes are pinned here:

    * **An unsampled candidate won the `min`.** `queue_full_retry_after` answers the 1-second floor with
      `measured=False` when the machine has no served-latency memory — the answer `docs/routing.md` records
      as "not guessed (#66)" — and `min` let that floor override the other box's measured drain. Warming with
      two profile requests put both warm runs on one machine, leaving the other unmeasured. Each box is now
      warmed on the model only *it* advertises, which is the only way to ask a specific box for a sample.
      Whether an unmeasured box should have that vote at all became #548's ruling (no, 2026-12-13), so the
      floor can no longer win even by accident — but this test keeps warming both boxes, because pinning the
      arithmetic and asking who may vote are different questions, and the second one is
      `test_an_unmeasured_candidate_does_not_answer_for_a_fleet_that_has_one`.
    * **The depth is read live** (`scheduler_registry.global_queued()` at the moment the candidate is
      skipped), so a schedule that drains mid-flight answers a different number. The arrivals are staged so
      the depth is known: `queue_global_depth` bounds the waiters across the whole fleet, so two arrivals take
      the two slots, two more 0.2 s apart are queued, and the fifth is refused while both engines are still
      inside their 2 s sleep — nothing drains between the bound firing and the read. This is how
      `test_a_saturated_machine_hints_its_measured_drain_not_one_second` pins its depth in the same file.

    Two waiters ahead on a fleet whose recent served time is ~2 s is a ~4 s drain, which is the number the
    header has to carry: a caller that obeyed `1` re-issues into the back of that line (#362).
    """
    uid = uuid.uuid4().hex[:8]
    (client, key, profile, server_a, server_b, processes) = await sta._fleet(uid, slow_a=2.0, slow_b=2.0)
    try:
        # Warm **each machine**, not just the fleet. A request for the profile can run on either box, so two
        # profile requests left one box with no served-latency memory — and a box with no sample answered the
        # 1-second floor (`queue_full_retry_after` answers `measured=False` for it, the answer
        # `docs/routing.md` records as "not guessed (#66)"), which `min` then let win the fleet-wide header.
        # Asking each box by the model only *it* advertises is the only way to put a sample on both. #548 has
        # since ruled that an unsampled box does not get that vote at all, so this rig warms both to measure
        # the arithmetic; the ruling's own case is the mixed fleet at the end of the file.
        model_a, model_b = await _advertised_model(server_a), await _advertised_model(server_b)
        warmed = await asyncio.gather(sta._chat(client, key, model_a), sta._chat(client, key, model_b))
        assert [r.status_code for r in warmed] == [200, 200], [r.text for r in warmed]

        # The depth is read live (`scheduler_registry.global_queued()` when the candidate is skipped), so the
        # schedule has to pin it, as the single-server test above does. `queue_global_depth` bounds the waiters
        # **across the whole fleet**, so: two arrivals take the two slots, two more 0.2 s apart are queued
        # (depth 2), and the fifth is refused while both engines are still inside their 2 s sleep — nothing
        # drains between the bound firing and the read.
        with sta._settings(queue_global_depth=2):
            held = [asyncio.create_task(sta._chat(client, key, profile)) for _ in range(2)]
            await asyncio.sleep(0.2)
            waiters = [asyncio.create_task(sta._chat(client, key, profile)) for _ in range(2)]
            await asyncio.sleep(0.2)
            refused = await sta._chat(client, key, profile)
            served = await asyncio.gather(*held, *waiters)

        assert refused.status_code == 503, refused.text
        assert "Every server" in refused.json()["error"]["message"]
        assert [r.status_code for r in served] == [200, 200, 200, 200], [r.text for r in served]
        hint = int(refused.headers["retry-after"])
        # Two waiters ahead, on a fleet whose recent served time is the engine's 2 s:
        # ceil(2 x 2 000 ms) = 4, plus whatever the engine's own overhead adds to the mean.
        assert 4 <= hint <= 6, refused.headers
        assert hint <= int(get_settings().queue_wait_timeout_s)
    finally:
        await client.aclose()
        await sta._shutdown(*processes)

    rows = await sta._rows(profile)
    refusals = [r for r in rows if r.status == 503]
    assert len(refusals) == 1 and refusals[0].error_class == "queue_full"
    assert refusals[0].server_id is None and not refusals[0].queue_wait_ms
    # The depth the header was computed against, read from the ledger rather than assumed: exactly the two
    # rows that waited. A third waited row would mean the global bound admitted more than the rig set.
    waited = [r for r in rows if r.status == 200 and r.queue_wait_ms]
    assert len(waited) == 2, [(r.server_id, r.queue_wait_ms) for r in rows if r.status == 200]


async def test_an_unmeasured_candidate_does_not_answer_for_a_fleet_that_has_one() -> None:
    """#548's mixed fleet on the wire: one box that has been serving, one that has not.

    The ruling's whole subject is a fleet in this state — "one engine that has been serving, one that
    just joined or just failed to warm" — and the sibling test above cannot show it because it warms
    **both** boxes, which is the right thing for pinning the arithmetic and the wrong thing for asking
    who is allowed to vote. So: warm machine A alone, by the model only it advertises, then fill both
    boxes and refuse the fifth arrival. A's drain is ~4 s (two waiters, the engine's own 2 s per turn);
    B has no served-latency memory at the moment the refusal is built, because its first turn is still
    inside the engine's sleep.

    Before #548 the header here was `1`, B's floor beating A's measurement in the `min`. That is
    #362's defect arriving through an absence rather than through a bad estimate: a client that obeys
    the header (#182) re-issues into the back of the line A was describing, and #338 counted what
    follows. The number the caller is told now comes from a machine the router observed.

    SPEC-R1 is the id this sits under — same refusal, same shared fleet depth (`global_queued()`), and
    the ruling leaves the depth half exactly as #393 left it. What moved is which candidates' served-time
    memory may be read at all: #66's "an unmeasured value is not guessed", applied to the aggregation.
    """
    uid = uuid.uuid4().hex[:8]
    (client, key, profile, server_a, _server_b, processes) = await sta._fleet(
        uid, slow_a=2.0, slow_b=2.0)
    try:
        model_a = await _advertised_model(server_a)
        warmed = await sta._chat(client, key, model_a)
        assert warmed.status_code == 200, warmed.text  # a sample on A only

        # Same staged schedule as the sibling test, so the depth the header is measured against is
        # pinned at two: two arrivals take the two slots, two more queue, the fifth is refused while
        # both engines are still inside their 2 s sleep.
        with sta._settings(queue_global_depth=2):
            held = [asyncio.create_task(sta._chat(client, key, profile)) for _ in range(2)]
            await asyncio.sleep(0.2)
            waiters = [asyncio.create_task(sta._chat(client, key, profile)) for _ in range(2)]
            await asyncio.sleep(0.2)
            refused = await sta._chat(client, key, profile)
            served = await asyncio.gather(*held, *waiters)

        assert refused.status_code == 503, refused.text
        assert refused.json()["error"]["code"] == "queue_full"
        assert [r.status_code for r in served] == [200, 200, 200, 200], [r.text for r in served]
        hint = int(refused.headers["retry-after"])
        # Two waiters ahead, priced at A's measured ~2 s turn. The lower bound is the assertion that
        # carries #548: an unsampled B's floor would answer 1, and 4 is what A alone says.
        assert 4 <= hint <= 6, refused.headers
    finally:
        await client.aclose()
        await sta._shutdown(*processes)
