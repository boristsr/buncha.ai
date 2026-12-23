# Extensibility audit — engines, detection, capability discovery, and Anthropic

> **Status: both proposed seams have landed (#192), and #163's front door is mounted.** This document
> began as an assessment and a proposal (approved and closed as completed in issue **#90**). Seam A — the
> pluggable engine-adapter registry, `proxy/engines/` — and Seam B — the protocol vocabulary
> `proxy/protocols.py`, the wire adapter seam `proxy/wire.py`, and protocol-filtered eligibility — landed
> on `devnext` as the three #192 commits. What landed is **same-protocol pass-through**: OpenAI traffic is
> unchanged byte-for-byte, Anthropic-speaking engines are discovered and routable for Anthropic
> requests, and a cross-protocol request resolves as "no route" (404). Cross-protocol *body translation*
> remains a deliberately deferred, separate decision (`proxy/wire.py:33-34` says so in the code, not only
> in this document). The client-facing door #163 was written for is now live: `POST /v1/messages` and
> `POST /v1/messages/count_tokens` are mounted routes (`proxy/router.py:1744-1785`), so §4 and §5 below
> describe the friction as it stood at assessment time and each item says what replaced it.

Written against the code on `devnext` after #84 / #85 / #87 / #89 (engine fingerprinting, capability
enrichment, engine surfacing, Strata / LM Studio / oMLX discovery); §6 records what has since landed
from its proposals. Related: **#57** (hosted cloud providers — OpenAI/Anthropic/Vertex/Bedrock — as
upstream servers), which this analysis informs.

---

## 1. Answers at a glance

