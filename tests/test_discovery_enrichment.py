"""Discovery enrichment (#84, #85): context length + capability flags from engine-native endpoints.

The OpenAI ``/v1/models`` list omits context length and capabilities for most engines. Once
discovery fingerprints the family (#87) it reads the engine's native endpoint — LM Studio
``/api/v0/models``, llama.cpp ``/props``, Ollama ``/api/tags`` + ``/api/show`` — and stores the
result on each ``ServerModel``. The catalog API then surfaces both to agents.

#218 covers the cadence, which is where the value used to be lost: a row the engine had not
answered is re-read on a later ordinary health cycle, and a cycle that reads no window keeps the
one already stored instead of writing NULL over it. Families that fan out per model (Ollama) are
re-read only on a forced reprobe.

#501 adds a third kind of fact from the ``/props`` two families already answer — what the *chat
template* accepts, reasoning-effort levels among it — which arrives under its own enrichment key.
Those tests drive the dispatcher directly rather than through discovery, because there is no column
for the fact to land in until #502.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import uuid
from contextlib import asynccontextmanager

import httpx
import uvicorn
from fastapi import FastAPI, Request
from sqlmodel import SQLModel, select

from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.models import ConnectMode, EngineType, Server, ServerModel, ShareScope, User
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.proxy.engine_enrich import enrich_models
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]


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


def _lmstudio_gated_app(publish: bool = True) -> tuple[FastAPI, dict]:
    """LM Studio mock whose context window is published on demand, with a native-request counter.

    LM Studio publishes the window only on ``/api/v0/models`` — its OpenAI ``/v1/models`` entry
    carries nothing — so whether a row ever gets a number depends on *when* the native read runs
    and on what a cycle that reads nothing writes. The mutable ``state`` lets a test make the
    engine answer on one cycle and not the next, which is the #218 scenario: a row created while
    the engine had no answer, kept alive by ordinary health cycles.
    """
    state = {"publish": publish, "native": 0}
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [
            {"id": "lazy-model", "object": "model", "owned_by": "lmstudio"}]}

    @app.get("/api/v0/models")
    async def native():
        state["native"] += 1
        obj: dict = {"id": "lazy-model", "type": "llm", "state": "not-loaded"}
        if state["publish"]:
            obj["max_context_length"] = 262144
        return {"object": "list", "data": [obj]}

    return app, state


def _lmstudio_loaded_app() -> FastAPI:
    """LM Studio reports the window a loaded model is actually running with, beside its maximum.

    A resident model carries ``loaded_context_length`` — the window configured for that load, which
    can be smaller than the headline maximum (262 144 advertised vs 164 096 loaded). #218: routing
    prices a request against the window in effect, so the loaded value is what must be stored; a
    cold model reports no loaded window, and then the maximum is all the engine has to say.
    """
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [
            {"id": "resident", "object": "model", "owned_by": "lmstudio"},
            {"id": "cold", "object": "model", "owned_by": "lmstudio"}]}

    @app.get("/api/v0/models")
    async def native():
        return {"object": "list", "data": [
            {"id": "resident", "type": "llm", "max_context_length": 262144,
             "loaded_context_length": 164096, "state": "loaded"},
            {"id": "cold", "type": "llm", "max_context_length": 512, "state": "not-loaded"},
        ]}

    return app


def _ollama_gated_app(publish: bool = True) -> tuple[FastAPI, dict]:
    """Ollama mock with a ``/api/show`` counter and an answer that can be switched off.

    Ollama is the fan-out family, and the cost question of #218: its window comes from one POST per
    model, so re-reading a row the engine never answered would spend a POST per model per health
    cycle for as long as that row stays empty. The counter is how a test can say what an ordinary
    cycle costs.
    """
    state = {"publish": publish, "show": 0}
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "llama3:latest", "object": "model",
                                            "owned_by": "ollama"}]}

    @app.get("/api/version")
    async def version():
        return {"version": "0.5.4"}

    @app.get("/api/tags")
    async def tags():
        return {"models": [{"name": "llama3:latest"}]}

    @app.post("/api/show")
    async def show(request: Request):
        state["show"] += 1
        if not state["publish"]:
            return {}
        body = await request.json()
        return {"modelfile": "", "parameters": "num_ctx 8192", "capabilities": ["completion"],
                "model_info": {"llama.context_length": 8192}} if body.get("name") else {}

    return app, state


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


async def _rows(sid: int) -> dict[str, tuple[int | None, dict]]:
    """What discovery has stored for this server: {model_id: (context_length, capabilities)}."""
    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.exec(select(ServerModel).where(ServerModel.server_id == sid))).all()
        return {
            r.model_id: (r.context_length, json.loads(r.capabilities_json or "{}"))
            for r in rows
        }


@asynccontextmanager
async def _engine(app: FastAPI):
    """Serve ``app`` as an engine and yield a direct server row pointing at it.

    The row is created in the database rather than through the admin API, so nothing probes it yet:
    the first ``discover_server`` call below is the cycle that fingerprints the family and creates
    the model rows, and every later call is an ordinary health cycle on a server whose engine verdict
    is already cached — the cadence the health loop runs. #218 lives in that distinction, so tests
    that need more than one cycle hold the engine open and change what it answers in between.
    """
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
        assert sid is not None
        yield sid
    finally:
        await _shutdown((server, task))


async def _discover(app: FastAPI) -> dict[str, tuple[int | None, dict]]:
    """Point a fresh direct server at ``app``, run discovery, return {model_id: (ctx, caps)}."""
    async with _engine(app) as sid:
        assert await discover_server(sid)
        return await _rows(sid)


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


def test_lmstudio_stores_the_window_a_load_is_running_with():
    # The headline maximum is not the window in effect: a resident model reports the one its load
    # was configured with, and that is the number routing must price a request against (#218).
    models = asyncio.run(_discover(_lmstudio_loaded_app()))
    assert models["resident"][0] == 164096, "the loaded window, not the model's maximum"
    assert models["cold"][0] == 512, "a cold model reports no loaded window: the maximum is the answer"


def test_a_row_the_engine_could_not_answer_is_filled_by_the_next_health_cycle():
    """#218: enrichment is not a once-per-model event — an unanswered row gets re-read.

    A row created while ``/api/v0/models`` had no window used to be read exactly once, so the dash
    the Models page showed was permanent: the engine publishes the window natively and nothing on
    ``/v1/models``, and every later cycle only looked at models it had not seen before. An ordinary
    cycle — no forced reprobe, no recovery — must fill such a row.
    """
    app, state = _lmstudio_gated_app(publish=False)

    async def run():
        async with _engine(app) as sid:
            assert await discover_server(sid)
            created = await _rows(sid)
            state["publish"] = True  # the engine starts publishing the window
            assert await discover_server(sid)  # an ordinary health cycle, nothing forced
            return created, await _rows(sid)

    created, after = asyncio.run(run())
    assert created["lazy-model"][0] is None, "created while the engine had no answer"
    assert after["lazy-model"][0] == 262144, "the next ordinary cycle fills it in"


def test_a_known_window_survives_a_cycle_that_learned_nothing():
    """#218: a cycle that observed no window must not write NULL over the one it already has.

    The stored value used to be overwritten from the OpenAI entry on every cycle, and that entry
    carries no window for LM Studio — so a value enrichment learned could not survive its first
    health cycle. This is the same rule the capabilities write already follows: write only what this
    cycle actually observed.
    """
    app, state = _lmstudio_gated_app(publish=True)

    async def run():
        async with _engine(app) as sid:
            assert await discover_server(sid)
            learned = (await _rows(sid))["lazy-model"][0]
            state["publish"] = False  # the native endpoint stops answering
            probes_before = state["native"]
            assert await discover_server(sid)  # ordinary cycle: reads nothing, must keep the number
            return learned, await _rows(sid), state["native"] - probes_before

    learned, after, native_calls = asyncio.run(run())
    assert learned == 262144
    assert after["lazy-model"][0] == 262144, "a cycle that learned nothing must not erase it"
    # One native read on this cycle, not zero: #227 made the load-state read an ordinary-cycle step
    # on every family that publishes one, so the window read is no longer avoidable. It is still
    # one request per server per interval — enrichment, the half that fans out per model, stays off
    # these cycles (see the Ollama cost guard below).
    assert native_calls == 1


def test_a_fanout_family_does_not_re_read_every_model_on_each_cycle():
    """#218's cost guard: a per-model read stays new-model-only, unless the operator forces it.

    Ollama's window comes from one ``/api/show`` POST per model. Re-reading an unanswered row every
    health cycle would spend a POST per empty row forever, on a window that engine may simply never
    publish — so the ordinary cycle leaves it alone and "Refresh models" does the full read.
    """
    app, state = _ollama_gated_app(publish=False)

    async def run():
        async with _engine(app) as sid:
            assert await discover_server(sid)
            created = await _rows(sid)
            after_first = state["show"]
            assert await discover_server(sid)  # an ordinary health cycle
            after_second = (state["show"], (await _rows(sid))["llama3:latest"][0])
            state["publish"] = True
            assert await discover_server(sid, force_reprobe=True)  # the card's "Refresh models"
            return created, after_first, after_second, await _rows(sid), state["show"]

    created, after_first, after_second, forced, after_force = asyncio.run(run())
    assert created["llama3:latest"][0] is None
    assert after_first == 1, "one /api/show for the new model"
    assert after_second == (1, None), "an ordinary cycle does not re-read an empty row"
    assert forced["llama3:latest"][0] == 8192, "a forced reprobe does read it"
    assert after_force == 2, "and only a forced reprobe fans out again"


def test_catalog_exposes_capabilities_and_engine():
    """The admin model-catalog surfaces context, capabilities and the hosting engine family."""
    from fastapi.testclient import TestClient

    from buncha_ai.main import app
    from buncha_ai.names import public_id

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


# --------------------------------------------------------------------------- chat-template capabilities (#501)
# What a chat template accepts is not shaped like a capability flag: llama.cpp's own probe (since
# 2026-10-27, #31271) answers *which reasoning-effort levels* a model renders distinctly, and the
# boolean capability map has no shape for a list. So the fact arrives under a third enrichment key,
# `template_caps`. The tests below drive the registry dispatcher directly — what an adapter *learns*,
# before discovery decides what to store — because #501 stops at the read: #502 gives the fact a
# column.

# llama.cpp's spelling, at the shape a build since #31271 answers: the levels its candidate probe
# rendered distinctly, lowest to highest, and the candidates its template raised on.
LLAMA_TEMPLATE_CAPS = {
    "supports_tools": True,
    "supports_tool_calls": True,
    "supports_parallel_tool_calls": True,
    "supports_system_role": True,
    "supports_preserve_reasoning": False,
    "supports_reasoning_effort": True,
    "reasoning_effort_levels": ["low", "medium", "xhigh"],
    "reasoning_effort_rejected": ["minimal", "max"],
}

# The same object as Strata 0.1.65 answers it, measured on `apoc` on 2026-11-27: five booleans and no
# level list, because that engine does not yet run the candidate probe.
STRATA_TEMPLATE_CAPS = {
    "supports_tools": True,
    "supports_tool_calls": True,
    "supports_system_role": True,
    "supports_parallel_tool_calls": True,
    "supports_preserve_reasoning": True,
}


def _llamacpp_template_app(
    caps: dict | None = LLAMA_TEMPLATE_CAPS,
    *,
    alias: str | None = "llama",
    models: tuple[str, ...] = ("llama",),
    health: dict | None = None,
) -> tuple[FastAPI, dict]:
    """llama.cpp's ``/props`` carrying ``chat_template_caps``, with the caps, the loaded model's alias,
    the advertised set and the ``/health`` body each switchable.

    The switches exist because the scoping rule is what #501 has to get right — a template's levels are
    an answer about one model — and the request counter proves the extra read costs nothing on a family
    that was already fetching ``/props``."""
    app = FastAPI()
    calls: dict[str, int] = {}

    def _count(path: str) -> None:
        calls[path] = calls.get(path, 0) + 1

    @app.get("/v1/models")
    async def list_models():
        _count("/v1/models")
        return {"object": "list", "data": [
            {"id": mid, "object": "model", "owned_by": "llama.cpp"} for mid in models
        ]}

    @app.get("/props")
    async def props():
        _count("/props")
        body: dict = {"general": {"version": "b5000", "n_ctx": 4096, "embedding": True},
                      "model": {"path": "m.gguf", "mmproj": "mmproj.gguf"}}
        if alias is not None:
            body["model_alias"] = alias
        if caps is not None:
            body["chat_template_caps"] = caps
        return body

    @app.get("/health")
    async def health_route():
        _count("/health")
        return health or {"status": "ok"}

    return app, calls


def _strata_template_app() -> FastAPI:
    """Strata mock that knows two models and has loaded one: ``/props`` answers for the resident model
    only and names it in ``model_alias``, the shape measured on `apoc`. ``/health`` names the same one,
    which is the fallback a host whose props say nothing has to be asked through."""
    app = FastAPI()

    def _entry(mid: str) -> dict:
        return {"id": mid, "object": "model", "meta": {"n_ctx": 204800},
                "architecture": {"input_modalities": ["text"]}}

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [_entry("qwen3.8-flash"), _entry("hy4-flash")]}

    @app.get("/models")
    async def native():
        return {"object": "list", "data": [_entry("qwen3.8-flash"), _entry("hy4-flash")]}

    @app.get("/props")
    async def props():
        return {"model_alias": "qwen3.8-flash", "chat_template_caps": STRATA_TEMPLATE_CAPS}

    @app.get("/health")
    async def health():
        return {"status": "ok", "service": "strata", "max_context": 204800, "images": False,
                "model": "qwen3.8-flash"}

    return app


async def _enrich(app: FastAPI, engine: str, model_ids: list[str]) -> dict[str, dict]:
    """What one enrichment cycle learns from a mock engine, straight from the registry dispatcher."""
    port = _free_port()
    server, task = await _start(app, port)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            return await enrich_models(client, engine, model_ids)
    finally:
        await _shutdown((server, task))


def test_llamacpp_reasoning_levels_come_through_the_props_read():
    """The levels sit on the ``/props`` body llama.cpp already answers for its window, and they ride
    through unchanged — including an answered ``False``, which is not the same as no answer."""
    app, calls = _llamacpp_template_app()
    entry = asyncio.run(_enrich(app, EngineType.llama_cpp.value, ["llama"]))["llama"]

    assert entry["template_caps"]["reasoning_effort_levels"] == ["low", "medium", "xhigh"]
    assert entry["template_caps"]["reasoning_effort_rejected"] == ["minimal", "max"]
    assert entry["template_caps"]["supports_preserve_reasoning"] is False
    # What the read already did is untouched by what it now also does.
    assert entry["context_length"] == 4096
    assert entry["capabilities"] == {"embedding": True, "vision": True}
    assert calls["/props"] == 1  # one /props fetch answers the window and the template facts


def test_a_build_that_answers_nothing_teaches_nothing():
    """Strata 0.1.65, and every llama.cpp before 2026-10-27: no object, or an empty one, leaves the
    key absent. An empty list of levels would read as "this model takes none", which is a claim."""
    for caps in (None, {}):
        app, _ = _llamacpp_template_app(caps=caps)
        entry = asyncio.run(_enrich(app, EngineType.llama_cpp.value, ["llama"]))["llama"]
        assert "template_caps" not in entry
        assert entry["context_length"] == 4096  # the rest of the read is not lost with it

    # An engine that answers only a flag has answered something, and the negative is worth keeping.
    app, _ = _llamacpp_template_app(caps={"supports_reasoning_effort": False})
    entry = asyncio.run(_enrich(app, EngineType.llama_cpp.value, ["llama"]))["llama"]
    assert entry["template_caps"] == {"supports_reasoning_effort": False}


def test_template_caps_attach_only_to_the_model_the_engine_describes():
    """A template's levels are an answer about one model. On a multi-model host the engine has to say
    which one — its props' own alias, else the model ``/health`` reports loaded — and an answer that
    cannot be named is attached to nothing rather than to a guess."""
    app, _ = _llamacpp_template_app(alias="b", models=("a", "b"))
    learned = asyncio.run(_enrich(app, EngineType.llama_cpp.value, ["a", "b"]))
    assert "template_caps" in learned["b"]
    assert "template_caps" not in learned["a"]

    # No alias in the props: the engine is asked which model it holds.
    app, _ = _llamacpp_template_app(alias=None, models=("a", "b"), health={"status": "ok", "model": "b"})
    learned = asyncio.run(_enrich(app, EngineType.llama_cpp.value, ["a", "b"]))
    assert "template_caps" in learned["b"]
    assert "template_caps" not in learned["a"]

    # Nothing names either advertised model: nothing is learned.
    app, _ = _llamacpp_template_app(alias="some-other-name", models=("a", "b"), health={"status": "ok"})
    learned = asyncio.run(_enrich(app, EngineType.llama_cpp.value, ["a", "b"]))
    assert all("template_caps" not in entry for entry in learned.values())


def test_a_prop_that_says_the_wrong_shape_teaches_nothing_about_that_key():
    """Engines disagree about this object, so a build that changes a type must not fail the read nor
    let a wrong type become a fact: only booleans and string lists are kept, strings are trimmed,
    repeats collapse, and a key the router does not know is not a fact it can act on."""
    app, _ = _llamacpp_template_app(caps={
        "supports_tools": "yes",                       # not a bool
        "supports_system_role": True,
        "reasoning_effort_levels": ["low", "", " low ", 3, "high", "high"],
        "reasoning_effort_rejected": {"minimal": True},  # not a list
        "supports_thinking_budget": True,              # unknown to the router
    })
    entry = asyncio.run(_enrich(app, EngineType.llama_cpp.value, ["llama"]))["llama"]
    assert entry["template_caps"] == {
        "supports_system_role": True,
        "reasoning_effort_levels": ["low", "high"],
    }


def test_strata_template_caps_belong_to_the_resident_model():
    """Measured on `apoc` (Strata 0.1.65, 2026-11-27): ``/props`` carries the five booleans and no
    level list, and it describes the loaded model. Strata swaps families and the levels change with
    them, so this fact is scoped to one model id and never to the server."""
    learned = asyncio.run(_enrich(
        _strata_template_app(), EngineType.strata.value, ["qwen3.8-flash", "hy4-flash"]))

    assert learned["qwen3.8-flash"]["template_caps"] == STRATA_TEMPLATE_CAPS
    assert "template_caps" not in learned["hy4-flash"]
    assert learned["qwen3.8-flash"]["context_length"] == 204800


def test_the_template_read_changes_what_discovery_stores_in_no_way():
    """#501 stops at the read: until #502 gives the fact a column, a ``/props`` carrying levels must
    leave the model row exactly as it would have been without them."""
    models = asyncio.run(_discover(_llamacpp_template_app()[0]))
    ctx, caps = models["llama"]
    assert ctx == 4096
    assert caps == {"embedding": True, "vision": True}
