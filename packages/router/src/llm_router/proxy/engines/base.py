"""Engine-adapter registry — Seam A of docs/extensibility.md §6 (#192).

One file per engine family in this package. Each family self-registers an adapter carrying
the engine-specific knowledge that used to be hand-ordered ``if`` chains inside
``engine_fingerprint`` / ``engine_enrich`` / ``engine_state``:

* ``detect``     — the family's native probe(s) (#87 fingerprinting) yielding a ``Match``.
* ``enrich``     — the native read for context length + capabilities (#84, #85); optional.
* ``load_state`` — the native load-state publish (#103 Tier 1); optional.
* ``owned_by``   — the ``/v1/models`` hint the family answers in, plus its position in the
  hint phase.

``fingerprint_engine``, ``enrich_models`` and ``load_state_map`` iterate the registry instead
of branching on engine names, so adding an engine family is one new module and the core
loops are never edited. Which families enrich or publish state is *derived* from which
adapters define those hooks — no hand-maintained sets (the §4.2 friction this seam removes).

Adapters are stateless and one instance per class is created at registration. The
per-cycle ``ProbeCache`` dedupes native GETs across adapters: it reproduces today's
combined ``/health`` probe (Strata / oMLX read the same response) with no extra HTTP calls,
and the previous probe chain is reproduced exactly through ``priority`` ordering.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import ClassVar

import httpx

from ...models import EngineType

# Normalized capability vocabulary surfaced to agents (#85, #64). Lives here so adapters and
# their callers share one definition; engine_enrich re-exports it for existing callers.
# `structured_output` has no producing adapter yet: no bundled engine reports it on an endpoint we
# read, so an absent key means "unknown" (#64's eligibility policy ranks such a candidate last
# rather than excluding it) and the fact comes from the overlay's declared tags. The fold below
# exists so an engine that *does* spell it lands on this key instead of being dropped.
CAP_KEYS = ("tools", "vision", "audio", "embedding", "reasoning", "structured_output")

# Normalized engine load state (#103 Tier 1). Lives here so adapters and warmth's proxy
# (engine_state) share one definition; engine_state re-exports it for existing callers.
LOADED = "loaded"
LOADING = "loading"
NOT_LOADED = "not-loaded"


@dataclass(frozen=True)
class Match:
    """An adapter's claim on the endpoint, carrying the engine version when the probe had one."""

    version: str | None = None


