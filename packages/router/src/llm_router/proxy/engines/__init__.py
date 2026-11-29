"""Engine-adapter registry (#192, Seam A of docs/extensibility.md §6).

Contract and registry queries live in ``base``; each engine family is one module in this
package and self-registers on import. Importing this package pulls in every bundled family,
so ``import llm_router.proxy.engines`` (through any of the chain modules) is what populates
the registry. Adding a family means adding a module here and listing it below — the core
loops in engine_fingerprint / engine_enrich / engine_state are never edited.
"""
from __future__ import annotations

# Bundled families — importing each module registers its adapter. Keep this list current
# when a family is added (Seam A's contributor story, docs/extensibility.md §6).
from . import kokoro, llamacpp, lmstudio, ollama, omlx, parakeet, strata, vllm  # noqa: F401
from .base import (
    CAP_KEYS,
    LOADED,
    LOADING,
    NOT_LOADED,
    EngineAdapter,
    InferredModels,
    KnownBand,
    Match,
    ProbeCache,
    RouteClaim,
    RouteKnowledge,
    adapter_for,
    detection_adapters,
    enrichable_engines,
    enriches,
    fallback_adapters,
    family_knowledge,
    infers_last_served_residency,
    infers_residency_for,
    knowledgeable_engines,
    model_supplying_engines,
    normalize_capabilities,
    openapi_version,
    publishes_state,
    register,
    residency_inferring_engines,
    routes_known_at,
    state_adapter_for,
    state_engines,
    states_knowledge,
    supplies_models,
    unregister,
    version_parts,
)

__all__ = [
    "CAP_KEYS",
    "LOADED",
    "LOADING",
    "NOT_LOADED",
    "EngineAdapter",
    "InferredModels",
    "KnownBand",
    "Match",
    "ProbeCache",
    "RouteClaim",
    "RouteKnowledge",
    "adapter_for",
    "detection_adapters",
    "enrichable_engines",
    "enriches",
    "fallback_adapters",
    "family_knowledge",
    "infers_last_served_residency",
    "infers_residency_for",
    "knowledgeable_engines",
    "model_supplying_engines",
    "normalize_capabilities",
    "openapi_version",
    "publishes_state",
    "register",
    "residency_inferring_engines",
    "routes_known_at",
    "state_adapter_for",
    "state_engines",
    "states_knowledge",
    "supplies_models",
    "unregister",
    "version_parts",
]
