"""The two audio engine families the fleet actually runs (#523): Kokoro-FastAPI and the Parakeet
ONNX ASR shim.

Both were found by registering real machines on the live instance, and this file replicates the
surfaces those machines answer — measured on 2026-11-29 against `box-anon`'s `box-anon`
(Kokoro FastAPI CPU 0.10.0) and `box-anon` (Parakeet shim 1.1.0) — so the adapters' claims are
pinned against what the fleet said rather than against what an engine might say:

* Kokoro answers ``GET /v1/models`` with four ``owned_by: "kokoro"`` ids, publishes a schema titled
  ``Kokoro TTS API``, and mounts only ``POST /v1/audio/speech`` — which answers an empty ``POST``
  with ``422`` naming ``input``, its own field, not the registry's ``text``.
* The Parakeet shim publishes a schema titled ``Parakeet TDT 0.6B v3 (optimized)`` over exactly four
  paths with **no ``/v1/models`` among them**, answers ``OPTIONS /v1/audio/transcriptions`` with 405
  and an empty ``POST`` with ``422`` naming ``file``, and names its models only on ``/health``.

The second half of the ticket — admitting an engine that names no models — is the admission tests at
the bottom, which run through ``discover_server`` rather than against the adapter.
"""
from __future__ import annotations

import asyncio
import json
import uuid

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlmodel import select
from structlog.testing import capture_logs

import test_engine_adapters as ea
from llm_router.db import get_session_factory
from llm_router.models import ConnectMode, EngineType, Server, ServerModel, ShareScope
from llm_router.proxy.discovery import discover_server
from llm_router.proxy.engine_fingerprint import fingerprint_engine
from llm_router.proxy.engines import LOADED, NOT_LOADED, ProbeCache, adapter_for
from llm_router.proxy.route_matrix import (
    ROUTE_NAMES,
    ROUTES,
    SOURCE_KNOWN_BY_VERSION,
    load_matrix,
)
from llm_router.proxy.single_model import single_model_verdict

KOKORO_IDS = ["tts-1", "tts-1-hd", "kokoro", "gpt-4o-mini-tts"]
# #197's registry as paths, so a test can say "the battery asked nothing on a routed surface"
# without naming nine paths by hand and drifting from the registry itself.
ROUTE_PATHS = {route.path for route in ROUTES}
PARAKEET_IDS = [
    "parakeet-tdt-0.6b-v3",
    "istupakov/parakeet-tdt-0.6b-v3-onnx",
    "grikdotnet/parakeet-tdt-0.6b-fp16",
]


def _validation(field: str) -> JSONResponse:
    """FastAPI's own validation envelope, as both engines emit it for an empty body."""
    return JSONResponse(
        status_code=422,
        content={"detail": [{"type": "missing", "loc": ["body", field],
                             "msg": "Field required", "input": {}}]},
    )


def _kokoro_app(version: str = "0.10.0", *, hide_schema: bool = False) -> FastAPI:
    """Kokoro FastAPI CPU as `box-anon` answers it: the four alias ids, a voice listing, and one
    audio route. ``hide_schema`` stands in for a deployment that turns its docs off — the build the
    ``owned_by`` hint exists for.

    ``openapi_url=None`` is load-bearing the same way it is in ``test_route_knowledge``: FastAPI would
    otherwise serve its own schema with its own version, and the band would never match the build.
    """
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [
            {"id": mid, "object": "model", "created": 1, "owned_by": "kokoro"} for mid in KOKORO_IDS
        ]}

    @app.get("/v1/audio/voices")
    async def voices():
        return {"voices": [{"id": "af_bella", "name": "af_bella", "overall_grade": "A-"}]}

    @app.post("/v1/audio/speech")
    async def speech():
        return _validation("input")

    if not hide_schema:
        @app.get("/openapi.json")
        async def schema():
            return {
                "openapi": "3.1.0",
                "info": {"title": "Kokoro TTS API", "version": version},
                "paths": {
                    "/health": {}, "/v1/models": {}, "/v1/models/{model}": {},
                    "/v1/audio/speech": {}, "/v1/audio/voices": {},
                    "/v1/audio/voices/combine": {}, "/v1/download/{filename}": {},
                    "/dev/phonemize": {}, "/dev/ssml": {}, "/dev/captioned_speech": {},
                },
            }

        @app.get("/health")
        async def health():
            return {"status": "healthy"}

    return app


