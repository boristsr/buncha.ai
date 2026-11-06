"""#233: an endpoint gap walks the candidate list; a genuine fault still gets one failover.

Before this ticket one number decided both cases: `_MAX_ATTEMPTS` = 2 ended the walk whether the engine
said "I don't mount that route" (a free answer) or failed expensively (a timeout, or GPU work already
spent). So two chat-only hosts with no `/v1/audio/speech` spent the whole budget on their two 404s and a
third server that does implement the route, ranked third, was never contacted — the client got
`endpoint_not_supported` for a fleet that could serve it. The retry rules are now split by answer class,
and a server's gap answer is remembered in memory so later requests do not pay for it again.

Everything is asserted through the request ledger rather than through internals: per-attempt rows say
which servers were contacted and with what answer, so "the third server was reached" and "the known-gap
server was not asked again" are both observable. Each request that must see the *candidate walk* uses a
fresh client key: a successful serve pins that key to the serving server (§6.8), and a pinned request
never walks at all — reusing one key here would prove the pin rather than the gap memory.

#234 Part 2 adds the other half of what the ledger must say: a skipped candidate logs nothing, so every
gap row is a discovery, and the row names which kind (`gap_reason`) — never tried, a gap the router knew
and stopped believing, or a route that answered and has gone away again.

**#327 is why these mocks answer the probe's control path.** A chat-only host that `404`s the speech route
*and* `404`s `/v1/lm-router-probe-unrouted` is a proven negative, and since #327 its host leaves the
candidate set before dispatch — the walk here would never run and no gap row would ever be written. So the
gap mocks 404 the route and answer the control path with a plain 200, which is #310's undecided pair
(`404_not_agreed_by_control`, verdict `unmeasured`) and the fleet shape LM Studio's shim actually has. That
is the fleet #233's memory still governs: a route the battery could not decide is only ever learned about
by asking, and this file is the guard on what happens when it is asked. `tests/test_matrix_dispatch_skip.py`
is the guard on the agreeing pair, where the durable verdict excludes the host instead.
"""
from __future__ import annotations

import asyncio
import os
import socket
import uuid

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlmodel import select

from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.db import get_session_factory
from llm_router.main import app as router_app
from llm_router.models import ClientKey, ConnectMode, KeyPriority, RequestLog, Server, ShareScope, User
from llm_router.proxy.discovery import discover_server
from llm_router.proxy.protocols import PROBE_CONTROL_PATH
from llm_router.proxy.route_gaps import (
    GAP_FORGOT_REFRESH,
    GAP_NEVER_TRIED,
    GAP_ROUTE_ANSWERED,
    route_gaps,
)
from llm_router.routing.log_writer import flush_logs

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
SPEECH = "/v1/audio/speech"

# Every mock engine advertises the same accumulated list, so candidate resolution really offers all of a
# test's servers: the difference between them is which routes they mount, not which models they carry.
# Each test adds its own id, so the request-log rows it reads back are only its own.
ADVERTISED: list[str] = []


def _advertise() -> dict:
    return {"object": "list",
            "data": [{"id": m, "object": "model", "owned_by": "mock"} for m in ADVERTISED]}


def _model(tag: str) -> str:
    """A model id every engine in the test advertises, unique to this test."""
    model = f"walk-tts-{tag}-{uuid.uuid4().hex[:6]}"
    ADVERTISED.append(model)
    return model


# --------------------------------------------------------------------------- engines
# The complete one: advertises the model and implements the speech route.
tts_app = FastAPI()


@tts_app.get("/v1/models")
async def _tts_models():
    return _advertise()


@tts_app.post(SPEECH)
async def _tts_speech(request: Request):
    return {"audio": "ok"}


# The incomplete one: advertises the model and mounts nothing else, so a speech request reaches it and
# answers 404 — the capability gap §7 routes around.
chat_only_app = FastAPI()


@chat_only_app.get("/v1/models")
async def _bare_models():
    return _advertise()


@chat_only_app.post(PROBE_CONTROL_PATH)
async def _bare_control():
    """A plain 200 on a path nothing mounts, so the battery cannot corroborate this host's `404` (#327).

    Without it the pair agrees and the stored verdict says `unsupported`, which since #327 means the host
    is excluded at eligibility and never reaches the walk this file exists to measure.
    """
    return {"ok": True}


