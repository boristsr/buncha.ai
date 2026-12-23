"""Advertised model ids for a detected engine that refuses ``GET /v1/models`` (#523).

Model rows have one writer: the body of that one response. An engine that answers 404 at the route has
nothing to route, so it stays ``model_count: 0`` behind a healthy tunnel forever — which is what the live
`box-c-stt` server did, and why the maintainer ruled (#523, 2026-11-29) that a **detected family** may
supply the ids from the endpoint its engine *does* answer. This module is the one place that asks, and it
asks through the adapter registry (Seam A), so no core loop names an engine.

Three boundaries keep the mechanism the size of the decision:

* **Only a family that states the hook.** `model_supplying_engines()` is the whole set, and the registry
  test asserts it. The `openai` floor has no adapter, so an ordinary OpenAI-compatible endpoint that
  refuses its model list is still refused as an ordinary broken engine.
* **Only when the route itself refused.** A 401 or 403 is a credential problem, not an absent route, and
  inventing a catalog over it would hide the misconfiguration the way #139's nested-router refusal
  exists to uncover. Discovery decides that, and passes ids in only for the shape it judged absent.
* **The engine's own answer always wins.** This never runs on a cycle where the engine listed models,
  and a later cycle where it does tombstones anything it no longer lists (#88).

An inferred id is written with `ServerModel.source = inferred`, so the row itself carries which of the
two happened, the cycle that wrote it logs `discovery_models_inferred` with the evidence sentence the
family supplied, and `GET /servers/{id}/models` reports `source` on every row so an operator can tell an
inferred id from an engine's own. Showing that on the server card and the Model Browser is still open
(#523) — the data is on the row and in the REST response; the badge is the half a UI ticket owns.
"""
from __future__ import annotations

import httpx

from ..logging_config import get_logger
from .engines import InferredModels, ProbeCache, adapter_for, supplies_models

# A model row is a claim about someone's engine, and a native endpoint that answers with a body full of
# junk would otherwise become a catalog of junk. Truncating is the honest failure: the rows the engine
# really named stay, and the log says how many were dropped.
MAX_INFERRED_MODELS = 64


async def infer_advertised_models(
    client: httpx.AsyncClient,
    engine_type: str | None,
    probe: ProbeCache | None = None,
) -> InferredModels | None:
    """What the family behind ``engine_type`` can name without ``GET /v1/models``, or None.

    None means the same thing every way it arrives: this router knows nothing about this engine that it
    may write as a model, so the cycle that could not read a model list refuses the server exactly as it
    did before this hook existed. A read that raises is swallowed the way `engine_state` swallows one —
    the engine stays opaque this cycle rather than turning a health check into an error.
    """
    adapter = adapter_for(engine_type)
    if adapter is None or not supplies_models(adapter):
        return None
    try:
        found = await adapter.infer_models(probe if probe is not None else ProbeCache(client))
    except Exception as exc:  # transport offline / engine unresponsive / native body malformed
        get_logger("engine_models").debug(
            "model_inference_read_failed", engine=engine_type, error=str(exc)
        )
        return None
    if found is None:
        return None
    named: list[str] = []
    for raw in found.models:
        model_id = str(raw).strip()
        if model_id and model_id not in named:
            named.append(model_id)
    if not named:
        return None
    if len(named) > MAX_INFERRED_MODELS:
        get_logger("engine_models").warning(
            "model_inference_truncated", engine=engine_type, named=len(named),
            kept=MAX_INFERRED_MODELS,
        )
        named = named[:MAX_INFERRED_MODELS]
    return InferredModels(models=tuple(named), evidence=found.evidence)
