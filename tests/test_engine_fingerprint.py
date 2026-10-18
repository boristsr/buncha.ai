"""Engine fingerprinting (#87): discovery identifies which inference engine a server runs.

Each family answers the OpenAI ``/v1/models`` (so discovery works) but is told apart by a
distinctive native endpoint — Ollama ``/api/version``, LM Studio ``/api/v0/models``, llama.cpp
``/props``, vLLM ``/metrics`` — which ``discover_server`` probes once and caches on the server.
"""
from __future__ import annotations

import asyncio
import os
import socket
import uuid

import uvicorn
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from sqlmodel import SQLModel, select

from llm_router.db import get_engine, get_session_factory
from llm_router.models import ConnectMode, EngineType, Server, ShareScope, User
from llm_router.proxy.discovery import discover_server

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]


# --------------------------------------------------------------------------- mock engines
def _ollama_app() -> FastAPI:
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "llama3", "object": "model", "owned_by": "ollama"}]}

    @app.get("/api/version")
    async def version():
        return {"version": "0.5.4"}

    return app


def _lmstudio_app() -> FastAPI:
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "my-model", "object": "model", "owned_by": "lmstudio"}]}

    @app.get("/api/v0/models")
    async def native():
        return {"object": "list", "version": "0.3.9", "data": [
            {"id": "my-model", "type": "llm", "max_context": 8192,
             "capabilities": {"vision": False, "openai.compatible": True}, "state": "ready"},
        ]}

    return app


def _llamacpp_app() -> FastAPI:
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "llama", "object": "model", "owned_by": "llama.cpp"}]}

    @app.get("/props")
    async def props():
        return {"general": {"version": "b2000", "n_ctx": 4096, "embedding": False},
                "model": {"path": "m.gguf", "mmproj": ""}}

    return app


def _strata_app() -> FastAPI:
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{
            "id": "qwen3.8-flash", "object": "model",
            "meta": {"n_ctx": 131072},
            "architecture": {"input_modalities": ["text", "image"]},
            "status": {"value": "loaded"},
        }]}

    # Strata's /props keys differently from llama.cpp: no top-level general/model/n_ctx. The
    # llama.cpp probe must not claim it; only its build_info line reveals the engine + version.
    @app.get("/props")
    async def props():
        return {"build_info": "Strata 0.1.45", "model_alias": "qwen3.8-flash", "total_slots": 1,
                "default_generation_settings": {"n_ctx": 131072}}

    # /health names the service explicitly — the primary, unambiguous discriminator.
    @app.get("/health")
    async def health():
        return {"status": "ok", "service": "strata", "max_context": 131072, "images": True,
                "model": "qwen3.8-flash"}

    # Strata's default /metrics (no Accept negotiation) is JSON and carries the engine version.
    @app.get("/metrics")
    async def metrics():
        return {"engine": {"version": "0.1.45", "engine": "0.1.45", "max_context": 131072}}

    return app


def _strata_metrics_only_app() -> FastAPI:
    """A Strata deployment whose /health is not routed (404): detection must still fall back to the
    distinctive strata:* Prometheus namespace instead of the vLLM floor."""
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "qwen3.8-flash", "object": "model"}]}

    @app.get("/metrics")
    async def metrics():
        return PlainTextResponse(
            "# HELP strata:engine_max_context Engine context window\n"
            "# TYPE strata:engine_max_context gauge\nstrata:engine_max_context 131072\n"
        )

    return app


def _vllm_app() -> FastAPI:
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "qwen", "object": "model", "owned_by": "vllm"}]}

    @app.get("/metrics")
    async def metrics():
        return PlainTextResponse(
            "# HELP vllm:num_requests\n# TYPE vllm:num_requests counter\nvllm:num_requests 3\n"
        )

    return app


def _openai_app() -> FastAPI:
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "gpt-x", "object": "model", "owned_by": "openai"}]}

    return app


def _omlx_app() -> FastAPI:
    # FastAPI serves /openapi.json itself; the app version is what info.version reports, so set it
    # to stand in for the oMLX release version a real oMLX publishes on its own schema.
    app = FastAPI(version="0.7.0")

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "Qwen3.5-4B-MLX-8bit", "object": "model",
                                            "owned_by": "omlx", "max_model_len": 262144}]}

    # oMLX's /health names its model engine pool — the primary discriminator. It answers no
    # /props or /metrics, so with /health absent the owned_by "omlx" hint (see the fallback test)
    # still classifies it.
    @app.get("/health")
    async def health():
        return {"status": "healthy", "default_model": "Qwen3.5-4B-MLX-8bit",
                "engine_pool": {"model_count": 1, "loaded_count": 1}, "mcp": None}

    return app


