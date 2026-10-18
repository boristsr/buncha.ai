"""Engine fingerprinting (#87) — identify which inference engine a server endpoint runs.

Discovery already fetches the OpenAI-compatible ``/v1/models``. That alone is a weak signal:
vLLM, Ollama, llama.cpp, LM Studio and hosted OpenAI-compatible servers all answer it. Each
family also exposes distinctive native endpoints, so a handful of cheap probes pins the engine
down. The result is cached on ``Server.engine_type`` and only re-probed while it is still
unknown, so a steady server is not re-fingerprinted every health cycle.

The engine family then tells discovery which engine-specific endpoints to read context length
and capabilities from (#84, #85).
"""
from __future__ import annotations

import httpx

from ..models import EngineType


async def _get(client: httpx.AsyncClient, path: str) -> httpx.Response | None:
    """GET a path, returning the response only on HTTP 200; None on any error or other status."""
    try:
        resp = await client.get(path)
    except Exception:  # transport offline / engine unreachable / tunnel closed
        return None
    return resp if resp.status_code == 200 else None


async def _get_json(client: httpx.AsyncClient, path: str):
    """GET a path and parse JSON; None if it is not 200 or not JSON (a web UI returning HTML
    for an unknown path must not be mistaken for a native endpoint)."""
    resp = await _get(client, path)
    if resp is None:
        return None
    if "json" not in resp.headers.get("content-type", ""):
        return None
    try:
        return resp.json()
    except Exception:
        return None


async def _openapi_version(client: httpx.AsyncClient) -> str | None:
    """Some OpenAI-compatible servers (oMLX) publish their engine version only in the FastAPI
    schema they serve: ``/openapi.json`` → ``info.version``. Returns None when absent."""
    openapi = await _get_json(client, "/openapi.json")
    if isinstance(openapi, dict):
        info = openapi.get("info")
        if isinstance(info, dict) and info.get("version") is not None:
            return str(info["version"])
    return None


async def fingerprint_engine(client: httpx.AsyncClient, model_entries: list) -> tuple[str, str | None]:
    """Return ``(engine_type_value, version_or_None)`` for the engine behind ``client``.

    Probes the most distinctive native endpoints first (each also yields a version where the
    engine reports one), then falls back to the OpenAI ``/v1/models`` ``owned_by`` hint. Never
    raises: an unreachable probe simply yields the next candidate, and the floor is ``openai``
    (the endpoint answered ``/v1/models``) or ``unknown``.
    """
    # Ollama: /api/version is distinctive and carries the version string.
    data = await _get_json(client, "/api/version")
    if isinstance(data, dict) and "version" in data:
        return EngineType.ollama.value, str(data["version"])

    # LM Studio: /api/v0/models returns rich objects (max_context_length / capabilities / state).
    data = await _get_json(client, "/api/v0/models")
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        objs = data["data"]
        keys = ("max_context", "max_context_length", "capabilities", "state", "publisher")
        if any(isinstance(o, dict) and any(k in o for k in keys) for o in objs):
            version = data.get("version")
            return EngineType.lmstudio.value, str(version) if version is not None else None

    # A single /health probe separates two llama.cpp-family servers that both answer it. Strata
    # names its service ("service":"strata") and reports the engine context; its version comes
    # from /metrics engine.version (fallback /props build_info "Strata <version>"). oMLX reports a
    # model "engine_pool" and its version lives only in its FastAPI schema (/openapi.json). Match
    # both BEFORE the llama.cpp and vLLM probes a Strata endpoint would otherwise partly satisfy
    # (its /metrics carries strata:* series; its /props has no top-level general/model/n_ctx).
    data = await _get_json(client, "/health")
    if isinstance(data, dict):
        if str(data.get("service", "")).strip().lower() == "strata":
            version = None
            metrics = await _get_json(client, "/metrics")
            if isinstance(metrics, dict) and isinstance(metrics.get("engine"), dict):
                v = metrics["engine"].get("version")
                if v is not None:
                    version = str(v)
            if version is None:
                props = await _get_json(client, "/props")
                if isinstance(props, dict) and isinstance(props.get("build_info"), str):
                    parts = props["build_info"].strip().split()
                    if parts and parts[0].lower() == "strata" and len(parts) > 1:
                        version = parts[-1]
            return EngineType.strata.value, version
        if "engine_pool" in data:  # oMLX's model engine pool
            return EngineType.omlx.value, await _openapi_version(client)

    # llama.cpp server: /props exposes general/model config (n_ctx, mmproj).
    data = await _get_json(client, "/props")
    if isinstance(data, dict) and ("general" in data or "model" in data or "n_ctx" in data):
        general = data.get("general")
        version = general.get("version") if isinstance(general, dict) else data.get("version")
        return EngineType.llama_cpp.value, str(version) if version is not None else None

    # vLLM: Prometheus /metrics exposing vllm:* series.
    resp = await _get(client, "/metrics")
    if resp is not None:
        try:
            text = resp.text
        except Exception:
            text = ""
        # Strata's distinctive Prometheus namespace (strata:*) is checked FIRST, so a deployment
        # whose /health is unreachable is not mistaken for vLLM (its metrics may even echo vllm:*
        # help lines). Match the series prefix, not the bare word, so a vLLM server that merely
        # mentions "strata" in a model label is not misread.
        if "strata:" in text:
            return EngineType.strata.value, None
        if "vllm" in text:
            return EngineType.vllm.value, None

    # OpenAI-compatible hint from /v1/models owned_by (vLLM sets owned_by="vllm").
    owned = {e.get("owned_by") for e in model_entries if isinstance(e, dict) and e.get("owned_by")}
    if "vllm" in owned:
        return EngineType.vllm.value, None
    if "ollama" in owned:
        return EngineType.ollama.value, None
    if "llama.cpp" in owned or "llamacpp" in owned:
        return EngineType.llama_cpp.value, None
    if "omlx" in owned:  # oMLX labels its /v1/models entries owned_by "omlx"
        return EngineType.omlx.value, await _openapi_version(client)

    # The endpoint answered /v1/models, so it is at least OpenAI-compatible.
    return EngineType.openai.value, None
