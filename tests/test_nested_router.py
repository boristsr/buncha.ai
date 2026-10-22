"""Nested-router enforcement (#139): a server whose engine_url points at another LLM Router
is detected from the router's own surface and refused — unless the server explicitly opts in.

A router upstream answers OpenAI ``/v1/models`` like any hosted engine, so the fingerprint
chain alone would fall through every engine probe to the ``openai`` floor and the outer
router would happily index the inner one's ``server/model`` ids — nested queues and
timeouts, doubled health checks, model-name collisions. A router gate therefore runs
*before* the engine chain inside ``fingerprint_engine``: the admin-API namespace (the one
conclusive signal), the unauthenticated admin gate, the exact ``/healthz``+``/readyz`` pair
and namespaced model ids — weak signals need a second to corroborate, so hosted engines
with HF-style ids are never refused. A refused server caches the ``llm_router`` badge (the
UI can say *why* it routes nothing), loses its cached models to tombstones, and is held
degraded; only ``allow_nested_router`` routes it, as advertised.
"""
from __future__ import annotations

import asyncio
import os
import socket
import uuid

import uvicorn
from fastapi import APIRouter, FastAPI
from fastapi.responses import JSONResponse
from sqlmodel import SQLModel, select

from llm_router.db import get_engine, get_session_factory
from llm_router.models import (
    ConnectMode, EngineType, ModelStatus, Server, ServerModel, ServerStatus, ShareScope, User,
)
from llm_router.proxy.discovery import discover_server
from llm_router.security import hash_password

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]


# --------------------------------------------------------------------------- mock upstreams
def _router_upstream_app() -> FastAPI:
    """An endpoint shaped like *this* router: the admin API with its 401 gate (also visible
    in the served OpenAPI schema), the exact liveness pair, and namespaced model ids whose
    ``owned_by`` values collide with real engine-family names — the trap that makes the
    detect-before-fingerprint order load-bearing."""
    app = FastAPI(title="LLM Router", version="0.1.0")

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [
            {"id": "gpu1/qwen3.5", "object": "model", "owned_by": "vllm"},
            {"id": "gpu2/tinyllama", "object": "model", "owned_by": "ollama"},
        ]}

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz():
        return {"status": "ready"}

    admin = APIRouter(prefix="/admin/api/v1")

    @admin.get("/me")
    async def me():
        return JSONResponse({"detail": "Authentication required"}, status_code=401)

    app.include_router(admin)
    return app


def _hidden_docs_router_app() -> FastAPI:
    """A router deployment with its FastAPI docs surface disabled and no admin route answered:
    the health pair — in its 503 ``draining`` spelling — and the namespaced ids must
    corroborate for the verdict (two weak signals, no conclusive one)."""
    app = FastAPI(title="Hidden Router", version="0.1.0", docs_url=None, redoc_url=None,
                  openapi_url=None)

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "edge/gemma", "object": "model", "owned_by": "edge"}]}

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz():
        return JSONResponse({"status": "draining"}, status_code=503)

    return app


def _key_gated_router_app() -> FastAPI:
    """The classic symptom: ``engine_url`` aims at a router whose OpenAI surface demands a
    client key (``sk-lr-…``), so ``/v1/models`` answers 401 to the keyless probe. The model
    probe fails, yet the fingerprint must still land on ``llm_router`` — "offline" alone
    would not explain why a perfectly reachable server never routes."""
    app = FastAPI(title="LLM Router", version="0.1.0")

    @app.get("/v1/models")
    async def models():
        return JSONResponse({"detail": "Invalid API key"}, status_code=401)

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz():
        return {"status": "ready"}

    admin = APIRouter(prefix="/admin/api/v1")

    @admin.get("/me")
    async def me():
        return JSONResponse({"detail": "Authentication required"}, status_code=401)

    app.include_router(admin)
    return app


def _hf_engine_app() -> FastAPI:
    """A hosted OpenAI-compatible engine advertising HF-style model ids: the namespaced-id
    signal alone must NOT be a verdict — one weak signal is exactly the false-positive shape
    #139 must tolerate."""
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [
            {"id": "microsoft/phi-3-mini", "object": "model", "owned_by": "hosted"},
            {"id": "openai/gpt-compat", "object": "model", "owned_by": "hosted"},
        ]}

    return app


def _health_pair_engine_app() -> FastAPI:
    """An engine that happens to expose ``/healthz``+``/readyz`` with exactly the router's
    payloads, but serves bare ids and has no admin namespace: the pair alone (one signal)
    keeps it an ordinary engine."""
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [
            {"id": "alpha", "object": "model", "owned_by": "custom"},
            {"id": "beta", "object": "model", "owned_by": "custom"},
        ]}

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz():
        return {"status": "ready"}

    return app


