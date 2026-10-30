"""Engine fingerprinting (#87, #139, #192 Seam A) — identify which inference engine a server endpoint runs.

Discovery already fetches the OpenAI-compatible ``/v1/models``. That alone is a weak signal:
vLLM, Ollama, llama.cpp, LM Studio and hosted OpenAI-compatible servers all answer it. Each
family also exposes distinctive native endpoints, so a handful of cheap probes pins the engine
down. The result is cached on ``Server.engine_type`` and only re-probed while it is still
unknown, so a steady server is not re-fingerprinted every health cycle.

Since #192 the probe chain is a priority-ordered loop over the adapter registry
(``proxy/engines/`` — Seam A of docs/extensibility.md §6): each family's native probe lives
in its own adapter module, the old chain's order is reproduced through adapter priorities,
and a per-cycle ``ProbeCache`` shares native GETs across adapters (the combined ``/health``
Strata/oMLX probe behaves exactly as before, with no extra HTTP calls). The engine family
then tells discovery which engine-specific endpoints to read context length and capabilities
from (#84, #85) — that dispatch walks the same registry (engine_enrich.enrich_models).

The same probe chain first answers a different question (#139): is this endpoint *another LLM
Router*? Discovery refuses that nesting unless the server explicitly allows it — so a mistaken
engine_url pointing at a router never becomes nested queues and doubled timeouts.
"""
from __future__ import annotations

import httpx

from ..models import EngineType
from .engines import ProbeCache, detection_adapters, fallback_adapters


async def detect_llm_router(
    probe: ProbeCache, model_entries: list
) -> tuple[list[str], str | None]:
    """#139: is the endpoint behind ``probe`` actually another LLM Router instance?

    Misconfiguration path: an operator points a server's ``engine_url`` at another router.
    Discovery happily answers ``/v1/models`` and the router ends up routing to another
    router — nested queues and timeouts, doubled health checks, and ``server/model`` ids
    inside model ids. The ticket's detection candidates, judged as a composite:

    - ``openapi_admin_paths`` — the FastAPI schema advertises ``/admin/api/v1/*`` routes.
      No inference engine uses that namespace; this signal is conclusive on its own.
    - ``admin_api_gate`` — ``GET /admin/api/v1/me`` answers 401/403 with the router's JSON
      error envelope (the router's unauthenticated admin gate). Covers deployments that
      hide ``/openapi.json``; strong, but catch-all auth middleware can 401 any engine's
      unknown paths, so alone it only corroborates.
    - ``router_health_pair`` — ``/healthz`` → ``{"status": "ok"}`` **and** ``/readyz`` →
      ``{"status": "ready"}`` (or 503 ``{"status": "draining"}``): the router's own liveness
      pair, spelled exactly as its endpoints spell it. Many engines have *a* health route;
      few have this exact pair, so alone it only corroborates.
    - ``namespaced_model_ids`` — every advertised model id looks like ``prefix/rest``. The
      router namespaces everything it lists; hosted engines legitimately advertise HF-style
      ids (``microsoft/phi-3``), so alone this only corroborates.

    The MCP/tunnel surfaces named in the ticket are deliberately **not** probed: MCP lives
    in a separate package (not a route on the router), and a WebSocket probe adds nothing
    once the admin-API namespace already answers.

    Returns ``(matched_signal_names, version_or_None)``; an empty signal list means "not a
    router". A verdict needs the conclusive signal or at least two corroborating ones.
    """
    signals: list[str] = []
    version: str | None = None

    # Signal 1 (conclusive): FastAPI serves /openapi.json by default, and the router's
    # schema namespaces its admin API under /admin/api/v1 — that path set is the router's
    # fingerprint. info.version doubles as the detected engine version.
    openapi = await probe.json("/openapi.json")
    if isinstance(openapi, dict):
        info = openapi.get("info")
        if isinstance(info, dict) and info.get("version") is not None:
            version = str(info["version"])
        paths = openapi.get("paths")
        if isinstance(paths, dict) and any(str(p).startswith("/admin/api/v1") for p in paths):
            signals.append("openapi_admin_paths")

    # Signal 2: the admin gate itself, for deployments that hide the schema. The probe
    # deliberately expects a 401/403 envelope, not a 200: the fingerprinting client has no
    # admin credential, and answering the gate unauthenticated would itself be a finding.
    if "openapi_admin_paths" not in signals:
        resp = await probe.response("/admin/api/v1/me")
        if resp is not None and resp.status_code in (401, 403):
            try:
                body = resp.json()
            except Exception:
                body = None
            if isinstance(body, dict) and "detail" in body:
                signals.append("admin_api_gate")

    # Signal 3: the router's liveness pair, exactly as main.py spells it.
    healthz = await probe.json("/healthz")
    if isinstance(healthz, dict) and healthz.get("status") == "ok":
        resp = await probe.response("/readyz")
        body = None
        if resp is not None and resp.status_code in (200, 503):
            try:
                body = resp.json()
            except Exception:
                body = None
        if isinstance(body, dict) and body.get("status") in ("ready", "draining"):
            signals.append("router_health_pair")

    # Signal 4: the router never advertises a bare model id.
    ids = [str(e["id"]) for e in model_entries if isinstance(e, dict) and e.get("id")]
    if ids and all("/" in model_id for model_id in ids):
        signals.append("namespaced_model_ids")

    conclusive = "openapi_admin_paths" in signals
    if not conclusive and len(signals) < 2:
        return [], None
    return signals, version


async def fingerprint_engine(
    client: httpx.AsyncClient, model_entries: list, probe: ProbeCache | None = None
) -> tuple[str, str | None, list[str]]:
    """Return ``(engine_type_value, version_or_None, router_signals)``.

    ``probe`` lets a caller share one cycle's native GET cache with the other probe steps
    (#227): discovery reads LM Studio's ``/api/v0/models`` for detection, enrichment and the
    load-state read, and one fetch answers all three. Without it each step opens its own.

    The #139 router check runs FIRST: a router upstream would otherwise fall through every
    engine probe to the ``openai`` floor (it answers ``/v1/models`` and nothing native), and
    its ``owned_by`` hint — the *inner server names* hosting the nested models — could even
    collide with a real engine family. ``router_signals`` is non-empty exactly when the value
    is ``llm_router``; discovery uses the signal names to explain the finding in the log.

    Engine-family detection (#87) is the Seam A registry loop: adapters in priority order
    (most distinctive native probe first), then the ``/v1/models`` ``owned_by`` hints in the
    old chain's order, then the floor ``openai`` (the endpoint answered ``/v1/models``).
    Never raises: an unreachable probe simply yields the next candidate.
    """
    probe = probe if probe is not None else ProbeCache(client)
    router_signals, router_version = await detect_llm_router(probe, model_entries)
    if router_signals:
        return EngineType.llm_router.value, router_version, router_signals

    for adapter in detection_adapters():
        match = await adapter.detect(probe, model_entries)
        if match is not None:
            return adapter.engine.value, match.version, []

    # OpenAI-compatible hint from /v1/models owned_by, in the old chain's order
    # (vllm, ollama, llama.cpp, omlx) — carried by the adapters' fallback_priority.
    owned = {e.get("owned_by") for e in model_entries if isinstance(e, dict) and e.get("owned_by")}
    for adapter in fallback_adapters():
        match = await adapter.fallback(probe, owned)
        if match is not None:
            return adapter.engine.value, match.version, []

    # The endpoint answered /v1/models, so it is at least OpenAI-compatible.
    return EngineType.openai.value, None, []
