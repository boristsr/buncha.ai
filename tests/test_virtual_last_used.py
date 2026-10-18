"""Virtual-model stickiness (#82): prefer the model last used on a server.

Models unload on engines over time, so a virtual profile can resolve to a concrete model that is no
longer resident on the chosen server. The router now records, per server, the concrete model that most
recently served a request successfully (a short-lived in-memory signal) and biases a profile's
per-server model choice toward it while it is fresh — falling back to normal pool order otherwise.

Three layers are locked:
  * the registry itself (record / peek / TTL expiry);
  * `_profile_candidates` selection (pool order by default, last-used when offered, aged-out or
    not-in-pool signals fall back);
  * the end-to-end proxy path: a successful inference records the signal, and a following profile
    request is served by that model instead of the pool-order one.
"""
from __future__ import annotations

import asyncio
import json
import socket
import time
import uuid

import httpx
import uvicorn
from fastapi import FastAPI, Request
from sqlmodel import SQLModel

from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app as router_app
from llm_router.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    Server,
    ServerModel,
    ShareScope,
    User,
    VirtualProfile,
    VirtualStrategy,
)
from llm_router.proxy.eligibility import _profile_candidates
from llm_router.routing.last_used import LastUsedRegistry, last_used_registry
from llm_router.security import hash_password


async def _ensure_tables() -> None:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)


# --------------------------------------------------------------------------- registry unit
def test_last_used_registry_records_and_expires():
    reg = LastUsedRegistry()
    reg.record(1, "m", now=1000.0)
    assert reg.peek(1, now=1000.0, ttl_s=300) == "m"
    # Aged out past the TTL → gone, and the entry is dropped.
    assert reg.peek(1, now=1301.0, ttl_s=300) is None
    assert reg.peek(1, now=1000.0, ttl_s=300) is None
    # Default TTL + wall clock.
    reg.record(2, "x")
    assert reg.peek(2) == "x"
    # An empty model id is not recorded.
    reg.record(3, "")
    assert reg.peek(3) is None
    reg.clear()
    assert reg.peek(2) is None


# --------------------------------------------------------------------------- selection unit
async def _seed_selection() -> dict:
    """A live server offering `hot` and `cold`, and a profile whose pool names `cold` first."""
    await _ensure_tables()
    suffix = uuid.uuid4().hex[:8]
    hot, cold = f"hot-{suffix}", f"cold-{suffix}"
    factory = get_session_factory()
    async with factory() as s:
        admin = User(username=f"lu-sel-{suffix}", password_hash=hash_password("pw123456"),
                     is_admin=True, is_active=True)
        s.add(admin)
        await s.commit()
        await s.refresh(admin)
        server = Server(owner_id=admin.id, name=f"lu-srv-{suffix}", connect_mode=ConnectMode.direct,
                        engine_url="http://127.0.0.1:59994", share_scope=ShareScope.owner)
        s.add(server)
        await s.commit()
        await s.refresh(server)
        s.add_all([
            ServerModel(server_id=server.id, model_id=hot),
            ServerModel(server_id=server.id, model_id=cold),
        ])
        profile = VirtualProfile(owner_id=admin.id, name=f"lu-pool-{suffix}",
                                 strategy=VirtualStrategy.any, entries_json=json.dumps([cold, hot]))
        s.add(profile)
        await s.commit()
        server_id, profile_id = server.id, profile.id
    return {"server_id": server_id, "profile_id": profile_id, "hot": hot, "cold": cold}


def test_profile_candidates_prefers_last_used_when_offered():
    seed = asyncio.run(_seed_selection())

    async def _go():
        await _ensure_tables()
        last_used_registry.clear()
        async with get_session_factory()() as s:
            server = await s.get(Server, seed["server_id"])
            profile = await s.get(VirtualProfile, seed["profile_id"])

            # No signal → pool order (cold is named first).
            cands = await _profile_candidates(s, [server], profile)
            assert [c[1].model_id for c in cands] == [seed["cold"]]

            # Fresh signal naming a pool model on this server → sticky preference for it.
            last_used_registry.record(server.id, seed["hot"])
            cands = await _profile_candidates(s, [server], profile)
            assert [c[1].model_id for c in cands] == [seed["hot"]]

            # Aged-out signal → fall back to pool order.
            last_used_registry.record(server.id, seed["hot"], now=time.monotonic() - 100_000)
            cands = await _profile_candidates(s, [server], profile)
            assert [c[1].model_id for c in cands] == [seed["cold"]]

            # Signal naming a model the pool does not offer on this server → pool order preserved.
            last_used_registry.record(server.id, "not-in-pool")
            cands = await _profile_candidates(s, [server], profile)
            assert [c[1].model_id for c in cands] == [seed["cold"]]
        last_used_registry.clear()

    asyncio.run(_go())