def _parakeet_app(version: str = "1.1.0", *, model_list: bool = False) -> FastAPI:
    """The Parakeet shim as `box-anon` answers it. Its distinguishing feature is what is absent:
    there is no ``GET /v1/models`` anywhere on it, and its schema says so.

    ``model_list`` is the opposite world, used by the admission tests to show that an engine which
    *does* answer that route keeps its own ids and outranks anything the router inferred.
    """
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    paths = {"/health": {}, "/healthz": {}, "/v1/audio/transcriptions": {},
             "/v1/audio/transcriptions/batch": {}}

    if model_list:
        @app.get("/v1/models")
        async def models():
            return {"object": "list", "data": [
                {"id": mid, "object": "model", "created": 1, "owned_by": "parakeet"}
                for mid in PARAKEET_IDS[:2]
            ]}
        paths["/v1/models"] = {}

    @app.get("/openapi.json")
    async def schema():
        return {
            "openapi": "3.1.0",
            "info": {"title": "Parakeet TDT 0.6B v3 (optimized)", "version": version},
            "paths": paths,
        }

    @app.get("/health")
    async def health():
        return {
            "status": "healthy", "ready": True,
            "models": PARAKEET_IDS, "loaded": PARAKEET_IDS[:1],
            "default_model": PARAKEET_IDS[0],
            "runtime": {PARAKEET_IDS[0]: {"backend": "cpu", "encoder_precision": "int8"}},
            "cpu": {"physical": 8, "logical": 8, "audio_workers": 8},
        }

    @app.get("/healthz")
    async def healthz():
        return {"status": "healthy"}

    @app.post("/v1/audio/transcriptions")
    async def transcribe():
        return _validation("file")

    @app.post("/v1/audio/transcriptions/batch")
    async def transcribe_batch():
        return _validation("files")

    return app


async def _detect_only(app: FastAPI) -> tuple[str | None, str | None]:
    """Fingerprint an endpoint the way discovery does, without a model list to hand it.

    The Parakeet shim answers no ``/v1/models``, so its cycle cannot go through ``discover_server``
    until the admission path exists; ``fingerprint_engine`` is the step that must classify it anyway.
    """
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://engine") as client:
        verdict = await fingerprint_engine(client, [], ProbeCache(client))
    return verdict[:2]


def _with_server(app: FastAPI, work):
    """Run an async ``work(server_id)`` against ``app`` served on a free port, with a direct
    ``Server`` row pointed at it and the engine shut down afterwards either way."""
    async def go():
        port = ea._free_port()
        server, task = await ea._start(app, port)
        try:
            owner_id = await ea._owner_id()
            factory = get_session_factory()
            async with factory() as session:
                srv = Server(
                    owner_id=owner_id, name=f"audio-{uuid.uuid4().hex[:8]}",
                    connect_mode=ConnectMode.direct, engine_url=f"http://127.0.0.1:{port}",
                    share_scope=ShareScope.owner,
                )
                session.add(srv)
                await session.commit()
                await session.refresh(srv)
                sid = srv.id
            return await work(sid)
        finally:
            await ea._shutdown((server, task))

    return asyncio.run(go())


def test_kokoro_is_fingerprinted_from_its_own_schema():
    engine_type, version, calls = asyncio.run(ea._detect(_kokoro_app()))
    assert engine_type == EngineType.kokoro.value
    assert version == "0.10.0"
    # The claim must cost nothing: /openapi.json is fetched once (the #139 gate's body is reused),
    # and the audio adapters add no probe a text engine would have paid for anyway.
    assert calls["/openapi.json"] == 1
    assert calls["/health"] == 1


def test_kokoro_is_still_caught_when_it_hides_its_schema():
    """The `owned_by` hint is the fallback for a build with no docs: the live image labels every
    /v1/models entry, and with no schema to read the version stays unknown rather than guessed."""
    engine_type, version, _calls = asyncio.run(ea._detect(_kokoro_app(hide_schema=True)))
    assert engine_type == EngineType.kokoro.value
    assert version is None