def _plain_engine_app() -> FastAPI:
    """The fixed endpoint: a plain OpenAI-compatible engine, bare ids, no router surface."""
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "phi", "object": "model", "owned_by": "custom"}]}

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
    raise RuntimeError(f"upstream on port {port} failed to start")


async def _shutdown(*pairs) -> None:
    for server, task in pairs:
        if server is not None:
            server.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5)
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass


async def _ensure_tables() -> None:
    """Create the schema for tests that use the DB without starting the router app."""
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)


async def _owner_id() -> int:
    """Ensure a user exists to own test servers (the bootstrap admin only exists once the
    router app has run, which these direct-DB tests skip). Seed the real bootstrap admin —
    `bootstrap_admin` skips creation once *any* user exists, so an ad-hoc placeholder here
    would leave server tests that start the app later in the session without an admin to
    log in as (their logins 401)."""
    await _ensure_tables()
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        if admin is not None and admin.id is not None:
            return admin.id
        user = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user.id


async def _mk_server(engine_url: str, *, allow_nested: bool = False,
                     seed_models: list[str] | None = None,
                     status: ServerStatus = ServerStatus.offline) -> int:
    """A fresh direct server pointed at ``engine_url``, optionally with cached models — the
    shape of a fleet that was already misconfigured (and possibly routing) before #139."""
    owner_id = await _owner_id()
    factory = get_session_factory()
    async with factory() as session:
        srv = Server(
            owner_id=owner_id, name=f"nested-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
            engine_url=engine_url, share_scope=ShareScope.owner, status=status,
            allow_nested_router=allow_nested,
        )
        session.add(srv)
        await session.commit()
        await session.refresh(srv)
        sid = srv.id
        for mid in seed_models or []:
            session.add(ServerModel(server_id=sid, model_id=mid, status=ModelStatus.ready))
        await session.commit()
    return sid


async def _facts(sid: int) -> dict:
    """The verdict facts: badge, version, status, and which model rows are live vs tombstoned."""
    factory = get_session_factory()
    async with factory() as session:
        s = await session.get(Server, sid)
        rows = (await session.exec(select(ServerModel).where(ServerModel.server_id == sid))).all()
        return {
            "status": s.status, "engine": s.engine_type, "version": s.engine_version,
            "live": sorted(r.model_id for r in rows if r.deleted_at is None),
            "tombstoned": sorted(r.model_id for r in rows if r.deleted_at is not None),
        }


async def _refuse(app: FastAPI, **mk_kw) -> dict:
    """Point a fresh server at ``app``, run discovery twice — the second cycle decides from
    the cached fingerprint without re-probing — and return both verdicts plus the facts."""
    port = _free_port()
    server, task = await _start(app, port)
    try:
        sid = await _mk_server(f"http://127.0.0.1:{port}", **mk_kw)
        ok = await discover_server(sid)
        ok_cached = await discover_server(sid)
        return {"ok": ok, "ok_cached": ok_cached, **await _facts(sid)}
    finally:
        await _shutdown((server, task))


# --------------------------------------------------------------------------- enforcement
def test_router_upstream_is_refused_and_badged():
    """A healthy router upstream is still refused: nesting is unsupported, not a fault."""
    out = asyncio.run(_refuse(_router_upstream_app()))
    assert out["ok"] is False
    assert out["ok_cached"] is False  # later cycles refuse from the cache, without the probes
    assert out["engine"] == EngineType.llm_router.value
    assert out["version"] == "0.1.0"  # the upstream's own info.version doubles as the version
    assert out["status"] == ServerStatus.degraded  # held out of rotation, not flapping online
    assert out["live"] == []  # the nested server/model ids are never offered for routing
    assert out["tombstoned"] == []


def test_refusal_tombstones_models_cached_before_the_fix():
    """A server that was already routing the nesting when #139 landed: discovery tombs its
    cached rows (#88 semantics — kept for analytics) so the nesting stops being routable,
    and the degraded hold keeps it out of rotation."""
    out = asyncio.run(_refuse(
        _router_upstream_app(), seed_models=["gpu1/qwen3.5", "legacy/model"], status=ServerStatus.online,
    ))
    assert out["ok"] is False
    assert out["tombstoned"] == ["gpu1/qwen3.5", "legacy/model"]
    assert out["live"] == []
    assert out["status"] == ServerStatus.degraded
    assert out["engine"] == EngineType.llm_router.value


def test_composite_signals_detect_a_schema_hidden_router():
    """No OpenAPI schema, no answered admin route: the exact health pair (draining spelling)
    and namespaced ids corroborate each other — two weak signals are a verdict."""
    out = asyncio.run(_refuse(_hidden_docs_router_app()))
    assert out["ok"] is False
    assert out["engine"] == EngineType.llm_router.value
    assert out["status"] == ServerStatus.degraded