# --------------------------------------------------------------------------- end-to-end proxy
def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _make_engine(models: list[str]) -> FastAPI:
    """A mock engine advertising several models; it echoes the concrete model it was sent."""
    app = FastAPI()

    @app.get("/v1/models")
    async def _models():
        return {"object": "list", "data": [{"id": m, "object": "model", "owned_by": "mock"} for m in models]}

    @app.post("/v1/chat/completions")
    async def _chat(request: Request):
        body = await request.json()
        return {
            "id": "chatcmpl-1", "object": "chat.completion", "model": body.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    return app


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


async def _wait_models(server_id: int, want: int, timeout_s: float = 10.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    from sqlmodel import select
    while loop.time() < deadline:
        async with get_session_factory()() as s:
            rows = (await s.exec(select(ServerModel).where(ServerModel.server_id == server_id))).all()
        if len(rows) >= want:
            return True
        await asyncio.sleep(0.05)
    return False


def test_proxy_records_signal_and_biases_profile_selection():
    """A successful request records the server's last-used model; the next profile request is served
    by that model instead of the pool-order one."""
    hot, cold = f"hot-{uuid.uuid4().hex[:8]}", f"cold-{uuid.uuid4().hex[:8]}"
    profile_name = f"pool-{uuid.uuid4().hex[:8]}"
    port, router_port = _free_port(), _free_port()

    async def _run():
        await _ensure_tables()
        engine = await _start(_make_engine([hot, cold]), port)
        router = await _start(router_app, router_port)
        try:
            suffix = uuid.uuid4().hex[:8]
            raw = generate_client_key()
            async with get_session_factory()() as s:
                admin = User(username=f"lu-e2e-{suffix}", password_hash=hash_password("pw123456"),
                             is_admin=True, is_active=True)
                s.add(admin)
                await s.commit()
                await s.refresh(admin)
                server = Server(owner_id=admin.id, name=f"lu-e2e-srv-{suffix}",
                                connect_mode=ConnectMode.direct, engine_url=f"http://127.0.0.1:{port}",
                                share_scope=ShareScope.owner)
                s.add(server)
                await s.commit()
                await s.refresh(server)
                server_id = server.id
                s.add_all([
                    ClientKey(user_id=admin.id, name="k", key_hash=hash_token(raw),
                              key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False),
                    VirtualProfile(owner_id=admin.id, name=profile_name, strategy=VirtualStrategy.any,
                                   entries_json=json.dumps([cold, hot])),
                ])
                await s.commit()

            from llm_router.proxy.discovery import discover_server
            await discover_server(server_id)
            assert await _wait_models(server_id, 2)

            last_used_registry.clear()
            headers = {"Authorization": f"Bearer {raw}"}
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", headers=headers) as client:
                # Profile request with no signal yet → pool order serves `cold`.
                r1 = await client.post("/v1/chat/completions", json={"model": profile_name})
                assert r1.status_code == 200
                assert r1.json()["model"] == cold

                # A concrete request to `hot` records it as this server's last used model.
                r2 = await client.post("/v1/chat/completions", json={"model": hot})
                assert r2.status_code == 200 and r2.json()["model"] == hot
                assert last_used_registry.peek(server_id) == hot

                # The same profile request is now sticky to `hot`, not the pool-order `cold`.
                r3 = await client.post("/v1/chat/completions", json={"model": profile_name})
                assert r3.status_code == 200
                assert r3.json()["model"] == hot
        finally:
            last_used_registry.clear()
            await _shutdown(engine, router)

    asyncio.run(_run())