class ProbeCache:
    """Lazy per-detection-cycle probe cache shared by every adapter.

    Each native GET (and OPTIONS) path is fetched at most once per fingerprint cycle — which
    is what the hand-written chain effectively did for the combined ``/health`` probe (Strata
    and oMLX read the same body) and now guarantees for every shared path (e.g. the router
    gate's and oMLX's ``/openapi.json`` reads). POSTs are never cached: the Ollama
    ``/api/show`` fan-out posts a distinct body per model.
    """

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client
        self._responses: dict[str, httpx.Response | None] = {}
        self._options: dict[str, int | None] = {}

    async def response(self, path: str) -> httpx.Response | None:
        """GET once per cycle, returning the raw response at any status (the #139 gate
        probes read 401/403/503 envelopes); None when the engine is unreachable."""
        if path not in self._responses:
            try:
                self._responses[path] = await self._client.get(path)
            except Exception:  # transport offline / engine unreachable / tunnel closed
                self._responses[path] = None
        return self._responses[path]

    async def json(self, path: str):
        """GET a path and parse JSON; None if it is not 200 or not JSON (a web UI returning
        HTML for an unknown path must not be mistaken for a native endpoint)."""
        resp = await self.response(path)
        if resp is None or resp.status_code != 200:
            return None
        if "json" not in resp.headers.get("content-type", ""):
            return None
        try:
            return resp.json()
        except Exception:
            return None

    async def text(self, path: str) -> str | None:
        """GET a path and return its body as text on HTTP 200; None otherwise (the
        Prometheus ``/metrics`` scan reads raw text, whatever the content type says)."""
        resp = await self.response(path)
        if resp is None or resp.status_code != 200:
            return None
        try:
            return resp.text
        except Exception:
            return None

    async def post_json(self, path: str, body: dict):
        """POST a JSON body and parse the JSON response; None on any error or non-JSON."""
        status, parsed = await self.post_json_status(path, body)
        return parsed if status == 200 else None

    async def post_json_status(self, path: str, body: dict) -> tuple[int | None, object]:
        """POST a JSON body and report ``(status_code, parsed JSON body or None)``; the status
        code carries the verdict while the body is parsed only when it is JSON at all. Never
        cached — POST bodies differ per call (the Ollama /api/show fan-out, one-shot protocol
        probes). status None means the transport failed."""
        try:
            resp = await self._client.post(path, json=body)
        except Exception:  # transport offline / engine unreachable / tunnel closed
            return None, None
        parsed: object = None
        if "json" in resp.headers.get("content-type", ""):
            try:
                parsed = resp.json()
            except Exception:
                parsed = None
        return resp.status_code, parsed

    async def options(self, path: str) -> int | None:
        """OPTIONS a path at most once per cycle and return its status code; None when the
        engine is unreachable. The status *is* the answer: 405 means the path is routed for
        another method, 404 that nothing listens at it (#192 protocol probes)."""
        if path not in self._options:
            try:
                self._options[path] = (await self._client.options(path)).status_code
            except Exception:  # transport offline / engine unreachable / tunnel closed
                self._options[path] = None
        return self._options[path]

    async def post_raw(self, path: str, body: dict) -> tuple[int | None, str]:
        """POST a JSON body and report ``(status_code, raw text)``; status None when the transport
        failed. Raw text rather than parsed JSON: a probe that reads a *sentence* out of a reply must
        not depend on the engine answering JSON at all (#197's feature battery claims a route on the
        field name its schema demands, and not every engine wraps that in JSON). Never cached — every
        probe body is one-shot.
        """
        try:
            resp = await self._client.post(path, json=body)
        except Exception:  # transport offline / engine unreachable / tunnel closed
            return None, ""
        return resp.status_code, resp.text


class EngineAdapter:
    """Engine-family knowledge: detection, and the optional native reads.

    ``priority`` places the adapter in the detection chain. The bundled priorities reproduce
    the old hand-written probe order exactly (Ollama ``/api/version`` first, then LM Studio
    ``/api/v0/models``, then the combined ``/health`` Strata/oMLX claims, then llama.cpp
    ``/props``, then the ``/metrics`` text claims with Strata's ``strata:*`` namespace
    before vLLM's).

    ``owned_by`` + ``fallback_priority`` cover the ``/v1/models`` hint phase, which runs
    only after every native probe chain has been tried — the old chain's tail order was
    vllm, ollama, llama.cpp, omlx, so the fallback priorities reproduce that.
    """

    engine: ClassVar[EngineType]
    priority: ClassVar[int]
    fallback_priority: ClassVar[int] = 0
    owned_by: ClassVar[tuple[str, ...]] = ()
    # True when enrichment fans out one request per model, so discovery bounds the fan-out
    # to the models it has not cached yet instead of the full advertised set (Ollama /api/show).
    enrich_fanout: ClassVar[bool] = False

    async def detect(self, probe: ProbeCache, model_entries: list) -> Match | None:
        """Claim the endpoint with this family's native probes; None defers to the next adapter."""
        return None

    async def fallback(self, probe: ProbeCache, owned: set) -> Match | None:
        """Claim from the ``/v1/models`` ``owned_by`` hints, after every native probe phase."""
        if any(hint in owned for hint in self.owned_by):
            return Match()
        return None

    async def enrich(self, probe: ProbeCache, model_ids: list[str]) -> dict[str, dict] | None:
        """Native read yielding ``{model_id: {context_length, capabilities[, state]}}``;
        None when the family publishes nothing beyond the OpenAI list."""
        return None

    async def load_state(
        self, probe: ProbeCache, advertised: Callable[[], Awaitable[list[str]]]
    ) -> dict[str, str] | None:
        """Native ``{model_id: loaded|loading|not-loaded}`` for admission decisions (#103).

        ``advertised`` reads the DB's advertised model set lazily: adapters whose native
        endpoint covers everything themselves (LM Studio) never pay for the query; adapters
        that diff against the advertised set (Ollama) await it.
        """
        return None


