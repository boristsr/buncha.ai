"""oMLX (#87 detection: ``/health`` model ``engine_pool`` with version only in its FastAPI
schema ``/openapi.json``; #139 hint: ``owned_by="omlx"``, which re-reads that schema for the
version). oMLX publishes no native context/capability or load-state endpoint, so the adapter
carries no ``enrich`` / ``load_state`` — the registry then keeps oMLX out of both derived sets.

That makes oMLX the family the shipped support matrix carries (#329): with nothing native to infer
from, #197's battery used to dial all nine surfaces on every fingerprint cycle, and the version it
reads from ``/openapi.json`` is exactly the key a band needs."""
from __future__ import annotations

from ...models import EngineType
from .base import EngineAdapter, KnownBand, Match, ProbeCache, RouteClaim, RouteKnowledge, openapi_version, register

# --------------------------------------------------------------------------- shipped bands (#329)
# Measured on `box-d-omlx` on 2026-11-03, keyed: oMLX 0.7.2 rejects the probe with its own validation
# sentence on four OpenAI-door routes and on `/v1/messages/count_tokens` — each naming the field that
# route's schema demands, which is #197's conclusive claim — and 404s three surfaces with the control path
# agreeing. Every proof below is a signal that battery recorded, and the whole answer is one band because
# one build was asked. An oMLX newer than 0.7.2 matches nothing here and keeps its full battery.
OMLX_0_7_2 = KnownBand(
    since="0.7.2",
    until="0.7.2",
    evidence=("battery on box-d-omlx, oMLX 0.7.2, keyed, 2026-11-03",),
    routes={
        "completions": RouteClaim(True, "options 405, post 422 naming prompt"),
        "responses": RouteClaim(True, "options 405, post 422 naming input"),
        "embeddings": RouteClaim(True, "options 405, post 422 naming input"),
        "images": RouteClaim(False, "post 404, control path 404 too"),
        "audio_speech": RouteClaim(True, "options 405, post 422 naming text"),
        "audio_transcriptions": RouteClaim(True, "options 405, post 422 naming file"),
        "audio_translations": RouteClaim(False, "post 404, control path 404 too"),
        "moderations": RouteClaim(False, "post 404, control path 404 too"),
        "count_tokens": RouteClaim(True, "options 405, post 422 naming messages"),
        # #913's two doors carry no claim: this battery ran before either was dialled, so nothing
        # was measured about them on this machine. #329's completeness rule keeps the row present
        # rather than dropping it, which is what makes the card say "not asked" for a surface the
        # shipped table is silent on instead of inferring one.
        "systemone": None,
        "decisions": None,
    },
)


@register
class OmlxAdapter(EngineAdapter):
    engine = EngineType.omlx
    priority = 40  # same combined /health probe as Strata, claim after it (engine_pool key)
    owned_by = ("omlx",)  # oMLX labels its /v1/models entries owned_by "omlx"
    fallback_priority = 40  # old hint chain tail: vllm, ollama, llama.cpp, omlx
    route_knowledge = RouteKnowledge(bands=(OMLX_0_7_2,))
    # #375's ruling, named family: oMLX publishes no load state on any surface (`load_state` is
    # deliberately absent above, which is what keeps it out of `state_engines()`), so its residency is
    # unknowable by asking. The maintainer ruled the router's own serving record is a fact there:
    # "the last model this machine answered with is resident until evidence says otherwise". oMLX is
    # also the family the live fleet actually has on a single-model box — `box-d-omlx` (server 11) —
    # which is why this inference is the half that closes #366's measured case for the whole class.
    infers_residency = True

    async def detect(self, probe: ProbeCache, model_entries: list) -> Match | None:
        data = await probe.json("/health")
        if isinstance(data, dict) and "engine_pool" in data:  # oMLX's model engine pool
            return Match(version=await openapi_version(probe))
        return None

    async def fallback(self, probe: ProbeCache, owned: set) -> Match | None:
        if any(hint in owned for hint in self.owned_by):
            return Match(version=await openapi_version(probe))
        return None
