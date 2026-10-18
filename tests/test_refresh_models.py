"""Manual model refresh (#81).

Discovery rides the health-check cadence and only enriches models it has not seen before. The
manual refresh — the ``POST /admin/api/v1/servers/{id}/refresh`` endpoint and the "Refresh models"
button on the servers page — forces a full re-probe now: it re-detects the engine family and
re-reads every advertised model, so an operator who loads a model on the engine does not wait for
the next cycle. These tests cover the success path (a model the router had not discovered shows up
after a refresh), the unreachable path (502), and the button's presence on the servers page.
"""
from __future__ import annotations

import asyncio
import socket
import uuid

import pytest
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select

from llm_router.admin.servers import refresh_server
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import ConnectMode, Server, ServerModel, ShareScope, User
from llm_router.proxy.discovery import discover_server
from llm_router.security import hash_password

DEAD_ENGINE = "http://127.0.0.1:59997"


# --------------------------------------------------------------------------- harness
def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def _start(engine: FastAPI, port: int):
    config = uvicorn.Config(engine, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            return server, task
        await asyncio.sleep(0.05)
    raise RuntimeError(f"engine on port {port} failed to start")


async def _shutdown(server, task) -> None:
    server.should_exit = True
    try:
        await asyncio.wait_for(task, timeout=5)
    except (TimeoutError, asyncio.CancelledError, Exception):
        pass


async def _ensure_tables() -> None:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)


async def _live_count(sid: int) -> int:
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.exec(
                select(ServerModel).where(ServerModel.server_id == sid, ServerModel.deleted_at.is_(None))
            )
        ).all()
        return len(rows)


def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": username, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303


# --------------------------------------------------------------------------- success: refresh finds a new model
def test_refresh_endpoint_discovers_a_model_the_router_had_not_seen():
    advertised = ["a"]
    engine = FastAPI()

    @engine.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": m, "object": "model", "owned_by": "test"} for m in advertised]}

    async def _go() -> tuple[int, int]:
        await _ensure_tables()
        port = _free_port()
        server, task = await _start(engine, port)
        try:
            factory = get_session_factory()
            async with factory() as session:
                owner = User(username=f"rf-{uuid.uuid4().hex[:8]}", password_hash="x", is_admin=True)
                session.add(owner)
                await session.commit()
                await session.refresh(owner)
                srv = Server(
                    owner_id=owner.id, name=f"rf-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
                    engine_url=f"http://127.0.0.1:{port}", share_scope=ShareScope.owner,
                )
                session.add(srv)
                await session.commit()
                await session.refresh(srv)
                sid, oid = srv.id, owner.id

            # First discovery sees only "a".
            assert await discover_server(sid)
            before = await _live_count(sid)

            # The engine loads a new model, but the router has NOT run a cycle yet.
            advertised[:] = ["a", "b"]

            # The manual refresh (the REST handler) re-probes everything now.
            async with factory() as session:
                owner_u = await session.get(User, oid)
                out = await refresh_server(sid, owner_u, session)
            return before, out.model_count
        finally:
            await _shutdown(server, task)

    before, after = asyncio.run(_go())
    assert before == 1
    assert after == 2, "a manual refresh must discover the newly loaded model immediately"


# --------------------------------------------------------------------------- failure: unreachable engine
def test_refresh_endpoint_returns_502_when_engine_is_unreachable():
    async def _go() -> int:
        await _ensure_tables()
        factory = get_session_factory()
        async with factory() as session:
            owner = User(username=f"rf-{uuid.uuid4().hex[:8]}", password_hash="x", is_admin=True)
            session.add(owner)
            await session.commit()
            await session.refresh(owner)
            srv = Server(
                owner_id=owner.id, name=f"rf-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
                engine_url=DEAD_ENGINE, share_scope=ShareScope.owner,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            sid, oid = srv.id, owner.id

        async with factory() as session:
            owner_u = await session.get(User, oid)
            with pytest.raises(HTTPException) as exc:
                await refresh_server(sid, owner_u, session)
            return exc.value.status_code

    assert asyncio.run(_go()) == 502


# --------------------------------------------------------------------------- UI: the button is on the servers page
def test_servers_page_shows_a_refresh_button():
    async def _seed() -> tuple[str, str, int]:
        await _ensure_tables()
        admin_name = f"rf-admin-{uuid.uuid4().hex[:8]}"
        admin_pass = "rfpass123"
        factory = get_session_factory()
        async with factory() as session:
            admin = User(username=admin_name, password_hash=hash_password(admin_pass), is_admin=True, is_active=True)
            session.add(admin)
            await session.commit()
            await session.refresh(admin)
            srv = Server(
                owner_id=admin.id, name=f"rf-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
                engine_url=DEAD_ENGINE, share_scope=ShareScope.owner,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            session.add(ServerModel(server_id=srv.id, model_id="m1"))
            await session.commit()
            return admin_name, admin_pass, srv.id

    admin_name, admin_pass, sid = asyncio.run(_seed())
    with TestClient(app) as c:
        _login(c, admin_name, admin_pass)
        html = c.get("/servers").text
        assert f'action="/servers/{sid}/refresh"' in html, "owned servers must offer a refresh action"
        assert "Refresh models" in html
        assert "Auto-refreshed" in html, "the page should document the discovery cadence"
