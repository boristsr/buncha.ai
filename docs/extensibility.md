# Extensibility audit — engines, detection, capability discovery, and Anthropic

> **Status: assessment + proposal only.** This document records a clear picture of how modular the
> router's engine handling is today and how hard specific extensions would be. It proposes a refactor
> (a pluggable engine-adapter registry, and a future wire-adapter seam). **No engine code is changed by
> this document.** The proposed refactor awaits separate maintainer approval (tracked in issue **#90**).

Written against the code on `devnext` after #84 / #85 / #87 / #89 (engine fingerprinting, capability
enrichment, engine surfacing, Strata / LM Studio / oMLX discovery). Related: **#57** (hosted cloud
providers — OpenAI/Anthropic/Vertex/Bedrock — as upstream servers), which this analysis informs.

---

## 1. Answers at a glance

| Question | Answer |
|---|---|
| Are engines modular today? | **Yes for engines that speak the OpenAI wire format** — a clean, if implicit, seam exists. **No for engines that speak a different protocol** — the proxy is OpenAI end-to-end with no translation layer. |
| How hard to add a new **OpenAI-compatible** engine family? | **Small.** Add an `EngineType` member, a detection branch, an optional enrich branch, and one entry in `_ENRICH_ENGINES`. No proxy change, no DB migration. The friction is that these four edits live as `if/elif` chains in two modules rather than a single registration point. |
| How well would someone add **Anthropic as a server** (the router calls an Anthropic Messages-API endpoint as an upstream)? | **A lot of work.** The router forwards the client's OpenAI body *verbatim* to the engine's OpenAI path (`proxy/router.py:_handle` → `client.post(path, content=openai_body)`) and passes the response through unchanged. An Anthropic upstream needs a request+response **translation layer** (OpenAI ⇄ Messages API, including SSE event-schema translation) that does not exist today. |
| How well would someone add **Anthropic as a client API** (clients call the router using Anthropic `/v1/messages`)? | **Moderate.** Routing, eligibility, priority queueing, failover, and key auth are reusable, but the router exposes an OpenAI-only surface (`_ENDPOINTS`). A new front-door (routes + Anthropic request parse + Anthropic response serialization) is needed. |
| Is the architecture *ready* for this, or a *lot* of work? | Engines that speak OpenAI: ready, small. Any non-OpenAI protocol (Anthropic, Gemini, future hosted providers): currently a lot of work, because protocol coupling is baked into the hot path. §6 proposes the two seams that would make it a small change. |

---

## 2. The engine-handling map (what touches what)

```
Server.engine_type (plain str column)  ── set once by discovery, cached
        │
        ├─ proxy/engine_fingerprint.py  ── probes native endpoints → (engine_type, version)
        ├─ proxy/engine_enrich.py       ── per-family native read → context window + capability flags
        │        └─ normalize_capabilities / _map_cap  (shared capability vocabulary)
        ├─ proxy/discovery.py           ── _context_length (generic /v1/models scan), _ENRICH_ENGINES gate
        ├─ models.py:EngineType         ── the family enum (no migration needed to add a value)
        └─ proxy/router.py, proxy/transport.py   ── the request hot path (OpenAI-only, engine-agnostic
                                                    at the *transport* level, OpenAI-coupled at the *wire* level)
```

The two halves are cleanly separated:

- **Discovery half** (fingerprint + enrich + context scan) decides *what a server is* and *what its
  models can do*. It is where every engine-family-specific behaviour lives.
- **Proxy half** (`_handle`, `transport.build_client`, the queue/slot machinery) decides *how a request
  is routed and forwarded*. Today it is engine-agnostic **only because every engine it speaks to already
  looks like OpenAI**. It never branches on `engine_type` — it just `POST`s the same OpenAI path/body to
  whichever server the router chose.

That fact is the whole story for Anthropic: the discovery half can already learn *about* many engines;
the proxy half can only *talk to* OpenAI-shaped ones.

---

## 3. What is already modular (the good seams)

1. **`EngineType` is a plain string column.** `Server.engine_type: str | None` stores the enum *value*
   (`"llama.cpp"`, `"strata"`, …). Adding a family is one `EngineType` member; there is **no Alembic
   migration** and no schema change. (`models.py`)
2. **Detection is isolated to one function.** `fingerprint_engine(client, model_entries) -> (value,
   version, router_signals)` is self-contained, best-effort, and cached: `discovery` re-probes only while
   the cached value is `None`/`unknown` or on a forced refresh. A new family adds probes without touching
   routing. The chain begins with the #139 router gate: when the endpoint is another LLM Router the value
   is `llm_router` and `router_signals` names the signals that decided it — and discovery acts on that
   verdict (the server is refused unless `Server.allow_nested_router` explicitly allows the nesting).
