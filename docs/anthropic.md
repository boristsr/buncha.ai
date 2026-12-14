# Anthropic Messages API front door — design record (#163, Phase 1)

> **Status: shipped. Phases 1–7 landed; Phase 8 landed its code and docs, with live-engine validation
> evidence still outstanding.** This document was the written design #163's landing order demanded before
> code ("endpoints / auth headers / alias-mapping surface written up before code"), and it stayed the record
> each phase was written against — §12 is the phase-by-phase map of what each commit actually changed. The
> door is mounted: `POST /v1/messages` and `POST /v1/messages/count_tokens` (`proxy/router.py:1336-1375`),
> on the same client-facing `/v1` origin as the OpenAI routes. What is *not* shipped is what §13 rules out
> for v1 — above all cross-protocol body translation, which the code states as deliberately absent
> (`proxy/wire.py:33-35`) rather than merely unimplemented. Prerequisite **#192** has landed in full
> (engine-adapter registry, protocol discovery + `Server.protocols_json`, wire adapters +
> protocol-filtered eligibility). Related: **#90** (assessment, closed), **#50** (closed as a future idea,
> superseded by this), **#57** (hosted upstreams, out of scope), **#231** (an engine-side `count_tokens`
> shape found during Phase 8 validation, awaiting a policy call).

## 0. Ground rules (from the maintainer decision, 2026-10-25)

- **v1 is same-protocol pass-through.** An Anthropic-format client (Claude Code with
  `ANTHROPIC_BASE_URL` at the router) is served by an **Anthropic-speaking engine**. The router queues,
  prioritizes, failovers, and reads usage — it does **not translate** bodies. Cross-protocol translation
  is a separately deferred decision.
- **Feature policy: support what the engine supports.** The router invents no features the engine lacks
  and validates nothing the engine does not itself validate.
- **No third-party-shim advice.** Engines without an Anthropic endpoint are simply not routable on the
  Anthropic protocol. The shim text in the config generator (`snippets.py`, #123) stays **unchanged
  until Phase 8** replaces it with the router-direct path (interim policy, 2026-10-25).
- What #192 already provides for this door: protocol-filtered eligibility (cross-protocol requests are
  invisible → 404), the dark `_ENDPOINTS["/v1/messages"]` entry (protocol `anthropic`, `gen_params=False`,
  warm-gate member, path family `chat`), `wire_for(protocol)` selection in `_handle`, byte-identical SSE
  relay with the Anthropic usage scanner (`message_start` / `message_delta`), and the acceptance suite
  `tests/test_anthropic_passthrough.py` which already drives `_handle` exactly as a route would.

## 1. Endpoint surface

| Client endpoint | Serves | Phase | Notes |
|---|---|---|---|
| `POST /v1/messages` (streaming and non-streaming) | Messages generation | 2 | Mounts the existing dark `_ENDPOINTS` entry behind a real FastAPI route; streaming works immediately via the #192 machinery. Phase 3 deepens streaming acceptance. |
| `GET /v1/models` (Anthropic shape) | model listing | 2 | Same route as today, output shape switched by the `anthropic-version` header (§11); OpenAI-format clients are untouched. |
| `POST /v1/messages/count_tokens` | token counting | 5 | New `_ENDPOINTS` entry (`protocol=anthropic`, `gen_params=False`, warm-gate member, family `chat`) routed like a normal request (§9). |

Client base URL is the router root — the Anthropic SDK/Claude Code append `/v1/...` themselves, and the
router already mounts its proxy under `/v1`, so no path rewriting is needed: `ANTHROPIC_BASE_URL=http://
<router>:8000` just works.

Query strings are **not** part of routing or forwarding (today and for this wire alike): `/v1/messages?beta=true`
matches the route by path and is forwarded engine-side as plain `/v1/messages`. `?beta=true` gets no special
semantics — modern SDKs use the `anthropic-beta` header instead (§3).

## 2. Request envelope — thin validation only

