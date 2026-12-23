"""The Parakeet ONNX ASR shim (#523) — a small OpenAI-compatible speech-to-text service
(``Parakeet TDT 0.6B v3 (optimized)``) that mounts ``POST /v1/audio/transcriptions`` and its batch
sibling and **never answers ``GET /v1/models``**.

That last line is the whole reason this family exists as an adapter rather than as an
``openai``-floor server: model rows have one writer, the ``/v1/models`` response, so an engine that
refuses that route has nothing to route and stays ``model_count: 0`` behind a healthy tunnel. The
shim names its models somewhere else — its ``/health`` publishes ``models``, ``loaded``,
``default_model`` and a per-model ``runtime`` map — and #523's decision (maintainer, 2026-11-29) is
that a detected family may read ids from the endpoint the engine *does* answer. Discovery uses
``infer_models`` only on a cycle where ``GET /v1/models`` did not answer; see ``proxy/discovery.py``.

Detection costs nothing again. ``/openapi.json`` is already fetched by the #139 nested-router gate,
and this engine's schema is a four-route set with no ``/v1/models`` in it — a claim stronger than a
404, because it is the engine's own statement of what it serves. A build that hides its schema is
caught by the ``/health`` key set, which ``/health``-reading adapters (Strata, oMLX) have already
fetched by the time this adapter runs at priority 70, so the whole chain stays at one schema GET and
one ``/health`` GET per fingerprint cycle exactly as before.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable

from ...models import EngineType
from .base import (
    LOADED,
    NOT_LOADED,
    EngineAdapter,
    InferredModels,
    KnownBand,
    Match,
    ProbeCache,
    RouteClaim,
    RouteKnowledge,
    openapi_version,
    register,
)

# Every path the shim serves. It is a complete FastAPI app with one ASR route and a batch sibling;
# no registered text family publishes that sibling, which is what makes the path set a claim on its
# own rather than a corroboration.
PARAKEET_PATHS = frozenset({
    "/health", "/healthz", "/v1/audio/transcriptions", "/v1/audio/transcriptions/batch",
})


def claims_schema(openapi: object) -> bool:
    """Whether a published schema is this shim's, by its title or by the route set it declares."""
    if not isinstance(openapi, dict):
        return False
    info = openapi.get("info")
    if isinstance(info, dict) and "parakeet" in str(info.get("title", "")).lower():
        return True
    paths = openapi.get("paths")
    if not isinstance(paths, dict):
        return False
    names = {str(p) for p in paths}
    # The batch sibling beside the transcriptions route, with no model list to contradict it: no
    # engine this router knows serves that pair.
    return "/v1/audio/transcriptions/batch" in names and "/v1/models" not in names


def health_body(data: object) -> dict | None:
    """The shim's ``/health`` answer as a dict when it has the shape that identifies it, else None.

    Four keys together are the claim: an engine offering a model set, naming what is resident in it,
    naming a default, and describing a runtime per resident model. A health route carrying only
    ``{"status": "healthy"}`` (Kokoro's, for instance) is not a claim about models.
    """
    if not isinstance(data, dict):
        return None
    models = data.get("models")
    if not isinstance(models, list) or not models:
        return None
    if not isinstance(data.get("loaded"), list):
        return None
    if not isinstance(data.get("default_model"), str):
        return None
    if not isinstance(data.get("runtime"), dict):
        return None
    return data


