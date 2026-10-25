"""oMLX (#87 detection: ``/health`` model ``engine_pool`` with version only in its FastAPI
schema ``/openapi.json``; #139 hint: ``owned_by="omlx"``, which re-reads that schema for the
version). oMLX publishes no native context/capability or load-state endpoint, so the adapter
carries no ``enrich`` / ``load_state`` — the registry then keeps oMLX out of both derived sets."""
from __future__ import annotations

from ...models import EngineType
from .base import EngineAdapter, Match, ProbeCache, openapi_version, register


@register
class OmlxAdapter(EngineAdapter):
    engine = EngineType.omlx
    priority = 40  # same combined /health probe as Strata, claim after it (engine_pool key)
    owned_by = ("omlx",)  # oMLX labels its /v1/models entries owned_by "omlx"
    fallback_priority = 40  # old hint chain tail: vllm, ollama, llama.cpp, omlx

    async def detect(self, probe: ProbeCache, model_entries: list) -> Match | None:
        data = await probe.json("/health")
        if isinstance(data, dict) and "engine_pool" in data:  # oMLX's model engine pool
            return Match(version=await openapi_version(probe))
        return None

    async def fallback(self, probe: ProbeCache, owned: set) -> Match | None:
        if any(hint in owned for hint in self.owned_by):
            return Match(version=await openapi_version(probe))
        return None
