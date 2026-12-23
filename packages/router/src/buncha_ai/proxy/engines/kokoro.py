"""Kokoro-FastAPI (#523) — the self-hosted voice engine most often put behind this router's audio
door: ``ghcr.io/remsky/kokoro-fastapi-cpu``, which answers ``POST /v1/audio/speech`` and nothing else
of the nine routed surfaces.

Both of its claims cost nothing, which is the reason this family is cheap to know. Its FastAPI schema
is titled ``Kokoro TTS API`` and carries voice-only paths (``/v1/audio/voices``,
``/v1/audio/voices/combine``, ``/dev/phonemize``, ``/dev/captioned_speech``), and ``/openapi.json`` is
already fetched on every fingerprint cycle by the #139 nested-router gate — so the native claim reads
a cached body and opens no probe. A deployment that hides its schema is still caught by the
``owned_by`` hint its ``/v1/models`` entries carry.

That hint is how the live ``box-anon`` server is classified today. The four ids this image
advertises — ``tts-1``, ``tts-1-hd``, ``kokoro``, ``gpt-4o-mini-tts`` — are OpenAI *aliases* onto one
weight set, not four models, so they are not evidence about residency and this adapter deliberately
claims no load state (see ``infers_residency`` below).
"""
from __future__ import annotations

from ...models import EngineType
from .base import (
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

# Paths no other bundled family publishes. A schema carrying any of them is a Kokoro build even if
# its `info.title` were localized or renamed; the title alone also suffices, which is what the
# measured build says.
KOKORO_PATHS = frozenset({
    "/v1/audio/voices", "/v1/audio/voices/combine", "/v1/download/{filename}",
    "/dev/phonemize", "/dev/ssml", "/dev/captioned_speech",
})

# The one model this family can speak, stated by the router for the case where its engine names none
# (#523). It is the id the image itself advertises, which is why the fallback reuses it rather than
# minting a new one a client could never have seen anywhere else.
KOKORO_DEFAULT_MODEL: tuple[str, ...] = ("kokoro",)

# --------------------------------------------------------------------------- shipped band (#329)
# Recorded by this router's own battery against the live `box-anon` server on 2026-11-29
# (`route_matrix_evidence` on that row, all nine routes `origin-answer`): text-to-speech corroborated
# by `options_405` and `post_422`, the other eight refused as `post_404` with `route_absent_agreed_by_control`
# — the conclusive absence shape, not a bare 404. The engine's own schema agrees: its path set lists
# `/v1/audio/speech` and no chat, embedding, image or moderation route.
#
# This is the case #359 worries about in the opposite direction. Strata's seven negatives were left to
# the battery because its `/v1/embeddings` route is a *launch flag*, so one deployment's 404 says
# nothing about the family. Kokoro's route table is compiled into the image: there is no launch flag
# that adds a completions route, and the version band is scoped to the one build that was asked.
# An unmeasured Kokoro version matches nothing here and keeps its full battery (#329's scope 4).
KOKORO_0_10_0 = KnownBand(
    since="0.10.0",
    until="0.10.0",
    evidence=("battery on box-anon's box-anon, Kokoro FastAPI CPU 0.10.0, unkeyed, 2026-11-29",),
    routes={
        "completions": RouteClaim(False, "post 404, control path 404 too"),
        "responses": RouteClaim(False, "post 404, control path 404 too"),
        "embeddings": RouteClaim(False, "post 404, control path 404 too"),
        "images": RouteClaim(False, "post 404, control path 404 too"),
        # The battery's `post_422` names `input`, not the registry's `text`: Kokoro speaks its own
        # request schema. A 405 and a validation reply agreeing is what made the route supported
        # (`corroborated_options_and_validation`), so the proof says which shape proved it.
        "audio_speech": RouteClaim(True, "options 405 and post 422 corroborate each other"),
        "audio_transcriptions": RouteClaim(False, "post 404, control path 404 too"),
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


def claims_schema(openapi: object) -> bool:
    """Whether a published FastAPI schema is Kokoro's: its own title, or a voice-only path."""
    if not isinstance(openapi, dict):
        return False
    info = openapi.get("info")
    if isinstance(info, dict) and "kokoro" in str(info.get("title", "")).lower():
        return True
    paths = openapi.get("paths")
    return isinstance(paths, dict) and any(str(p) in KOKORO_PATHS for p in paths)


@register
class KokoroAdapter(EngineAdapter):
    engine = EngineType.kokoro
    # Last of the native claims: an audio engine answers none of the text families' probes
    # (`/api/version`, `/api/v0/models`, `/health`, `/props`, `/metrics`), so putting it earlier would
    # only make a text engine read a schema nobody else asked for.
    priority = 65
    owned_by = ("kokoro",)  # the image labels its /v1/models entries owned_by "kokoro"
    fallback_priority = 50  # after the four text families' hints: this endpoint answers /v1/models anyway
    route_knowledge = RouteKnowledge(bands=(KOKORO_0_10_0,))
    # Nothing to infer (#375): the four advertised ids are aliases of one weight set, so "this machine
    # last served `tts-1`" says nothing about whether a request for `kokoro` needs a load — and a guard
    # that believed it would book a swap that evicts nothing. Kokoro also publishes no load state on
    # any surface (`/health` is `{"status": "healthy"}` and nothing more), so there is no read either.
    infers_residency = False

    async def detect(self, probe: ProbeCache, model_entries: list) -> Match | None:
        # Reads the #139 gate's cached body; version is the schema's own `info.version`.
        if claims_schema(await probe.json("/openapi.json")):
            return Match(version=await openapi_version(probe))
        return None

    async def fallback(self, probe: ProbeCache, owned: set) -> Match | None:
        if any(hint in owned for hint in self.owned_by):
            return Match(version=await openapi_version(probe))
        return None

    async def infer_models(self, probe: ProbeCache) -> InferredModels | None:
        """The one voice model this family ships, for a build that stopped answering ``GET /v1/models``.

        Kokoro 0.10.0 does answer it — the live ``box-anon`` server advertises its four aliases from
        the route — so nothing on this fleet reaches here. It is the guard for the shape the maintainer
        asked for in #523: a detected engine with no model list still gets one entry it can be routed to.
        Kokoro has no endpoint outside ``/v1/models`` that names a model — ``/v1/audio/voices`` lists
        voices, and ``/health`` is ``{"status": "healthy"}`` and nothing more — so the entry is stated
        here rather than read, and the evidence says so instead of implying a probe that never happened.
        """
        return InferredModels(
            models=KOKORO_DEFAULT_MODEL,
            evidence="the router's declared default for this family: Kokoro-FastAPI ships one weight "
                     "set and names it on no endpoint outside GET /v1/models",
        )
