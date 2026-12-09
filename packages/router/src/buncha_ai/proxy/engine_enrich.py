"""Engine-specific model enrichment (#84, #85, #192 Seam A).

Once discovery knows the engine family (#87) it reads that engine's native endpoint to capture
context length and capability flags that the OpenAI ``/v1/models`` list omits. The reads
themselves live in each family's adapter in the engine-adapter registry (``proxy/engines/``,
Seam A of docs/extensibility.md §6):

* LM Studio  — ``/api/v0/models`` carries ``max_context`` and a per-model ``capabilities`` map.
* llama.cpp  — ``/props`` carries ``n_ctx`` plus server-level ``embedding`` and a per-model
  ``mmproj`` (vision) for the single model a llama-server hosts.
* Ollama     — ``/api/tags`` then ``/api/show`` per model carry a ``capabilities`` list and the
  architecture's ``context_length``.
* Strata     — ``/models`` carries per-model ``meta.n_ctx`` and ``architecture.input_modalities``,
  backfilled by the ``/health`` engine context.

Everything is best-effort: an engine that exposes nothing yields an empty result and discovery
keeps whatever the ``/v1/models`` entry already carried. A capability key that is *absent* means
"the engine did not report it" and is deliberately distinct from a reported ``False``.

Since #501 the two families that serve ``/props`` also read the one object on it that speaks for the
chat template — ``chat_template_caps`` — and return it under a third key, ``template_caps``. It needs
its own key because it is not shaped like a capability: llama.cpp's probe (since 2026-10-27, #31271)
answers *which reasoning-effort levels* a template renders, a list where the capability map can only
say yes or no. Strata 0.1.65 answers the object's booleans and no levels. Storage and precedence are
#502's half, so discovery currently carries the fact past the row writer rather than persisting it.

Since #192 this module is the registry dispatcher: which families enrich is derived from which
adapters define ``enrich`` (``enrichable_engines``), never a hand-maintained set. The shared
capability vocabulary (``CAP_KEYS`` / ``normalize_capabilities``) now lives in the registry base
and is re-exported here so existing imports keep working.
"""
from __future__ import annotations

import httpx

from .engines import CAP_KEYS, ProbeCache, adapter_for, enriches, normalize_capabilities

__all__ = ["CAP_KEYS", "enrich_models", "normalize_capabilities"]


async def enrich_models(
    client: httpx.AsyncClient,
    engine_type: str | None,
    model_ids: list[str],
    probe: ProbeCache | None = None,
) -> dict[str, dict]:
    """Return ``{model_id: {"context_length": int|None, "capabilities": {flag: bool}[,
    "template_caps": {key: bool|list[str]}]}}`` from the engine's native endpoint. Empty when the
    engine family has no adapter, its adapter does not define ``enrich`` (vLLM, hosted
    OpenAI-compatible) or the probe fails.

    ``probe`` shares one discovery cycle's native-GET cache (#227): on LM Studio enrichment and the
    load-state read want the same ``/api/v0/models`` body, so one fetch answers both."""
    adapter = adapter_for(engine_type)
    if adapter is None or not enriches(adapter):
        return {}
    result = await adapter.enrich(probe if probe is not None else ProbeCache(client), model_ids)
    return result or {}
