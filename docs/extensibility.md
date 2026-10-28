# Extensibility audit — engines, detection, capability discovery, and Anthropic

> **Status: both proposed seams have landed (#192).** This document began as an assessment and a
> proposal (approved and closed as completed in issue **#90**). Seam A — the pluggable engine-adapter
> registry, `proxy/engines/` — and Seam B — the protocol vocabulary `proxy/protocols.py`, the wire
> adapter seam `proxy/wire.py`, and protocol-filtered eligibility — landed on `devnext` as the three
> #192 commits. What landed is **same-protocol pass-through**: OpenAI traffic is unchanged
> byte-for-byte, Anthropic-speaking engines are discovered, pin-able, and routable for Anthropic
> requests, and a cross-protocol request resolves as "no route" (404). Cross-protocol *body
> translation* remains a deliberately deferred, separate decision (the #163 review), and the
> client-facing `/v1/messages` front door is **#163** itself.

Written against the code on `devnext` after #84 / #85 / #87 / #89 (engine fingerprinting, capability
enrichment, engine surfacing, Strata / LM Studio / oMLX discovery); §6 records what has since landed
from its proposals. Related: **#57** (hosted cloud providers — OpenAI/Anthropic/Vertex/Bedrock — as
upstream servers), which this analysis informs.

---

## 1. Answers at a glance

| Question | Answer |
|---|---|
| Are engines modular today? | **Yes.** Seam A landed: `proxy/engines/` is a one-file-per-family adapter registry, and the proxy has a protocol dimension (Seam B) — OpenAI stays verbatim, and a different protocol reaches the hot path only through its adapter. |
| How hard to add a new **OpenAI-compatible** engine family? | **Small, as designed.** One new `proxy/engines/<family>.py` registering an `EngineAdapter`; no core-loop edits, no proxy change, no DB migration. Its protocol support (does the engine also speak Anthropic natively?) comes from the protocol probe battery (`proxy/protocols.py`) or an admin pin. |
| How well would someone add **Anthropic as a server** (the router calls an Anthropic Messages-API endpoint as an upstream)? | **Landed as same-protocol pass-through (#192).** Clients speaking Anthropic `/v1/messages` are forwarded unchanged to Anthropic-speaking engines (LM Studio ≥0.4.1, llama.cpp, vLLM, Ollama 0.14+ expose it natively; oMLX on a per-build check). An OpenAI client → Anthropic-speaking engine pair is a 404 "no route" until the separate translation decision (#163 review). |
| How well would someone add **Anthropic as a client API** (clients call the router using Anthropic `/v1/messages`)? | **The machinery already landed (#192):** protocol-filtered eligibility, warm gate, queue/slots, failover, Anthropic-shaped usage accounting, and a dark `/v1/messages` entry in `_ENDPOINTS`. The client-facing route registration is #163's front door. |
| Is the architecture *ready* for this, or a *lot* of work? | **Ready.** Both seams from §6 landed. Adding another API standard = a protocol name in `proxy/protocols.py` + probe-battery signals + a `WireAdapter` in `proxy/wire.py` + engine-adapter knowledge; cross-protocol *translation* is the one open design question. |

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
   engine's idiosyncratic spelling (`tool_use`, `function_calling`, `input_modalities`, `mmproj`,
   `structured_output`, …) into
   `CAP_KEYS = (tools, vision, audio, embedding, reasoning, structured_output)`. New engines plug
   into the same map. What an adapter reports is only the **floor**: #64 keeps the operator's
   declared tags and per-door observations in a separate column (`capability_overlay_json`,
   `capabilities.py`), whose declared scope discovery never writes and whose observation scope it
   owns only for `embedding` — so an engine that publishes nothing (oMLX) can still be told what its
   models do.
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

## 6. The refactor — implemented (#192)

Two independent seams, in priority order. Both landed backward-compatibly: the public entry points
(`fingerprint_engine`, `enrich_models`, `discover_server`, the `_ENDPOINTS` routes) kept their exact
signatures, and the pre-existing suite is what proved the equivalence; `tests/test_anthropic_passthrough.py`
adds the pass-through acceptance on top.

### Seam A — pluggable **engine-adapter registry** (addresses §4.1–4.4) — *landed, #192 commit 1*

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

**Landed as** `proxy/engines/`: `base.py` (`EngineAdapter`, `Match`, per-cycle `ProbeCache`, the
priority-ordered registry) plus the `ollama`, `lmstudio`, `strata`, `omlx`, `llamacpp`, and `vllm`
adapters, whose priorities reproduce the old chain's exact probe order (including the combined-`/health`
Strata/oMLX discrimination and the `metrics`-only Strata claim). `engine_fingerprint.py`,
`engine_enrich.py`, and `discovery.py` now drive the registry; `_ENRICH_ENGINES` and
`_ENGINES_WITH_STATE` are derived from adapter capabilities — fan-out enrichment is an `enrich_fanout`
class var that only Ollama declares. Covered by `tests/test_engine_adapters.py`.

**What an `enrich()` costs per health cycle (#218).** Discovery re-reads a model when its stored
`context_length` is `NULL`, not only when the model is new: an engine that publishes the window on its
native endpoint and nothing on `/v1/models` (LM Studio) otherwise leaves that row empty forever. A
single-call family therefore pays one extra native GET per cycle while any row is still unanswered, and
stops once the value lands. A family with `enrich_fanout = True` is *not* re-read on an ordinary cycle
—one POST per empty row per cycle would never end — and is read in full only by a forced re-probe, which
is what the Servers page's "Refresh models" button issues. An ordinary cycle also never writes `NULL`
over a window it already has: a cycle that observed nothing keeps what an earlier cycle learned.

**Blast radius:** `engine_fingerprint.py`, `engine_enrich.py`, `discovery.py` internals; a new
`proxy/engines/` package. **No** DB migration, **no** proxy/hot-path change, **no** API/template change.
**Risk:** medium (detection ordering + the shared probe cache); mitigated by the existing fingerprint and
enrichment tests, which already cover every family plus the tricky metrics-only-Strata and owned_by-omlx
fallbacks.

### Seam B — a **wire-adapter** seam for non-OpenAI protocols (addresses §4.3, §5b, §5c) — *landed as same-protocol pass-through, #192 commits 2–3*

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

**Landed as three coordinated pieces:**

- **Protocol vocabulary + discovery** (`proxy/protocols.py`, commit 2): `openai` / `anthropic` names, a
  probe battery that answers which protocols an engine's base URL natively serves (a conclusive
  Anthropic error envelope, or the `405`-on-`OPTIONS` + validation-error signal pair — the routing
  signals never cost generation), stored as `Server.protocols_json` (empty = the OpenAI floor, so every
  pre-existing server and behavior is untouched). Admins pin or override via REST/web/config-export;
  discovery re-derives only inside the fingerprint-persist block, so a pin survives the health cadence.
- **The wire adapters** (`proxy/wire.py`, commit 3): one `WireAdapter` per protocol answering
  `upstream_path()` (pass-through: identity) and `scan_stream_usage()` — the shipped OpenAI scanners
  moved verbatim, and an Anthropic scanner reads `message_start`-nested usage plus `message_delta`
  totals. `_handle` selects `wire_for(endpoint.protocol)` from the endpoint table and threads the engine
  path and scan hook through forwarding, the warm gate, and `_sse_stream` (which now takes `scan`).
- **Protocol-filtered eligibility** (`proxy/eligibility.py`, commit 3): one chokepoint —
  `candidates_for_model` keeps only servers speaking the request's protocol — threaded through
  profile, pinned-prefix, and unavailable-classification paths. A protocol mismatch is invisible
  candidacy, so it 404s like a genuinely unknown model; pair selection collapses to the endpoint's
  protocol because eligibility guarantees the pair matches.

Deliberately **not** landed: request/response *body translation* (the #163 deferral — the first
translating adapter will grow those hooks), and mounting `/v1/messages` for clients — the
`_ENDPOINTS` entry stays dark behind the catch-all until #163's front door. Acceptance:
`tests/test_anthropic_passthrough.py` drives `_handle` against mock Anthropic engines (byte-identical
relay, usage rows in the canonical columns, bidirectional protocol filtering, failover, queue/slot
admission).

### Sequencing recommendation

1. **Seam A first** (engine-adapter registry): self-contained, test-covered, unlocks easy OpenAI-shaped
   engine contributions. → **Landed** (#192 commit 1).
2. **Seam B later** (wire adapters), scoped separately, only after A, and gated on proxy/streaming test
   coverage. → **Landed** (#192 commits 2–3) scoped to same-protocol pass-through, gated by the untouched
   proxy/streaming suite plus `tests/test_anthropic_passthrough.py`.
3. **Remaining:** #163's front door (mounting the client `/v1/messages` route, `count_tokens`,
   tools/thinking acceptance, alias mapping) — and, only if OpenAI ⇄ Anthropic pairing is ever wanted,
   the separately deferred translation decision. #57's hosted providers build on the same vocabulary.

---

## 7. Verdict

- The **discovery half is genuinely extensible**: Seam A landed it — a one-file-per-engine
  contribution with no core edits, now joined by protocol discovery for engines that speak more than
  one client wire.
- The **proxy half is no longer the constraint**: the Seam B wire-adapter seam landed and the hot path
  is protocol-pluggable. Anthropic *pass-through* is implemented machinery awaiting only its #163
  front door; Anthropic *translation* (OpenAI clients ⇄ Anthropic engines) remains a deliberately
  deferred, separate decision.
- Concretely: *adding engines* stayed easy, and *adding protocols* now has a home — a protocol name in
  `proxy/protocols.py`, probe-battery signals, a `WireAdapter` in `proxy/wire.py`, and engine-adapter
  knowledge, fronted per protocol by a #163-shaped door. Cross-protocol translation semantics are the
  open question that stays behind an explicit decision.