# The broken one: implements the route and fails on it. Expensive by definition, so it is what the
# fault budget is for.
faulty_app = FastAPI()


@faulty_app.get("/v1/models")
async def _faulty_models():
    return _advertise()


@faulty_app.post(SPEECH)
async def _faulty_speech():
    return JSONResponse({"error": {"message": "boom", "type": "server_error"}}, status_code=500)


def _flip_app(state: dict) -> FastAPI:
    """An engine whose speech route can be mounted and unmounted while the router holds it (#234 Part 2).

    Only the route changes: `/v1/models` keeps advertising the model either way, because §5's gap is an
    engine that advertises and answers "no such route", and an engine that serves the route is not a gap
    whatever it advertises.
    """
    app = FastAPI()

    @app.get("/v1/models")
    async def _flip_models():
        return _advertise()

    @app.post(SPEECH)
    async def _flip_speech():
        if not state["mounted"]:
            return JSONResponse({"error": {"message": "no such route", "type": "invalid_request_error"}},
                                status_code=404)
        return {"audio": "ok"}

    @app.post(PROBE_CONTROL_PATH)
    async def _flip_control():
        """Same as above: an uncorroborated `404` keeps this host a candidate, which is what the flip
        below needs to be observable at all (#327)."""
        return {"ok": True}

    return app


# --------------------------------------------------------------------------- harness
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


async def _create_key(user_id: int) -> str:
    """A fresh key: pins are keyed by (key, model), so a new key starts from the candidate walk."""
    raw = generate_client_key()
    async with get_session_factory()() as session:
        session.add(ClientKey(
            user_id=user_id, name=f"gap-key-{uuid.uuid4().hex[:6]}", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium,
        ))
        await session.commit()
    return raw


async def _create_server(owner_id: int, engine_port: int, name: str) -> int:
    """A direct server, discovered so its model rows exist. Created in call order, so the ids encode the
    order the scoring falls back to when nothing else distinguishes the candidates."""
    async with get_session_factory()() as session:
        server = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", share_scope=ShareScope.all,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    await discover_server(server_id)  # first health check doubles as discovery (§6.6)
    return server_id


async def _rows(model: str) -> list[RequestLog]:
    await flush_logs()
    async with get_session_factory()() as session:
        return list((await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model)
        )).all())


def _gaps(rows: list[RequestLog]) -> list[RequestLog]:
    """The route-gap rows, oldest dispatch first, so a test can name which attempt it means."""
    return sorted((r for r in rows if r.error_class == "unsupported_endpoint"),
                  key=lambda r: r.id or 0)


def _served(rows: list[RequestLog]) -> list[RequestLog]:
    return [r for r in rows if r.status == 200]


async def _speech(router_port: int, key: str, model: str) -> httpx.Response:
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                 headers={"Authorization": f"Bearer {key}"}, timeout=30.0) as c:
        return await c.post(SPEECH, json={"model": model, "input": "say this", "voice": "alloy"})


# --------------------------------------------------------------------------- the walk
@pytest.mark.slow  # long set (#354): >= 1 s measured
async def test_two_gap_answers_do_not_use_up_the_search():
    """The bug: two chat-only hosts 404 on the route, the capable host ranks third, and the client was
    told nobody implements it. A route-absent answer now spends no fault attempt, so the walk reaches the
    third server and the client gets its audio."""
    gap_a_port, gap_b_port, good_port, router_port = (_free_port() for _ in range(4))
    engines = [await _start(chat_only_app, gap_a_port), await _start(chat_only_app, gap_b_port),
               await _start(tts_app, good_port)]
    router = await _start(router_app, router_port)
    model = _model("walk")
    route_gaps.clear()
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        # Created first, so they are the lower ids: the first two candidates by the scoring's tie-break.
        servers = [await _create_server(admin_id, gap_a_port, f"gap-a-{router_port}"),
                   await _create_server(admin_id, gap_b_port, f"gap-b-{router_port}"),
                   await _create_server(admin_id, good_port, f"good-{router_port}")]

        resp = await _speech(router_port, key, model)
        assert resp.status_code == 200, resp.text
        assert resp.json()["audio"] == "ok"  # the router also rewrites `model` to what it routed to

        rows = await _rows(model)
        assert len(_gaps(rows)) == 2, "both incapable hosts were tried, not just the first two"
        assert {r.server_id for r in _gaps(rows)} == {servers[0], servers[1]}
        assert len(_served(rows)) == 1 and _served(rows)[0].server_id == servers[2]

        # #234 Part 2: neither host had ever answered this path, so both rows say what they taught the
        # router rather than leaving the row to imply the router asked blindly.
        assert [r.gap_reason for r in _gaps(rows)] == [GAP_NEVER_TRIED, GAP_NEVER_TRIED]
        assert _served(rows)[0].gap_reason is None, "a served attempt is not a route gap"
    finally:
        route_gaps.clear()
        await _shutdown(*engines, router)