Required in the JSON body: `model` (string), `messages` (array), `max_tokens` (number). Anything else is
forwarded **unchanged and unparsed**: `system`, `tools`, `tool_choice`, `temperature`/`top_p`/`top_k`,
`stop_sequences`, `thinking`, `metadata`, `service_tier`, `stream`, and future fields the router has never
seen. Deep validation (`tool_use` block shape, thinking budgets, …) is the engine's job — the router's
envelope check exists only to fail fast on bodies that cannot be requests. Malformed JSON or a missing
required key → 400 in the Anthropic envelope (§7). The existing body cap (`max_request_body_bytes`, 64 MB)
applies, and a caller with no credential is held to the tighter keyless cap instead (#208) — refused with
413 in this envelope too, since both doors report the same code.

**Model field asymmetry** (deliberate): engine-side, the forwarded body carries the *resolved concrete id*
(the engine must receive a model it hosts — same as the OpenAI wire today). Client-side, the success
response echoes the **requested name** (§5), so alias/profile requests (§10) come back under the name the
client sent.

## 3. Client headers

| Header | Decision |
|---|---|
| `x-api-key` | Accepted as the client credential (Phase 7); when both it and `Authorization` are present, the Bearer value wins (§7) — the door has one credential lookup for every wire (`auth.keys.require_client_key`). **Always dropped from the engine-forwarded headers** — like `authorization`, it is a client-side credential and must never reach an engine host; since Phase 2 `x-api-key` sits in `_DROP_REQUEST_HEADERS` to make that so, and the engine's own key comes from `build_client`'s protocol-aware injection instead. |
| `Authorization: Bearer sk-lr-…` | Accepted as the alternative credential — this is what Claude Code sends via `ANTHROPIC_AUTH_TOKEN`, so Phase 2's door is already usable by Claude Code before Phase 7 lands `x-api-key` acceptance. Engine-side it is already stripped. |
| `anthropic-version` | Forwarded verbatim; **not validated** by the router (each engine polices its own compat). Its *presence* is the switch on `GET /v1/models`, and since #64 it selects the **door** rather than only the shape: listing shape, retrieve shape *and* retrieve candidacy, and the envelope a router-raised error at that path renders in — `proxy.router.protocol_for_request` is the single source (mounted path plus this one header case), closing #192 comment 5017's gap 2. |
| `anthropic-beta` | Forwarded verbatim both directions (feature flags are engine-side facts). |
| everything else (`anthropic-dangerous-direct-browser-access`, …) | Forwarded as today; response headers (`anthropic-ratelimit-*`, …) pass back through `_response_headers` unchanged. |

## 4. Engine-side credentials (protocol-aware)

`Server.engine_api_key_enc` (the server's own upstream key, §storage) is injected outbound. Today that is
always `Authorization: Bearer <key>`. For the Anthropic wire the injection moves behind a `WireAdapter`
hook `engine_auth_headers(key)`:

- **openai** wire → `Authorization: Bearer <key>` (byte-identical to today).
- **anthropic** wire → `x-api-key: <key>` **and** `Authorization: Bearer <key>` (LM Studio's Anthropic
  compat authenticates via `x-api-key`; llama.cpp `--api-key` checks `Authorization`; injecting both lets
  one stored key serve either engine convention).

Tunnel mode keeps working unchanged: headers travel with the request down the tunnel and the agent relays
them (the agent never stores the key).

## 5. Response contract (success)

- Byte-for-byte pass-through of engine bodies (JSON or SSE) and status codes — the #192 relay, already
  acceptance-tested; no usage injection on this wire (§6).
- **Model echo:** `_passthrough_json` rewrites the top-level `model` field. On the OpenAI wire it stays
  *resolved concrete* (today's behavior, useful when a profile picked the copy). On the Anthropic wire it
  echoes the **requested name** — the client-visible alias — so Claude Code sees its own model string back.
  The echo governs 2xx **JSON** responses only: streams relay byte-for-byte, so mid-stream frames
  (`message_start`) carry the model string the *engine* was given — the concrete id it hosts.
- Engine-produced error bodies (4xx/5xx) pass through untouched: an Anthropic-speaking engine already
  answers in the Anthropic envelope, and the router does not rewrite another API's errors.

## 6. Streaming contract

- The full Anthropic event sequence relays unchanged: `message_start` (with the nested `usage` the scanner
  reads), `content_block_start/delta/stop` (text / `input_json_delta` / `thinking_delta` /
  `signature_delta`), `message_delta` (final `output_tokens`), `message_stop`, `ping`, and engine-emitted
  `error` events.
- Keep-alive on upstream silence stays the existing SSE **comment** injection (`: …` frames) — comments are
  no-ops to Anthropic SDKs and are not part of any event.
- Mid-stream upstream failure: the stream ends where the engine stopped (identical to the OpenAI wire
  today). If the engine emitted an Anthropic `error` event before dying, it relayed. The router
  **synthesizes no error events** in v1.
- Client disconnect keeps the existing cancel semantics (#169), and since #322 they cover the
  dispatched attempt too: a non-streaming request whose client goes is closed at the engine and its
  slot returns at once, and a streamed one is ended by the web server cancelling the response task,
  exactly as on the OpenAI wire. The ledger class is `client_cancelled` in both phases, and it is
  out of the fault aggregates (#321).
- `_USAGE_INJECT_PATHS` stays OpenAI-only: Anthropic streams carry usage in their own events, so this wire
  gets no `stream_options` injection and no usage-event suppression (#192 decision, restated).

## 7. Error envelope (router-generated errors only)

Router-raised errors on Anthropic routes render in the Anthropic shape
`{"type":"error","error":{"type":…,"message":…}}`. Mechanism (realized in Phase 7): the raise
sites stay protocol-agnostic — auth, queue, rate cap and routing all share these conditions —
and the app's exception handler resolves which wire the request speaks
(`proxy.router.protocol_for_request` — the mounted path via `protocol_for_path`, single source of truth
`_ENDPOINTS`, plus the `anthropic-version` case on `/v1/models*`), selecting the per-wire renderer on
the error (`to_response` vs `to_anthropic_response`). OpenAI-door rendering is untouched. Engine-served
errors bypass this table (they are pass-through, §5).

The Anthropic shape is canonical: `type` + `message` only — `code`/`param` have no slot, the
message text carries the detail. Any router 503 (`model_unavailable`, `model_warming`,
`model_load_failed` #312 and `model_swap_cooldown` #333: capacity the caller should wait on,
`Retry-After` in the envelope's
headers) reads as 529 `overloaded_error` with `Retry-After` preserved; other
router 5xx collapse to 500 `api_error`, unmapped 4xx to 400 `invalid_request_error`. The header
survives the collapse, because #312's rule is about the header and not the status — which is what
carries #805's queue hint onto this wire.

| Router condition (OpenAI-wire today) | Anthropic rendering |
|---|---|
| 401 `missing_key` / `invalid_api_key` | 401 `authentication_error` |
| 403 `ip_not_allowed` (§11 allow list) | 403 `permission_error` |
| 404 `model_not_found` — genuinely unknown model **or cross-protocol request** (#192: protocol mismatch is invisible candidacy; the #32 unknown-vs-unavailable classification is reused) | 404 `not_found_error` |
| 503 `model_unavailable` + `Retry-After` (#32: model lives only on a currently unavailable server) | 529 `overloaded_error`, `Retry-After` preserved |
| 504 `queue_timeout` + `Retry-After` (#805: the fleet line's drain at the end of `queue_wait_timeout_s`, and no header where nothing was measured to project from) | 500 `api_error`, `Retry-After` preserved — this wire's error vocabulary has no 504 slot, so any router 504 collapses here, including `upstream_timeout` (#432), which carries no header |
| 413 body cap | 413 `request_too_large` |
| 502 `response_too_large` — the engine's answer is over `max_response_body_bytes`, so the router refuses it rather than holding it (#266) | 500 `api_error` with the same message: this wire's error vocabulary has no 502 slot, so any router 5xx outside the overload mapping collapses to `api_error` |
| 400 malformed JSON / missing required key (§2) | 400 `invalid_request_error` |
| 400 `capability_not_supported` (#64: every authorized candidate answers `false` for a capability the request needs — see §11a; raised before any candidate is contacted, so the engine never gets a request it would reject) | 400 `invalid_request_error`, message names the capability and why the request needed it |
| 429 per-key rate cap | 429 `rate_limit_error` |
| router-internal failure (500) | 500 `api_error` |

An engine's own cold-model `503 + Retry-After` is engine-served, therefore pass-through, not remapped.

Credential acceptance (landed with this phase): the doors take the router key in
`Authorization: Bearer` **or** Anthropic-style `x-api-key` — Claude Code works with zero
client-side reconfiguration. Bearer keeps precedence when present; either way the credential
never reaches an engine host (§3 drop list). `anthropic-version`/`anthropic-beta` ride through
to the engine untouched (§3), asserted in the Phase 7 acceptance.

## 8. Usage → RequestLog columns (Phase 5)

The cost plumbing (#159/#162) already understands Anthropic spellings; Phase 5 makes the mapping explicit
by moving usage extraction behind a `WireAdapter.usage(payload)` hook (the stream side is already the
adapter's scanner):

| Anthropic usage field | RequestLog column |
|---|---|
| `input_tokens` | `prompt_tokens` |
| `cache_creation_input_tokens` | added into `prompt_tokens` (charged at the base in-price) |
| `cache_read_input_tokens` | `cached_tokens` (charged at the #162 cached price) |
| `output_tokens` | `completion_tokens` |

Documented approximation: Anthropic prices cache *writes* at a 1.25× premium, which the router's two-price
model (base in / cached in) cannot express — cache writes are billed as ordinary input. `None` stays
`None` when a field is unreported (#66 discipline: never a fabricated 0).

## 9. `POST /v1/messages/count_tokens`

- Routed as a normal request: eligibility (protocol-filtered), warm gate, queue/slots, failover — counting
  is exact only when the model is resident, which is the warm gate's whole point. Candidates lacking the
  route (`404`/`405` ∈ `_UNSUPPORTED`) fail over like any missing endpoint (`retry_on_missing=True`).
  Implementation detail (Phase 5): a count does no inference and never loads a JIT model, so on a
  single-model server the gate's 1-token probe rides the Messages **generation** route; the count request
  itself follows only once the model is resident.
- If **no** candidate serves the endpoint, the router answers with a documented heuristic estimate:
  `input_tokens = max(1, ceil(chars / 4))` over the serialized string content of `system`, `messages`
  (including tool results), and the `tools` JSON schemas — enough for context-budget UIs, explicitly not
  billed data. The response is `{"input_tokens": N, "estimated": true}`.
  (Phase 5 realization: "serialized content" = compact JSON serialization of the three fields.)
- A natively served count relays key-for-key: the §5 echo rewrite applies where the wire's response shape
  has a `model` field — a count response has none, so the router must not inject one (Phase 5).
- **A 200 that answers "no such route" is one** (#231). LM Studio's Anthropic shim mounts the path and
  replies `200 {"error": "Unexpected endpoint or method. (POST /v1/messages/count_tokens)"}`, so
  `_UNSUPPORTED` never sees the gap. On this route only the router reads the shape: a JSON object whose
  top level carries an `error` key. It then behaves exactly like a 404 on this endpoint — the walk
  fails over to the next candidate, the server is remembered as a route gap (#233), and if nothing can
  count, the estimate above stands in. The engine's body is *not* relayed here: a client reading
  `input_tokens` for its context budget would otherwise get an object with no such key and no way to
  tell it from a zero-token count. The attempt row keeps the engine's real 200 and records
  `unsupported_error_body` — the fact is that the engine lied, not that the router failed — and it is
  not a health signal. Nothing is written back to the engine, and the shape is matched, never a
  vendor's message text. **Every other route keeps §7's pass-through unchanged**, LM Studio's error
  bodies included.
- The estimate response logs a normal completed RequestLog row with token columns `None`: a response-side
  estimate must not pollute usage/cost analytics (#66). It sits next to the engines' own gap attempt rows
  (`unsupported_endpoint`, or #231's `unsupported_error_body`), and credits no server. Since #617 the row
  carries `error_class = router_estimate`, which is what keeps it out of *served*: it is a request that
  happened — the caller was answered and waited — and an answer no engine gave, so it counts in the traffic
  totals and in no served count, no latency mean, and no machine's error column.
- Landscape: llama.cpp and vLLM serve the endpoint natively; Ollama 0.14 does not → estimate path; LM
  Studio answers the path without counting (#231) → also the estimate path.

## 10. Model-name alias mapping — **profiles as aliases** (no new schema)

Claude Code requests `claude-*`-style names; engines host concrete ids. Decision: use the existing
virtual-profile machinery (#82/#141/#168) as the alias surface — zero migration, zero new routing code.

- Operators bake profiles whose **name is the alias** (`claude-sonnet-4-5-20250929` — valid profile slug
  `[A-Za-z0-9_.-]`), with a pool of concrete routable ids. Bake them via REST, web settings, config
  export, or MCP as usual.
- Resolution is already exactly what aliases need (post-#192 it is protocol-filtered): bare name resolves
  concrete-model-first, then accessible profile (own-profile preferred, else unambiguous); qualified
  `<owner>/<profile>` pins to that owner's alias. Pool ranking/stickiness (#82) then chooses the concrete
  copy per server, and pool models on **Anthropic-ineligible servers are invisible** to Anthropic requests.
- The §5 echo rule makes the alias round-trip clean: Claude Code sends `claude-sonnet-4-5-…`, gets it
  back, while RequestLog records the concrete resolved id for analytics (#33).
- Listing asymmetry (decision): `GET /v1/models` in Anthropic shape lists **concrete ids only**. Profiles
  are user constructs with namespacing semantics, not engine models; the alias recipe is documented for
  the snippet (`ANTHROPIC_MODEL` may name either a concrete id or a fleet-baked profile alias). Surfacing
  profile names in the listing is a follow-up if model pickers turn out to need it.

The recipe in practice — ordinary profile calls, nothing Anthropic-specific (baked via REST here; web,
config export, or MCP work the same):

```bash
curl -s -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$BASE/admin/api/v1/virtual" \
  -d '{"name": "claude-sonnet-4-5-20250929", "strategy": "any",
       "entries": ["gpu-box/claude-3-5-sonnet-latest", "gpu1/llama-3.1-70b"]}'
```

Claude Code then works with **zero client-side renaming**: it asks for `claude-sonnet-4-5-20250929`,
the pool pick lands on a concrete copy on an Anthropic-capable server, and every answer — generation
and `count_tokens` alike — resolves through the same alias, with the engine only ever seeing the
concrete id. Phase 6 acceptance: `test_profiles_act_as_claude_aliases_end_to_end`.

## 11. `GET /v1/models` — Anthropic listing shape

Shape selected by the **presence of the `anthropic-version` request header** (Anthropic SDKs send it on
every request; OpenAI clients never do — the OpenAI listing is byte-identical for every existing client).

```json
{"data": [{"type": "model", "id": "<namespaced public id, `server/model`>",
           "display_name": "<engine-side model id>",
           "created_at": "<ISO-8601, when the router last saw the model>",
           "capabilities": {"tools": true, "vision": false}, "context_length": 131072,
           "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["text"]}}],
 "has_more": false, "first_id": "<first id>", "last_id": "<last id>"}
```

Scope: concrete models on servers that are authorized **and anthropic-eligible** (`protocols_json`
contains `anthropic`) — the same visibility rule as routing, so a server not routable on this wire never
appears in the listing. Empty listing → `{"data": [], "has_more": false, "first_id": null, "last_id":
null}`. No pagination in v1 (`has_more` always false).

`capabilities`, `context_length` and `architecture` ride on every entry of **both** shapes (#64 step 4,
#800). The first two are read for the door being served — the operator's declared tag over that door's
probe observation over the engine's floor (#85). `architecture` is the engine's own modality object —
`input_modalities` / `output_modalities` in the spelling vLLM and Ollama clients read — repeated so this
listing answers the modality question `GET /v1/models/{id}` has always answered (#800).

A qualified id reports its own server's values. An id several machines answer for — a profile's pooled
entry on the OpenAI door, a bare id asked of retrieve — reports what **every** one of them offers: a
capability is `true` only when every host that answered claims it and `false` when any host denies it,
a modality is listed only when every member published it (`[]` when they share none, which is an answer
rather than silence), and the window is the **smallest** across hosts because routing does not narrow by
context (#64 comment 5018, the pattern #800 extends to the other two). So `{}` and `null` still mean
"nobody has said", never "cannot", and a promise the entry does make is one no answering machine breaks.

That makes the entry deliberately stricter than the hot path, which reads each candidate on its own
(#64 comment 5206): an image sent to a pool whose entry does not list `image` is still routed to the
member that can read it. What the entry stops doing is promising that outcome, because a caller cannot
see which member will answer (#800). See §11a for what this door can and cannot claim.

`GET /v1/models/{id}` retrieve honours the same header as **shape and filter** (#192 comment 5017's gap
1 *and* 2, closed by #64): a model hosted only on OpenAI-only engines answers 404 here exactly as it is
absent from the listing, and a virtual profile — deliberately omitted from this listing — is not
retrievable on this door either.

## 11a. Capability shapes per door (#64, #192)

The same *need* arrives as different JSON on the two wires, and one need has no shape at all on this
door. `proxy/requirements.py` reads the door's own spelling, and the extracted flag is then applied to
each candidate's effective view (§7's refusal, docs/api.md §4). Nothing is inferred from a model's name.

| What the request needs | OpenAI door | This door | Flag required |
|---|---|---|---|
| tool calling | `tools` (or legacy `functions`) present, or a `tool_choice` / `function_call` that is not an off-spelling | `tools` present, or `tool_choice` set to anything but an off-spelling — an object naming a tool counts, because it forces a call | `tools` |
| image input | parts typed `image_url` / `image` / `image_path` (also the bare-key form engines accept), `/v1/images/variations`, `/v1/images/edits` | content blocks of type `image` **and** `document` — a PDF block is multimodal an image-blind model cannot read | `vision` |
| audio | parts `input_audio` / `audio_url` / `audio`, `modalities: ["audio"]` or an `audio` object asking for audio out, the three `/v1/audio/*` routes | content block `audio` | `audio` |
| embeddings | the `/v1/embeddings` route itself | **no endpoint on this wire** | `embedding` (never required here) |
| reasoning / thinking | `reasoning_effort`, `reasoning` as a string or `{enabled: true}` / `{effort: …}`, or a borrowed `thinking` toggle | `thinking` — `{"type": …}` other than an off-spelling, `budget_tokens` above 0, or `true` | `reasoning` |
| structured output | `response_format` of type `json_schema` / `json_object`, or the Responses API's nested `text.format` with one of those; a bare `"json"` or `{"type": "text"}` is JSON *flavour*, not a schema, so it requires nothing | **no shape exists** — a client wanting schema-shaped JSON declares a tool and forces `tool_choice`, so the need arrives as `tools` | `structured_output` (never required here) |

An off-spelling is `none` / `disabled` / `off` / `false`: a toggle that says "not asking for this"
requires nothing. Nesting is scanned two levels deep — a message's content list and a `tool_result`'s
own content list, because a screenshot returned by a tool is still image input the model must read.

What that means in practice, from this door:

- **`embedding` is denied here by a wire rule, not an engine's answer.** The probe records
  `embedding: false` for every `anthropic` observation, because the Messages API has no embeddings
  endpoint — so a fingerprinted server denies it however its engine's floor claims, and the same rows
  answer `embedding: true` on the OpenAI door. An operator's `declared` tag still outranks that
  (precedence is declared > door > floor, comment 5206), but nothing routable follows from it here:
  there is no embeddings route on this wire to serve, so the flag is inert on this door and only
  meaningful on the OpenAI one.
- **Structured output is never required on this door.** Requiring it would exclude every Anthropic
  model on the fleet, since no client can express it; the need arrives as `tools` instead. A declared
  `structured_output: false` still excludes that model from an OpenAI-door request that needs it.
- **Capabilities are read from the wire's own shapes.** A live oMLX `messages` answer carrying content
  blocks of `type: "thinking"` is the evidence these shapes differ from the OpenAI body; the router
  relays them and does not translate.
- **A denial is the router's answer, not an engine's.** Every authorized candidate answering `false` for
  a required flag is refused with 400 `invalid_request_error` before any candidate is contacted, so the
  request-log row has no `server_id` and the client is told which capability it lacked instead of an
  engine's opaque "unsupported task type". An absent key is *unknown*, not denied: that candidate stays
  eligible and ranks last (#64 comment 5206's decision 2).

## 12. Phase → commit map (each commit names #163)

1. **Design pass** — this document. ✅
2. **Mount the door:** ✅ `POST /v1/messages` route (streaming worked immediately via #192), Anthropic-shape
   `GET /v1/models` switch (and the same eligibility rule applied to both listing shapes), `x-api-key` added
   to `_DROP_REQUEST_HEADERS`, engine-credential injection moved behind `WireAdapter.engine_auth_headers`
   (warm probe and discovery battery threaded too), and the per-wire response echo via
   `WireAdapter.echo_model` — profile aliases round-trip through the live route. End-to-end tests drive the
   *mounted* routes (the dark-route test flipped to a live 401-before-routing assertion).
3. **Streaming acceptance:** ✅ `ping` relay, engine `error`-event relay, tool-delta (`input_json_delta`)
   frames, and bare SSE comment heartbeats all relay byte-for-byte; keepalive comments inject ahead of the
   first event without corrupting the relay (`: keep-alive` frames strip exactly); disconnect/abort semantics
   carry over unchanged (proved through the mounted route against a slow engine). The one production piece:
   the dying-stream terminal frame became a wire hook — `WireAdapter.stream_error_event` (OpenAI keeps its
   shipped event; the Anthropic wire answers `None`, so a dying engine ends the stream where it stopped).
4. **Field pass-through acceptance:** ✅ `_Endpoint.required_fields` (descriptor-level thin
   validation: presence of `messages` + `max_tokens` next to the existing `model` rule — OpenAI
   endpoints keep their shipped empty set); a full envelope (cache_control system blocks, tool
   schemas, `tool_choice`, `tool_use`/`tool_result` history, a signed thinking block, `metadata`,
   `stop_sequences`, sampling params) reaches the engine byte-identically and is echoed back
   field-for-field; bodies missing a required field 400 `invalid_request_error` before routing,
   engine untouched. (LM Studio live check deferred to Phase 8.)
5. **`count_tokens`** + the §8 usage-mapping hook + estimate fallback with its logging discipline:
   ✅ the route joins `_ENDPOINTS` / `_WARM_GATE_PATHS` / chat family (probe rides the Messages
   generation route, §9); native answers relay key-for-key with no injected `model`; exhausted
   endpoint-missing attempts yield `{"input_tokens": max(1, ceil(chars/4)), "estimated": true}`
   plus a token-NULL 200 row crediting no server (§9, #66). §8 landed as `WireAdapter.usage` —
   the non-stream row now reads through the wire adapter, and both the OpenAI-era helpers and the
   Anthropic fold (`cache_creation_input_tokens` → prompt) are exercised per wire.
6. **Aliases:** tests pinning the profile-as-alias recipe end-to-end (Claude-style name → profile →
   concrete engine copy, echo rule, protocol filtering), docs for the recipe. No new machinery expected;
   if tests expose a gap, fix it here. ✅ bare and qualified resolution, engine-side rewrite, §5 echo
   (JSON only — count responses carry no model field), in-pool protocol invisibility, and the #33 row
   discipline all pinned by `test_profiles_act_as_claude_aliases_end_to_end`; recipe block added to §10.
   No gap found — no routing code changed in this phase.
7. **Anthropic error envelope** (§7 renderer + mapping table), `x-api-key` credential acceptance,
   `anthropic-version`/`anthropic-beta` pass-through assertions. ✅ status-driven renderer
   (`OpenAIAPIError.to_anthropic_response`, door resolved from `_ENDPOINTS` via
   `protocol_for_path` — raise sites untouched), 503→529+Retry-After and the 5xx→500 collapse,
   canonical shape without `code`/`param`, engine bodies still relayed verbatim, `x-api-key`
   accepted as a client credential on all proxy doors (Bearer precedence kept), live acceptance
   incl. the paired OpenAI-door rendering-stays-shipped assert.
8. **Snippets + docs:** `snippets.py` Claude Code text switches to the router-direct native path (the
   shim text is removed outright — this is *why* the ticket exists); `docs/api.md` gains the Anthropic
   surface; live validation on real engines (an LM Studio host ≥0.4.1, whose restart was tracked in #190,
   and an oMLX host after its native-Anthropic check). No load on non-owned servers.
   ✅ snippets rewritten (env-var pins, no install step; `litellm` now appears nowhere in the
   repo outside the pinning test), `docs/api.md` §10 added — door, protocol visibility,
   credentials, alias echo, dual listing incl. the deliberate retrieve-shape gap,
   `count_tokens`, per-door envelopes — with §1 table rows and a §7 pointer.
   ✅ live validation on real engines, own servers only. An LM Studio host is
   protocol-discovered as `[anthropic, openai]` and the mounted door relays it: a non-streaming
   `POST /v1/messages` answered 200 with a proper Anthropic envelope (`stop_reason: "max_tokens"`,
   `usage.input_tokens` 7 / `output_tokens` 16 / `cache_read_input_tokens` 0) and echoed the qualified name
   the client asked for. The requestlog row carries prompt 7 / completion 16 / cached 0 on that host, so
   §8's usage fold is confirmed against a real engine rather than only the mock. An oMLX 0.7.2 host is
   likewise discovered as `[anthropic, openai]`; no round-trip was run there because the
   host is single-model and the request would have loaded a 26B model — the protocol verdict is the
   evidence. ⏳ still open: the third engine leg was never run — that host has since been retired (#190).
   ⚠️ one gap the validation exposed, filed as **#231** for a policy call rather than fixed here: LM
   Studio's shim answers `POST /v1/messages/count_tokens` with **HTTP 200 and an error body**
   (`{"error": "Unexpected endpoint or method. (POST /v1/messages/count_tokens)"}`), so §9's
   endpoint-missing rule (404/405/406/501) never fires — the estimate is not returned, the client gets a
   body with no `input_tokens` to read, and the requestlog keeps a usage-less 200 row crediting the server.

Push gate: a full `make check` before each push of a phase group (the ticket's "full `make check` gate
before the series pushes").

## 13. Explicit non-goals for v1

Cross-protocol translation (any direction); hosted Anthropic / cloud upstreams (#57); `?beta=true`
endpoint semantics; inventing engine features or re-validating engine-owned fields; usage injection on
the Anthropic wire; synthetic mid-stream error events; caching/heuristic token accounting beyond the §9
estimate; surfacing profile names in the model listing.
