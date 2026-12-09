"""llama.cpp server (#87 detection: ``/props`` general/model config; #84/#85 enrichment:
``n_ctx`` plus server-level ``embedding`` and a per-model ``mmproj`` (vision); #139 hint:
``owned_by="llama.cpp"``/``"llamacpp"``; #501 enrichment: the ``chat_template_caps`` object on the
same ``/props``, whose level half exists only on a build since 2026-10-27).

llama.cpp ships no route-knowledge band (#329), and this is the clearest case for scope 5: its
``/v1/embeddings`` route exists only when the server was **started** with ``--embedding``, so the one
route-level fact its native read carries is a fact about a deployment and never about the family. A
band keyed on a llama.cpp version would answer embeddings for a server that cannot serve it."""
from __future__ import annotations

from ...models import EngineType
from .base import EngineAdapter, Match, ProbeCache, RouteKnowledge, read_template_caps, register


@register
class LlamaCppAdapter(EngineAdapter):
    engine = EngineType.llama_cpp
    priority = 50  # /props runs after the combined /health claims so Strata's /props cannot be claimed here
    owned_by = ("llama.cpp", "llamacpp")
    fallback_priority = 30
    route_knowledge = RouteKnowledge(reason=(
        "its /v1/embeddings route is a launch flag read from /props, which is a fact about how one "
        "server was started and never about the family (#329's scope 5)"
    ))

    async def detect(self, probe: ProbeCache, model_entries: list) -> Match | None:
        # llama.cpp server: /props exposes general/model config (n_ctx, mmproj).
        data = await probe.json("/props")
        if isinstance(data, dict) and ("general" in data or "model" in data or "n_ctx" in data):
            general = data.get("general")
            version = general.get("version") if isinstance(general, dict) else data.get("version")
            return Match(str(version) if version is not None else None)
        return None

    async def enrich(self, probe: ProbeCache, model_ids: list[str]) -> dict[str, dict] | None:
        props = await probe.json("/props")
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

        # #501: the same body answers what the loaded model's chat template accepts. It is kept beside
        # the launch-flag capabilities rather than folded into them — `general.embedding` says what this
        # server was started with, `supports_tools` says what the template can render, and #64's rule is
        # that the router acts on what it was told, not on a cross-check it inferred.
        template_caps = await read_template_caps(probe, model_ids)

        # /props describes the currently loaded model. Applying its context to every advertised model
        # is only sound for a single-model llama-server; for multi-model hosts leave per-model context
        # unknown rather than guess.
        single = len(model_ids) == 1
        out: dict[str, dict] = {}
        for mid in model_ids:
            entry = {
                "context_length": ctx if single else None,
                "capabilities": dict(caps),
            }
            if mid in template_caps:
                entry["template_caps"] = template_caps[mid]
            out[mid] = entry
        return out
