"""#314: a request is not parked behind waiters when another candidate could start it now.

The maintainer's scheduling model (#315, whose decision is recorded on #309's history) is one queue
dispatched to machines as they become available, and only when a machine can actually serve the
request. Step one gets that behaviour without restructuring the queue: the candidate walk is ordered
by *can this machine begin the request this instant*, and a full queue becomes a hop rather than an
answer. What the tree does today is `docs/routing.md` §5 and §6 — the file is the current state, and
#309 is the history behind it.

Both integration tests route through a `custom` virtual profile, because that is what isolates the
rule: the score already prefers an idle machine in a tie (#122's test proves it), so the behaviour
that used to be wrong is the one an explicit pool order pins in place (`routing/virtual.py:46-47`,
"admin pool order is the ranking") — a saturated first pool entry took the request into its queue
while the idle second entry sat unused, and a full queue ended the request without trying the fleet.

Before the fix: the second request queued behind the slow one on A and finished *after* it, and a
request that found every queue full was refused by the first machine it asked.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import time
import uuid

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from sqlmodel import select

from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.config import get_settings
from llm_router.db import get_session_factory
from llm_router.main import app as router_app
from llm_router.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    ModelStatus,
    RequestLog,
    Server,
    ServerModel,
    User,
    VirtualProfile,
    VirtualStrategy,
)
from llm_router.proxy.discovery import discover_server
from llm_router.proxy.route_gaps import route_gaps
from llm_router.proxy.router import Choice, _can_start_now, _prefer_startable
from llm_router.routing.log_writer import flush_logs
from llm_router.routing.scheduler import scheduler_registry

# Long set (#354): 11.0 s measured — the tests wait on real router timers and stub-engine latency.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]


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


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def _start(app: FastAPI, port: int):
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            return server, task
        await asyncio.sleep(0.05)
    raise RuntimeError(f"server on port {port} failed to start")


async def _shutdown(*pairs) -> None:
    for server, task in pairs:
        if server is not None:
            server.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5)
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass


async def _admin_id() -> int:
    async with get_session_factory()() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return admin.id


async def _create_key(user_id: int, name: str) -> str:
    raw = generate_client_key()
    async with get_session_factory()() as session:
        session.add(ClientKey(
            user_id=user_id, name=name, key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False,
        ))
        await session.commit()
    return raw


def _engine(model: str, served_by: str, slow_s: float) -> FastAPI:
    app = FastAPI(openapi_url=None)

    @app.get("/v1/models")
    async def _models():
        return {"object": "list", "data": [{"id": model, "object": "model", "owned_by": "mock"}]}

    @app.post("/v1/chat/completions")
    async def _chat(request: Request):
        await request.json()
        await asyncio.sleep(slow_s)
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:8]}", "object": "chat.completion",
            "created": int(time.time()), "model": model, "served_by": served_by,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    return app


async def _server(owner_id: int, engine_port: int, name: str) -> int:
    async with get_session_factory()() as session:
        server = Server(
            owner_id=owner_id, name=f"{name}-{engine_port}", connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", max_concurrent=1,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        assert server.id is not None
        server_id = server.id
    await discover_server(server_id)
    return server_id


async def _profile(owner_id: int, name: str, entries: list[str]) -> None:
    async with get_session_factory()() as session:
        session.add(VirtualProfile(
            owner_id=owner_id, name=name, strategy=VirtualStrategy.custom,
            entries_json=json.dumps([{"model": m} for m in entries]),
        ))
        await session.commit()


async def _chat(client: httpx.AsyncClient, key: str, model: str) -> httpx.Response:
    return await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "messages": [{"role": "user", "content": "hello"}]},
    )


async def _rows(model: str) -> list[RequestLog]:
    await flush_logs()
    async with get_session_factory()() as session:
        rows = (await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model)
        )).all()
    return list(rows)


async def _set_status(server_id: int, model_id: str, status: ModelStatus) -> None:
    async with get_session_factory()() as session:
        row = (await session.exec(
            select(ServerModel).where(
                ServerModel.server_id == server_id, ServerModel.model_id == model_id
            )
        )).first()
        assert row is not None
        row.status = status
        session.add(row)
        await session.commit()


async def _fleet(uid: str, *, slow_a: float, slow_b: float):
    """Two engines advertising different models, behind one `custom` pool ordered A then B."""
    model_a, model_b = f"sa-{uid}", f"sb-{uid}"
    port_a, port_b, router_port = _free_port(), _free_port(), _free_port()
    engine_a = await _start(_engine(model_a, "A", slow_a), port_a)
    engine_b = await _start(_engine(model_b, "B", slow_b), port_b)
    router = await _start(router_app, router_port)
    client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=30)
    admin_id = await _admin_id()
    key = await _create_key(admin_id, f"sta-{uid}")
    server_a = await _server(admin_id, port_a, "sta-a")
    server_b = await _server(admin_id, port_b, "sta-b")
    profile = f"pool-{uid}"
    await _profile(admin_id, profile, [model_a, model_b])
    return client, key, profile, server_a, server_b, (engine_a, engine_b, router)


async def test_a_saturated_pool_entry_no_longer_holds_the_request_the_next_one_can_take():
    uid = uuid.uuid4().hex[:8]
    (client, key, profile, server_a, server_b, servers) = await _fleet(uid, slow_a=1.2, slow_b=0.05)
    try:
        warm = await _chat(client, key, profile)
        assert warm.status_code == 200 and warm.json()["served_by"] == "A", warm.text

        busy = asyncio.create_task(_chat(client, key, profile))  # A's only slot, mid-engine
        await asyncio.sleep(0.3)                                  # …A is saturated, B is idle
        second = await _chat(client, key, profile)
        first = await busy

        assert second.status_code == 200 and first.status_code == 200, (second.text, first.text)
        assert second.json()["served_by"] == "B", (
            f"queued behind the busy pool entry instead of served now: {second.text}"
        )
        rows = {r.server_id: r for r in await _rows(profile) if r.status == 200}
        assert rows[server_b].queue_wait_ms == 0, (
            f"request queued instead of falling through: {rows[server_b].queue_wait_ms} ms"
        )
        assert rows[server_a].latency_ms >= int(1.2 * 1000) * 0.8
    finally:
        await client.aclose()
        await _shutdown(*servers)


async def test_every_full_candidate_answers_queue_full_after_the_fleet_was_tried():
    uid = uuid.uuid4().hex[:8]
    (client, key, profile, _a, _b, servers) = await _fleet(uid, slow_a=1.2, slow_b=1.2)
    try:
        with _settings(queue_global_depth=2):  # 2 slots + 2 waiting fleet-wide; the 5th is refused
            responses = await asyncio.gather(*[_chat(client, key, profile) for _ in range(5)])
        refused = [r for r in responses if r.status_code == 503]
        served = [r for r in responses if r.status_code == 200]
        assert len(served) == 4, [r.status_code for r in responses]  # 2 slots + 2 queued
        assert len(refused) == 1, [r.status_code for r in responses]
        body = refused[0].json()
        assert body["error"]["code"] == "queue_full", body
        assert refused[0].headers.get("retry-after") == "1"
        assert "Every server" in body["error"]["message"], body
        rows = [r for r in await _rows(profile) if r.status == 503]
        assert len(rows) == 1 and rows[0].error_class == "queue_full", [
            (r.status, r.error_class) for r in rows
        ]
        # A refusal is the router's admission decision, not a machine's failure (#133), and this
        # one waited nothing — which is what separates it from `queue_timeout`.
        assert rows[0].server_id is None
        assert not rows[0].queue_wait_ms
    finally:
        await client.aclose()
        await _shutdown(*servers)


async def test_a_cold_pool_entry_still_cannot_take_a_request_from_a_busy_resident_one():
    """#314 must never trade a short queue for a model load: `ready` is part of *can start now*.
    (The unit test below is the isolation; this one shows the queued outcome end to end.)"""
    uid = uuid.uuid4().hex[:8]
    model_b = f"sb-{uid}"
    (client, key, profile, _a, server_b, servers) = await _fleet(uid, slow_a=1.2, slow_b=0.05)
    try:
        await _set_status(server_b, model_b, ModelStatus.unloaded)
        warm = await _chat(client, key, profile)
        assert warm.status_code == 200 and warm.json()["served_by"] == "A", warm.text

        busy = asyncio.create_task(_chat(client, key, profile))
        await asyncio.sleep(0.3)
        second = await _chat(client, key, profile)
        first = await busy

        assert second.status_code == 200, second.text
        assert second.json()["served_by"] == "A", (
            f"a cold idle machine took the request from a warm busy one: {second.text}"
        )
        assert first.status_code == 200
        waited = [r for r in await _rows(profile) if r.status == 200 and (r.queue_wait_ms or 0) > 0]
        assert waited, "the request should have queued behind A's batch, not been refused"
    finally:
        await client.aclose()
        await _shutdown(*servers)


# --------------------------------------------------------------------------- the predicate
def _bare_server(server_id: int, *, slots: int = 1, single_model: bool = False) -> Server:
    """An unpersisted row: the reader only consults `id`, and the registry is keyed by it."""
    return Server(
        id=server_id, owner_id=1, name=f"unit-{server_id}", connect_mode=ConnectMode.direct,
        engine_url="http://127.0.0.1:9", max_concurrent=slots, single_model_mode=single_model,
    )


def _row(server_id: int, model: str, status: ModelStatus = ModelStatus.ready) -> ServerModel:
    return ServerModel(server_id=server_id, model_id=model, status=status)


@contextlib.contextmanager
def _scratch_scheduler(server: Server):
    sched = scheduler_registry.get(server)
    try:
        yield sched
    finally:
        scheduler_registry.drop(server.id)  # type: ignore[arg-type]


def test_start_now_requires_a_slot_nobody_queued_and_a_resident_model():
    free, busy, behind, warming, gone = 990_001, 990_002, 990_003, 990_004, 990_005
    assert _can_start_now(_bare_server(free), _row(free, "m"), "m") is True
    assert _can_start_now(_bare_server(free), _row(free, "m", ModelStatus.unloaded), "m") is False
    assert _can_start_now(_bare_server(free), _row(free, "m", ModelStatus.loading), "m") is False

    with _scratch_scheduler(_bare_server(busy)) as sched:
        sched.active = 1  # at `max_concurrent`: nothing starts here
        assert _can_start_now(_bare_server(busy), _row(busy, "m"), "m") is False

    with _scratch_scheduler(_bare_server(behind)) as sched:
        sched.queued = 1  # a waiter is already ahead — a fresh grab would overtake it (#122)
        assert _can_start_now(_bare_server(behind), _row(behind, "m"), "m") is False

    with _scratch_scheduler(_bare_server(warming)) as sched:
        sched.begin_probe("m")  # #103: the engine is mid-load, no slot may be granted for it
        assert _can_start_now(_bare_server(warming), _row(warming, "m"), "m") is False
        assert _can_start_now(_bare_server(warming), _row(warming, "other"), "other") is True

    with _scratch_scheduler(_bare_server(gone)) as sched:
        sched.closed = True  # the server went away: nothing is served from it
        assert _can_start_now(_bare_server(gone), _row(gone, "m"), "m") is False


def test_single_model_server_busy_on_one_model_cannot_start_another():
    sid = 990_010
    server = _bare_server(sid, slots=4, single_model=True)
    with _scratch_scheduler(server) as sched:
        sched.active = 1  # one request in flight…
        sched.active_by_model = {"x": 1}
        sched.current_model = "x"
        assert sched.headroom("x") == 3  # …and its model still has three slots free
        assert _can_start_now(server, _row(sid, "x"), "x") is True
        assert sched.headroom("y") == 0
        assert _can_start_now(server, _row(sid, "y"), "y") is False  # #98: waits for the drain


def test_startable_candidates_go_first_and_each_group_keeps_its_order():
    a, b, c = 990_020, 990_021, 990_022
    path = "/v1/chat/completions"
    choices = [
        Choice(_bare_server(a), "ma", _row(a, "ma")),
        Choice(_bare_server(b), "mb", _row(b, "mb")),
        Choice(_bare_server(c), "mc", _row(c, "mc")),
    ]
    with _scratch_scheduler(_bare_server(a)) as busy_a:
        busy_a.active = 1
        reordered = _prefer_startable(choices, path)
        assert [ch.server.id for ch in reordered] == [b, c, a]
        # Reordering, never dropping: a busy machine stays the fallback if the startable ones fail.
        assert {ch.server.id for ch in reordered} == {a, b, c}


def test_the_walk_order_is_unchanged_when_nothing_can_start_or_everything_can():
    a, b = 990_030, 990_031
    path = "/v1/chat/completions"
    idle = [Choice(_bare_server(a), "ma", _row(a, "ma")),
            Choice(_bare_server(b), "mb", _row(b, "mb"))]
    with _scratch_scheduler(_bare_server(a)), _scratch_scheduler(_bare_server(b)):
        assert _prefer_startable(idle, path) == idle

    busy = [Choice(_bare_server(a), "ma", _row(a, "ma")),
            Choice(_bare_server(b), "mb", _row(b, "mb"))]
    with _scratch_scheduler(_bare_server(a)) as sa, _scratch_scheduler(_bare_server(b)) as sb:
        sa.active = 1
        sb.active = 1
        assert _prefer_startable(busy, path) == busy


def test_a_hard_route_is_never_reordered_and_a_gapped_machine_is_never_startable():
    sid, other = 990_040, 990_041
    path = "/v1/embeddings"
    hard = [Choice(_bare_server(sid), "m", _row(sid, "m"))]  # §6.8: one candidate, chain intact
    assert _prefer_startable(hard, path) == hard

    choices = [Choice(_bare_server(sid), "m", _row(sid, "m")),
               Choice(_bare_server(other), "m", _row(other, "m"))]
    route_gaps.note(sid, path)  # #233 already knows this origin has no such route
    try:
        with _scratch_scheduler(_bare_server(sid)), _scratch_scheduler(_bare_server(other)) as busy:
            busy.active = 1  # the only machine not ruled out is busy, so nothing is startable
            # A gapped machine must not become "startable" and jump ahead: it would take the slot
            # and the warm gate's load for a route the origin has already refused (#311's shape).
            assert _prefer_startable(choices, path) == choices
    finally:
        route_gaps.forget(sid)


def test_the_scratch_schedulers_do_not_survive_their_tests():
    # A phantom scheduler for a real server id would hand a later test a queue that does not exist.
    for sid in range(990_000, 990_060):
        assert scheduler_registry.peek(sid) is None
