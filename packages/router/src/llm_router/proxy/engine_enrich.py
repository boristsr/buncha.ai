"""Engine-specific model enrichment (#84, #85).

Once discovery knows the engine family (#87) it reads that engine's native endpoint to capture
context length and capability flags that the OpenAI ``/v1/models`` list omits:

* LM Studio  — ``/api/v0/models`` carries ``max_context`` and a per-model ``capabilities`` map.
* llama.cpp  — ``/props`` carries ``n_ctx`` plus server-level ``embedding`` and a per-model
  ``mmproj`` (vision) for the single model a llama-server hosts.
* Ollama     — ``/api/tags`` then ``/api/show`` per model carry a ``capabilities`` list and the
  architecture's ``context_length``.

Everything is best-effort: an engine that exposes nothing yields an empty result and discovery
keeps whatever the ``/v1/models`` entry already carried. A capability key that is *absent* means
"the engine did not report it" and is deliberately distinct from a reported ``False``.
"""
from __future__ import annotations

import re

import httpx

from ..models import EngineType

# Normalized capability vocabulary surfaced to agents (#85).
CAP_KEYS = ("tools", "vision", "audio", "embedding", "reasoning")

# Ollama needs one /api/show per model; bound the fan-out so a huge model list cannot stall a
# discovery cycle.
_OLLAMA_MAX_SHOW = 24


async def _get_json(client: httpx.AsyncClient, path: str):
    try:
        resp = await client.get(path)
    except Exception:
        return None
    if resp.status_code != 200 or "json" not in resp.headers.get("content-type", ""):
        return None
    try:
        return resp.json()
    except Exception:
        return None


async def _post_json(client: httpx.AsyncClient, path: str, body: dict):
    try:
        resp = await client.post(path, json=body)
    except Exception:
        return None
    if resp.status_code != 200 or "json" not in resp.headers.get("content-type", ""):
        return None
    try:
        return resp.json()
    except Exception:
        return None


def _map_cap(name: str) -> str | None:
    """Map an engine's varied capability spelling onto the normalized vocabulary."""
    name = name.strip().lower()
    if name in ("tools", "tool_calling", "tool-calling", "function_calling", "functions", "tool_use"):
        return "tools"
    if name in ("vision", "images", "image", "image_input", "mmproj", "multimodal", "is_multimodal"):
        return "vision"
    if name == "audio":
        return "audio"
    if name in ("embedding", "embeddings", "embed"):
        return "embedding"
    if name in ("reasoning", "thinking"):
        return "reasoning"
    return None


def normalize_capabilities(raw) -> dict[str, bool]:
    """Normalize an engine's capability representation (list of names or {name: bool}) to
    ``{flag: bool}``. Unrecognized names are dropped; a reported False is preserved."""
    caps: dict[str, bool] = {}
    if isinstance(raw, dict):
        for key, val in raw.items():
            flag = _map_cap(str(key))
            if flag and isinstance(val, bool):
                caps[flag] = val
    elif isinstance(raw, list):
        lowered = {str(x).strip().lower() for x in raw}
        for name in lowered:
            flag = _map_cap(name)
            if flag:
                caps[flag] = True
    return caps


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


async def _enrich_lmstudio(client: httpx.AsyncClient) -> dict[str, dict]:
    data = await _get_json(client, "/api/v0/models")
    out: dict[str, dict] = {}
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        for obj in data["data"]:
            if not isinstance(obj, dict) or not obj.get("id"):
                continue
            # LM Studio spells the context window ``max_context_length`` in the current API; older
            # builds used ``max_context``. Read the current key first, fall back to the legacy one.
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


