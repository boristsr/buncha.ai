# Anthropic Messages API front door

**Status: shipped.** The router mounts `POST /v1/messages` and `POST /v1/messages/count_tokens` on
the same `/v1` origin as the OpenAI routes, plus an Anthropic-shaped `GET /v1/models` selected by the
`anthropic-version` header. Clients such as Claude Code work by pointing `ANTHROPIC_BASE_URL` at the
router.

This page is the design record for that door (#163). Cross-protocol body translation is deliberately
**not** supported: an Anthropic client needs an Anthropic-speaking engine. Related work: #192
(engine adapters, protocol discovery and wire adapters), #90, #50, #57, #231.

## 0. Ground rules

- **Same-protocol pass-through.** The router queues, prioritizes, fails over, and accounts usage; it
  does not translate request or response bodies.
- **Support what the engine supports.** The router invents no engine features and validates only what
  is needed to reject bodies that cannot be requests.
- **No third-party shim advice.** Engines without an Anthropic endpoint are not routable on this
  protocol.
- **Protocol-filtered eligibility** is shared with the OpenAI wire: a server is a candidate only when
  its origin speaks the requested protocol, otherwise the request gets a normal 404.

## 1. Endpoint surface

| Client endpoint | Serves | Notes |
|---|---|---|
| `POST /v1/messages` | Messages generation, streaming and non-streaming | Same warm gate, queue, failover, and SSE relay as the OpenAI routes. |
| `GET /v1/models` | Model listing | Anthropic shape when the `anthropic-version` header is present (§11). |
| `POST /v1/messages/count_tokens` | Token counting | Routed like a normal request; heuristic estimate fallback (§9). |

The client base URL is the router root: the Anthropic SDK and Claude Code append `/v1/...`
themselves. Query strings are not part of routing or forwarding; for example
`/v1/messages?beta=true` is matched by path and forwarded as `/v1/messages`. Use the
`anthropic-beta` header for beta features.

## 2. Request envelope

Thin validation only. Required JSON fields:

- `model` — string
- `messages` — array
- `max_tokens` — number

Everything else is forwarded unchanged and unparsed: `system`, `tools`, `tool_choice`, sampling
parameters, `stop_sequences`, `thinking`, `metadata`, `service_tier`, `stream`, and future fields.
Deep validation is the engine's job. Malformed JSON or a missing required field returns `400` in the
Anthropic error envelope (§7).

The request body cap is `max_request_body_bytes` (64 MiB), or the tighter keyless cap under
`allow_anonymous_access`; both return `413` in this door's envelope.

**Model field asymmetry:** the engine receives the resolved concrete model id it hosts; a successful
JSON response echoes the name the client requested, so alias/profile names round-trip cleanly (§5).

## 3. Client headers

| Header | Behaviour |
|---|---|
| `x-api-key` | Accepted as the client credential. Stripped before the engine hop. |
| `Authorization: Bearer sk-lr-…` | Also accepted (Claude Code sends this via `ANTHROPIC_AUTH_TOKEN`). Bearer wins when both are present. Stripped before the engine hop. |
| `anthropic-version` | Forwarded verbatim, not validated. Its presence selects the Anthropic door on `/v1/models*`: listing/retrieve shape, retrieve candidacy, and router-error envelope. |
| `anthropic-beta` | Forwarded verbatim in both directions. |
| Other headers | Forwarded as usual; response headers such as `anthropic-ratelimit-*` pass back unchanged. |

## 4. Engine credentials

A server's stored upstream key is injected according to the engine's wire:

- **OpenAI wire:** `Authorization: Bearer <key>`.
- **Anthropic wire:** both `x-api-key: <key>` and `Authorization: Bearer <key>`, so one stored key
  works with engines that accept either convention.

Tunnel mode is unchanged: headers travel through the tunnel and the agent relays them without storing
the key.

## 5. Response contract

- Success bodies (JSON or SSE) and status codes pass through byte-for-byte.
- On a 2xx JSON response, the top-level `model` field echoes the client's requested name on the
  Anthropic wire (the OpenAI wire keeps the resolved concrete id). Streams relay unchanged, so
  `message_start` carries the concrete id the engine was given.
- Engine-produced error bodies pass through untouched. The router does not rewrite another API's
  errors.

## 6. Streaming contract

- The full Anthropic event sequence relays unchanged: `message_start`, content block events
  (`text`, `input_json_delta`, `thinking_delta`, `signature_delta`), `message_delta`,
  `message_stop`, `ping`, and engine-emitted `error` events.
- Keep-alive on upstream silence uses SSE comment frames (`: …`), which Anthropic SDKs ignore.
- If an upstream fails mid-stream, the stream ends where the engine stopped; the router synthesizes no
  error events in v1.
- Client disconnect uses the normal cancel semantics (#169, #322): a queued waiter is dropped, a
  dispatched non-streaming attempt is closed at the engine and its slot returns at once, and the
  ledger class is `client_cancelled` (outside fault aggregates).
- No `stream_options` injection and no usage-event stripping on this wire. Anthropic streams carry
  usage in their own events.

## 7. Error envelope (router-generated errors only)

Router-raised errors on Anthropic routes render in the Anthropic shape:

```json
{"type": "error", "error": {"type": "…", "message": "…"}}
```

Raise sites stay protocol-agnostic; the exception handler picks the wire from the mounted path or the
`anthropic-version` header on `/v1/models*`. Engine-served errors are pass-through.

| Router condition | Anthropic rendering |
|---|---|
| 401 `missing_key` / `invalid_api_key` | 401 `authentication_error` |
| 403 `ip_not_allowed` | 403 `permission_error` |
| 404 `model_not_found` (unknown or cross-protocol) | 404 `not_found_error` |
| 503 `model_unavailable`, `model_warming`, `model_load_failed`, `model_swap_cooldown` | 529 `overloaded_error`, preserving `Retry-After` |
| 413 body cap | 413 `request_too_large` |
| 502 `response_too_large` | 500 `api_error` |
| 400 malformed JSON / missing required field | 400 `invalid_request_error` |
| 400 `capability_not_supported` | 400 `invalid_request_error` naming the missing capability |
| 429 per-key rate cap | 429 `rate_limit_error` |
| Router-internal 500 | 500 `api_error` |

The Anthropic envelope has `type` and `message` only; there are no `code`/`param` slots. An engine's
own 503 with `Retry-After` is pass-through, not remapped.

## 8. Usage to request-log columns

| Anthropic usage field | RequestLog column |
|---|---|
| `input_tokens` | `prompt_tokens` |
| `cache_creation_input_tokens` | added into `prompt_tokens` (charged at base in-price) |
| `cache_read_input_tokens` | `cached_tokens` (charged at cached in-price) |
| `output_tokens` | `completion_tokens` |

Anthropic bills cache writes at a premium the router's two-price model cannot express, so cache writes
are billed as ordinary input. Absent fields stay `None`, never a fabricated `0`.

## 9. `POST /v1/messages/count_tokens`

- Routed like a normal request: protocol-filtered eligibility, warm gate, queue/slots, failover.
  A candidate missing the route fails over like any excluded endpoint.
- If no candidate serves the endpoint, the router returns a documented heuristic estimate:
  `input_tokens = max(1, ceil(chars / 4))` over the compact JSON serialization of `system`,
  `messages` (including tool results), and `tools`, with `{"estimated": true}`. This is not billed
  data.
- LM Studio can answer the path with HTTP 200 and an error body containing `Unexpected endpoint or
  method`. On this route the router treats a top-level `error` object like a missing endpoint, fails
  over, remembers the route gap (#233), and falls back to the estimate. The attempt row records the
  engine's 200 and `unsupported_error_body`.
- An estimate logs a normal completed row with token columns `None` and
  `error_class = router_estimate`, so it counts as traffic but not as served usage or latency.
- Native support today: llama.cpp and vLLM. Ollama 0.14 and LM Studio use the estimate path.

## 10. Model-name aliases via virtual models

Use the existing virtual-model machinery as the alias surface; there is no Anthropic-specific schema.

- Create a profile whose name is the Claude alias (valid profile slug), with concrete routable models
  as entries.
- Bare names resolve concrete-model-first, then an accessible profile; qualified
  `<owner>/<profile>` pins to that owner's alias. Protocol-filtered eligibility keeps
  Anthropic-ineligible members invisible to Anthropic requests.
- The §5 echo rule makes JSON responses come back under the alias name while request logs record the
  concrete resolved id.
- Anthropic-shaped `GET /v1/models` lists concrete ids only; profiles are not listed.

Example via REST:

```bash
curl -s -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$BASE/admin/api/v1/virtual" \
  -d '{"name": "claude-sonnet-4-5-20250929", "strategy": "any",
       "entries": ["gpu-box/claude-3-5-sonnet-latest", "gpu1/llama-3.1-70b"]}'
```

Claude Code can then request `claude-sonnet-4-5-20250929` without client-side renaming.

## 11. `GET /v1/models` in Anthropic shape

The presence of the `anthropic-version` header switches the response shape:

```json
{"data": [{"type": "model", "id": "<server/model>",
           "display_name": "<engine-side model id>",
           "created_at": "<ISO-8601>",
           "capabilities": {"tools": true, "vision": false},
           "context_length": 131072}],
 "has_more": false, "first_id": "<first id>", "last_id": "<last id>"}
```

- Scope: concrete models on servers authorized for the caller and Anthropic-eligible
  (`protocols_json` contains `anthropic`). Empty results use `[]` and null `first_id`/`last_id`.
- No pagination in v1 (`has_more` is always false).
- `capabilities` and `context_length` are present on both shapes; `{}` and `null` mean "not
  advertised", never "cannot". A bare id reports what every answering host agrees on: a capability is
  claimed only when every answering host claims it, denied when any host denies it, and absent while
  any host has not answered. The context window is the smallest across hosts.
- `GET /v1/models/{id}` honours the same header as shape and candidacy: an OpenAI-only model or a
  virtual profile returns 404 on this door.

## 11a. Capability shapes per door

`proxy/requirements.py` reads the request's need from the wire's own shape and applies it to each
candidate's effective view. Nothing is inferred from a model's name.

| Need | OpenAI door | Anthropic door | Required flag |
|---|---|---|---|
| Tool calling | `tools` or legacy `functions`, or an active `tool_choice` / `function_call` | `tools`, or an active `tool_choice` | `tools` |
| Image input | `image_url` / `image` / `image_path` parts, image variation/edit routes | `image` and `document` content blocks | `vision` |
| Audio | `input_audio` / `audio_url` / `audio`, audio-output modalities, audio routes | `audio` content block | `audio` |
| Embeddings | `/v1/embeddings` | no endpoint on this wire | `embedding` (never required here) |
| Reasoning | `reasoning_effort`, `reasoning`, or `thinking` toggle | `thinking` type, `budget_tokens > 0`, or true | `reasoning` |
| Structured output | `response_format` schema/object or Responses `text.format` | no such shape (expressed as tools) | `structured_output` (never required here) |

Off-spellings (`none`, `disabled`, `off`, `false`) require nothing. Nesting is scanned two levels deep
so a screenshot returned by a tool still requires image support.

On this door:

- `embedding` is denied by the wire itself (no endpoint) regardless of engine claims or declared tags.
- `structured_output` is never required; a schema-shaped need arrives as `tools`.
- If every authorized candidate answers `false` for a required flag, the router returns `400
  invalid_request_error` before contacting an engine. An absent key is unknown, not denied: that
  candidate stays eligible and ranks last (#64).

## 12. Implementation map

- `proxy/router.py` mounts the Anthropic routes and shares `_handle` with the OpenAI door.
- `proxy/wire.py` supplies the Anthropic wire adapter: path pass-through, engine auth headers, usage
  scanning, and model echo.
- `proxy/protocols.py` probes which wires an origin answers; `Server.protocols_json` stores the
  result and `proxy/eligibility.py` filters candidates by the request's protocol.
- `tests/test_anthropic_passthrough.py` is the acceptance suite, including live and mocked engine
  cases.

## 13. Non-goals for v1

- Cross-protocol body translation in either direction.
- Hosted Anthropic/cloud upstreams (#57).
- `?beta=true` endpoint semantics.
- Inventing engine features or re-validating engine-owned fields.
- Usage injection on the Anthropic wire.
- Synthetic mid-stream error events.
- Token accounting beyond the §9 estimate.
- Surfacing profile names in the model listing.