_REGISTRY: list[EngineAdapter] = []


def register(cls: type[EngineAdapter]) -> type[EngineAdapter]:
    """Class decorator: instantiate the adapter once and append it to the registry."""
    _REGISTRY.append(cls())
    return cls


def unregister(adapter: EngineAdapter) -> None:
    """Remove an adapter from the registry.

    Bundled families live in their modules and are never unregistered in production; this
    exists so tests can register a synthetic family to prove the chains are registry-driven
    and take it back out afterwards.
    """
    _REGISTRY.remove(adapter)


def detection_adapters() -> list[EngineAdapter]:
    """Adapters in detection order (most distinctive native probe first)."""
    return sorted(_REGISTRY, key=lambda a: a.priority)


def fallback_adapters() -> list[EngineAdapter]:
    """Adapters with an ``owned_by`` hint, in hint-phase order."""
    return sorted((a for a in _REGISTRY if a.owned_by), key=lambda a: (a.fallback_priority, a.priority))


def adapter_for(engine_value: str | None) -> EngineAdapter | None:
    """The adapter owning a stored ``Server.engine_type`` value. When a family registers a
    secondary claim (Strata's metrics-only fallback), the primary adapter wins: it has the
    lower priority, and it is the instance carrying ``enrich`` / ``load_state``."""
    if not engine_value:
        return None
    for adapter in detection_adapters():
        if adapter.engine.value == engine_value:
            return adapter
    return None


def _overrides(adapter: EngineAdapter, hook: str) -> bool:
    return getattr(type(adapter), hook) is not getattr(EngineAdapter, hook)


def enriches(adapter: EngineAdapter) -> bool:
    """True when the adapter defines ``enrich`` — the fact ``_ENRICH_ENGINES`` used to hand-maintain."""
    return _overrides(adapter, "enrich")


def publishes_state(adapter: EngineAdapter) -> bool:
    """True when the adapter defines ``load_state`` (the fact ``_ENGINES_WITH_STATE`` hand-maintained)."""
    return _overrides(adapter, "load_state")


def state_adapter_for(engine_value: str | None) -> EngineAdapter | None:
    """The adapter for a stored engine value, only when it publishes load state."""
    adapter = adapter_for(engine_value)
    return adapter if adapter is not None and publishes_state(adapter) else None


def enrichable_engines() -> set[str]:
    """Engine values whose adapter defines ``enrich`` — derived, never a hand-maintained set."""
    return {a.engine.value for a in _REGISTRY if enriches(a)}


def state_engines() -> set[str]:
    """Engine values whose adapter defines ``load_state``."""
    return {a.engine.value for a in _REGISTRY if publishes_state(a)}


async def openapi_version(probe: ProbeCache) -> str | None:
    """Some OpenAI-compatible servers (oMLX) publish their engine version only in the FastAPI
    schema they serve: ``/openapi.json`` → ``info.version``. Returns None when absent."""
    openapi = await probe.json("/openapi.json")
    if isinstance(openapi, dict):
        info = openapi.get("info")
        if isinstance(info, dict) and info.get("version") is not None:
            return str(info["version"])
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
    # Structured output is what a `response_format`/`json_schema` request needs (#64). Nothing the
    # router reads reports it today, so this flag normally comes from the operator's declared
    # overlay; the spellings below are the ones engines in this space use when they do publish it.
    if name in (
        "structured_output", "structured_outputs", "structured-output",
        "supports_structured_output", "json_schema", "json_schema_output", "json_mode", "grammar",
    ):
        return "structured_output"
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