3. **Enrichment is isolated and optional.** `enrich_models(client, engine_value, ids)` returns
   `{id: {context_length, capabilities}}`; a family that exposes nothing returns `{}` and discovery
   keeps whatever `/v1/models` already carried. Absent capability ≠ reported `False`.
4. **A shared capability vocabulary.** `normalize_capabilities` / `_map_cap` already fold every
   engine's idiosyncratic spelling (`tool_use`, `function_calling`, `input_modalities`, `mmproj`, …) into
   `CAP_KEYS = (tools, vision, audio, embedding, reasoning)`. New engines plug into the same map.
5. **A generic context fallback.** `_context_length` scans many spellings/nestings on the `/v1/models`
   entry itself, so a context window is captured even for a family with no dedicated enricher (this is
   how oMLX's `max_model_len` is captured without an oMLX enricher).
6. **Transport is engine-agnostic.** `build_client` just yields an `httpx.AsyncClient` at the server's
   base URL + optional engine key header. It knows nothing about engines.

**Net:** an outside contributor can already add an OpenAI-compatible engine with a handful of edits, and
the tests (`test_engine_fingerprint.py`, `test_discovery_enrichment.py`) are a strong safety net for
detection/enrichment changes.

---

## 4. Where it is *not* modular (the friction points)

1. **Detection is a chain, not a registry.** `fingerprint_engine` is one ordered sequence of `if`
   blocks (the #139 LLM-Router gate → Ollama → LM Studio → combined `/health` (Strata/oMLX) → llama.cpp
   → vLLM `owned_by` fallback → `openai` floor). The **order is load-bearing** (the router gate must
   answer first — a router upstream's namespaced ids and `owned_by` server names would otherwise be
   misread as engine hints; Strata's `/metrics` must be tested before vLLM's, the `/health` probe serves
   two families at once), so a contributor must insert into the middle of the chain and reason about
   ordering — not add an independent unit.
2. **Enrichment dispatch is a second chain.** `enrich_models` is `if engine == lmstudio / llama_cpp /
   ollama / strata`, and `discovery` keeps a **separate, hand-maintained** `_ENRICH_ENGINES` set that
   must stay in sync with `enrich_models`. Adding a family means editing **both**.
3. **No wire-adapter seam.** There is nothing that says "engine X's chat request looks like this and its
   response parses like that." `_handle` assumes the engine's OpenAI path + OpenAI JSON. This is the
   blocker for any non-OpenAI upstream.
4. **`EngineType` is closed.** Families are a fixed enum. A truly open third-party engine ecosystem
   would want engine families discoverable/registered without editing the core enum (minor, but relevant
   to "outside contributions").

---

## 5. Effort, task by task

### 5a. Add a new OpenAI-compatible engine family — **Small**

Recipe today (all additive, no migration, no proxy change):

1. `models.py` — add an `EngineType` member (e.g. `tabbyapi = "tabbyapi"`).
2. `engine_fingerprint.py` — add a distinctive probe branch (native endpoint → match + version).
3. `engine_enrich.py` — optionally add an enrich branch (native endpoint → context + capabilities);
   if the engine's context is already on `/v1/models`, skip it (the generic `_context_length` scan wins).
4. `discovery.py` — add the family to `_ENRICH_ENGINES` **iff** step 3 added an enrich branch.
5. Tests — a mock FastAPI app exposing the native endpoint, mirroring `test_engine_fingerprint.py`.

This is genuinely small. The only real skill required is placing the detection branch in the correct
order relative to existing probes.

### 5b. Add Anthropic **as an upstream server** — **Large**

An Anthropic Messages-API server does **not** answer `/v1/models` or `/v1/chat/completions`; it answers
`GET /v1/models`? (Anthropic actually has `GET /v1/models`, but with a different shape) and `POST
/v1/messages` with a different request body (`max_tokens` required, `system` as a top-level string, no
`messages[].role == "system"`) and a different response/SSE schema.

Today `_handle` would:
- resolve candidates fine (routing/eligibility are model/server-based, not protocol-based);
- **fail to forward correctly**, because it posts the OpenAI body to the engine and expects an OpenAI
  response — there is no OpenAI→Anthropic request translation and no Anthropic→OpenAI response/SSE
  translation.

To support it you must add a **per-engine wire translation** in the hot path: request-body translation,
path mapping, non-streaming response translation, and streaming (SSE event-name + delta shape)
translation. That is the bulk of Anthropic-server support and is the single biggest extensibility gap.

### 5c. Add Anthropic **as a client-facing API** — **Moderate**

Expose Anthropic shape to clients (client calls the router at `/v1/messages` in Anthropic format):

- New routes outside the OpenAI `_ENDPOINTS` (e.g. a `/v1/messages` router) with Anthropic request
  parsing.
- Reuse the whole routing core (`resolve_candidates_full`, `_order_choices`, `acquire_slot`, sticky
  Responses chain) — none of that is OpenAI-specific.
- Serialize the chosen engine's result back as an Anthropic response/SSE.

The routing machinery transfers directly; the new work is the Anthropic wire codec at the front door and
the response serializer. If the *upstream* is OpenAI-shaped, translation happens once at the edge; if the
upstream is also Anthropic, you reuse the §5b translation.

---

## 6. Proposed refactor (awaiting approval — not implemented)

Two independent seams, in priority order. Both are backward-compatible; public entry points
(`fingerprint_engine`, `enrich_models`, `discover_server`, the `_ENDPOINTS` routes) keep their exact
signatures, so the existing suite is the safety net.

### Seam A — pluggable **engine-adapter registry** (addresses §4.1–4.4)

One file per engine exposing detection + optional enrichment, self-registered with a priority:

```python
# proxy/engines/ollama.py
@register
class OllamaAdapter(EngineAdapter):
    engine = EngineType.ollama
    priority = 10                      # explicit ordering replaces the implicit chain
    owned_by = ("ollama",)             # /v1/models fallback hints, also registered

    async def detect(self, probe: ProbeCache, entries) -> Match | None: ...   # Match(version=...) or None
    async def enrich(self, probe: ProbeCache, model_ids) -> dict[str, dict] | None: ...  # None = not enrichable
```

- `fingerprint_engine` becomes a priority-ordered loop over registered adapters. A shared per-cycle
  `ProbeCache` dedupes `/health`, `/metrics`, `/props` across adapters — this reproduces today's
  combined-`/health` Strata/oMLX probe exactly, with **no extra HTTP calls** and the current ordering
  preserved via `priority`.
- `_ENRICH_ENGINES` is **derived** from which adapters define `enrich()` (families without an enricher —
  vLLM, oMLX — fall out automatically, matching today), eliminating the hand-maintained set.
- Adding a family = **one new module** that registers itself; the core loops are never edited. This is
  the "open to outside contributions" payoff.

**Blast radius:** `engine_fingerprint.py`, `engine_enrich.py`, `discovery.py` internals; a new
`proxy/engines/` package. **No** DB migration, **no** proxy/hot-path change, **no** API/template change.
**Risk:** medium (detection ordering + the shared probe cache); mitigated by the existing fingerprint and
enrichment tests, which already cover every family plus the tricky metrics-only-Strata and owned_by-omlx
fallbacks.

### Seam B — a **wire-adapter** seam for non-OpenAI protocols (addresses §4.3, §5b, §5c)

Introduce a per-protocol adapter that maps (client request ⇄ upstream request) and (upstream response ⇄
client response), including SSE. `_handle` keeps its routing but delegates body/path/response
construction to a `WireAdapter` selected per server (default `openai` = today's verbatim passthrough).

- Anthropic-as-server then becomes **a new `WireAdapter`** (OpenAI ⇄ Anthropic Messages) plus the §5a
  fingerprint/enrich/`EngineType` work — not a hot-path rewrite.
- Anthropic-as-client becomes **a new front-door router** that plugs into the same routing core and
  either serializes directly (upstream is Anthropic) or reuses the Anthropic wire adapter.

**Blast radius:** the proxy hot path (`_handle`, streaming generators) — the riskiest area of the router.
This is a **separate, later ticket** from Seam A, and it should land only behind strong end-to-end proxy
tests (the repo already has `test_proxy.py`, `test_streaming.py`, `test_api_surface.py`).

### Sequencing recommendation

1. **Seam A first** (engine-adapter registry): self-contained, test-covered, unlocks easy OpenAI-shaped
   engine contributions. **Proposed next actionable step.**
2. **Seam B later** (wire adapters), scoped separately, only after A, and gated on proxy/streaming test
   coverage. This is the path to Anthropic/Gemini/hosted-provider upstreams (#57).

---

## 7. Verdict

- The **discovery half is genuinely extensible** for OpenAI-compatible engines, and a small refactor
  (Seam A) would make it a one-file-per-engine contribution with no core edits — I recommend it as the
  first, low-risk step, but it is **not started** pending approval.
- The **proxy half is the real constraint**: it is OpenAI-coupled by design and cannot speak a foreign
  protocol today. Anthropic (client or server) is therefore **moderate-to-large** work, and its enabler
  is the Seam B wire-adapter abstraction — a larger, separate change.
- Concretely: *adding engines* is a lot easier than *adding protocols*. The router is a strong OpenAI
  multiplexer; extending it beyond OpenAI is feasible but requires new seams, not just new branches.
