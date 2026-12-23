"""Strata (llama.cpp serving stack) — #87 detection via ``/health`` ``service: "strata"`` with
version from ``/metrics`` ``engine.version`` (fallback ``/props`` ``build_info`` "Strata <version>"),
plus a metrics-only fallback claim for deployments whose ``/health`` is unreachable; #84/#85
enrichment via ``/models`` ``meta.n_ctx`` / ``architecture.input_modalities`` backfilled by the
``/health`` engine context; #501 enrichment via ``/props``, the body detection's version fallback
already reads — its ``chat_template_caps`` Strata derives from its own template probe
(``serve/server.py:7374`` at 0.1.65) and which carries no reasoning-effort levels there."""
from __future__ import annotations

from ...models import EngineType
from .base import (
    EngineAdapter,
    KnownBand,
    Match,
    ProbeCache,
    RouteClaim,
    RouteKnowledge,
    normalize_capabilities,
    read_template_caps,
    register,
)

# Measured on `box-anon` on 2026-11-03, at Strata 0.1.45. Only two of the nine answers are
# shipped, and that restraint is the point: the battery ran **without an engine key**, so the seven
# negatives are that one machine's agreeing `404` pair rather than a claim this router is willing to
# make about every Strata 0.1.45 deployment. #319 (answered 2026-11-04) lets dispatch act on an unkeyed
# refusal *from the origin that gave it*, and #330 (answered the same day) gives a shipped claim the same
# routing authority — which is precisely why the content question is still open rather than settled by
# that answer: shipping the seven now moves traffic, and whether one unkeyed deployment's `404` pair
# describes the family is the maintainer's call, logged as #359. So the two *positive* answers — each from
# the route's own validation sentence rather than from an absence — are what this band carries, and the
# seven 404s stay the battery's to make. `apoc` runs Strata 0.1.51 and matches nothing here, so it keeps
# its full battery rather than inheriting a claim about a build nobody asked.
STRATA_0_1_45 = KnownBand(
    since="0.1.45",
    until="0.1.45",
    evidence=("battery on box-anon, Strata 0.1.45, 2026-11-03",),
    routes={
        "completions": None,
        "responses": RouteClaim(True, "post 400 naming input"),
        "embeddings": None,
        "images": None,
        "audio_speech": None,
        "audio_transcriptions": None,
        "audio_translations": None,
        "moderations": None,
        "count_tokens": RouteClaim(True, "post 400 naming messages"),
        # #913's two doors carry no claim: this battery ran before either was dialled, so nothing
        # was measured about them on this machine. #329's completeness rule keeps the row present
        # rather than dropping it, which is what makes the card say "not asked" for a surface the
        # shipped table is silent on instead of inferring one.
        "systemone": None,
        "decisions": None,
    },
)


@register
class StrataAdapter(EngineAdapter):
    engine = EngineType.strata
    priority = 30  # the combined /health probe must claim Strata BEFORE the llama.cpp and vLLM
    # probes a Strata endpoint would otherwise partly satisfy (its /metrics carries strata:*
    # series; its /props has no top-level general/model/n_ctx).
    route_knowledge = RouteKnowledge(bands=(STRATA_0_1_45,))
    # Strata's first token is not a prefill clock (#620's ruling 23071, question 2). Measured on the
    # live fleet in the 7 days to 2026-12-09, on the streamed rows the engine itself said it had
    # computed in full (`cached_tokens = 0`): `box-anon` 97 rows, median prompt 100,201 tokens,
    # median first token 3,399 ms, correlation between prompt size and that time **-0.165**;
    # `box-anon` 32 rows, correlation 0.101; `box-anon` 25 rows, 0.291. The prompt
    # bands on `box-anon` invert outright — 7,765 ms of first token on prompts under 2,000
    # tokens against 681 ms on prompts over 128,000, which no machine can prefill. Queue wait is not the
    # explanation: `queue_wait_ms` and `warm_gate_ms` are separate columns and the attempt clock starts
    # after both. Non-Strata hosts in the same window behave like the measurement their name claims
    # (`box-anon` correlation 0.922), which is what makes this a family fact rather than a router bug. So a Strata
    # machine reports `prefill_tps` as unavailable rather than as, say, 51,472 tok/s.
    stamps_first_token_before_prefill = True

    async def detect(self, probe: ProbeCache, model_entries: list) -> Match | None:
        data = await probe.json("/health")
        if isinstance(data, dict) and str(data.get("service", "")).strip().lower() == "strata":
            version = None
            metrics = await probe.json("/metrics")
            if isinstance(metrics, dict) and isinstance(metrics.get("engine"), dict):
                v = metrics["engine"].get("version")
                if v is not None:
                    version = str(v)
            if version is None:
                props = await probe.json("/props")
                if isinstance(props, dict) and isinstance(props.get("build_info"), str):
                    parts = props["build_info"].strip().split()
                    if parts and parts[0].lower() == "strata" and len(parts) > 1:
                        version = parts[-1]
            return Match(version)
        return None

    async def enrich(self, probe: ProbeCache, model_ids: list[str]) -> dict[str, dict] | None:
        """Strata nests each model's context in ``meta.n_ctx`` and its input types in
        ``architecture.input_modalities`` (image -> vision). The engine context from ``/health`` fills
        any advertised model Strata lists but has not loaded (its ``meta`` is then absent)."""
        data = await probe.json("/models") or await probe.json("/v1/models")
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
            health = await probe.json("/health")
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
        # #501: the chat template's own capabilities, from ``/props`` — one GET per cycle at most, since
        # the per-cycle probe cache shares it with detection's version fallback. Strata serves the object
        # for the model it has loaded and 404s for one it has not, and it swaps families freely: a box's
        # level table changes with the model resident in it. So these belong to one model id, never to the
        # server, and are scoped by the props' own alias.
        for mid, caps in (await read_template_caps(probe, model_ids)).items():
            out.setdefault(mid, {"context_length": None, "capabilities": {}})["template_caps"] = caps
        return out


@register
class StrataMetricsClaim(EngineAdapter):
    """Strata deployments whose ``/health`` is unreachable still expose their distinctive
    Prometheus namespace (``strata:*``). This secondary claim carries it into the registry at
    priority 55 — after llama.cpp's ``/props`` probe and before vLLM's ``/metrics`` claim — so
    the old chain's probe order and its "``strata:*`` beats ``vllm:*``" rule are reproduced
    exactly. It carries no native reads of its own: enrichment and load state belong to
    ``StrataAdapter`` (the lower priority wins ``adapter_for``)."""

    engine = EngineType.strata
    priority = 55

    async def detect(self, probe: ProbeCache, model_entries: list) -> Match | None:
        # Match the series prefix, not the bare word, so a vLLM server that merely mentions
        # "strata" in a model label is not misread.
        text = await probe.text("/metrics")
        if text is not None and "strata:" in text:
            return Match()
        return None
