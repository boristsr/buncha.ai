"""Seam A — the engine-adapter registry (#192, docs/extensibility.md §6).

The fingerprint/enrich/load-state chains are now priority-ordered loops over
``buncha_ai.proxy.engines``. These tests pin the registry to the contract the hand-written
chains had — native probe-chain order, ``owned_by`` hint order, which families enrich
(the old ``_ENRICH_ENGINES``), which publish load state (the old ``_ENGINES_WITH_STATE``) —
so the refactor is provably behavior-preserving next to ``test_engine_fingerprint.py`` and
``test_discovery_enrichment.py``, and prove the two Seam A payoffs: the per-cycle
``ProbeCache`` shares native GETs, and a new family is only a registered adapter.
"""
from __future__ import annotations

import asyncio
import os
import uuid

from fastapi import FastAPI, Request
from sqlmodel import SQLModel, select

import live_uvicorn
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.models import ConnectMode, EngineType, Server, ShareScope, User
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.proxy.engines import (
    EngineAdapter,
    Match,
    adapter_for,
    detection_adapters,
    enrichable_engines,
    enriches,
    fallback_adapters,
    infers_residency_for,
    publishes_state,
    register,
    residency_inferring_engines,
    state_engines,
    unregister,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]

# --------------------------------------------------------------------------- registry invariants


def test_detection_chain_reproduces_the_old_probe_order():
    """Adapters iterate in exactly the order the hand-written chain probed: Ollama
    /api/version, LM Studio /api/v0/models, the combined /health Strata and oMLX claims,
    llama.cpp /props, then the /metrics text claims — Strata's ``strata:*`` fallback before
    vLLM's (the old chain checked ``strata:`` first on the same body). The two audio families
    (#523) come last on purpose: an audio engine answers none of the text probes, and a text
    engine must not pay for a schema or health claim nobody else would have read. The one addition to
    that order is #1032's gateway claim, ahead of llama.cpp's ``/props``, because a gateway's props
    describe its loaded member rather than the endpoint being fingerprinted."""
    chain = [(a.engine.value, a.priority) for a in detection_adapters()]
    assert chain == [
        (EngineType.ollama.value, 10),
        (EngineType.lmstudio.value, 20),
        (EngineType.strata.value, 30),
        (EngineType.omlx.value, 40),
        (EngineType.llama_swap.value, 45),  # #1032: the gateway's own entry namespace, before its
        # member's `/props` claim — a gateway that answers /props describes one loaded model, and
        # claiming it as llama.cpp would enrich every listed model from that one model's props
        (EngineType.llama_cpp.value, 50),
        (EngineType.strata.value, 55),  # metrics-only Strata fallback claim
        (EngineType.vllm.value, 60),
        (EngineType.kokoro.value, 65),  # #523: reads the /openapi.json the #139 gate already fetched
        (EngineType.parakeet.value, 70),  # #523: schema, then the /health Strata/oMLX already fetched
    ]


def test_owned_by_hints_keep_the_old_fallback_order():
    """The /v1/models hint phase runs after every native probe, in the old chain's order:
    vllm, ollama, llama.cpp, omlx. Kokoro's hint (#523) sits behind all four because it is the
    last resort for a Kokoro build that hides its schema — the native schema claim normally wins."""
    hints = [(a.engine.value, a.owned_by) for a in fallback_adapters()]
    assert hints == [
        (EngineType.vllm.value, ("vllm",)),
        (EngineType.ollama.value, ("ollama",)),
        (EngineType.llama_cpp.value, ("llama.cpp", "llamacpp")),
        (EngineType.omlx.value, ("omlx",)),
        (EngineType.kokoro.value, ("kokoro",)),
    ]


def test_enrichable_and_state_families_are_derived_not_hand_maintained():
    """The sets discovery (``_ENRICH_ENGINES``) and engine_state (``_ENGINES_WITH_STATE``)
    used to hand-maintain are now derived from which adapters define the hooks — parity pinned.
    Parakeet joins the state set because its ``/health`` names what is resident (#523); Kokoro does
    not, because its four ids are aliases of one weight set and it publishes nothing about them."""
    assert enrichable_engines() == {
        EngineType.lmstudio.value, EngineType.llama_cpp.value,
        EngineType.ollama.value, EngineType.strata.value,
        # #1032: the gateway enriches from the listing body it already published, not from a native
        # endpoint — which is the whole point of the family.
        EngineType.llama_swap.value,
    }
    assert state_engines() == {
        EngineType.lmstudio.value, EngineType.ollama.value, EngineType.parakeet.value,
    }


def test_the_residency_inferring_families_are_stated_not_hand_maintained():
    """#375's family-scoped ruling is adapter data, so the set the guard uses is derived from it.

    The two named families and nothing else: oMLX because it publishes no load state on any surface the
    router reads, LM Studio because its answer is only there while a read succeeds. Every family with no
    adapter at all — hosted OpenAI-compatible, an unfingerprinted server — is absent, which is the
    "stays unknown" half of the answer rather than a default.
    """
    assert residency_inferring_engines() == {
        EngineType.omlx.value, EngineType.lmstudio.value,
    }
    assert infers_residency_for(EngineType.omlx.value) is True
    assert infers_residency_for(EngineType.vllm.value) is False  # has an adapter, states no inference
    assert infers_residency_for(EngineType.openai.value) is False  # no adapter at all
    assert infers_residency_for(None) is False