# --------------------------------------------------------------------------- shipped band (#329)
# Probed against the live engine on 2026-11-29 (`box-anon`'s `box-anon` container, host port
# 8091), in the same inference-free shape #197's battery uses: `OPTIONS` 405 and an empty `POST`
# answered 422 naming `file` — that route's own schema field, which is #197's conclusive claim — on
# `/v1/audio/transcriptions`; the other eight surfaces answered 404 with the unrouted control path
# answering 404 too. The engine's own schema lists exactly two `/v1/audio/*` paths and no chat route.
#
# Scoped to 1.1.0, the build that was asked. A newer shim matches nothing here and keeps its full
# battery (#329's scope 4), which is the direction that costs a request rather than traffic.
PARAKEET_1_1_0 = KnownBand(
    since="1.1.0",
    until="1.1.0",
    evidence=("probes on box-anon's box-anon, Parakeet ONNX shim 1.1.0, unkeyed, 2026-11-29",),
    routes={
        "completions": RouteClaim(False, "post 404, control path 404 too"),
        "responses": RouteClaim(False, "post 404, control path 404 too"),
        "embeddings": RouteClaim(False, "post 404, control path 404 too"),
        "images": RouteClaim(False, "post 404, control path 404 too"),
        "audio_speech": RouteClaim(False, "post 404, control path 404 too"),
        "audio_transcriptions": RouteClaim(True, "options 405, post 422 naming file"),
        "audio_translations": RouteClaim(False, "post 404, control path 404 too"),
        "moderations": RouteClaim(False, "post 404, control path 404 too"),
        "count_tokens": RouteClaim(False, "post 404, control path 404 too"),
        # #913's two doors carry no claim: this battery ran before either was dialled, so nothing
        # was measured about them on this machine. #329's completeness rule keeps the row present
        # rather than dropping it, which is what makes the card say "not asked" for a surface the
        # shipped table is silent on instead of inferring one.
        "systemone": None,
        "decisions": None,
    },
)


@register
class ParakeetAdapter(EngineAdapter):
    engine = EngineType.parakeet
    # After Kokoro: the two audio families cannot claim each other's schema or health shape, so the
    # order between them is only "text families first", and both read bodies already cached.
    priority = 70
    route_knowledge = RouteKnowledge(bands=(PARAKEET_1_1_0,))
    # No `owned_by` hint is possible: this engine has no `/v1/models` to carry one.
    # `infers_residency` stays False (#375) because there is nothing to infer — the shim answers the
    # residency question directly below, which is the side of that ruling that needs no prior.
    infers_residency = False

    async def detect(self, probe: ProbeCache, model_entries: list) -> Match | None:
        if claims_schema(await probe.json("/openapi.json")):
            return Match(version=await openapi_version(probe))
        if health_body(await probe.json("/health")) is not None:
            # A schema-hiding build: the health shape is the claim, and with no version published
            # the shipped band applies to nothing, so the battery still asks this engine everything.
            return Match()
        return None

    async def load_state(
        self, probe: ProbeCache, advertised: Callable[[], Awaitable[list[str]]]
    ) -> dict[str, str] | None:
        """The shim's own residency statement: `loaded` names what is in memory.

        Whatever it offers but does not list there is cold — the runtime map holds one entry per
        resident model, and on the measured build three models are offered while one is resident.
        This is the read #366 needed for a machine that routes little traffic: the warmth cache used
        to fill only on admission, so an ASR box that had never been routed to looked like it held
        nothing.
        """
        data = health_body(await probe.json("/health"))
        if data is None:
            return None
        out: dict[str, str] = {str(mid): LOADED for mid in data["loaded"]}
        for model_id in await advertised():
            out.setdefault(model_id, NOT_LOADED)
        return out or None

    async def infer_models(self, probe: ProbeCache) -> InferredModels | None:
        """The ids this shim names on ``/health`` — the read #523 exists for.

        This engine has no ``GET /v1/models`` to answer, so without this hook it can never be routed:
        model rows have one writer, and this engine refuses the response that feeds it. The live
        `box-anon` server sat at ``model_count: 0`` behind a healthy tunnel for exactly that reason.
        The ids are the engine's own words, not a router's guess, so the evidence names the endpoint and
        how many ids it gave, and the same body the load-state read uses is already in this cycle's
        ``ProbeCache``.
        """
        # `health_body` is the gate, and it is the same gate that identifies the family: a /health that
        # names no models is not this engine, and supplies nothing to catalogue.
        data = health_body(await probe.json("/health"))
        if data is None:
            return None
        models = tuple(str(mid) for mid in data["models"])
        return InferredModels(
            models=models,
            evidence=f"the engine names {len(models)} model(s) on GET /health, which is the only "
                     "surface it publishes them on",
        )
