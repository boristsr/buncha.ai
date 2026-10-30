"""#233's invalidation rule: the gap memory is kept until something says the engine may have moved.

The memory first shipped with a 15-minute timeout, on the reasoning that an engine can gain a route
without anyone noticing and must not stay excluded forever. The maintainer's decision on 2026-10-30
replaces the clock with events: an entry stands until the engine verdict is re-derived and the engine
family or version has actually changed (`forgotten_version`), until a forced re-probe re-derives it and
finds the same engine (`forgotten_refresh` — an operator's *Refresh models*, or a tunnel agent
reconnecting to its engine), until the server row is deleted, or until that path answers with something
other than a gap. #254 records what to watch now that nothing ages out on a clock.

`discover_server` is the only writer of these events, so the cases are asserted through it against mock
engines rather than through the table (whose vocabulary is pinned in
`tests/test_route_gap_memory.py`). A gap is written directly rather than earned through a request walk:
this ticket is about what clears it, and #233's own walk tests already show what writes it.

The engine is shaped like llama.cpp server, whose `/props` general version is what the fingerprint
records for that family (#87) — so moving that string is exactly the signal that should drop the memory.
The model list advertises one id either way, because a gap belongs to a route, not to an advertised id.
"""
from __future__ import annotations

import asyncio
import os
import socket
import uuid

import uvicorn
from fastapi import FastAPI
from sqlmodel import select

from llm_router.db import get_session_factory
from llm_router.models import ConnectMode, Server, ServerStatus, ShareScope, User
from llm_router.proxy.discovery import discover_server
from llm_router.proxy.route_gaps import (
    GAP_FORGOT_REFRESH,
    GAP_FORGOT_VERSION,
    GAP_KNOWN,
    route_gaps,
)

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
PATH = "/v1/audio/speech"
MODEL = f"gap-cycle-{uuid.uuid4().hex[:6]}"


# --------------------------------------------------------------------------- harness
def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = int(s.getsockname()[1])
    s.close()
    return port