def test_primary_adapter_wins_for_a_family_with_a_secondary_claim():
    """Strata registers a metrics-only fallback claim; ``adapter_for`` must return the primary
    adapter (lower priority) — the instance that carries ``enrich``. oMLX/openai/llm_router:
    oMLX has an adapter, the floor and the gate stay in engine_fingerprint and have none."""
    strata = adapter_for(EngineType.strata.value)
    assert strata is not None and strata.priority == 30 and enriches(strata)
    assert adapter_for(EngineType.omlx.value) is not None
    assert adapter_for(EngineType.openai.value) is None
    assert adapter_for(EngineType.llm_router.value) is None
    assert adapter_for(None) is None


def test_load_state_hooks_match_the_published_families():
    from buncha_ai.proxy.engines import state_adapter_for

    assert state_adapter_for(EngineType.lmstudio.value) is not None
    assert state_adapter_for(EngineType.ollama.value) is not None
    assert state_adapter_for(EngineType.strata.value) is None  # publishes_state is per hook
    assert publishes_state(adapter_for(EngineType.ollama.value))


# --------------------------------------------------------------------------- mock engines / harness


# `live_uvicorn` instead of a hand-picked port: #935. A released port can be taken by another process
# before uvicorn binds it, and the failure lands as CancelledError in whoever is waiting for the server.
_start = live_uvicorn.start
_shutdown = live_uvicorn.stop


async def _owner_id() -> int:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        if admin is not None and admin.id is not None:
            return admin.id
        user = User(username=f"ad-owner-{uuid.uuid4().hex[:8]}", password_hash="x", is_admin=True)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user.id


async def _detect(app: FastAPI) -> tuple[str | None, str | None, dict[str, int]]:
    """Point a fresh direct server at ``app``, run discovery, return
    (engine_type, engine_version, per-path request counts)."""
    calls: dict[str, int] = {}

    async def _counting(request: Request, call_next):
        calls[request.url.path] = calls.get(request.url.path, 0) + 1
        return await call_next(request)

    app.middleware("http")(_counting)
    server, task, port = await _start(app)
    try:
        owner_id = await _owner_id()
        factory = get_session_factory()
        async with factory() as session:
            srv = Server(
                owner_id=owner_id, name=f"ad-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
                engine_url=f"http://127.0.0.1:{port}", share_scope=ShareScope.owner,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            sid = srv.id
        assert await discover_server(sid)
        async with factory() as session:
            s = await session.get(Server, sid)
            return s.engine_type, s.engine_version, calls
    finally:
        await _shutdown((server, task))


def _omlx_app() -> FastAPI:
    # Same shape as test_engine_fingerprint's oMLX mock: /health engine_pool names the engine,
    # version only in the FastAPI schema. FastAPI serves /openapi.json itself.
    app = FastAPI(version="0.7.0")

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "Qwen3.5-4B-MLX-8bit", "object": "model", "owned_by": "omlx"}]}

    @app.get("/health")
    async def health():
        return {"status": "healthy", "engine_pool": {"model_count": 1, "loaded_count": 1}}

    return app


# --------------------------------------------------------------------------- tests


def test_probe_cache_shares_native_gets_across_adapters():
    """The #139 gate reads /openapi.json for its admin-namespace signal and the oMLX adapter
    re-reads the same body for the version; the per-cycle ProbeCache serves both from one GET.
    Before #192 the chain fetched /openapi.json twice. The combined /health probe (Strata's
    claim, then oMLX's on the same body) stays a single request too."""
    engine_type, version, calls = asyncio.run(_detect(_omlx_app()))
    assert engine_type == EngineType.omlx.value
    assert version == "0.7.0"
    assert calls.get("/openapi.json", 0) == 1
    assert calls.get("/health", 0) == 1


def test_the_chain_is_the_registry_a_new_family_is_only_an_adapter():
    """Seam A's payoff test: a synthetic family (TabbyAPI stand-in) classifies end-to-end with
    no edit to any core loop — one registered adapter with a distinctive native probe. It is
    unregistered afterwards so the shared registry stays pristine for the rest of the suite."""

    class TabbyAdapter(EngineAdapter):
        engine = EngineType.unknown  # stand-in family; the registry never inspects the enum itself
        priority = 5

        async def detect(self, probe, model_entries) -> Match | None:
            data = await probe.json("/api/tabby")
            if isinstance(data, dict) and data.get("tabby"):
                return Match("9.9.9")
            return None

    register(TabbyAdapter)
    instance = next(a for a in detection_adapters() if isinstance(a, TabbyAdapter))
    try:
        app = FastAPI()

        @app.get("/v1/models")
        async def models():
            return {"object": "list", "data": [{"id": "tabby-lite", "object": "model", "owned_by": "tabbyapi"}]}

        @app.get("/api/tabby")
        async def tabby():
            return {"tabby": True}

        engine_type, version, calls = asyncio.run(_detect(app))
        assert engine_type == EngineType.unknown.value
        assert version == "9.9.9"
        assert calls.get("/api/tabby", 0) == 1  # the new family's probe actually ran
    finally:
        unregister(instance)