def test_router_upstream_without_a_client_key_is_still_flagged():
    """The classic symptom — the upstream refuses ``/v1/models`` because it wants its own
    client key — must still produce the ``llm_router`` badge and the degraded hold, even
    though the probe never got a model list."""
    out = asyncio.run(_refuse(_key_gated_router_app()))
    assert out["ok"] is False
    assert out["engine"] == EngineType.llm_router.value
    assert out["version"] == "0.1.0"
    assert out["status"] == ServerStatus.degraded
    assert out["live"] == []


def test_namespaced_ids_alone_are_not_a_verdict():
    """A hosted engine with legitimate HF-style model ids stays an engine: the router never
    advertises a bare id, but HF-style ids are not evidence of a router by themselves."""
    out = asyncio.run(_refuse(_hf_engine_app()))
    assert out["ok"] is True
    assert out["engine"] == EngineType.openai.value
    assert out["status"] == ServerStatus.online
    assert out["live"] == ["microsoft/phi-3-mini", "openai/gpt-compat"]


def test_health_pair_alone_is_not_a_verdict():
    """An engine copying the router's liveness pair verbatim stays an engine: one corroborating
    signal is not a verdict."""
    out = asyncio.run(_refuse(_health_pair_engine_app()))
    assert out["ok"] is True
    assert out["engine"] == EngineType.openai.value
    assert out["status"] == ServerStatus.online
    assert out["live"] == ["alpha", "beta"]


def test_explicit_override_routes_the_nesting():
    """``allow_nested_router`` is the operator's explicit word: the fingerprint is still
    ``llm_router`` (and the allowed nesting is logged), but the nested ids are recorded and
    the server goes online."""
    out = asyncio.run(_refuse(_router_upstream_app(), allow_nested=True))
    assert out["ok"] is True
    assert out["ok_cached"] is True
    assert out["engine"] == EngineType.llm_router.value
    assert out["status"] == ServerStatus.online
    assert out["live"] == ["gpu1/qwen3.5", "gpu2/tinyllama"]  # recorded exactly as advertised


def test_override_lifts_a_prior_refusal():
    """The operator path through the settings surface: a refused server starts routing as soon
    as the override is set on the row — the cached ``llm_router`` verdict stands, it is now
    honored instead of enforced."""
    async def flow() -> dict:
        port = _free_port()
        server, task = await _start(_router_upstream_app(), port)
        try:
            sid = await _mk_server(f"http://127.0.0.1:{port}")
            refused = not await discover_server(sid)
            factory = get_session_factory()
            async with factory() as session:
                srv = await session.get(Server, sid)
                srv.allow_nested_router = True  # what the settings form / REST PATCH applies
                session.add(srv)
                await session.commit()
            lifted = await discover_server(sid)
            return {"refused": refused, "lifted": lifted, **await _facts(sid)}
        finally:
            await _shutdown((server, task))

    out = asyncio.run(flow())
    assert out["refused"] is True
    assert out["lifted"] is True
    assert out["engine"] == EngineType.llm_router.value
    assert out["status"] == ServerStatus.online
    assert out["live"] == ["gpu1/qwen3.5", "gpu2/tinyllama"]


def test_url_fix_recovers_on_forced_reprobe():
    """Fixing the engine URL is the other operator path: the admin surface re-discovers with
    ``force_reprobe=True`` on a URL change (#139), which re-runs the router gate against the
    new endpoint, overwrites the stale ``llm_router`` cache, and restores normal flow."""
    async def flow() -> dict:
        bad_port, good_port = _free_port(), _free_port()
        srv1, t1 = await _start(_router_upstream_app(), bad_port)
        srv2, t2 = await _start(_plain_engine_app(), good_port)
        try:
            sid = await _mk_server(f"http://127.0.0.1:{bad_port}")
            refused = not await discover_server(sid)
            factory = get_session_factory()
            async with factory() as session:
                srv = await session.get(Server, sid)
                srv.engine_url = f"http://127.0.0.1:{good_port}"
                session.add(srv)
                await session.commit()
            ok = await discover_server(sid, force_reprobe=True)
            return {"refused": refused, "ok": ok, **await _facts(sid)}
        finally:
            await _shutdown((srv1, t1), (srv2, t2))

    out = asyncio.run(flow())
    assert out["refused"] is True
    assert out["ok"] is True
    assert out["engine"] == EngineType.openai.value  # the stale fingerprint is overwritten
    assert out["status"] == ServerStatus.online
    assert out["live"] == ["phi"]
