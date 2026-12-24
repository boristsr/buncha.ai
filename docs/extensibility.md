# Extensibility — engines, protocols, and capabilities

The router is built around two seams:

- **Engine adapters** (`proxy/engines/`): one module per engine family, handling detection and
  optional enrichment.
- **Wire adapters** (`proxy/wire.py`): one adapter per client protocol, handling pass-through paths,
  engine auth headers, usage scanning, and model echo.

Adding a family or a protocol is intended to be a module addition, not a proxy rewrite. Cross-protocol
body translation is deliberately **not** implemented: a protocol mismatch resolves as "no route" (404).
Related: #192 (seams), #163 (Anthropic door), #57 (hosted cloud providers, out of scope).

## Answers at a glance

| Question | Answer |
|---|---|
| Are engines modular? | Yes. Engine families live in `proxy/engines/`, one adapter per family, selected by explicit priority. Protocols are selected through the wire adapter seam. |
| How hard is a new OpenAI-compatible engine family? | Small. Add one `proxy/engines/<family>.py`, register it, and list it in the package's bundled imports. No core-loop, proxy, or database changes. Protocol support comes from the probe battery, not a pin. |
| Can the router call an Anthropic Messages engine? | Yes, as same-protocol pass-through (#192): Anthropic-speaking clients are forwarded unchanged to origins whose probe answers `/v1/messages`. An OpenAI client cannot route to a Messages-only engine. |
| Can clients call the router using Anthropic `/v1/messages`? | Yes (#163). It rides the same eligibility, warm gate, queue, failover, usage accounting, `x-api-key` auth, and Anthropic-shaped error handling as the OpenAI routes. See [`anthropic.md`](anthropic.md) and [`api.md`](api.md) §10. |
| How hard is a new protocol? | Add the protocol name and probe signals in `proxy/protocols.py`, a `WireAdapter` in `proxy/wire.py`, engine-adapter knowledge where needed, an endpoint descriptor, and a mounted route. |

## Engine handling map

```
Server.engine_type (plain str)               set once by discovery, cached
Server.protocols_json (empty = unprobed)     same-origin probe battery, its only writer (#239)
        │
        ├─ proxy/engines/              one adapter per family: detect() + optional enrich/load_state/
        │                              route_knowledge/infer_models
        ├─ proxy/engine_fingerprint.py priority-ordered registry walk → (engine_type, version)
        ├─ proxy/engine_enrich.py      per-family native read → context window + capability flags
        ├─ proxy/discovery.py          generic /v1/models scan; enrich set derived from adapters
        ├─ proxy/single_model.py       one-shot inference of single_model_mode (#255)
        ├─ proxy/protocols.py          inference-free battery: which wires this origin answers
        ├─ models.py:EngineType        family enum (no migration to add a value)
        └─ proxy/router.py, transport.py, wire.py  request hot path; engine-agnostic at transport,
                                                   protocol-aware at wire level
```

### Discovery half

The discovery half decides **what a server is**, **what its models can do**, and **which client wires
it answers**. All engine-family and protocol-specific detection lives here.

- `fingerprint_engine` runs the nested-router gate first, then a priority-ordered walk through
  registered adapters, then `/v1/models` `owned_by` fallbacks in `fallback_priority` order, then the
  `openai` floor. A new family contributes a module, not a branch in this function.
- Discovery re-probes while the cached value is unknown, on a forced refresh, and on edits that could
  change what the engine answers (#328).
- A fingerprint cycle may turn `single_model_mode` on from its evidence (#255,
  `proxy/single_model.py`). The write is one-directional and stops once a surface stamps
  `single_model_human_set_at`, so adding an adapter cannot silently change an existing fleet's queueing.
- `enrich_models` returns `{id: {context_length, capabilities[, template_caps]}}`. A family with
  nothing to report returns `{}`; an absent capability is unknown, not `False`. `template_caps`
  (#501) carries chat-template capabilities such as reasoning-effort levels and is stored only where
  the row is not an operator's declared blob.
- `route_knowledge` (#329) declares which routed surfaces the router's shipped support table knows
  for an engine family and version band. Every adapter family must state a position: a family that
  ships no band says so explicitly, and `tests/test_route_knowledge.py` fails an adapter that leaves it
  unset. `known-by-version` verdicts participate in routing authority under #330.
- `infer_models` (#523) names models when an engine refuses `GET /v1/models` (404/405/501). It runs
  only on that failing cycle and has two valid shapes: read ids from another endpoint the engine
  publishes, or state the single model the family ships. Inferred rows store
  `ServerModel.source = inferred`. Recording this provenance used migration `e5b7d3a9c4f2`.
- `stamps_first_token_before_prefill` (#620) marks a family whose first streamed token arrives before
  prefill completes (currently Strata). Its `ttft_ms` is a real first-token time but is excluded
  from prefill-rate figures.

### Proxy half

`_handle`, `transport.build_client`, and the queue/slot machinery decide **how a request is routed
and forwarded**. They never branch on `engine_type`. `_handle` picks `wire_for(endpoint.protocol)`,
and the wire adapter supplies the engine path, credential headers, usage scanner, and model echo.
Candidate resolution filters to servers that speak the request's protocol (`proxy/eligibility.py`).
Cross-protocol translation is absent by design (`proxy/wire.py`).

## Adding an OpenAI-compatible engine family

1. Add a member to `EngineType` in `models.py` if needed (no migration).
2. Create `proxy/engines/<family>.py` with a `@register`ed `EngineAdapter`:
   - `engine`
   - explicit `priority` clear of existing claims
   - `owned_by` / `fallback_priority` if the family labels `/v1/models` entries
   - `detect()` returning `Match(version=...)` or `None`
   - optional `enrich()`, `load_state()`, `route_knowledge`, `infer_models`, or
     `stamps_first_token_before_prefill`
3. Add the module to the bundled-import list in `proxy/engines/__init__.py`. An unlisted module never
   populates the registry and fails silently.
4. Add tests with a mock FastAPI app exposing the native endpoint, following
   `tests/test_engine_adapters.py`.

Keep priority choices deliberate: a lower-priority probe that claims another family's `/health` or
`/metrics` will steal detection. The load-bearing orderings (Strata before llama.cpp; the shared
`/health` used by Strata and oMLX) are documented where their priorities are declared.

## Adding a protocol

- Add the protocol name and probe signals to `proxy/protocols.py`. The probe must be inference-free:
  a conclusive error envelope or endpoint/validation signals, never a generation request.
- Add a `WireAdapter` in `proxy/wire.py` for upstream path, engine auth headers, usage scanning,
  model echo, and stream error behaviour.
- Add an endpoint descriptor in the `_ENDPOINTS` table with the protocol and required fields, plus
  the mounted route if it is a new client door.
- Update eligibility and error-envelope mapping as needed. Protocol-filtered eligibility already
  filters candidates by `Server.protocols_json`.

`proxy/wire.py` has hooks for a translating adapter, but no request/response translation is
implemented today.

## Current limits

- **Cross-protocol translation is deferred.** OpenAI clients cannot reach Anthropic-only engines, and
  Anthropic clients cannot reach OpenAI-only engines.
- **A Messages-only host is not discoverable today.** Discovery lists models from `/v1/models`; a host
  that answers only Messages has nothing to enumerate and would still need translation for OpenAI
  clients (#57).
- **`EngineType` is a closed enum.** Families are registered in the enum; there is no third-party
  plugin loading from outside the tree.

## Acceptance tests

- `tests/test_engine_adapters.py` and `tests/test_engine_fingerprint.py`
- `tests/test_discovery_enrichment.py` and `tests/test_protocol_discovery.py`
- `tests/test_anthropic_passthrough.py`
- `tests/test_audio_engines.py` (model-inference hook and audio families)
- `tests/test_route_knowledge.py` (shipped route support table)
