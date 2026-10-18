"""Discovery enrichment (#84, #85): context length + capability flags from engine-native endpoints.

The OpenAI ``/v1/models`` list omits context length and capabilities for most engines. Once
discovery fingerprints the family (#87) it reads the engine's native endpoint — LM Studio
``/api/v0/models``, llama.cpp ``/props``, Ollama ``/api/tags`` + ``/api/show`` — and stores the
result on each ``ServerModel``. The catalog API then surfaces both to agents.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import uuid

import uvicorn
from fastapi import FastAPI, Request
from sqlmodel import SQLModel, select

from llm_router.db import get_engine, get_session_factory
from llm_router.models import ConnectMode, EngineType, Server, ServerModel, ShareScope, User
from llm_router.proxy.discovery import discover_server
from llm_router.security import hash_password

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]


# --------------------------------------------------------------------------- mock engines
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
        return {"general": {"version": "b2000", "n_ctx": 4096, "embedding": True},
                "model": {"path": "m.gguf", "mmproj": "mmproj.gguf"}}

    return app


def _ollama_app() -> FastAPI:
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "llama3:latest", "object": "model", "owned_by": "ollama"}]}

    @app.get("/api/version")
    async def version():
        return {"version": "0.5.4"}

    @app.get("/api/tags")
    async def tags():
        return {"models": [{"name": "llama3:latest"}]}

    @app.post("/api/show")
    async def show(request: Request):
        body = await request.json()
        return {"modelfile": "", "parameters": "num_ctx 8192",
                "capabilities": ["completion", "tools", "vision"],
                "model_info": {"llama.context_length": 8192}, "license": ""} if body.get("name") else {}

    return app


def _lmstudio_real_app() -> FastAPI:
    """LM Studio's real /api/v0/models shape: max_context_length (not max_context), a capabilities
    list, and a per-model type that distinguishes vlm / embeddings."""
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [
            {"id": "gemma-embed", "object": "model", "owned_by": "lmstudio"},
            {"id": "gemma-vlm", "object": "model", "owned_by": "lmstudio"},
            {"id": "gemma-llm", "object": "model", "owned_by": "lmstudio"},
        ]}

    @app.get("/api/v0/models")
    async def native():
        return {"object": "list", "data": [
            {"id": "gemma-embed", "type": "embeddings", "max_context_length": 512, "state": "not-loaded"},
            {"id": "gemma-vlm", "type": "vlm", "max_context_length": 131072,
             "capabilities": ["tool_use"], "state": "not-loaded"},
            {"id": "gemma-llm", "type": "llm", "max_context_length": 32768,
             "capabilities": ["tool_use"], "state": "loaded"},
        ]}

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

    @app.get("/models")
    async def native():
        return {"object": "list", "data": [{
            "id": "qwen3.8-flash", "object": "model",
            "meta": {"n_ctx": 131072},
            "architecture": {"input_modalities": ["text", "image"]},
        }]}

    @app.get("/health")
    async def health():
        return {"status": "ok", "service": "strata", "max_context": 131072, "images": True,
                "model": "qwen3.8-flash"}

    @app.get("/metrics")
    async def metrics():
        return {"engine": {"version": "0.1.45", "max_context": 131072}}

    return app


def _omlx_app() -> FastAPI:
    app = FastAPI(version="0.7.0")

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "Qwen3.5-4B-MLX-8bit", "object": "model",
                                            "owned_by": "omlx", "max_model_len": 262144}]}

    @app.get("/health")
    async def health():
        return {"status": "healthy", "default_model": "Qwen3.5-4B-MLX-8bit",
                "engine_pool": {"model_count": 1, "loaded_count": 1}, "mcp": None}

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
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)


async def _owner_id() -> int:
    await _ensure_tables()
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        if admin is not None and admin.id is not None:
            return admin.id
        user = User(username=f"enr-owner-{uuid.uuid4().hex[:8]}", password_hash="x", is_admin=True)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user.id


async def _discover(app: FastAPI) -> dict[str, tuple[int | None, dict]]:
    """Point a fresh direct server at ``app``, run discovery, return {model_id: (ctx, caps)}."""
    port = _free_port()
    server, task = await _start(app, port)
    try:
        owner = await _owner_id()
        factory = get_session_factory()
        async with factory() as session:
            srv = Server(
                owner_id=owner, name=f"enr-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
                engine_url=f"http://127.0.0.1:{port}", share_scope=ShareScope.owner,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            sid = srv.id
        assert await discover_server(sid)
        async with factory() as session:
            rows = (await session.exec(select(ServerModel).where(ServerModel.server_id == sid))).all()
            return {
                r.model_id: (r.context_length, json.loads(r.capabilities_json or "{}"))
                for r in rows
            }
    finally:
        await _shutdown((server, task))


# --------------------------------------------------------------------------- tests
def test_lmstudio_context_and_capabilities():
    models = asyncio.run(_discover(_lmstudio_app()))
    ctx, caps = models["my-model"]
    assert ctx == 8192  # from /api/v0/models max_context
    assert caps.get("vision") is False  # reported False is preserved, not treated as unknown


def test_lmstudio_real_api_shape():
    # Current LM Studio spells the context window ``max_context_length`` (the bug: the enricher
    # read ``max_context`` and got nothing). A ``tool_use`` capability maps to tools; the model
    # ``type`` distinguishes vlm (vision) from embeddings (embedding), which the caps list omits.
    models = asyncio.run(_discover(_lmstudio_real_app()))
    ctx, caps = models["gemma-llm"]
    assert ctx == 32768  # read from max_context_length
    assert caps.get("tools") is True
    vlm_ctx, vlm_caps = models["gemma-vlm"]
    assert vlm_ctx == 131072
    assert vlm_caps.get("vision") is True  # inferred from type == vlm
    assert vlm_caps.get("tools") is True  # capabilities list carried through
    embed_ctx, embed_caps = models["gemma-embed"]
    assert embed_ctx == 512
    assert embed_caps.get("embedding") is True  # inferred from type == embeddings


def test_llamacpp_context_and_capabilities():
    models = asyncio.run(_discover(_llamacpp_app()))
    ctx, caps = models["llama"]
    assert ctx == 4096  # from /props general.n_ctx (single-model host)
    assert caps.get("embedding") is True  # general.embedding
    assert caps.get("vision") is True  # model.mmproj present


def test_ollama_context_and_capabilities():
    models = asyncio.run(_discover(_ollama_app()))
    ctx, caps = models["llama3:latest"]
    assert ctx == 8192  # from /api/show model_info llama.context_length
    assert caps.get("tools") is True
    assert caps.get("vision") is True
    assert "completion" not in caps  # unmapped names are dropped from the normalized vocabulary


def test_strata_context_and_capabilities():
    # Strata nests the window under meta.n_ctx on /v1/models (cross-checked against /health
    # max_context) and its input types under architecture.input_modalities (image -> vision).
    models = asyncio.run(_discover(_strata_app()))
    ctx, caps = models["qwen3.8-flash"]
    assert ctx == 131072
    assert caps.get("vision") is True


def test_omlx_context_from_generic_scan():
    # oMLX has no engine-specific enricher: its per-model max_model_len is read by the generic
    # /v1/models scan (#84). Labelling it omlx must not regress that already-working context
    # capture, so discovery still yields the window for an omlx server.
    models = asyncio.run(_discover(_omlx_app()))
    ctx, _caps = models["Qwen3.5-4B-MLX-8bit"]
    assert ctx == 262144


def test_catalog_exposes_capabilities_and_engine():
    """The admin model-catalog surfaces context, capabilities and the hosting engine family."""
    from fastapi.testclient import TestClient

    from llm_router.main import app
    from llm_router.names import public_id

    owner_name = f"cat-owner-{uuid.uuid4().hex[:8]}"
    owner_pass = "catpass123"

    async def _seed() -> str:
        await _ensure_tables()
        factory = get_session_factory()
        async with factory() as session:
            owner = User(username=owner_name, password_hash=hash_password(owner_pass), is_admin=True)
            session.add(owner)
            await session.commit()
            await session.refresh(owner)
            srv = Server(
                owner_id=owner.id, name=f"cat-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
                engine_url="http://127.0.0.1:59999", engine_type=EngineType.ollama.value,
                share_scope=ShareScope.owner,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            session.add(ServerModel(
                server_id=srv.id, model_id="qwen", context_length=32768,
                capabilities_json=json.dumps({"tools": True, "vision": False}),
            ))
            await session.commit()
            return public_id(srv.name, "qwen")

    pid = asyncio.run(_seed())

    with TestClient(app) as c:
        c.get("/login")
        csrf = c.cookies.get("lr_csrf")
        r = c.post("/login", data={"username": owner_name, "password": owner_pass,
                                   "csrf_token": csrf}, follow_redirects=False)
        assert r.status_code == 303
        catalog = c.get("/admin/api/v1/model-catalog").json()
        row = next(m for m in catalog if m["public_id"] == pid)
        assert row["context_length"] == 32768
        assert row["capabilities"] == {"tools": True, "vision": False}
        assert row["engine_type"] == EngineType.ollama.value
