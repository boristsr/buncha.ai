"""The two audio engine families the fleet actually runs (#523): Kokoro-FastAPI and the Parakeet
ONNX ASR shim.

Both were found by registering real machines on the live instance, and this file replicates the
surfaces those machines answer — measured on 2026-11-29 against `box-c`'s `box-c-tts`
(Kokoro FastAPI CPU 0.10.0) and `box-c-asr` (Parakeet shim 1.1.0) — so the adapters' claims are
pinned against what the fleet said rather than against what an engine might say:

* Kokoro answers ``GET /v1/models`` with four ``owned_by: "kokoro"`` ids, publishes a schema titled
  ``Kokoro TTS API``, and mounts only ``POST /v1/audio/speech`` — which answers an empty ``POST``
  with ``422`` naming ``input``, its own field, not the registry's ``text``.
* The Parakeet shim publishes a schema titled ``Parakeet TDT 0.6B v3 (optimized)`` over exactly four
  paths with **no ``/v1/models`` among them**, answers ``OPTIONS /v1/audio/transcriptions`` with 405
  and an empty ``POST`` with ``422`` naming ``file``, and names its models only on ``/health``.

The second half of the ticket — admitting an engine that names no models — is section 5, which runs
through ``discover_server`` rather than against the adapter, and finishes at ``candidates_for_model``
because "routable" is decided there and not in the cycle that wrote the rows.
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

import live_uvicorn
import test_engine_adapters as ea
from buncha_ai.db import get_session_factory
from buncha_ai.models import (
    ConnectMode,
    EngineType,
    ModelStatus,
    Server,
    ServerModel,
    ServerModelSource,
    ServerStatus,
    ShareScope,
)
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.proxy.eligibility import candidates_for_model
from buncha_ai.proxy.engine_fingerprint import fingerprint_engine
from buncha_ai.proxy.engines import (
    LOADED,
    NOT_LOADED,
    ProbeCache,
    adapter_for,
    model_supplying_engines,
    supplies_models,
)
from buncha_ai.proxy.engines.kokoro import KOKORO_DEFAULT_MODEL
from buncha_ai.proxy.route_matrix import (
    ROUTE_NAMES,
    ROUTES,
    SOURCE_KNOWN_BY_VERSION,
    load_matrix,
)
from buncha_ai.proxy.single_model import single_model_verdict

KOKORO_IDS = ["tts-1", "tts-1-hd", "kokoro", "gpt-4o-mini-tts"]
# #197's registry as paths, so a test can say "the battery asked nothing on a routed surface"
# without naming eleven paths by hand and drifting from the registry itself.
ROUTE_PATHS = {route.path for route in ROUTES}
# The two decision doors (#913) are in the registry and in neither audio band: this battery ran before
# either was dialled, so a fingerprint cycle still asks them, and this file's "asked nothing" assertions
# hold for the nine surfaces these machines' bands actually measured.
DECISION_DOOR_PATHS = ["/v1/systemone", "/v1/decisions"]  # registry order, which is dialling order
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


def _kokoro_app(
    version: str = "0.10.0", *, hide_schema: bool = False, no_model_list: bool = False
) -> FastAPI:
    """Kokoro FastAPI CPU as `box-c-tts` answers it: the four alias ids, a voice listing, and one
    audio route. ``hide_schema`` stands in for a deployment that turns its docs off — the build the
    ``owned_by`` hint exists for. ``no_model_list`` is the #523 hypothetical this router has never seen
    on the fleet: a Kokoro build that dropped ``GET /v1/models``.

    ``openapi_url=None`` is load-bearing the same way it is in ``test_route_knowledge``: FastAPI would
    otherwise serve its own schema with its own version, and the band would never match the build.
    """
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    if no_model_list:
        @app.get("/v1/models")
        async def models_missing():
            return JSONResponse(status_code=404, content={"detail": "Not Found"})
    else:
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
            paths = {
                "/health": {}, "/v1/audio/speech": {}, "/v1/audio/voices": {},
                "/v1/audio/voices/combine": {}, "/v1/download/{filename}": {},
                "/dev/phonemize": {}, "/dev/ssml": {}, "/dev/captioned_speech": {},
            }
            if not no_model_list:
                paths["/v1/models"] = {}
                paths["/v1/models/{model}"] = {}
            return {
                "openapi": "3.1.0",
                "info": {"title": "Kokoro TTS API", "version": version},
                "paths": paths,
            }

        @app.get("/health")
        async def health():
            return {"status": "healthy"}

    return app


def _parakeet_app(
    version: str = "1.1.0", *, model_list: bool = False, names: bool = True,
    credential_status: int | None = None,
) -> FastAPI:
    """The Parakeet shim as `box-c-asr` answers it. Its distinguishing feature is what is absent:
    there is no ``GET /v1/models`` anywhere on it, and its schema says so.

    Three variants, for the three things the admission path has to get right: ``model_list`` gives the
    engine a model list (the engine's own answer, which must outrank inference); ``names=False`` keeps
    the identifying schema but empties the endpoint that carries the ids; ``credential_status`` makes
    the model list refuse to authorise, which is a key problem and not a missing route.
    """
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    paths = {"/health": {}, "/healthz": {}, "/v1/audio/transcriptions": {},
             "/v1/audio/transcriptions/batch": {}}

    if model_list or credential_status is not None:
        paths["/v1/models"] = {}

        @app.get("/v1/models")
        async def models():
            if credential_status is not None:
                return JSONResponse(status_code=credential_status,
                                    content={"detail": "Unauthorized"})
            return {"object": "list", "data": [
                {"id": mid, "object": "model", "created": 1, "owned_by": "parakeet"}
                for mid in PARAKEET_IDS[:2]
            ]}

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
            "models": PARAKEET_IDS if names else [], "loaded": PARAKEET_IDS[:1] if names else [],
            "default_model": PARAKEET_IDS[0] if names else "",
            "runtime": {PARAKEET_IDS[0]: {"backend": "cpu", "encoder_precision": "int8"}} if names
            else {},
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
    """Fingerprint an endpoint with no model list in hand, isolating the classification step.

    The Parakeet shim answers no ``GET /v1/models``, so classification is what its admission depends on
    (#523): discovery fingerprints even on a cycle where that route refused, and the family is what makes
    the inferred-id read possible. These two tests ask only that question; the discovery-level proof of
    the same engine is `test_parakeet_becomes_routable_from_the_ids_it_names_on_health` below.
    """
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://engine") as client:
        verdict = await fingerprint_engine(client, [], ProbeCache(client))
    return verdict[:2]


def _with_server(app: FastAPI, work):
    """Run an async ``work(server_id)`` against ``app`` served on a live port, with a direct
    ``Server`` row pointed at it and the engine shut down afterwards either way.

    The engine is started first and the row points at the port it was given: with uvicorn choosing the
    number there is nothing to pick beforehand (#935). This module used to borrow ``ea._free_port`` from
    ``test_engine_adapters``, which is the same released-port race reached through an import.
    """
    async def go():
        live = await live_uvicorn.start(app)
        try:
            owner_id = await ea._owner_id()
            factory = get_session_factory()
            async with factory() as session:
                srv = Server(
                    owner_id=owner_id, name=f"audio-{uuid.uuid4().hex[:8]}",
                    connect_mode=ConnectMode.direct, engine_url=f"http://127.0.0.1:{live.port}",
                    share_scope=ShareScope.owner,
                )
                session.add(srv)
                await session.commit()
                await session.refresh(srv)
                sid = srv.id
            return await work(sid)
        finally:
            await live_uvicorn.stop(live)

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
    recorded on the live server — so a fingerprint cycle asks it no route question about the nine it
    measured, and only the two decision doors #913 added after that measurement exists."""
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
        assert set(settled) == set(ROUTE_NAMES) - {"systemone", "decisions"}, (
            f"the band settled {sorted(settled)}; the battery dialled the rest"
        )
        matrix = json.loads(await _matrix(sid))
        assert matrix["verdicts"]["audio_speech"] == "supported"
        assert matrix["verdicts"]["audio_transcriptions"] == "unsupported"
        assert matrix["sources"]["audio_speech"] == SOURCE_KNOWN_BY_VERSION
        assert set(matrix["verdicts"]) == set(ROUTE_NAMES)

    _with_server(app, check)
    # `OPTIONS` is what #197's battery spends on a surface it has to ask, so a cycle that settled the
    # band's nine opens none of them. The embeddings POST the cycle *did* send is #64's door-capability
    # probe — a different question, on a different cadence, and not what a band can settle.
    asked = [path for method, path in calls if method == "OPTIONS" and path in ROUTE_PATHS]
    assert asked == DECISION_DOOR_PATHS, (
        f"the battery dialled {asked} despite the shipped band; only the two doors no band measures "
        "should be open"
    )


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


# ------------------------------------------------------------------ 5. admission without a model list
def test_parakeet_becomes_routable_from_the_ids_it_names_on_health():
    """The #523 mechanism on the engine that motivated it: an endpoint with no ``GET /v1/models``, a
    healthy tunnel, and a family that can read the ids off ``/health``.

    Before #523 this cycle refused the server, so an ASR box behind a healthy agent sat at
    ``model_count: 0`` forever — the live ``box-c-stt`` server. The ids are written as inferred,
    because the engine never listed them: `box-c-stt` has no model list to list them on.
    """
    async def check(sid: int) -> None:
        with capture_logs() as logs:
            assert await discover_server(sid), "the cycle must admit the server, not refuse it"
        events = [line["event"] for line in logs]
        assert "discovery_models_inferred" in events
        assert "discovery_bad_status" not in events
        assert "discovery_ok" in events
        evidence = next(e["evidence"] for e in logs if e["event"] == "discovery_models_inferred")
        assert "/health" in evidence and "3 model" in evidence, evidence

        assert set(await _rows(sid)) == set(PARAKEET_IDS)
        sources = await _sources(sid)
        assert set(sources.values()) == {ServerModelSource.inferred.value}, sources
        fields = await _server_fields(sid)
        assert fields["engine_type"] == EngineType.parakeet.value
        assert fields["model_count"] == 3
        assert fields["status"] == ServerStatus.online.value

    _with_server(_no_schema_parakeet(), check)


def test_kokoro_gets_the_models_its_family_ships_when_a_build_stops_listing_them():
    """The maintainer's option 2 on #523 for the family that names nothing anywhere else.

    No Kokoro build this router has measured behaves this way — 0.10.0 advertises four aliases — so
    this is the shape the ruling asked for rather than a bug observed on the fleet. The entry is the
    family's declared default, and the evidence says so instead of implying a probe that never happened.
    """
    async def check(sid: int) -> None:
        assert await discover_server(sid)
        rows = await _rows(sid)
        assert list(rows) == [KOKORO_DEFAULT_MODEL[0]], rows
        assert rows[KOKORO_DEFAULT_MODEL[0]] == ModelStatus.ready.value
        sources = await _sources(sid)
        assert sources[KOKORO_DEFAULT_MODEL[0]] == ServerModelSource.inferred.value

    _with_server(_kokoro_app(no_model_list=True), check)


def test_an_inferred_id_is_a_routing_candidate_once_the_cycle_has_written_it():
    """"Becomes routable" has to be measured where routing decides, not where discovery writes.

    Eligibility matches a request on `ServerModel.model_id` being the bare id the caller asked for, so
    this is the whole of #523 as a caller experiences it: before the ruling, no row and no candidate for
    any id, however healthy the tunnel; after it, the engine's own three ids answer on the same path a
    text model's do.
    """
    async def check(sid: int) -> None:
        assert await discover_server(sid)
        async with get_session_factory()() as session:
            srv = await session.get(Server, sid)
            for model_id in PARAKEET_IDS:
                found = [c[1].model_id for c in await candidates_for_model(session, [srv], model_id)]
                assert found == [model_id], f"{model_id} is advertised but not a candidate: {found}"
            assert await candidates_for_model(session, [srv], "no-such-model") == []

    _with_server(_no_schema_parakeet(), check)


def test_a_model_list_the_engine_answered_is_never_relabelled_as_inferred():
    """The engine's own answer wins, and provenance records that it did: Kokoro 0.10.0 lists four
    aliases on GET /v1/models, so every cycle writes four advertised rows."""
    async def check(sid: int) -> None:
        assert await discover_server(sid)
        sources = await _sources(sid)
        assert set(sources) == set(KOKORO_IDS)
        assert set(sources.values()) == {ServerModelSource.advertised.value}, sources

    _with_server(_kokoro_app(), check)


def test_a_refused_model_list_still_refuses_the_server_when_no_family_can_name_the_engine():
    """The mechanism is only as wide as the ruling: an engine this router cannot classify — the
    ``openai`` floor, which has no adapter — is still a broken engine, not a catalog to invent.

    This is the boundary that keeps #523 from becoming the pass-through the maintainer rejected as
    option 3: a guessed wildcard would route *something* at an engine nobody has identified.
    """
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get("/anything")
    async def anything():
        return {"ok": True}

    async def check(sid: int) -> None:
        assert not await discover_server(sid)
        assert await _rows(sid) == {}

    _with_server(app, check)


def test_a_401_is_read_as_a_credential_problem_not_as_a_missing_model_list():
    """#139's lesson: a refused model list can mean a bad key, and rows invented over one would hide
    the misconfiguration behind a plausible-looking catalog. Only an absent *route* admits inference."""
    async def check(sid: int) -> None:
        with capture_logs() as logs:
            assert not await discover_server(sid)
        assert not any(e["event"] == "discovery_models_inferred" for e in logs)
        assert await _rows(sid) == {}

    _with_server(_credential_refusal(), check)


def test_only_the_two_audio_families_may_name_a_model_the_engine_did_not_list():
    """The #523 permission is a stated position per family, derived and asserted like the others.

    Supplying an id is the one act in discovery that writes a model the engine never listed, so which
    families may do it has to be a position someone can read, not something inferred from the registry:
    a future adapter that silently inherits the base's `None` supplies nothing, and one that defines the
    hook lands in this set and has to be named here as well.
    """
    assert model_supplying_engines() == {EngineType.kokoro.value, EngineType.parakeet.value}
    # The hook is opt-in by override, not by inheritance: every other bundled family declines it, and an
    # adapter that silently inherits the base's `None` is not in the set above either.
    declining = {
        e.value for e in EngineType
        if e is not EngineType.llm_router and e not in (EngineType.kokoro, EngineType.parakeet)
    }
    for value in sorted(declining):
        adapter = adapter_for(value)
        assert adapter is None or not supplies_models(adapter), value
    assert supplies_models(adapter_for(EngineType.kokoro.value))
    assert not supplies_models(adapter_for(EngineType.vllm.value))
    assert not supplies_models(adapter_for(EngineType.omlx.value))


def test_a_parakeet_build_that_names_nothing_supplies_nothing():
    """The read is the mechanism, so an engine whose native endpoint is empty gets the old refusal —
    with a hint naming which of the two fixes the operator has to make."""
    async def check(sid: int) -> None:
        with capture_logs() as logs:
            assert not await discover_server(sid)
        assert not any(e["event"] == "discovery_models_inferred" for e in logs)
        hints = [e.get("hint") for e in logs if e["event"] == "discovery_bad_status"]
        assert any("supplies no model ids" in (h or "") for h in hints), hints
        assert await _rows(sid) == {}

    _with_server(_parakeet_app(names=False), check)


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


def _credential_refusal() -> FastAPI:
    """The same engine, with ``GET /v1/models`` present but refusing to authorise a probe."""
    return _parakeet_app(credential_status=401)


async def _rows(server_id: int) -> dict[str, str]:
    """Advertised model id → load status, for the assertions every admission test makes."""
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


async def _sources(server_id: int) -> dict[str, str]:
    """Advertised model id → the provenance the cycle stamped on it (#523)."""
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.exec(
                select(ServerModel).where(
                    ServerModel.server_id == server_id, ServerModel.deleted_at.is_(None)
                )
            )
        ).all()
        return {row.model_id: row.source.value for row in rows}


async def _server_fields(server_id: int) -> dict:
    """What the cycle left on the server row: the family it detected, and how many rows it wrote.

    `model_count` is not a column — the admin API counts rows for it — so this counts them the same
    way, which is the number an operator sees on the server card.
    """
    factory = get_session_factory()
    async with factory() as session:
        server = await session.get(Server, server_id)
        rows = (
            await session.exec(
                select(ServerModel).where(
                    ServerModel.server_id == server_id, ServerModel.deleted_at.is_(None)
                )
            )
        ).all()
        return {
            "engine_type": server.engine_type,
            "model_count": len(rows),
            "status": server.status.value,
        }


async def _matrix(server_id: int) -> str:
    factory = get_session_factory()
    async with factory() as session:
        return await load_matrix(session, server_id)