def _omlx_owned_by_only_app() -> FastAPI:
    """An oMLX build with no /health and no schema: the owned_by "omlx" hint must still classify
    it, but with nothing to read the version stays unknown."""
    app = FastAPI(openapi_url=None)

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "m", "object": "model", "owned_by": "omlx",
                                            "max_model_len": 131072}]}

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
    raise RuntimeError(f"engine on port {port} failed to start")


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
    router app has run, which these direct-DB tests skip)."""
    await _ensure_tables()
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        if admin is not None and admin.id is not None:
            return admin.id
        user = User(username=f"fp-owner-{uuid.uuid4().hex[:8]}", password_hash="x", is_admin=True)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user.id


async def _detect(app: FastAPI) -> tuple[str | None, str | None]:
    """Point a fresh direct server at ``app``, run discovery, return (engine_type, version)."""
    port = _free_port()
    server, task = await _start(app, port)
    try:
        owner_id = await _owner_id()
        factory = get_session_factory()
        async with factory() as session:
            srv = Server(
                owner_id=owner_id, name=f"fp-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
                engine_url=f"http://127.0.0.1:{port}", share_scope=ShareScope.owner,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            sid = srv.id
        assert await discover_server(sid)
        async with factory() as session:
            s = await session.get(Server, sid)
            return s.engine_type, s.engine_version
    finally:
        await _shutdown((server, task))


# --------------------------------------------------------------------------- tests
def test_fingerprint_ollama():
    engine_type, version = asyncio.run(_detect(_ollama_app()))
    assert engine_type == EngineType.ollama.value
    assert version == "0.5.4"


def test_fingerprint_lmstudio():
    engine_type, version = asyncio.run(_detect(_lmstudio_app()))
    assert engine_type == EngineType.lmstudio.value
    assert version == "0.3.9"


def test_fingerprint_llamacpp():
    engine_type, version = asyncio.run(_detect(_llamacpp_app()))
    assert engine_type == EngineType.llama_cpp.value
    assert version == "b2000"


def test_fingerprint_strata():
    # /health names the service; the version comes from /metrics engine.version.
    engine_type, version = asyncio.run(_detect(_strata_app()))
    assert engine_type == EngineType.strata.value
    assert version == "0.1.45"


def test_fingerprint_strata_metrics_only():
    # With no /health route, the distinctive strata:* metrics must still beat the vLLM floor and
    # the llama.cpp /props probe (Strata's /props has no top-level general/model/n_ctx).
    engine_type, _ = asyncio.run(_detect(_strata_metrics_only_app()))
    assert engine_type == EngineType.strata.value


def test_fingerprint_omlx():
    # /health engine_pool names the engine; its version comes from /openapi.json info.version.
    engine_type, version = asyncio.run(_detect(_omlx_app()))
    assert engine_type == EngineType.omlx.value
    assert version == "0.7.0"


def test_fingerprint_omlx_owned_by_fallback():
    # With no /health route, the owned_by "omlx" hint still classifies it; no openapi → no version.
    engine_type, version = asyncio.run(_detect(_omlx_owned_by_only_app()))
    assert engine_type == EngineType.omlx.value
    assert version is None


def test_fingerprint_vllm():
    engine_type, _ = asyncio.run(_detect(_vllm_app()))
    assert engine_type == EngineType.vllm.value


def test_fingerprint_openai_fallback():
    engine_type, version = asyncio.run(_detect(_openai_app()))
    assert engine_type == EngineType.openai.value
    assert version is None


def test_fingerprint_is_cached_and_exposed_on_the_api():
    """The detected fingerprint surfaces on the server REST API (ServerOut).

    Seeded directly rather than via a live engine: TestClient runs the router synchronously on
    its own thread, so a uvicorn mock started on this test's event loop would never be scheduled
    to answer a discovery probe. The unit tests above already prove detection end-to-end.
    """
    from fastapi.testclient import TestClient

    from llm_router.main import app
    from llm_router.security import hash_password

    # A self-contained admin: bootstrap_admin only seeds the default admin when the user table
    # is empty, and the unit tests above have already created owner users.
    owner_name = f"fpapi-owner-{uuid.uuid4().hex[:8]}"
    owner_pass = "ownerpass123"

    async def _seed() -> int:
        await _ensure_tables()
        factory = get_session_factory()
        async with factory() as session:
            owner = User(username=owner_name, password_hash=hash_password(owner_pass), is_admin=True)
            session.add(owner)
            await session.commit()
            await session.refresh(owner)
            srv = Server(
                owner_id=owner.id, name=f"fpapi-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
                engine_url="http://127.0.0.1:59999", engine_type=EngineType.ollama.value,
                engine_version="0.5.4", share_scope=ShareScope.owner,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            return srv.id

    sid = asyncio.run(_seed())

    with TestClient(app) as c:
        c.get("/login")
        csrf = c.cookies.get("lr_csrf")
        r = c.post("/login", data={"username": owner_name, "password": owner_pass,
                                   "csrf_token": csrf}, follow_redirects=False)
        assert r.status_code == 303
        body = c.get(f"/admin/api/v1/servers/{sid}").json()
        assert body["engine_type"] == EngineType.ollama.value
        assert body["engine_version"] == "0.5.4"