@pytest.mark.slow  # long set (#354): >= 1 s measured
async def test_a_fault_still_costs_first_candidate_plus_one_failover():
    """The other half of the split: two hosts that fail on the route are expensive, so the walk stops
    after first candidate + one failover and relays that engine's answer. The capable third server is
    never contacted — widening the walk for gaps must not widen it for faults."""
    bad_a_port, bad_b_port, good_port, router_port = (_free_port() for _ in range(4))
    engines = [await _start(faulty_app, bad_a_port), await _start(faulty_app, bad_b_port),
               await _start(tts_app, good_port)]
    router = await _start(router_app, router_port)
    model = _model("fault")
    route_gaps.clear()
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        servers = [await _create_server(admin_id, bad_a_port, f"bad-a-{router_port}"),
                   await _create_server(admin_id, bad_b_port, f"bad-b-{router_port}"),
                   await _create_server(admin_id, good_port, f"good-fault-{router_port}")]

        resp = await _speech(router_port, key, model)
        assert resp.status_code == 500, resp.text

        rows = await _rows(model)
        assert len(rows) == 2, "first candidate + one failover, then the walk stops"
        assert {r.server_id for r in rows} == {servers[0], servers[1]}
        assert all(r.error_class == "upstream_5xx" for r in rows)
        assert not _served(rows), "the third server was never tried"
        # #234 Part 2: a 5xx says nothing about whether the route is mounted, so it neither records a gap
        # nor clears one — an engine that is merely sick stays eligible.
        assert not route_gaps.paths(servers[0]) and not route_gaps.paths(servers[1])
        assert not route_gaps.forgotten_paths(servers[0])
    finally:
        route_gaps.clear()
        await _shutdown(*engines, router)


async def test_a_known_gap_is_skipped_for_every_client_until_the_engine_is_re_probed():
    """The memory is per server, not per client: a second key with no pin is served without ever asking
    the incapable host, so no slot, no round trip and no attempt row are spent. Forgetting it is the
    forced re-probe — what an operator presses after an upgrade (#233 dropped the timeout, so nothing
    else clears it) — and a re-probed server is asked again."""
    gap_port, good_port, router_port = (_free_port() for _ in range(3))
    engines = [await _start(chat_only_app, gap_port), await _start(tts_app, good_port)]
    router = await _start(router_app, router_port)
    model = _model("memory")
    route_gaps.clear()
    try:
        admin_id = await _admin_id()
        gap_id = await _create_server(admin_id, gap_port, f"mem-gap-{router_port}")
        good_id = await _create_server(admin_id, good_port, f"mem-good-{router_port}")

        first = await _speech(router_port, await _create_key(admin_id), model)
        assert first.status_code == 200
        assert route_gaps.has(gap_id, SPEECH)
        gaps = _gaps(await _rows(model))
        assert len(gaps) == 1
        assert gaps[0].gap_reason == GAP_NEVER_TRIED  # this attempt is what taught the router

        second = await _speech(router_port, await _create_key(admin_id), model)
        assert second.status_code == 200
        rows = await _rows(model)
        # Still one gap row: the incapable server was skipped before its slot, so it was never asked.
        assert len(_gaps(rows)) == 1
        assert len(_served(rows)) == 2
        assert all(r.server_id == good_id for r in _served(rows))

        # A forced re-probe clears it, so an engine upgraded into having the route is asked again.
        await discover_server(gap_id, force_reprobe=True)
        assert not route_gaps.has(gap_id, SPEECH)

        third = await _speech(router_port, await _create_key(admin_id), model)
        assert third.status_code == 200
        gaps = _gaps(await _rows(model))
        assert len(gaps) == 2
        # #234 Part 2: the row says the router *had* known and the re-probe dropped it, which is the
        # difference between "we asked a host we never asked" and "we asked because the engine changed".
        # The mock engine reports the same floor verdict on both cycles, so this is a re-probe rather
        # than an engine change — see tests/test_gap_invalidation_events.py for the version half.
        assert gaps[1].gap_reason == GAP_FORGOT_REFRESH
    finally:
        route_gaps.clear()
        await _shutdown(*engines, router)