async def _start(app: FastAPI):
    """A mock engine on a free port, returned with its shutdown handle."""
    config = uvicorn.Config(app, host="127.0.0.1", port=_free_port(),
                            log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            return f"http://127.0.0.1:{config.port}", server, task
        await asyncio.sleep(0.05)
    raise RuntimeError(f"engine on port {config.port} failed to start")


async def _stop(server: uvicorn.Server, task: asyncio.Task) -> None:
    server.should_exit = True
    try:
        await asyncio.wait_for(task, timeout=5)
    except (TimeoutError, asyncio.CancelledError, Exception):
        pass


async def _admin_id() -> int:
    async with get_session_factory()() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return admin.id


async def _create_server(owner_id: int, url: str) -> int:
    """A direct server that has never been probed, so its engine verdict is still unset."""
    async with get_session_factory()() as session:
        server = Server(
            owner_id=owner_id, name=f"gap-cycle-{uuid.uuid4().hex[:6]}",
            connect_mode=ConnectMode.direct, engine_url=url, share_scope=ShareScope.owner,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    assert server_id is not None
    return server_id


async def _stored_version(server_id: int) -> str | None:
    async with get_session_factory()() as session:
        server = await session.get(Server, server_id)
        assert server is not None
        return server.engine_version


async def _status(server_id: int) -> str:
    async with get_session_factory()() as session:
        server = await session.get(Server, server_id)
        assert server is not None
        return server.status.value


def _engine_app(version: dict) -> FastAPI:
    """A llama.cpp-shaped engine whose advertised build version is mutable between cycles."""
    app = FastAPI()

    @app.get("/v1/models")
    async def _models():
        return {"object": "list",
                "data": [{"id": MODEL, "object": "model", "owned_by": "llama.cpp"}]}

    @app.get("/props")
    async def _props():
        return {"model_type": "llama", "general": {"version": version["v"], "n_ctx": 4096}}

    return app


async def _live_server_with_a_gap(version: dict):
    """A discovered, online server plus its engine, with the speech gap noted by hand.

    Discovery runs first so the server has a stored engine verdict: the interesting question is what a
    *later* cycle does to the memory, not what the first cycle did to an empty table. The gap is written
    directly — #233's walk tests cover what writes it from traffic, and this file is about clearing it.
    """
    url, engine, task = await _start(_engine_app(version))
    server_id = await _create_server(await _admin_id(), url)
    assert await discover_server(server_id) is True
    assert await _status(server_id) == ServerStatus.online.value
    route_gaps.note(server_id, PATH)
    assert route_gaps.paths(server_id) == [PATH]
    return server_id, engine, task


# --------------------------------------------------------------------------- the events
async def test_an_ordinary_health_cycle_leaves_the_memory_alone():
    """A steady server is not re-fingerprinted (#87), so its gaps keep standing and keep saving the trip.

    This is the point of dropping the timeout: under the old rule the entry would have aged out during a
    quiet period and the next speech request would pay for the same 404 again — the thrash #233 exists to
    stop.
    """
    server_id, engine, task = await _live_server_with_a_gap({"v": "b1800"})
    try:
        assert await discover_server(server_id) is True   # an ordinary cycle, nobody pressed anything
        assert route_gaps.paths(server_id) == [PATH]
        assert route_gaps.forgotten_paths(server_id) == {}
        assert route_gaps.why_unknown(server_id, PATH) == GAP_KNOWN
    finally:
        await _stop(engine, task)


async def test_a_forced_refresh_clears_it_even_when_the_engine_is_the_same():
    """*Refresh models* is the operator's off-switch, whatever the engine reports back.

    The memory goes because it was asked to, and the ledger reason says so rather than implying an
    upgrade nobody saw: `forgotten_refresh`, not `forgotten_version`.
    """
    server_id, engine, task = await _live_server_with_a_gap({"v": "b1800"})
    try:
        assert await discover_server(server_id, force_reprobe=True) is True
        assert await _stored_version(server_id) == "b1800"                 # the engine read back the same
        assert route_gaps.paths(server_id) == []                            # eligible again next request
        assert route_gaps.forgotten_paths(server_id) == {PATH: GAP_FORGOT_REFRESH}
    finally:
        await _stop(engine, task)


async def test_a_refresh_that_finds_a_newer_version_names_the_engine_reason():
    """The engine's build moved, so its route table may have moved with it: a different fact, a different
    reason, and one that makes the next attempt read as a deliberate re-check."""
    version = {"v": "b1800"}
    server_id, engine, task = await _live_server_with_a_gap(version)
    try:
        version["v"] = "b1900"
        assert await discover_server(server_id, force_reprobe=True) is True
        assert await _stored_version(server_id) == "b1900"
        assert route_gaps.paths(server_id) == []
        assert route_gaps.forgotten_paths(server_id) == {PATH: GAP_FORGOT_VERSION}
    finally:
        await _stop(engine, task)


async def test_the_first_probe_reports_an_engine_reason_from_nothing():
    """A server discovered for the first time has no stored verdict, so the re-derivation *is* a change.

    Forced first discovery with a gap already noted — a tunnel agent connecting before the router has ever
    fingerprinted this engine — must not claim an operator pressed a button.
    """
    url, engine, task = await _start(_engine_app({"v": "b1800"}))
    server_id = await _create_server(await _admin_id(), url)
    route_gaps.note(server_id, PATH)
    try:
        assert await discover_server(server_id, force_reprobe=True) is True
        assert await _stored_version(server_id) == "b1800"
        assert route_gaps.forgotten_paths(server_id) == {PATH: GAP_FORGOT_VERSION}
    finally:
        await _stop(engine, task)


async def test_a_relearned_gap_survives_until_the_next_event():
    """The refresh clears, the engine answers the gap again, and the new answer stands just as long."""
    server_id, engine, task = await _live_server_with_a_gap({"v": "b1800"})
    try:
        assert await discover_server(server_id, force_reprobe=True) is True
        route_gaps.note(server_id, PATH)                    # the engine 404'd again after the refresh
        assert route_gaps.forgotten_paths(server_id) == {}  # the newest fact wins (#66)
        assert await discover_server(server_id) is True     # an ordinary cycle leaves it alone
        assert route_gaps.paths(server_id) == [PATH]
        assert route_gaps.why_unknown(server_id, PATH) == GAP_KNOWN
    finally:
        await _stop(engine, task)
