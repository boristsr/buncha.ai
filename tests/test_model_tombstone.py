"""Model tombstone (#88).

A model that disappears from a server that is still online is no longer hard-deleted: its row is
tombstoned (``deleted_at`` stamped) so analytics and its stored context/cost/capabilities survive,
while routing and presentation skip it. When the engine advertises the model again the tombstone
is cleared ("may be available later"). This suite proves the whole loop end-to-end and checks every
surface that must stop seeing a tombstoned model: routing candidates, the client ``/v1/models``
list, the server model count, and the admin model catalog.
"""
from __future__ import annotations

import asyncio
import socket
import uuid

import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select

from llm_router.auth.keys import clear_key_cache
from llm_router.auth.tokens import generate_client_key, hash_token, key_prefix
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    ModelStatus,
    Server,
    ServerModel,
    ShareScope,
    User,
    utcnow,
)
from llm_router.names import public_id
from llm_router.proxy.discovery import discover_server
from llm_router.proxy.eligibility import candidates_for_model
from llm_router.security import hash_password

DEAD_ENGINE = "http://127.0.0.1:59998"


# --------------------------------------------------------------------------- discovery harness
# The mock engine answers /v1/models from this mutable list, so a test can make a model appear or
# disappear between discovery passes without restarting the engine.
_ADVERTISED: list[str] = []


def _engine_app() -> FastAPI:
    engine = FastAPI()

    @engine.get("/v1/models")
    async def models():
        return {"object": "list", "data": [
            {"id": m, "object": "model", "owned_by": "test"} for m in _ADVERTISED
        ]}

    return engine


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


async def _owner_id() -> int:
    await _ensure_tables()
    factory = get_session_factory()
    async with factory() as session:
        user = User(username=f"tomb-owner-{uuid.uuid4().hex[:8]}", password_hash="x", is_admin=True)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user.id


async def _snapshot(sid: int) -> dict[str, tuple[bool, str]]:
    """{model_id: (tombstoned?, status)} for a server, read fresh from the DB."""
    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.exec(select(ServerModel).where(ServerModel.server_id == sid))).all()
        return {r.model_id: (r.deleted_at is not None, r.status.value) for r in rows}


# --------------------------------------------------------------------------- discovery: tombstone + revival
def test_model_tombstone_and_revival():
    async def _go() -> None:
        owner = await _owner_id()
        port = _free_port()
        server, task = await _start(_engine_app(), port)
        try:
            factory = get_session_factory()
            async with factory() as session:
                srv = Server(
                    owner_id=owner, name=f"tomb-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
                    engine_url=f"http://127.0.0.1:{port}", share_scope=ShareScope.owner,
                )
                session.add(srv)
                await session.commit()
                await session.refresh(srv)
                sid = srv.id

            # Pass 1: engine advertises "a" → live.
            _ADVERTISED[:] = ["a"]
            assert await discover_server(sid)
            snap = await _snapshot(sid)
            assert set(snap) == {"a"} and snap["a"][0] is False

            # Pass 2: engine drops "a", advertises "b" → "a" tombstoned but KEPT, "b" live.
            _ADVERTISED[:] = ["b"]
            assert await discover_server(sid)
            snap = await _snapshot(sid)
            assert set(snap) == {"a", "b"}, "tombstoned row must survive, not be deleted"
            assert snap["a"][0] is True   # tombstoned
            assert snap["b"][0] is False  # live

            # Pass 3: engine advertises both again → "a" revived (tombstone cleared).
            _ADVERTISED[:] = ["a", "b"]
            assert await discover_server(sid)
            snap = await _snapshot(sid)
            assert snap["a"][0] is False, "reappearing model must be un-tombstoned"
            assert snap["b"][0] is False
        finally:
            await _shutdown(server, task)

    asyncio.run(_go())


# --------------------------------------------------------------------------- routing exclusion
def test_tombstoned_model_is_not_routable():
    async def _go() -> tuple[int, int]:
        owner = await _owner_id()
        factory = get_session_factory()
        async with factory() as session:
            srv = Server(
                owner_id=owner, name=f"tomb-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
                engine_url=DEAD_ENGINE, share_scope=ShareScope.owner,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            session.add(ServerModel(server_id=srv.id, model_id="live", status=ModelStatus.ready))
            session.add(ServerModel(
                server_id=srv.id, model_id="gone", status=ModelStatus.ready, deleted_at=utcnow()
            ))
            await session.commit()
            sid = srv.id

        async with factory() as session:
            srv = await session.get(Server, sid)
            live = await candidates_for_model(session, [srv], "live")
            gone = await candidates_for_model(session, [srv], "gone")
            return len(live), len(gone)

    live_n, gone_n = asyncio.run(_go())
    assert live_n == 1
    assert gone_n == 0, "a tombstoned model must not be a routing candidate"


# --------------------------------------------------------------------------- API surfaces
async def _seed_api() -> tuple[str, str, str, int, str, str]:
    """A self-contained admin who owns a server with one live and one tombstoned model, plus a key."""
    await _ensure_tables()
    admin_name = f"tomb-admin-{uuid.uuid4().hex[:8]}"
    admin_pass = "tombpass123"
    raw = generate_client_key()
    factory = get_session_factory()
    async with factory() as session:
        admin = User(username=admin_name, password_hash=hash_password(admin_pass), is_admin=True, is_active=True)
        session.add(admin)
        await session.commit()
        await session.refresh(admin)
        srv = Server(
            owner_id=admin.id, name=f"tomb-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
            engine_url=DEAD_ENGINE, share_scope=ShareScope.owner,
        )
        session.add(srv)
        await session.commit()
        await session.refresh(srv)
        session.add(ServerModel(server_id=srv.id, model_id="live", status=ModelStatus.ready))
        session.add(ServerModel(
            server_id=srv.id, model_id="gone", status=ModelStatus.ready, deleted_at=utcnow()
        ))
        session.add(ClientKey(
            user_id=admin.id, name=f"k-{uuid.uuid4().hex[:6]}", key_hash=hash_token(raw),
            key_prefix=key_prefix(raw), priority=KeyPriority.medium,
        ))
        await session.commit()
        sid, name = srv.id, srv.name
    clear_key_cache()
    return admin_name, admin_pass, raw, sid, public_id(name, "live"), public_id(name, "gone")


def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": username, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303


def test_tombstoned_model_hidden_from_v1_models():
    _, _, raw, _sid, live_pub, gone_pub = asyncio.run(_seed_api())
    with TestClient(app) as c:
        r = c.get("/v1/models", headers={"Authorization": f"Bearer {raw}"})
        assert r.status_code == 200
        ids = {m["id"] for m in r.json()["data"]}
        assert live_pub in ids
        assert gone_pub not in ids, "a tombstoned model must not be presented to clients"


def test_tombstoned_model_excluded_from_count_and_catalog():
    admin_name, admin_pass, _raw, sid, live_pub, gone_pub = asyncio.run(_seed_api())
    with TestClient(app) as c:
        _login(c, admin_name, admin_pass)

        server = c.get(f"/admin/api/v1/servers/{sid}").json()
        assert server["model_count"] == 1, "tombstoned model must not count toward the server"

        catalog = c.get("/admin/api/v1/model-catalog").json()
        pubs = {m["public_id"] for m in catalog}
        assert live_pub in pubs
        assert gone_pub not in pubs, "a tombstoned model is not a routable catalog entry"