async def _enrich_llamacpp(client: httpx.AsyncClient, model_ids: list[str]) -> dict[str, dict]:
    props = await _get_json(client, "/props")
    if not isinstance(props, dict):
        return {}
    general = props.get("general") if isinstance(props.get("general"), dict) else {}
    model = props.get("model") if isinstance(props.get("model"), dict) else {}
    ctx = general.get("n_ctx") or props.get("n_ctx")
    ctx = ctx if isinstance(ctx, int) else None

    caps: dict[str, bool] = {}
    if isinstance(general.get("embedding"), bool):
        caps["embedding"] = general["embedding"]
    mmproj = model.get("mmproj")
    if isinstance(mmproj, str):
        caps["vision"] = bool(mmproj.strip())

    # /props describes the currently loaded model. Applying its context to every advertised model
    # is only sound for a single-model llama-server; for multi-model hosts leave per-model context
    # unknown rather than guess.
    single = len(model_ids) == 1
    out: dict[str, dict] = {}
    for mid in model_ids:
        out[mid] = {
            "context_length": ctx if single else None,
            "capabilities": dict(caps),
        }
    return out


async def _enrich_ollama(client: httpx.AsyncClient, model_ids: list[str]) -> dict[str, dict]:
    tags = await _get_json(client, "/api/tags")
    names: set[str] = set()
    if isinstance(tags, dict) and isinstance(tags.get("models"), list):
        for m in tags["models"]:
            if isinstance(m, dict) and m.get("name"):
                names.add(str(m["name"]))
    # Prefer advertised ids that /api/tags recognizes; fall back to the advertised ids themselves.
    targets = [mid for mid in model_ids if not names or mid in names]
    out: dict[str, dict] = {}
    for mid in targets[:_OLLAMA_MAX_SHOW]:
        show = await _post_json(client, "/api/show", {"name": mid})
        if not isinstance(show, dict):
            continue
        out[mid] = {"context_length": _ollama_context(show), "capabilities": normalize_capabilities(show.get("capabilities"))}
    return out


async def _enrich_strata(client: httpx.AsyncClient, model_ids: list[str]) -> dict[str, dict]:
    """Strata nests each model's context in ``meta.n_ctx`` and its input types in
    ``architecture.input_modalities`` (image -> vision). The engine context from ``/health`` fills
    any advertised model Strata lists but has not loaded (its ``meta`` is then absent)."""
    data = await _get_json(client, "/models") or await _get_json(client, "/v1/models")
    out: dict[str, dict] = {}
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        for obj in data["data"]:
            if not isinstance(obj, dict) or not obj.get("id"):
                continue
            meta = obj.get("meta") if isinstance(obj.get("meta"), dict) else {}
            ctx = meta.get("n_ctx")
            arch = obj.get("architecture") if isinstance(obj.get("architecture"), dict) else {}
            out[str(obj["id"])] = {
                "context_length": ctx if isinstance(ctx, int) else None,
                "capabilities": normalize_capabilities(arch.get("input_modalities")),
            }
    if not out or any(v["context_length"] is None for v in out.values()):
        health = await _get_json(client, "/health")
        engine_ctx = health.get("max_context") if isinstance(health, dict) else None
        engine_ctx = engine_ctx if isinstance(engine_ctx, int) else None
        images = isinstance(health, dict) and health.get("images") is True
        if engine_ctx is not None or images:
            for mid in model_ids:
                entry = out.setdefault(mid, {"context_length": None, "capabilities": {}})
                if entry["context_length"] is None and engine_ctx is not None:
                    entry["context_length"] = engine_ctx
                if images:
                    entry["capabilities"].setdefault("vision", True)
    return out


async def enrich_models(client: httpx.AsyncClient, engine_type: str | None, model_ids: list[str]) -> dict[str, dict]:
    """Return ``{model_id: {"context_length": int|None, "capabilities": {flag: bool}}}`` from the
    engine's native endpoint. Empty when the engine family exposes nothing extra (vLLM, hosted
    OpenAI-compatible) or the probe fails."""
    if engine_type == EngineType.lmstudio.value:
        return await _enrich_lmstudio(client)
    if engine_type == EngineType.llama_cpp.value:
        return await _enrich_llamacpp(client, model_ids)
    if engine_type == EngineType.ollama.value:
        return await _enrich_ollama(client, model_ids)
    if engine_type == EngineType.strata.value:
        return await _enrich_strata(client, model_ids)
    return {}
