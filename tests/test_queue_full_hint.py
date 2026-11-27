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
"""
from __future__ import annotations

import asyncio
import contextlib
import math
import uuid

import httpx
import pytest

import test_refusal_log as rl
import test_start_now_admission as sta
from llm_router.config import get_settings
from llm_router.models import ConnectMode, Server
from llm_router.proxy.errors import OpenAIAPIError
from llm_router.routing.metrics import metrics_registry
from llm_router.routing.scheduler import acquire_slot, queue_full_retry_after, scheduler_registry

# Long set (#354): 13.4 s measured — the tests wait on real router timers and stub-engine latency.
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
    err = OpenAIAPIError(503, "Server queue is full; try again shortly", "rate_limit_error",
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


async def test_the_fleet_wide_refusal_repeats_the_soonest_candidate_drain() -> None:
    """#314's final refusal (every candidate full) used to answer 1 whatever the machines were doing."""
    uid = uuid.uuid4().hex[:8]
    (client, key, profile, _a, _b, servers) = await sta._fleet(uid, slow_a=2.0, slow_b=2.0)
    try:
        warmed = await asyncio.gather(sta._chat(client, key, profile), sta._chat(client, key, profile))
        assert [r.status_code for r in warmed] == [200, 200], [r.text for r in warmed]

        with sta._settings(queue_global_depth=2):  # 2 slots in flight + 2 waiting, the 5th refused
            responses = await asyncio.gather(*[sta._chat(client, key, profile) for _ in range(5)])
        refused = [r for r in responses if r.status_code == 503]
        served = [r for r in responses if r.status_code == 200]
        assert len(served) == 4 and len(refused) == 1, [r.status_code for r in responses]
        assert "Every server" in refused[0].json()["error"]["message"]
        hint = int(refused[0].headers["retry-after"])
        assert 1 < hint <= int(get_settings().queue_wait_timeout_s), refused[0].headers
    finally:
        await client.aclose()
        await sta._shutdown(*servers)

    rows = await sta._rows(profile)
    refusals = [r for r in rows if r.status == 503]
    assert len(refusals) == 1 and refusals[0].error_class == "queue_full"
    assert refusals[0].server_id is None and not refusals[0].queue_wait_ms