async def test_a_route_that_came_and_went_blames_the_engine_not_the_memory():
    """A host that gains the route and loses it again must read as the engine's change of mind.

    The first gap is a discovery, the re-probe makes the host eligible again, and a served request proves
    the route is mounted. When the route disappears a second time — with no re-probe in between — the last
    thing the router knew was that this host *answers* the path, so the new row says `route_answered`.
    Without that positive marker the row would repeat the older expiry reason and send an operator looking
    for a memory that went stale instead of an engine that changed.
    """
    flip_port, router_port = _free_port(), _free_port()
    state = {"mounted": False}
    engines = [await _start(_flip_app(state), flip_port)]
    router = await _start(router_app, router_port)
    model = _model("flip")
    route_gaps.clear()
    try:
        admin_id = await _admin_id()
        flip_id = await _create_server(admin_id, flip_port, f"flip-{router_port}")

        first = await _speech(router_port, await _create_key(admin_id), model)
        assert first.status_code == 404  # the fleet has the route nowhere, so the client is told so
        gaps = _gaps(await _rows(model))
        assert len(gaps) == 1 and gaps[0].gap_reason == GAP_NEVER_TRIED
        assert route_gaps.has(flip_id, SPEECH)

        # The engine gains the route, and the operator's forced re-probe drops the remembered gap.
        state["mounted"] = True
        await discover_server(flip_id, force_reprobe=True)
        assert not route_gaps.has(flip_id, SPEECH)

        second = await _speech(router_port, await _create_key(admin_id), model)
        assert second.status_code == 200
        rows = await _rows(model)
        assert len(_gaps(rows)) == 1, "a route that is served is not a gap"
        assert route_gaps.forgotten_paths(flip_id) == {SPEECH: GAP_ROUTE_ANSWERED}

        # The route goes away again, and nothing re-probed in between: the row must blame the engine.
        state["mounted"] = False
        third = await _speech(router_port, await _create_key(admin_id), model)
        assert third.status_code == 404
        gaps = _gaps(await _rows(model))
        assert len(gaps) == 2
        assert gaps[1].gap_reason == GAP_ROUTE_ANSWERED
        assert gaps[1].server_id == flip_id
    finally:
        route_gaps.clear()
        await _shutdown(*engines, router)


async def test_a_fleet_with_the_route_nowhere_still_says_so():
    """With every candidate's gap remembered, nobody is contacted at all — and the client is still told
    `endpoint_not_supported` naming the route and the model, rather than a fault that never happened."""
    gap_port, router_port = _free_port(), _free_port()
    engine = await _start(chat_only_app, gap_port)
    router = await _start(router_app, router_port)
    model = _model("nowhere")
    route_gaps.clear()
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        await _create_server(admin_id, gap_port, f"only-gap-{router_port}")

        first = await _speech(router_port, key, model)
        assert first.status_code == 404
        assert first.json()["error"]["code"] == "endpoint_not_supported"

        second = await _speech(router_port, key, model)
        assert second.status_code == 404
        body = second.json()
        assert body["error"]["code"] == "endpoint_not_supported"
        assert model in body["error"]["message"] and SPEECH in body["error"]["message"]
        # The second request contacted nothing: the same honest answer, with no new attempt row behind it.
        rows = await _rows(model)
        assert len(_gaps(rows)) == 1
        assert _gaps(rows)[0].gap_reason == GAP_NEVER_TRIED
        assert all(r.gap_reason is None for r in rows if r.error_class != "unsupported_endpoint")
    finally:
        route_gaps.clear()
        await _shutdown(engine, router)
