"""LM Studio (#87 detection: rich objects on ``/api/v0/models``; #84/#85 enrichment: same
body carries ``max_context`` and a per-model ``capabilities`` map; #103 Tier 1 load state:
the per-model ``state`` field its OpenAI ``/v1/models`` list omits)."""
from __future__ import annotations

from collections.abc import Awaitable, Callable

from ...models import EngineType
from .base import LOADED, LOADING, NOT_LOADED, EngineAdapter, Match, ProbeCache, normalize_capabilities, register

# The keys that mark /api/v0/models objects as LM-Studio-rich (and not some other server
# answering the same path shape).
_LM_RICH_KEYS = ("max_context", "max_context_length", "capabilities", "state", "publisher")


@register
class LMStudioAdapter(EngineAdapter):
    engine = EngineType.lmstudio
    priority = 20

    async def detect(self, probe: ProbeCache, model_entries: list) -> Match | None:
        # LM Studio: /api/v0/models returns rich objects (max_context_length / capabilities / state).
        data = await probe.json("/api/v0/models")
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            objs = data["data"]
            if any(isinstance(o, dict) and any(k in o for k in _LM_RICH_KEYS) for o in objs):
                version = data.get("version")
                return Match(str(version) if version is not None else None)
        return None

    async def enrich(self, probe: ProbeCache, model_ids: list[str]) -> dict[str, dict] | None:
        data = await probe.json("/api/v0/models")
        out: dict[str, dict] = {}
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            for obj in data["data"]:
                if not isinstance(obj, dict) or not obj.get("id"):
                    continue
                # LM Studio spells the context window ``max_context_length`` in the current API; older
                # builds used ``max_context``. Read the current key first, fall back to the legacy one.
                # #218: when a model is loaded, LM Studio also reports ``loaded_context_length`` — the
                # window actually configured for that load, which can be smaller than the model's
                # maximum (262 144 headline vs 164 096 loaded). Routing must price a request against
                # the window in effect, so the loaded value wins and the maximum is only the fallback
                # while nothing is resident.
                ctx = obj.get("loaded_context_length")
                if not isinstance(ctx, int):
                    ctx = obj.get("max_context_length")
                if not isinstance(ctx, int):
                    ctx = obj.get("max_context")
                caps = normalize_capabilities(obj.get("capabilities"))
                # The ``capabilities`` list flags tool_use but omits vision/embedding; the model ``type``
                # distinguishes them (vlm -> vision, embeddings -> embedding). Infer only when not already
                # reported so an explicit False is preserved.
                mtype = str(obj.get("type", "")).strip().lower()
                if mtype == "vlm":
                    caps.setdefault("vision", True)
                elif mtype in ("embeddings", "embedding"):
                    caps.setdefault("embedding", True)
                # #103 Tier 1: LM Studio reports a per-model `state` (loaded / loading /
                # not-loaded) natively, but not through its OpenAI /v1/models list. Carry it
                # so discovery can store the truthful ServerModel.status (see discovery.py).
                raw_state = str(obj.get("state", "")).strip().lower()
                state: str | None = None
                if raw_state in ("loaded", "ready"):
                    state = "loaded"
                elif raw_state in ("loading", "warming"):
                    state = "loading"
                elif raw_state:  # "not-loaded" and any future spelling: the engine says it is cold
                    state = "not-loaded"
                out[str(obj["id"])] = {
                    "context_length": ctx if isinstance(ctx, int) else None,
                    "capabilities": caps,
                    "state": state,
                }
        return out

    async def load_state(self, probe: ProbeCache, advertised: Callable[[], Awaitable[list[str]]]) -> dict[str, str] | None:
        # The native endpoint covers every model itself — `advertised` is never awaited.
        data = await probe.json("/api/v0/models")
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            return None
        out: dict[str, str] = {}
        for obj in data["data"]:
            if not isinstance(obj, dict) or not obj.get("id"):
                continue
            raw = str(obj.get("state", "")).strip().lower()
            if raw in ("loaded", "ready"):
                out[str(obj["id"])] = LOADED
            elif raw in ("loading", "warming"):
                out[str(obj["id"])] = LOADING
            elif raw:  # "not-loaded" and any future spelling: the engine says it is cold
                out[str(obj["id"])] = NOT_LOADED
        return out or None
