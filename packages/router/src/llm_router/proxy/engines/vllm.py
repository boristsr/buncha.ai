"""vLLM (#87 detection: Prometheus ``/metrics`` with ``vllm:*`` series; #139 hint:
``owned_by="vllm"``). The metrics claim runs at priority 60 — last among native probes — so a
deployment carrying the ``strata:*`` namespace is claimed by ``StrataMetricsClaim`` first even
when its metrics text also echoes vllm help lines. vLLM adds nothing beyond the OpenAI list,
so the adapter carries no ``enrich`` / ``load_state``.

vLLM ships no route-knowledge band (#329) for two reasons: its detection reads only the presence of
``vllm:*`` series, so the fingerprint carries **no version** to scope a band to, and no vLLM on this
machine has ever been battery-probed — a claim with neither a version nor a measurement is the shape
#330 refuses to let cost a machine its traffic."""
from __future__ import annotations

from ...models import EngineType
from .base import EngineAdapter, Match, ProbeCache, RouteKnowledge, register


@register
class VllmAdapter(EngineAdapter):
    engine = EngineType.vllm
    priority = 60
    owned_by = ("vllm",)  # vLLM sets owned_by="vllm" on its /v1/models entries
    fallback_priority = 10  # head of the old hint chain: vllm, ollama, llama.cpp, omlx
    route_knowledge = RouteKnowledge(reason=(
        "detection reads the presence of `vllm:*` series and no version, and no vLLM here has been "
        "battery-probed, so there is nothing to write a band from"
    ))

    async def detect(self, probe: ProbeCache, model_entries: list) -> Match | None:
        # vLLM: Prometheus /metrics exposing vllm:* series.
        text = await probe.text("/metrics")
        if text is not None and "vllm" in text:
            return Match()
        return None