| Question | Answer |
|---|---|
| Are engines modular today? | **Yes.** Seam A landed: `proxy/engines/` is a one-file-per-family adapter registry, and the proxy has a protocol dimension (Seam B) — OpenAI stays verbatim, and a different protocol reaches the hot path only through its adapter. |
| How hard to add a new **OpenAI-compatible** engine family? | **Small, as designed.** One new `proxy/engines/<family>.py` registering an `EngineAdapter`, listed once in that package's bundled imports; no core-loop edits, no proxy change, no DB migration. Its protocol support (does the engine also speak Anthropic natively?) comes only from the protocol probe battery (`proxy/protocols.py`) — nobody pins it (#239). |
| How well would someone add **Anthropic as a server** (the router calls an Anthropic Messages-API endpoint as an upstream)? | **Landed as same-protocol pass-through (#192).** Clients speaking Anthropic `/v1/messages` are forwarded unchanged to engines whose *origin* answers that route — decided by the inference-free probe battery (`proxy/protocols.py:10-17`), not by the fingerprinted family name, because LM Studio, llama.cpp, Ollama and vLLM each gained the Messages route at different versions and behind deployment flags. An OpenAI client → Anthropic-speaking engine pair is a 404 "no route": cross-protocol *translation* is the separately deferred decision, and nothing in the tree does it. |
| How well would someone add **Anthropic as a client API** (clients call the router using Anthropic `/v1/messages`)? | **Landed (#163).** `POST /v1/messages` and `POST /v1/messages/count_tokens` are mounted on the same `/v1` origin and ride the same lifecycle as the OpenAI routes — protocol-filtered eligibility, warm gate, queue/slots, failover, Anthropic-shaped usage accounting, `x-api-key` as a client credential, and Anthropic-shaped router-raised errors. Design record: `docs/anthropic.md`; client surface: `docs/api.md` §10. |
| Is the architecture *ready* for this, or a *lot* of work? | **Ready — and one protocol beyond OpenAI has already been added this way.** Both seams from §6 landed. Adding another API standard = a protocol name in `proxy/protocols.py` + probe-battery signals + a `WireAdapter` in `proxy/wire.py` + engine-adapter knowledge + a mounted route (that is exactly the shape #192 + #163 took for Anthropic). Cross-protocol *translation* is the one open design question. |

---

## 2. The engine-handling map (what touches what)

```
Server.engine_type (plain str column)          ── set once by discovery, cached
Server.protocols_json (empty = never probed)   ── same-origin probe battery, its only writer (#239)
        │
        ├─ proxy/engines/               ── one adapter per family: detect() + optional enrich/load_state
        ├─ proxy/engine_fingerprint.py  ── priority-ordered loop over the registry → (engine_type, version)
        ├─ proxy/engine_enrich.py       ── per-family native read → context window + capability flags
        │        └─ normalize_capabilities / _map_cap  (shared capability vocabulary)
        ├─ proxy/discovery.py           ── _context_length (generic /v1/models scan); enrich set derived
        ├─ proxy/single_model.py        ── one-shot inference of single_model_mode from the cycle's
        │                                  family + advertised count + load state (#255); fingerprint
        │                                  cycles only, ON only, never while a human owns the flag
        ├─ proxy/protocols.py           ── inference-free battery: which wires this origin answers
        ├─ models.py:EngineType         ── the family enum (no migration needed to add a value)
        ├─ proxy/router.py, proxy/transport.py, proxy/wire.py ── the request hot path: engine-agnostic
        │                                  at the *transport* level, protocol-aware at the *wire* level
        └─ proxy/upstream_clients.py    ── the outbound client cache: one leased `httpx.AsyncClient` per
                                           (server, wire), retired when the row or a construction-time
                                           setting moves it (#529)
```

The two halves are cleanly separated:

- **Discovery half** (adapter registry + enrich + context scan + protocol battery) decides *what a server
  is*, *what its models can do* and *which client wires it answers*. It is where every engine-family- and
  protocol-specific detection behaviour lives. One of those decisions is a setting rather than a report:
  a fingerprint cycle may turn `single_model_mode` on from the evidence it holds (#255,
  `proxy/single_model.py`), which is why that module is in this half — the proxy half reads the flag and
  never derives it. The write is confined to fingerprint cycles, one-directional, and refused outright
  once any surface has stamped `Server.single_model_human_set_at`, so adding a family to the registry
  cannot silently change a running fleet's queueing shape.
- **Proxy half** (`_handle`, `transport.build_client`, the queue/slot machinery) decides *how a request is
  routed and forwarded*. It still never branches on `engine_type`. What changed is that it no longer
  assumes OpenAI: `_handle` picks `wire_for(endpoint.protocol)` from the endpoint descriptor
  (`proxy/router.py:1101`) and the wire adapter supplies the engine-side path, the engine credential
  headers, the usage scan and the model-name echo (`proxy/wire.py:322-327`); candidate resolution filters to
  servers speaking the request's protocol (`proxy/eligibility.py:262`).

That is the whole story for Anthropic, and it is why the door needed no routing work: a second client wire
is a protocol name, a probe battery, a wire adapter and a mounted route — not a hot-path rewrite. Cross-
protocol *translation* is still absent, deliberately (`proxy/wire.py:33-34`).

---

## 3. What is already modular (the good seams)

1. **`EngineType` is a plain string column.** `Server.engine_type: str | None` stores the enum *value*
   (`"llama.cpp"`, `"strata"`, …). Adding a family is one `EngineType` member; there is **no Alembic
   migration** and no schema change. (`models.py`)
2. **Detection has a single entry point.** `fingerprint_engine(client, model_entries) -> (value,
   version, router_signals)` is self-contained, best-effort, and cached: `discovery` re-probes while
   the cached value is `None`/`unknown`, on a forced refresh, and on any accepted edit to the server row
   the engine could answer differently (#328 — its URL, its key, its concurrency, its availability set,
   its nested gate, or switching it back on). Since Seam A its body is the #139 router
   gate first — when the endpoint is another buncha.ai the value is `llm_router` and `router_signals`
   names the signals that decided it, and discovery acts on that verdict (the server is refused unless
   `Server.allow_nested_router` explicitly allows the nesting) — then a priority-ordered loop over
   registered adapters (`engine_fingerprint.py:133-136`), then the `/v1/models` `owned_by` hints in the
   old chain's order through each adapter's `fallback_priority`, then the `openai` floor. A new family
   contributes a module, not a branch inside this function.
3. **Enrichment is isolated and optional.** `enrich_models(client, engine_value, ids)` returns
   `{id: {context_length, capabilities[, template_caps]}}`; a family that exposes nothing returns `{}`
   and discovery keeps whatever `/v1/models` already carried. Absent capability ≠ reported `False`.
   `template_caps` (#501) is the engine's own `chat_template_caps` — what a *chat template* accepts,
   reasoning-effort levels among it — which the boolean capability map has no shape for. The two
   families that serve `/props` read it, scoped to the model those props describe, and it has no
   column to land in until #502.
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
6. **Transport is engine-agnostic.** `proxy/upstream_clients.client_for(server, protocol=OPENAI)`
   yields a leased `httpx.AsyncClient` at the server's base URL over the chosen transport, and knows
   nothing about engine families — the client is one per server, reused, and released back rather than
   closed (#529), so a new caller asks for a lease and does not own the socket. Ask one of two ways:
   `client_for` when the answer outlives the call (a dispatch holds the handle into its streaming
   generator and releases it when the stream ends), or `async with shared_client(server)` when nothing
   does — the health cycle, discovery, a warm probe, a load-state read, a benchmark press, and a
   realtime turn's engine leg all take the second form, so the router's own unadmitted traffic and its
   routed traffic reach one engine over one pool (#529's second commit, ruling 26583). Nothing else
   engine-facing builds one, and the guard
   `tests/test_upstream_clients.py::test_only_the_cache_builds_an_upstream_client` fails the suite if
   something starts to. `transport.build_client` stays public because its construction shape is what
   tests assert on, and because `python -m scripts.bench_upstream_construction` prices what a
   construction costs in router CPU. A cached entry is re-checked at every acquisition against the row
   it was built for and against the **event loop** it was opened on: a connection pool belongs to the
   loop that opened it, and a probe that runs off the serving loop must not leave one behind for the
   requests that follow. Its one protocol input (#163 Phase 2) is the *credential shape*: the wire
   adapter's `engine_auth_headers` picks the header names, so a stored engine key reaches an
   Anthropic-speaking engine as `x-api-key` as well as `Authorization` (`proxy/transport.py:29-36`).

**Net:** an outside contributor can already add an OpenAI-compatible engine as one new adapter module, and
the tests are a strong safety net around detection, enrichment and protocol detection
(`test_engine_fingerprint.py`, `test_engine_adapters.py`, `test_discovery_enrichment.py`,
`test_protocol_discovery.py`).

---

## 4. Where it is *not* modular (the friction points)

These were the four friction points at assessment time. Seam A and Seam B (§6) removed the first three;
the fourth is still open. Each item says what replaced it, because the replacement is the part a
contributor needs to know.

1. **Was: detection was a chain, not a registry.** `fingerprint_engine` was one ordered sequence of `if`
   blocks (the #139 buncha.ai gate → Ollama → LM Studio → combined `/health` (Strata/oMLX) → llama.cpp
   → vLLM `owned_by` fallback → `openai` floor), so a contributor had to insert into the middle of the
   chain and reason about ordering. The **order is still load-bearing** — the router gate must answer
   first, a router upstream's namespaced ids and `owned_by` server names would otherwise be misread as
   engine hints; Strata's `/metrics` must be tested before vLLM's; the `/health` probe serves two families
   at once — but it is now declared, not implied: adapters carry an explicit `priority` and
   `fallback_priority`, and the ordering reason is written next to the priority that needs it
   (`engines/strata.py:15`, `engines/llamacpp.py:13`, `engines/vllm.py:17`) instead of living inside one
   long function.
2. **Was: enrichment dispatch was a second chain.** `enrich_models` branched `if engine == lmstudio /
   llama_cpp / ollama / strata`, and `discovery` kept a separate, hand-maintained `_ENRICH_ENGINES` set
   that had to stay in sync. Both sets are now **derived** from which adapters define `enrich` and
   `load_state` (`engines/base.py:233,238`), so a family with no enricher (vLLM, oMLX) falls out
   automatically and adding one means editing a single module.
3. **Was: no wire-adapter seam.** Nothing said "engine X's chat request looks like this and its response
   parses like that", and `_handle` assumed the engine's OpenAI path and OpenAI JSON — the blocker for any
   non-OpenAI upstream. `proxy/wire.py` is that seam now: `wire_for(protocol)` answers `upstream_path()`,
   `engine_auth_headers`, `scan_stream_usage()`, `stream_usage_scanner(path)`, `usage()`, `echo_model()`
   and `stream_error_event()`, and
   a protocol mismatch is resolved as *no route* before an adapter is ever consulted
   (`proxy/wire.py:28-35`). What it deliberately does **not** do is translate bodies between protocols —
   that is still the deferred decision, so an OpenAI client still cannot reach an Anthropic-only engine.
4. **Still open: `EngineType` is closed.** Families are a fixed enum (eight members, including
   `buncha_ai` from #139). A truly open third-party engine ecosystem would want engine families
   discoverable/registered without editing the core enum (minor, but relevant
   to "outside contributions").

---

## 5. Effort, task by task

### 5a. Add a new OpenAI-compatible engine family — **Small**

Recipe today (additive; no migration, no proxy change, no `discovery` edit):

1. `models.py` — add an `EngineType` member (e.g. `tabbyapi = "tabbyapi"`).
2. `proxy/engines/tabbyapi.py` — one module: a `@register`-ed `TabbyapiAdapter(EngineAdapter)` with
   `engine`, a `priority` clear of the existing claims, `owned_by` plus a `fallback_priority` if the
   family labels `/v1/models` entries, `detect()` returning `Match(version=...)` or `None`, and optional
   `enrich()` / `load_state()`.
3. `proxy/engines/__init__.py` — add the module to the bundled-import line. `@register` runs when
   the module is imported, so a module that is not listed there never populates the registry: it
   detects nothing, enriches nothing, and never appears in `fingerprint_engine`, with no error to say
   so. Beyond that listing, nothing else. `fingerprint_engine` loops the registry, and the derived
   enrich / load-state sets follow from what the adapter defines (`engines/base.py:233,238`), so the
   old step of editing `_ENRICH_ENGINES` is gone.
4. Tests — a mock FastAPI app exposing the native endpoint, mirroring `test_engine_adapters.py`. If the
   origin also answers another client wire, protocol discovery finds it (`proxy/protocols.py`); that probe
   is the only thing that records what the origin speaks, so an origin whose answers stay undecidable is
   re-probed (`POST /admin/api/v1/servers/{id}/refresh`) rather than pinned (#239).

This is genuinely small. The only real skill required is choosing a `priority` that does not steal a probe
from an existing family — and the two probe claims that are load-bearing (Strata before llama.cpp, the
combined `/health` shared by Strata and oMLX) are commented at the priority that needs them.

### 5b. Add Anthropic **as an upstream server** — **Small for a dual-wire engine, Large for a Messages-only host**

The assessment used one label for two different kinds of server:

- **An engine that answers `/v1/chat/completions` and `/v1/messages` on one origin.** That is the shape LM
  Studio, llama.cpp, vLLM and Ollama arrived at, and it is a routable Anthropic upstream *today* with no
  engine work at all: the family is already fingerprinted, the protocol battery records what the origin
  answers in `Server.protocols_json`, protocol-filtered eligibility admits the server only to Messages
  requests, and the wire adapter relays the body unchanged in both directions while reading usage from
  Anthropic's own events. Nothing on this path translates anything.
- **A Messages-only host with no OpenAI surface** — the hosted Anthropic API, which is **#57** and still
  out of scope. It cannot be registered as a server today: discovery enumerates models from `/v1/models`,
  so a host that answers only Messages has nothing to discover, and serving it to an OpenAI-shaped client
  would require the translation that is deliberately unwritten (`proxy/wire.py:33-35`).

What this section called "the single biggest extensibility gap" — request-body translation, path mapping,
non-streaming response translation, SSE event-name and delta-shape translation — is therefore still open,
but open *behind a decision* rather than behind missing plumbing: the wire seam already leaves
request/response hooks empty for a translating adapter to grow, and no hot-path rewrite is needed to add
one.

### 5c. Add Anthropic **as a client-facing API** — **Landed (#163)**

`POST /v1/messages` and `POST /v1/messages/count_tokens` are mounted on the same `/v1` origin
(`proxy/router.py:1744-1785`), with the design record in `docs/anthropic.md` and the client-facing
contract in `docs/api.md` §10. Where the prediction and the implementation differ is worth recording:

- The routes did **not** need a router outside the OpenAI endpoint table. `_ENDPOINTS` gained a `protocol`
  dimension and `required_fields` on the descriptor (`proxy/router.py:209-216`), so one table still owns
  every door — and because it owns them, the same lookup decides which error envelope a router-raised
  failure answers in.
- The routing core was reused exactly as predicted: `resolve_candidates_full`, `_order_choices`,
  `acquire_slot` and the sticky Responses chain needed no change, because none of them is OpenAI-specific.
- The front door itself needed less than the section expected. Validation is thin (`messages` +
  `max_tokens` present; system blocks, tool schemas, thinking history and sampling params ride through
  unparsed and byte-identical), `x-api-key` is accepted as a client credential with Bearer keeping
  precedence (`auth/keys.py:172-180`), router-raised errors answer in the Anthropic envelope
  (`proxy/errors.py:29,73-80`), the response echoes the model name the client asked for so a virtual profile
  answers `claude-*` names with zero renaming, and `count_tokens` falls back to a documented
  `max(1, ceil(chars / 4))` estimate marked `estimated: true` with a token-NULL log row when no authorized
  engine serves the route (`proxy/router.py:1060-1072,1776-1784`).

For the next client wire, that is the recipe: a protocol name and probe signals in `proxy/protocols.py`, a
`WireAdapter` in `proxy/wire.py`, an `_ENDPOINTS` descriptor carrying the protocol and its required fields,
a mounted route that calls `_handle` with that path, and an error-envelope mapping. Translation of an OpenAI
client onto an engine that does not speak the client's wire is still the separately deferred decision, and
a cross-protocol pair still answers 404 "no route".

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
- Adding a family = **one new module** that registers itself plus one entry in this package's
  bundled-import list (`proxy/engines/__init__.py` — unlisted means unregistered, silently); the core
  loops are never edited. This is the "open to outside contributions" payoff.

**Landed as** `proxy/engines/`: `base.py` (`EngineAdapter`, `Match`, per-cycle `ProbeCache`, the
priority-ordered registry) plus the `ollama`, `lmstudio`, `strata`, `omlx`, `llamacpp`, `vllm`,
`kokoro`, `parakeet` and `llamaswap` adapters, whose priorities reproduce the old chain's exact probe
order (including the combined-`/health` Strata/oMLX discrimination and the `metrics`-only Strata claim),
with the two audio families (#523) appended after every text probe and the gateway claim (#1032) placed
ahead of `llamacpp` because a gateway's `/props` describes the member it has loaded, not the endpoint
being fingerprinted. `engine_fingerprint.py`,
`engine_enrich.py`, and `discovery.py` now drive the registry; `_ENRICH_ENGINES` and
`_ENGINES_WITH_STATE` are derived from adapter capabilities — fan-out enrichment is an `enrich_fanout`
class var that only Ollama declares. Covered by `tests/test_engine_adapters.py`.

**A third knowledge hook (#329).** An adapter also carries `route_knowledge`: what this router *ships*
about which routed surfaces the family mounts, per version band it has actually measured
(`KnownBand`/`RouteClaim` in `base.py`), so discovery settles those surfaces the moment it fingerprints
the family and version and the route battery dials only the rest. Like the other two hooks the position is
stated per family and never defaulted — a family that ships nothing says so with
`RouteKnowledge(reason=…)`, and `knowledgeable_engines()` is the derived set a test uses to fail an adapter
that left it unset. A family that ships no band (LM Studio, whose version no surface publishes — #358;
llama.cpp, whose `/v1/embeddings` route is a launch flag rather than a family fact) is a deliberate
statement, not an omission, and contributes no verdict. A band is a routing decision and not only a probe
saving: since **#330** a shipped `unsupported` takes that host out of candidacy for the surface exactly as
the engine's own refusal does, which is why a band claims only what a battery answered on a named build of
the family, and why widening one's content is the maintainer's call rather than an adapter author's (#359).

**A fourth hook (#523): naming the models an engine does not list.** `infer_models` answers one question
discovery has no other way to answer — what this machine serves, when its engine refuses
`GET /v1/models`. It runs only on a cycle where that route answered 404/405/501, and it has two legitimate
shapes: read the ids off an endpoint the engine *does* publish (the Parakeet ASR shim names them on
`/health`, which is also where its load state comes from), or state the one entry the family ships
(Kokoro's single weight set). Anything else returns `None`, which leaves the cycle refusing the server as
it did before the hook existed — including for an engine this router could not classify, since the `openai`
floor has no adapter to ask. `supplies_models()` and `model_supplying_engines()` are the derived set and
the stated position, asserted in `tests/test_audio_engines.py` the way the other three hooks are, because
this is the one act in discovery that writes a model nobody listed. An id it returns is stored with
`ServerModel.source = inferred` so the row says who made it, and the engine's own list outranks it on every
cycle that answers. This hook is the exception to the seam's usual no-migration rule: recording provenance
needed a column, which is migration `e5b7d3a9c4f2`.

**A statement about the router's own clock (#620, ruling 23071).** `stamps_first_token_before_prefill` is
a per-family flag, and the only one on an adapter that is about an instrument rather than about the engine:
`True` says this family answers a streamed request with its first token **before the prompt has finished
computing**, so its `ttft_ms` is a first-token time and cannot be read as a prefill duration.
`prefill_clock_for(engine_value)` is the read every prefill figure in the router goes through
(`monitor/analytics.py`'s rates and `monitor/thrash.py`'s per-kilochars calibration), and
`prefill_clockless_engines()` is the derived set. Here the default is deliberately *not* a statement of
absence, unlike `route_knowledge` and `infers_residency`: a family that states nothing keeps its prefill
figures, because the alternative would take `prefill_tps` from every hosted OpenAI-compatible endpoint — no
adapter, so no flag to read — on a measurement nobody made. Withdrawing an instrument is done on evidence,
not on a gap. Strata is the only family that has stated it, and the sentence on the class names the hosts,
the window, and the prompt-versus-first-token correlation that earned it.

**A template fact beside the capability floor (#501, stored by #502).** `enrich()` may also return
`template_caps`: the engine's `chat_template_caps`, normalized in `base.py` and scoped by
`read_template_caps` to the model the engine's `/props` actually describes. It is a separate key, not
another capability, because it is not boolean — since llama.cpp 2026-10-27 the same object answers
*which* reasoning-effort levels a template renders, a list a capability flag could only distort. It is
kept out of `capabilities_json` on purpose: what a template can render and what a server was started able
to serve are different facts, and #64's rule is that the router acts on what it was told. Discovery now
carries it into `ServerModel.reasoning_levels_json` as `source: "engine-read"` (`reasoning.py` owns the
blob and its precedence), and writes it only where the stored row is not an operator's `declared` blob —
the same survival rule the capability overlay and the params columns follow. Strata 0.1.65 answers the
object's booleans and no levels, so that read learns nothing there, leaves any stored blob alone, and is
wrong nowhere.

**A gateway reads its levels off the listing, not off `/props` (#1032).** llama-swap fronts a fleet of
single-model machines behind one endpoint, so its `/props` describes whatever it happens to have loaded,
and a menu read from there would be attached to every model it lists — #501's wrong-model risk with
several models on it, which is why the levels are a list on their own key and never a capability flag.
Such a gateway forwards each model's table on its own listing entry instead
(`meta.llamaswap.reasoning_effort_levels`, with `reasoning_effort_rejected` beside it), because reading
a listing costs no model load, and the `llamaswap` adapter reads that body through `normalize_template_caps`
and hands discovery `template_caps` per model. It claims the family at priority 45, ahead of `llamacpp`'s
`/props` at 50, for the same reason: the gateway's namespace is a fact about this endpoint, and its props
are a fact about a member. The read is per entry, so a member that forwards nothing leaves its stored blob
alone exactly as a llama.cpp cycle that read no levels does, and `reasoning_for_cycle` still refuses to
write over an operator's declaration. What the gateway cannot say is stated rather than guessed: no shipped
route band, because a route answer belongs to whichever member is resident (#329's scope 5), and no
residency inference (#333's conservative side), because this endpoint reports neither its member's family
nor its memory. `tests/test_llama_swap_gateway.py` holds those five positions, and #1036 is what puts the
stored menu on `GET /v1/models`.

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
  pre-existing server and behavior is untouched). #192 also gave admins a pin on REST, the web form and
  the config export; **that pin has since been removed (#239)** — the probe is now the only writer, so
  there is nothing for a re-probe to overwrite and nothing for a settings save to wipe. Discovery still
  writes only inside the fingerprint-persist block, so ordinary health cycles leave the answer alone.
- **The wire adapters** (`proxy/wire.py`, commit 3): one `WireAdapter` per protocol answering
  `upstream_path()` (pass-through: identity) and `scan_stream_usage()` — the shipped OpenAI scanners
  moved verbatim, and an Anthropic scanner reads `message_start`-nested usage plus `message_delta`
  totals. A door *inside* a protocol can also report usage its own way: the Responses door relays on the
  OpenAI wire but nests its counts inside `response.completed`, so `stream_usage_scanner(path)` hands
  that path its own reader (#224). `_handle` selects `wire_for(endpoint.protocol)` from the endpoint table
  and threads the engine path and scan hook through forwarding, the warm gate, and `_sse_stream` (which
  now takes `scan`).
- **Protocol-filtered eligibility** (`proxy/eligibility.py`, commit 3): one chokepoint —
  `candidates_for_model` keeps only servers speaking the request's protocol — threaded through
  profile, pinned-prefix, and unavailable-classification paths. A protocol mismatch is invisible
  candidacy, so it 404s like a genuinely unknown model; pair selection collapses to the endpoint's
  protocol because eligibility guarantees the pair matches.

Deliberately **not** landed: request/response *body translation* — translation was deferred as a separate
decision, so the first translating adapter will grow those hooks (`proxy/wire.py:33-35`). Mounting
`/v1/messages` for clients was Seam B's unfinished half at the time of writing and #163 landed it, so the
`_ENDPOINTS` entry is no longer dark: that descriptor now also drives the thin required-field check, the
warm gate (`_WARM_GATE_PATHS`, `proxy/router.py:171-172`), and the chat-family classification
(`proxy/router.py:310`). Acceptance: `tests/test_anthropic_passthrough.py` drives `_handle` against mock
Anthropic engines (byte-identical relay, usage rows in the canonical columns, bidirectional protocol
filtering, failover, queue/slot admission) and its mounted-route cases drive the door over HTTP against the
running router app.

### Sequencing recommendation

1. **Seam A first** (engine-adapter registry): self-contained, test-covered, unlocks easy OpenAI-shaped
   engine contributions. → **Landed** (#192 commit 1).
2. **Seam B later** (wire adapters), scoped separately, only after A, and gated on proxy/streaming test
   coverage. → **Landed** (#192 commits 2–3) scoped to same-protocol pass-through, gated by the untouched
   proxy/streaming suite plus `tests/test_anthropic_passthrough.py`.
3. **Then #163's front door** → **Landed.** `POST /v1/messages` and `POST /v1/messages/count_tokens`
   mounted, tool/thinking frames relayed byte-for-byte (the acceptance is that a full envelope,
   `tool_use`/`tool_result` history and a signed thinking block reach the engine unchanged), alias mapping
   taken as the profile-as-alias recipe rather than new schema, the Anthropic error envelope added, and the
   Claude Code snippets switched to the router-direct path. `docs/anthropic.md` §12 is the phase-by-phase
   record; its only unfinished line is live-engine validation evidence, on which no code rides.
4. **Still open:** the cross-protocol translation decision — wanted only if OpenAI ⇄ Anthropic pairing is
   ever wanted — and **#57**, hosted cloud providers as upstream servers (an open `future-idea`, out of v1
   scope). It builds on the same protocol vocabulary, but discovery today fetches the OpenAI `/v1/models`
   list only (`proxy/discovery.py:330`), so a host that answers that path in Anthropic's shape has no
   protocol-aware discovery route to be cached through.

---

## 7. Verdict

- The **discovery half is genuinely extensible**: Seam A landed it — a one-file-per-engine contribution
  with no core edits, now joined by protocol discovery for engines that speak more than one client wire.
- The **proxy half is no longer the constraint**: the Seam B wire-adapter seam landed and the hot path is
  protocol-pluggable, and #163 proved it by adding a second client wire without touching routing.
  Anthropic *pass-through* is shipped end to end; Anthropic *translation* (OpenAI clients ⇄ Anthropic
  engines) remains a deliberately deferred, separate decision, and a cross-protocol pair answers 404.
- Concretely: *adding engines* stayed easy, and *adding protocols* now has a proven shape — a protocol name
  and probe signals in `proxy/protocols.py`, a `WireAdapter` in `proxy/wire.py`, an `_ENDPOINTS` descriptor
  with its protocol and required fields, a mounted route, and an error-envelope mapping. Cross-protocol
  translation semantics are the open question that stays behind an explicit decision.
