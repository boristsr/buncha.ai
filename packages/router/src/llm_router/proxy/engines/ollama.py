"""Ollama (#87 detection: ``/api/version``; #84/#85 enrichment: ``/api/tags`` + ``/api/show``
per model; #103 Tier 1 load state: ``/api/ps``; #139 hint: ``owned_by="ollama"``).

Ollama ships no route-knowledge band (#329): its OpenAI shim is the one family whose answers this
router has read but cannot attribute to a version — #64 found it 404-ing ``model not found`` on routes
it does serve, so an Ollama refusal is the least trustworthy negative in the fleet, and no Ollama on
this machine has been battery-probed at a pinned version to write a band from. It keeps its battery."""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable

from ...models import EngineType
from .base import (
    LOADED,
    NOT_LOADED,
    EngineAdapter,
    Match,
    ProbeCache,
    RouteKnowledge,
    normalize_capabilities,
    register,
)

# Ollama needs one /api/show per model; bound the fan-out so a huge model list cannot stall a
# discovery cycle.
_OLLAMA_MAX_SHOW = 24


@register
class OllamaAdapter(EngineAdapter):
    engine = EngineType.ollama
    priority = 10  # /api/version is the most distinctive native endpoint
    owned_by = ("ollama",)
    fallback_priority = 20
    enrich_fanout = True
    route_knowledge = RouteKnowledge(reason=(
        "its OpenAI shim 404s about a model on routes it does serve (#64), so an Ollama refusal is not "
        "a fact about a route, and no Ollama here has been battery-probed at a pinned version"
    ))

    async def detect(self, probe: ProbeCache, model_entries: list) -> Match | None:
        # Ollama: /api/version is distinctive and carries the version string.
        data = await probe.json("/api/version")
        if isinstance(data, dict) and "version" in data:
            return Match(str(data["version"]))
        return None

    async def enrich(self, probe: ProbeCache, model_ids: list[str]) -> dict[str, dict] | None:
        tags = await probe.json("/api/tags")
        names: set[str] = set()
        if isinstance(tags, dict) and isinstance(tags.get("models"), list):
            for m in tags["models"]:
                if isinstance(m, dict) and m.get("name"):
                    names.add(str(m["name"]))
        # Prefer advertised ids that /api/tags recognizes; fall back to the advertised ids themselves.
        targets = [mid for mid in model_ids if not names or mid in names]
        out: dict[str, dict] = {}
        for mid in targets[:_OLLAMA_MAX_SHOW]:
            show = await probe.post_json("/api/show", {"name": mid})
            if not isinstance(show, dict):
                continue
            out[mid] = {"context_length": _ollama_context(show), "capabilities": normalize_capabilities(show.get("capabilities"))}
        return out

    async def load_state(self, probe: ProbeCache, advertised: Callable[[], Awaitable[list[str]]]) -> dict[str, str] | None:
        model_ids = await advertised()
        if not model_ids:
            return None
        data = await probe.json("/api/ps")
        if not isinstance(data, dict) or not isinstance(data.get("models"), list):
            return None
        resident = {
            str(obj["model"]) for obj in data["models"] if isinstance(obj, dict) and obj.get("model")
        }
        # /api/ps lists only the loaded models; every advertised model absent from it is cold.
        return {mid: (LOADED if mid in resident else NOT_LOADED) for mid in model_ids}


def _ollama_context(show: dict) -> int | None:
    """Pull context length out of an Ollama /api/show payload: architecture model_info first,
    then a top-level field, then a ``num_ctx`` line in the Modelfile parameters string."""
    model_info = show.get("model_info")
    if isinstance(model_info, dict):
        for key, val in model_info.items():
            if key.endswith(".context_length") and isinstance(val, int):
                return val
    top = show.get("context_length")
    if isinstance(top, int):
        return top
    params = show.get("parameters")
    if isinstance(params, str):
        match = re.search(r"num_ctx\s+(\d+)", params)
        if match:
            return int(match.group(1))
    return None