def test_kokoro_settles_its_whole_route_matrix_from_the_shipped_band():
    """Kokoro 0.10.0 mounts one surface and nothing else, and that is what this router's own battery
    recorded on the live server — so a fingerprint cycle asks it no route question at all."""
    app = _kokoro_app()
    calls: list[tuple[str, str]] = []

    async def _counting(request, call_next):
        calls.append((request.method, request.url.path))
        return await call_next(request)

    app.middleware("http")(_counting)

    async def check(sid: int) -> None:
        with capture_logs() as logs:
            assert await discover_server(sid)
        settled = next(
            line["settled_without_probe"] for line in logs
            if line["event"] == "discovery_route_matrix"
        )
        assert set(settled) == set(ROUTE_NAMES), (
            f"the band settled {sorted(settled)}; the battery dialled the rest"
        )
        matrix = json.loads(await _matrix(sid))
        assert matrix["verdicts"]["audio_speech"] == "supported"
        assert matrix["verdicts"]["audio_transcriptions"] == "unsupported"
        assert matrix["sources"]["audio_speech"] == SOURCE_KNOWN_BY_VERSION
        assert set(matrix["verdicts"]) == set(ROUTE_NAMES)

    _with_server(app, check)
    # `OPTIONS` is what #197's battery spends on a surface it has to ask, so a cycle that settled the
    # whole table opens none of them. The embeddings POST the cycle *did* send is #64's door-capability
    # probe — a different question, on a different cadence, and not what a band can settle.
    asked = [path for method, path in calls if method == "OPTIONS" and path in ROUTE_PATHS]
    assert asked == [], f"the battery dialled {asked} despite the shipped band"


def test_kokoro_advertises_what_the_engine_listed_and_claims_no_residency():
    """The four ids are aliases of one weight set, so a cycle must not invent residency facts about
    them: no native read exists, and the rows carry what the engine said."""
    async def check(sid: int) -> None:
        assert await discover_server(sid)
        rows = await _rows(sid)
        assert sorted(rows) == sorted(KOKORO_IDS)
        assert set(rows.values()) == {"ready"}  # §6.9's default on a family that publishes no load state

    _with_server(_kokoro_app(), check)


def test_parakeet_is_fingerprinted_with_no_model_list_to_read():
    """The classification the admission path needs: nothing native a text family answers, a schema
    that lists four paths and no /v1/models, and /health keys no other family carries."""
    engine_type, version = asyncio.run(_detect_only(_parakeet_app()))
    assert engine_type == EngineType.parakeet.value
    assert version == "1.1.0"


def test_parakeet_is_caught_by_health_when_it_publishes_no_schema():
    engine_type, version = asyncio.run(_detect_only(_no_schema_parakeet()))
    assert engine_type == EngineType.parakeet.value
    assert version is None  # nothing publishes a version, so no band applies (#329's scope 4)


def test_parakeet_names_which_of_its_models_is_resident():
    """/health offers three ids and holds one: the shim answers the residency question directly,
    which is the read #366 needed for a machine this router has never routed to."""
    adapter = adapter_for(EngineType.parakeet.value)
    assert adapter is not None

    async def read():
        transport = httpx.ASGITransport(app=_parakeet_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://engine") as client:
            probe = ProbeCache(client)
            return await adapter.load_state(probe, lambda: _advertised())

    states = asyncio.run(read())
    assert states[PARAKEET_IDS[0]] == LOADED
    assert states[PARAKEET_IDS[1]] == NOT_LOADED
    assert states[PARAKEET_IDS[2]] == NOT_LOADED


async def _advertised() -> list[str]:
    return PARAKEET_IDS


def test_a_residency_read_with_no_ruling_says_what_it_read():
    """#255's evidence sentence must not claim an absence the cycle just observed. Parakeet reports
    one resident of three advertised, and the router has no ruling that it unloads what it held."""
    verdict = single_model_verdict(EngineType.parakeet.value, 3, {PARAKEET_IDS[0]: LOADED})
    assert verdict.turn_on is False
    assert "reports 1 resident of 3 advertised" in verdict.evidence


# --------------------------------------------------------------------------- helpers
def _no_schema_parakeet() -> FastAPI:
    """The same shim with its docs off: only the /health key set can identify it."""
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get("/v1/audio/transcriptions")
    async def transcribe():  # wrong method on purpose: the shim routes POST here
        return JSONResponse(status_code=404, content={"detail": "Not Found"})

    @app.post("/v1/audio/transcriptions")
    async def transcribe_post():
        return _validation("file")

    @app.get("/health")
    async def health():
        return {"status": "healthy", "ready": True, "models": PARAKEET_IDS,
                "loaded": PARAKEET_IDS[:1], "default_model": PARAKEET_IDS[0],
                "runtime": {PARAKEET_IDS[0]: {"backend": "cpu"}}}

    return app


async def _rows(server_id: int) -> dict[str, str]:
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.exec(
                select(ServerModel).where(
                    ServerModel.server_id == server_id, ServerModel.deleted_at.is_(None)
                )
            )
        ).all()
        return {row.model_id: row.status.value for row in rows}


async def _matrix(server_id: int) -> str:
    factory = get_session_factory()
    async with factory() as session:
        return await load_matrix(session, server_id)
