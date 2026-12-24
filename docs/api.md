# API surface

What the router's `/v1` API implements, what it deliberately does not implement, and how it handles
engines that lack an endpoint. The router is a **proxy**, not an engine: it accepts and routes requests
to the engines you register; success depends on the engine behind the model.

Client surface only. For configuring the router, see [`admin-api.md`](admin-api.md).

## 1. Supported endpoints

| Endpoint | Body | Notes |
|---|---|---|
| `POST /v1/chat/completions` | JSON | Streaming and non-streaming. |
| `POST /v1/completions` | JSON | Legacy text completions. |
| `POST /v1/embeddings` | JSON | |
| `POST /v1/responses` | JSON | Responses API, including `previous_response_id` chains (§6). |
| `GET /v1/responses/{id}` | — | Retrieve; routed to the server that produced the response. |
| `DELETE /v1/responses/{id}` | — | Delete, including the router's routing record. |
| `POST /v1/responses/{id}/cancel` | — | Cancel a background response. |
| `POST /v1/responses/compact` | JSON | Compaction; a `previous_response_id` pins it to the owning server. |
| `GET /v1/models` | — | Namespaced catalog: `server/model` and `username/profile`. Omits models blocked by availability control (#99). Entries carry `capabilities`, `context_length`, and `architecture`; OpenAI entries also carry `reasoning_levels` (§5). An `anthropic-version` header selects the Anthropic shape (§10). Under `allow_anonymous_access`, a keyless caller sees only models on servers shared with everyone, with no profiles. |
| `GET /v1/models/{model}` | — | Retrieve one model from the router's catalog, in the caller's door shape. `anthropic-version` selects Anthropic shape and Anthropic-only candidacy (#192, #64). Reports the same `capabilities`, `context_length`, `architecture`, and `reasoning_levels` as the listing. |
| `POST /v1/images/generations` | JSON | |
| `POST /v1/images/variations` | JSON | |
| `POST /v1/images/edits` | multipart | File part forwarded byte-for-byte. |
| `POST /v1/audio/speech` | JSON | JSON in, audio out; body untouched. |
| `POST /v1/audio/transcriptions` | multipart | |
| `POST /v1/audio/translations` | multipart | |
| `POST /v1/moderations` | JSON | `model` optional (§4). |
| `POST /v1/systemone` | JSON | Structured decisions, TypeSafe shape (#913): `state` plus keyed `questions` of `choice` / `noul` / `score`, answered in parallel with probability, confidence, and diagnostics. `model` is required for routing. |
| `POST /v1/decisions` | JSON | Structured decisions on OpenAI's Decisions shape (#913): a list of questions with `name` plus `predicate` or `choices` / `levels`. |
| `POST /v1/messages` | JSON | Anthropic Messages pass-through (#163) — §10. |
| `POST /v1/messages/count_tokens` | JSON | Anthropic token counting; heuristic estimate when no engine serves it — §10. |
| `GET /v1/realtime` (WebSocket) | JSON events | Realtime turn session (#100) — §8. Plain HTTP methods on this path get the 404 below. |

Anything else under `/v1` returns an OpenAI-format 404 with `code: "endpoint_not_supported"`, never
FastAPI's `{"detail": "Not Found"}`:

```json
{"error": {"message": "This router does not support /v1/batches",
           "type": "invalid_request_error", "param": null, "code": "endpoint_not_supported"}}
```

## 2. Not implemented

| Endpoint | Why |
|---|---|
| `/v1/fine_tuning/jobs*`, `/v1/files*`, `/v1/uploads*` | Control plane, not inference. These create long-lived jobs and artifacts on one engine, with no coherent pool-wide routing. |
| `GET /v1/batches`, `/v1/evals*`, `/v1/assistants*`, `/v1/vector_stores*` | Provider-account features, not a router surface over many engines. |

Clients get the 404 above: a clean "this deployment does not offer that".

Realtime is no longer on this list: the router offers its own turn-based text realtime session
(§8). OpenAI's bidirectional audio realtime wire remains unsupported.

## 3. Bodies

**JSON** bodies are forwarded with two edits:

- `model` is rewritten from the public namespaced id (`gpu-box/llama-3-8b`) to the engine's bare id.
- A streamed chat/completions request to a verified family (`lmstudio`, `omlx`) without
  `stream_options` gets `stream_options: {"include_usage": true}` added (#159). The usage-only event
  is stripped before reaching the client. A client that sent its own `stream_options` is untouched.

**Streamed token counts** are read from each door's own events: chat/completions from the usage chunk
(#159); Messages from `message_start` / `message_delta` (§10); Responses from the nested `usage` in
`response.completed` (#224). If the engine never reports usage, prompt, completion, and cached remain
NULL (#66). Responses relays `response.completed` byte-for-byte with no event stripping.

**Generation defaults (#150, #992)** resolve as **request > virtual model > answering model row**. A
value sent by the request is never overwritten; an unset field takes the profile's `params`; anything
still unset takes the model row's stored default (Params page or
`PATCH /admin/api/v1/model-params/{row_id}`). This applies to chat completions, completions, responses,
and compact. Embeddings, images, audio, moderation, decision doors (#913), and Anthropic
`/v1/messages` get no injection; warm-up probes carry none. Request-defining fields (`model`,
`messages`, `input`, `prompt`, `stream`, `previous_response_id`) cannot have defaults.

**Values are opaque (#504).** A stored `reasoning_effort` is checked against neither declared thinking
levels (#502) nor anything else the router knows; an engine error naming an unknown level is relayed
as the engine wrote it. The router checks only that a request asking for thinking has the `reasoning`
capability (§4); a spelling that turns thinking off needs nothing.

**Multipart** bodies forward byte-for-byte with only the `model` part replaced in place. Send `model`
as a plain form field; if absent, the request is rejected with 400.

**Request body size.** `BUNCHA_AI_MAX_REQUEST_BODY_BYTES` (default 64 MiB, runtime-editable) caps
request bodies. `Content-Length` is checked before reading, so oversized requests get `413` without
being buffered:

```json
{"error": {"message": "Request body exceeds the 64 MB limit",
           "type": "invalid_request_error", "param": null, "code": "request_too_large"}}
```

The ceiling is named as `64 MB` at or above 1 MiB and `4 KB` below it (#271); the realtime frame
refusal quotes the same figure. A keyless request under `allow_anonymous_access` is held to
`anonymous_max_request_body_bytes` (default and minimum 1 MiB), when smaller than the general cap:

```json
{"error": {"message": "Request body exceeds the 1 MB limit for requests without a client key",
           "type": "invalid_request_error", "param": null, "code": "request_too_large"}}
```

A request-side refusal writes a ledger row (`413`, `error_class="request_too_large"`,
`server_id` NULL, `model_requested` set to the route; #751). This is the one 4xx class recorded,
because the cap is the router's own protection rather than caller error.

**Every `/v1` route** reads bodies through the same bound. Admin surfaces have a separate fixed
2 MiB ceiling: `POST /admin/api/v1/config` returns 413 `Config document exceeds the 2 MB import limit`
before parsing; settings and model-params forms flash the same limit; every other admin write is
bounded by an ASGI guard (#600).

Tunneled bodies use a run of 4 MB `req_data` frames, so the request setting — not the tunnel frame
cap — bounds them (#268). The router sets `ws_max_size=MAX_MESSAGE_BYTES` itself.

**Malformed tunnel frames** get `{"type": "error", "code": "bad_frame", "id": …}` and the connection
stays up (#265). A frame naming an unknown request id is logged and ignored. "Offline" means the host
went away, not that an agent sent a bad frame.

**Response head limits (#960).** `status` is an integer **200 to 599**. A header name must be RFC
9110's token production; a header value must be printable ASCII plus tab (no CR or LF). A bad `res`
head is refused as `bad_frame`. A `hello` that is not JSON, or not an object, closes with **1008**.

**Response body size.** `BUNCHA_AI_MAX_RESPONSE_BODY_BYTES` (default 64 MiB, boot-only) caps answers
the router holds in memory: non-streaming answers, upstream 5xx bodies kept for failover, verbatim
rejections, cold-model answers, and realtime's buffered read. Streamed answers are not capped by it.
A `Content-Length` above the cap is refused before reading; a chunked body is stopped once the
running total passes it. Over the cap returns:

```json
{"error": {"message": "Upstream answer exceeds the 64 MB limit",
           "type": "upstream_error", "param": null, "code": "response_too_large"}}
```

This is terminal, not a failover trigger: the generation was paid for and there is no body to relay.
The upstream is closed and the slot returned before recording (#264). A tunneled answer counts bytes
the router is holding but has not handed on; a client that stops reading can hit this cap, gets
`502 response_too_large`, and the agent is sent `cancel`.

**`x-priority`** (`high`, `medium`, `low`; default `medium`) is this router's own request header, not
an OpenAI field. It orders a request inside its key's priority band (#402), never above it. Unknown
values, including `anonymous`, read as `medium`; keyless requests ignore it and queue below all
credentialed traffic (#208). Realtime accepts the same header on the upgrade handshake.

## 4. Model resolution

- `server/model` pins to that server's copy.
- `username/profile` resolves a virtual model. Strategies: `any`, `fastest`, `preferred_order` (pool
  order; renamed from `best` in #988, old spelling rejected on write since #1033), or `custom`.
- A bare id matches concrete models first, then a uniquely named shared profile.
- **Prefixes fold; the model half does not (#797).** `box-d/llama-3` reaches `Box-D/llama-3` and
  `ALICE/Fast` reaches `alice/fast`. Exact matches win first, so an id copied from `GET /v1/models`
  is never re-routed. Text after the first slash is the engine id and compares byte-for-byte.
- **Leading slash is a fallback (#981).** The exact string is tried first; only if nothing matches is
  one leading `/` removed and matching retried. Doubled slashes are never collapsed. Normalization
  happens once before conversation identity and pin lookup. On failure, the 404 keeps the caller's
  spelling and suggests the stripped id.
- **Virtual models prefer the last-used model on a server (#82).** Within a server, a profile biases
  toward the model that most recently served successfully there while `last_used_model_ttl_s`
  (default 300 s) has not expired and the model is still offered.
- **Virtual-model defaults (#992):** fields merge **request > profile > answering model row** field
  by field. Profile defaults apply on OpenAI-shaped generation doors only, not Anthropic
  `/v1/messages`, embeddings, images, audio, moderation, or realtime.
- **A virtual model never widens a private key (#712).** Pool entries resolve inside the caller's
  authorization envelope; a `privacy_mode` key only sees its own servers.
- Unknown ids return 404 `model_not_found`. A private key's message names its owner-only restriction
  (#699) without revealing whether anyone else hosts the model.
- A known model whose only hosts are offline/degraded/disabled returns 503 `model_unavailable` with
  `Retry-After` (the shortest wait across unavailable servers; #32). The message says whether nothing
  in the caller's view is online or live machines do not offer the model (#699).
- **Capability-aware routing (#64):** the router reads the requirement from the request's shape
  (`proxy/requirements.py`) and checks each candidate's effective view: declared tag over door
  observation over engine floor (#85). A `false` excludes; an unreported value is unknown and ranks
  last. If every authorized candidate denies a required flag, the router returns 400
  `capability_not_supported` before contacting an engine, naming the flag and why. Resolution order:
  no hosts → 404; hosts unavailable → 503; all deny capability → 400. A `previous_response_id` chain
  is pinned to its holder and refused if that holder denies the capability. Per-door shapes are in
  [`anthropic.md`](anthropic.md) §11a.
- **Availability control (#99):** a server can blocklist, allowlist, or disable models. A blocked
  model is absent from `GET /v1/models`, not retrievable, never routed, and returns 404
  `model_not_found`, never 503. Selections survive re-discovery.
- **`POST /v1/moderations`** works without a resolvable model: if `model` resolves, route normally;
  otherwise every authorized live OpenAI-wire server is a candidate, ordered by normal scoring, and
  the body's `model` value is forwarded untouched. Route-absent answers fail over through all
  candidates (#233). The log keeps the sent model; when none was sent it records the endpoint path.

## 5. When the engine does not have the endpoint

| Engine answer | Router behaviour |
|---|---|
| `503` + `Retry-After` | Cold model (§6); forwarded verbatim and not counted as a server fault. |
| `404` / `405` / `406` / `501` on a proxied endpoint | **Capability gap.** Try the next candidate until one answers (#233). Logged as `unsupported_endpoint`, excluded from the server's health verdict and error rate, and creates no pin. Analytics shows it under `unsupported`, not `errors` (#234). The row carries `gap_reason`: `never_tried`, `route_answered`, `forgotten_version`, `forgotten_refresh`, `forgotten_reset`, or `known`. A remembered gap is skipped before taking a slot, so it logs no attempt row. |
| Every candidate answers capability `false` | Router-generated `400 capability_not_supported` before any engine (#64). |
| Any other `4xx` | Engine's answer forwarded verbatim. Latency sampled, but no success/failure verdict and no pin. |
| Other `5xx` or transport failure | Fail over to the next candidate, counted as an error; at most one failover (§7). |
| `200` with top-level `error` object | Engine lied about having the route (#231, #323). On `/v1/messages/count_tokens`, treat like 404 and fail over; remember the gap; estimate if nobody counts. On other routes, relay the body; if the caller **named the machine**, also record `unsupported_error_body` with `count_error=False` and remember the gap (#233, #340). Not counted in errors; shown under `unsupported` (#234). Streamed answers are never inspected this way. |
| `2xx` / `3xx` | Success: metrics, request log, pin refresh. |

**Forwarded response headers** are an allow-list: `content-type` and `retry-after` only (#267).
Everything else is dropped, including `set-cookie`, `location`, `refresh`, `www-authenticate`,
`access-control-allow-origin`, and hop-by-hop headers. The router adds its own `x-accel-buffering`,
`content-length`, and refusal `Retry-After` where needed.

**Outbound requests drop credentials (#950):** hop-by-hop headers, `host`, `content-length`,
`accept-encoding`, `authorization`, `x-api-key`, and `cookie`. This prevents a browser's `lr_session`
cookie on same-origin `/v1` calls from reaching an engine or tunnel agent. The tunnel protocol and
agent apply the same filter.

### Reasoning output

`reasoning_content` is not a field the router reads or writes; it is relayed inside the engine's body
on the OpenAI door. On the Messages door the same channel is `thinking` blocks and `thinking_delta`
events ([`anthropic.md`](anthropic.md) §5–§6).

A 200 with `content: null` and `finish_reason: "length"` means the model spent its whole token budget
on reasoning (#427). Usage still counts the tokens, and the request is served, not failed. Raise
`max_tokens` or turn thinking off. Neither size cap trims an answer (both refuse instead).

### `reasoning_levels` (#1031)

OpenAI-shaped model entries and retrieve bodies carry:

```json
{"id": "box-d/gemma-4B-it", "object": "model", "owned_by": "box-d", "created": 1766300000,
 "capabilities": {"reasoning": true}, "context_length": 8192, "architecture": null,
 "reasoning_levels": {"levels": ["low", "medium", "high"], "off": true, "default": "medium",
                      "rejected": ["minimal"]}}
```

This is the router's answer, read from the engine's `/props` `chat_template_caps` (#501) and stored
per model row with operator declarations outranking the read (#502).

- `levels`: engine spellings, lowest to highest, without the off-spelling.
- `off`: whether `reasoning_effort: "none"` is evidenced on every host.
- `default`: the level every speaking host names, or `null` if they differ.
- `rejected`: levels any host's template rejects.

For a bare id or pool, the menu reports what every host accepts (#503). `null` means nobody has said
(unprobed or one host silent); `[]` means the template accepts none. `reasoning_effort` is still
forwarded untouched; the router does not validate it (§3). Anthropic shape does not carry this key.

### Route-absent refusals and stored verdicts

If every candidate lacks the route, the router returns:

```json
{"error": {"message": "No authorized server implements /v1/audio/speech for model 'gpu-box/tts'",
           "type": "invalid_request_error", "param": null, "code": "endpoint_not_supported"}}
```

A stored route verdict can be what excluded the candidates (#327). The 404 then names the servers,
says whether the route probe found no such route or the shipped support matrix ruled it out, and tells
the operator to press **Refresh models**:

```json
{"error": {"message": "No authorized server implements /v1/embeddings for model 'gpu-box/bge'. The route probe found no such route on gpu-box; press Refresh models on a server to ask its engine again (#197).",
           "type": "invalid_request_error", "param": null, "code": "endpoint_not_supported"}}
```

```json
{"error": {"message": "No authorized server implements /v1/embeddings. the shipped support matrix (#329) says no such route for strata-host, which is this router's knowledge of those engines' family and version rather than an answer from them; press Refresh models on a server to ask its engine again (#197).",
           "type": "invalid_request_error", "param": null, "code": "endpoint_not_supported"}}
```

A fleet with both kinds concatenates both clauses. Exclusion happens before a slot is taken, so no
load or warm probe is paid for an excluded route. It replaced #311's pass-over with candidacy
exclusion (#327): a request should go to a server that supports the surface.

**Trusted verdicts (#330):** `origin-answer` and `known-by-version` can exclude a host; a `native-read`
inference never excludes (#317) and a source this build does not name proves nothing (#66). Authority
is read from `route_matrix_sources`, not the verdict word.

Limits on a verdict: it must be `unsupported` (not `unmeasured`); the origin's 404 must agree with its
control path (#310); and a route that answers a real request stops excluding anything (#233). An
unkeyed probe's verdict counts the same as a keyed one (#319); `route_matrix_authenticated` reports
which ran. A shipped claim carries its version band, measured host, and date (#329).

**Exception:** a caller that **names the machine** (`gpu-box/llama-3-8b`) asks for that host, so it
is sent there even if the route verdict excludes it. A bare id, the router's sticky pin (`pin_ttl_s`),
and a pool pin are not named-machine requests. A `previous_response_id` turn stays hard-routed (§6).

A model capability refusal is distinct from a route gap:

```json
{"error": {"message": "The model 'gpu-box/tts' cannot serve this request: no authorized server supports tools (the request sends tool definitions)",
           "type": "invalid_request_error", "param": "model", "code": "capability_not_supported"}}
```

A silent engine is unknown, not denied: it remains eligible and ranks last. Set a capability explicitly
with `PATCH /admin/api/v1/model-capabilities/{row_id}`.

Retrieve-style calls (`GET`/`DELETE /v1/responses/{id}`, `GET /v1/models/{model}`) answer 404 directly
when the object does not exist; they do not fail over.

**Retries:** route-absent answers (`404` / `405` / `406` / `501`) cost one round trip and keep walking
through all candidates. Genuine faults (transport failure or pre-stream `5xx`) use first candidate plus
one failover (`_MAX_ATTEMPTS`, #233). Retries happen only before bytes are streamed; each attempt
writes its own ledger row.

**Route-gap memory (`proxy/route_gaps.py`)** remembers `(server, route)` in memory so later requests
skip it. It does not age out (#233). It clears when the engine verdict is re-derived with a changed
family or version (`forgotten_version`), a forced re-probe finds the same engine (`forgotten_refresh`),
the server row is deleted (`forgotten_reset`), or the path answers anything else (`route_answered`).
An accepted edit that could change the engine answer runs a forced re-probe (#328). It is never
persisted, so restarts forget it. The realtime door shares this memory through `/v1/chat/completions`.

**Durable route matrix (#197).** Discovery probes each routed surface once without inference: an
`OPTIONS` reply plus a `POST` naming a model already loaded and asking for no generation (#310). The
result per server and route is `supported`, `unsupported`, or `unmeasured` for the route matrix
(`/v1/completions`, `/v1/responses`, `/v1/embeddings`, `/v1/images/generations`, the three
`/v1/audio` routes, `/v1/moderations`, `/v1/messages/count_tokens`). Shipped `known-by-version` entries
can answer without dialling (#329); the rest are probed. `unmeasured` is never a refusal. Eligibility
reads the matrix (#327): an `unsupported` route removes that host from candidacy. Dispatch itself no
longer consults the matrix; only a named-machine request reaches such a host. The in-process gap
memory remains authoritative for live engine answers and outranks stored verdicts.

A skipped candidate logs nothing, so a `gap_reason` row records an attempt that learned something new
(#234). A gap clears when the engine answers the route with anything other than a gap — served 2xx, 4xx
rejection, or cold-model 503 — and is kept on 5xx or transport failure. A restart resets it to
`never_tried`.

## 6. Responses API state

`previous_response_id` routes to the server that produced the response while that server can take the
turn. The router stores `response_id → (server, key, model)` only — never the response body.

- The chain is honoured only for the same model: bare or server-qualified to the owning server. A
  different model or server starts a fresh request and drops `previous_response_id`.
- Records expire after `BUNCHA_AI_RESPONSE_STATE_TTL_S` (default 3600 s); an expired chain returns 400
  `previous_response_id_not_found`.
- Records are key-scoped; another key gets 404 `response_not_found`.
- `DELETE /v1/responses/{id}` drops the record too.
- A failed turn on a held chain writes a request-log row (#670): 503 `sticky_target_unavailable`, 500
  `server_misconfigured` (#247), and 502 `upstream_error` each write a null-server refusal row with
  `model_requested` as `/v1/responses/{response_id}` and `model_resolved` as the chain's model. The
  machine is named on the row's `relay_server_id`; per-server views exclude refusal rows and report
  it under **Failed chain reads**. A 404 `response_not_found` and 413 `request_too_large` write no row.
- If the owning server cannot serve at all (offline, disabled, owner parked, or model blocked), a body
  carrying its own history may move to another eligible server cold (#355): `previous_response_id` is
  not forwarded, and the next turn records on the new holder. A body carrying only a new turn stays on
  the hard route and gets 503 `sticky_target_unavailable` (or 404 `model_not_found` if blocked).
  `chain_rehome_enabled` (default on) restores the hard route.

`GET /v1/models/{model}` is answered from the router's catalog with `capabilities`, `context_length`,
and `architecture`, using the same helpers as the listing (#800), with no queue slot or upstream call.

## 7. Errors

Router-generated errors use the OpenAI envelope; upstream errors are forwarded unchanged. The Messages
door renders the same conditions in Anthropic's envelope (§10).

| `code` | Status | Meaning |
|---|---|---|
| `missing_key` | 401 | No `Authorization: Bearer` or `x-api-key`. Under `allow_anonymous_access`, keyless HTTP requests are admitted as anonymous, but realtime sockets still return this. |
| `invalid_api_key` | 401 | Key unknown, revoked, disabled, retired by a password change requiring re-login (#288), or owned by a deactivated account (#292). An upgraded realtime socket is closed with this code if its key is revoked. |
| `ip_not_allowed` | 403 | Source address outside `ip_allowlist`; an empty list allows all, a configured list fails closed. |
| `owner_disabled` | 403 | Model hosted only on servers whose owner is deactivated (#292). Not retryable and no `Retry-After`; does not name the owner (#206). A model with another retryable host returns `model_unavailable`. |
| `endpoint_not_supported` | 404 | Path outside the API surface, or no authorized server implements it. Stored verdicts name the excluded servers, source, and **Refresh models** remedy (#327, #330). No slot, probe, load, or engine call. |
| `model_not_found` | 404 | No authorized server hosts the model, or its host blocks it (#99), or a chain's model was blocked. A private key's message names its restriction (#699). |
| `model_unavailable` | 503 | Model cached on a usable server that is offline/degraded/disabled (#32) or tripped (#1111). `Retry-After` gives next retry time; message says whether nothing in view is online or live machines lack the model (#699). |
| `capability_not_supported` | 400 | Every authorized server answers `false` for a required capability (#64). `param` is `model`; no engine was contacted. |
| `model_warming` | 503 | Warm gate refuses because the model is cold or mid-swap on the only server (§6). `Retry-After` present; null-server refusal row; probe attempts recorded separately (#133, #211, #361). |
| `model_load_failed` | 503 | A load attempt failed or timed out (`warm_wait_timeout_s`) and is remembered for `warm_cooldown_s` (#312). Refused before slot, no probe or engine call. `Retry-After` is remaining cooldown. |
| `model_swap_cooldown` | 503 | Router declined a swap on a single-model machine: evicted model within `model_swap_cooldown_s`, or over `model_swap_cooldown_max_swaps` per window (#333). `Retry-After` is remaining hold; no queue time or engine call. |
| `server_misconfigured` | 500 | Stored engine key cannot be decrypted with any accepted key (#247). Names server and remedy; no `Retry-After`; attempt records `decrypt_failed`. |
| `request_too_large` | 413 | Request body over the applicable cap (#208). Refused before routing; writes a null-server row with route as `model_requested` (#751). |
| `response_too_large` | 502 | Engine answer over `max_response_body_bytes` (§3, #266). Never truncated or failed over; attempt names server. Messages door renders 500 `api_error`; realtime sends an error event. |
| `previous_response_id_not_found` | 400 | Chain expired, unknown, owned by another key, or keyless (#208). |
| `response_not_found` | 404 | Unknown or another key's `response_id`; keyless callers own none. Writes no row (#670). |
| `sticky_target_unavailable` | 503 | Chain owner cannot take the turn and the request carries no history to replay (#355). |
| `queue_full` | 503 | Fleet queue at `queue_global_depth` or key at `queue_per_key_depth` (#342). Per-server cap retired (SPEC-R1). Fleet bound carries a drain-estimate `Retry-After`; per-key bound has none (#642). With multiple candidates, a full queue tries the next candidate (#314); `Retry-After` is the soonest measured estimate and is omitted if only an unmeasured floor exists (#548). Message says whether the router queue or this key's line is full (#535). |
| `queue_timeout` | 504 | Waiter still queued after `queue_wait_timeout_s` (plain or family-affinity-held). Carries `Retry-After` from the remaining queue projection when measured (#805); none when nothing was measured. |
| `upstream_timeout` | 504 | Engine was reached but did not begin its answer within `tunnel_head_timeout_s` (tunnel) or `upstream_read_timeout` before first byte (direct, #613). Names the applicable knob; attempt records `upstream_timeout`, not counted as server fault or error. |
| `request_timeout` | 504 | Request's own ceiling (`request_timeout_s`, default 3600) expired (#616, #877). Covers queue wait plus attempts; does not cut a started answer; no `Retry-After`. Null-server row if no machine was asked, else an uncharged `status 0` attempt row. Messages renders 500 `api_error`; realtime error event leaves socket open. |
| `server_offline` | 503 | Server went offline/degraded or was disabled while the request waited (#406), and no other live candidate was available. |
| `db_pool_exhausted` | 503 | Router could not get a DB connection within `pool_timeout` (#395). Returns 503 with `Retry-After: 1`; admin API uses `detail`; Messages renders 529. |
| `client_cancelled` | 499 | Client disconnected while queued (#169), during warm-gate wait (#361), or dispatched (#322). Dispatched attempts close the engine connection, return the slot, and stop the walk; rows keep server and real latency; excluded from fault aggregates (#321). |
| `upstream_error` | 502 | All candidates failed at transport level, or an upstream answer stopped inside the read window. Message names the kind, never the transport's own text (#613). Logged as `dispatch_transport_failure` or `relay_transport_failure` (#650). |
| `stream_error` | 502 | Stream failed after the response began. Realtime ends the turn with `error` + `response.failed` and keeps the session open; relayed streams get a terminal error frame. Message names kind, not transport detail. |
| `rate_limit_exceeded` | 429 | Per-key cap (`rate_limit_per_key_per_min`); `Retry-After` gives seconds to wait. |
| `rate_limit_exceeded_unauth_ip` | 429 | Unauthenticated address cap (`rate_limit_per_ip_unauth_per_min`), charged before lookup and refunded for valid keys already cached (#212). |
| `rate_limit_exceeded_ip` | 429 | Authenticated address cap (`rate_limit_per_ip_per_min`, off by default), checked after per-key cap. |

Refusal rows carry bounded `server_id:reason` pairs in `admission_note` (#341) explaining why nothing
could serve; that is an operator record, not part of the response. They also record `streamed=1` for
streaming/realtime requests (#215).

**Warm-gate timing:** `warm_gate_ms` is recorded per attempt (#211), excluded from `latency_ms`;
`queue_wait_ms + warm_gate_ms + latency_ms` is what the client waited. `warm_wait_timeout_s` is 120 s.
A failed load is remembered for `warm_cooldown_s` (#312). An instant swap-signature refusal is not
remembered (#181). `model_swap_cooldown_*` guards swaps (#333): `model_swap_cooldown_s`, and at most
`model_swap_cooldown_max_swaps` per window, only when a load requires eviction; a candidate skipped
before its slot, no attempt row. `prewarm_enabled` is off by default (#334) and loads the most-served
model on idle single-model machines when priced under `prewarm_max_warm_ms`; it never queues and never
touches a machine with a waiter. `model_lease_idle_release_s` (60) and `model_lease_s` (180) govern
the quiet period and lease (#400, #478); callers held by them queue normally and get `queue_timeout`,
never `model_swap_cooldown`.

**Client disconnect cancellation:** `cancel_queued_on_disconnect` and `cancel_inflight_on_disconnect`
(default on) are separate switches, polled every `client_disconnect_poll_s` (#169, #322). Streaming
responses rely on the web server cancelling the task. The warm-gate wait is not cancelled early
(#361); its row records `499 client_cancelled` with `warm_gate_ms` when it ends.

## 8. Realtime sessions — `GET /v1/realtime` (WebSocket) (#100)

No engine speaks OpenAI's bidirectional Realtime audio wire. This is a router-native **turn protocol**:
one authenticated WebSocket carrying JSON text events, mapping realtime semantics onto the same
eligibility, pin routing, scoring, queue admission, failover, EWMA metrics, and RequestLog as HTTP
streaming. Event names follow OpenAI's Realtime API where semantics match. Text turns only; audio,
tool-call deltas, and server-side conversation state are out (each turn carries its own history).

**Connecting:** `ws(s)://<router>/v1/realtime?model=<id>`. `model` is required at the handshake; an
optional `realtime.v1.lr` subprotocol is echoed. Auth is a client key in `Authorization: Bearer sk-lr-…`
or `?access_token=sk-lr-…` for browser clients. The token parameter is stripped from access logs
(#269) but can remain in browser history and proxies; prefer the header. Key IP allowlist and rate caps
apply. Keyless sessions are refused even with `allow_anonymous_access` on (#208).

Handshake rejections use the §7 HTTP error envelope: 401 `missing_key` / `invalid_api_key`, 403
`ip_not_allowed`, 400 (no `model`), 404 `model_not_found` (including blocked), 503 `model_unavailable`
with `Retry-After`, and 429 `realtime_session_limit_exceeded` /
`realtime_session_limit_exceeded_ip` (#270).

**Bounds (#270):**

- `realtime_max_sessions_per_key` (default **8**, runtime-editable) caps open sockets per key.
  `realtime_max_sessions_per_ip` is the per-address variant, **off by default** (#212). Past the cap
  returns 429 before `accept()`, with no `Retry-After` (closing a session frees the slot). An idle
  socket has no idle timeout; the caps bound accumulation without cutting paused conversations.
- `realtime_max_queued_events` (default **32**, runtime-editable) caps frames banked while a turn
  runs. Excess frames are answered with `error` (`realtime_queue_full`, `rate_limit_error`) and
  dropped; accepted events continue in order.

Both bounds apply to sessions opened after the edit and are per router process.

**Events** (JSON text frames, each with `type`):

| Direction | Event | Shape / meaning |
|---|---|---|
| → client | `session.created` | `{session: {id, model, protocol}}` immediately after accept. |
| client → | `session.update` | `{model?, session?: {temperature, max_tokens, …}}`; model switch validated immediately, bad switch returns `error` and keeps the old model. |
| client → | `response.create` | `{input: "<text>" \| messages: […], model?, temperature?, …}`; extra fields become sampling overrides. |
| → client | `response.created` | `{response: {id, model, server, server_id}}` — engine model and serving server. |
| → client | `response.output_text.delta` | `{response_id, delta}` — one streamed chunk. |
| → client | `response.output_text.done` | `{response_id, text}` — full answer. |
| → client | `response.completed` | `{response: {id, status: "completed", model, server, usage}}`; `usage` is `{input_tokens, output_tokens}` or `null`. |
| → client | `error` | `{error: {message, type, param, code, retry_after?}}` — §7 error as event. |
| → client | `response.failed` | `{response: {id, status: "failed"}}` — closes an announced turn. |

**Turn semantics:**

- Turns serialize per session. A `response.create` during a turn waits. Idle sessions hold no slot; a
  streaming turn holds a server slot like an HTTP stream and writes `queue_wait_ms`. Realtime turns do
  not pass the warm gate (`warm_gate_ms = null`, #211).
- Before first delta, failures behave like HTTP: 5xx/transport error fails over, then `error
  upstream_error`; head wait timeout ends with `error upstream_timeout` (uncharged, #432, #613, #615);
  engine 4xx relays as its own error; missing chat route is `endpoint_not_supported` (not a health
  fault). Route-gap memory is shared (#233, #234). Cold model returns `error` with `retry_after`.
- Oversized buffered answers return `error response_too_large`, with `response.failed` if announced
  (§3, #266). An oversized 4xx body is replaced before `response.created`. The session stays usable.
- Each `response.create` gets its own `request_timeout_s` ceiling covering queue + head wait (#877),
  delivered as `error request_timeout`; no session deadline and the socket stays open.
- After first delta, failure closes with `error stream_error` + `response.failed`, releases the slot,
  and keeps the session usable.
- A key revoked mid-session ends it at the next turn with `error invalid_api_key` and close code
  1008. Bad client frames get an `error` event and leave the session alive.

```python
import asyncio, json
from websockets.asyncio.client import connect

async def main():
    uri = "ws://localhost:8000/v1/realtime?model=llm-chat/qwen"
    async with connect(uri, additional_headers={"Authorization": "Bearer sk-lr-…"}) as ws:
        print(json.loads(await ws.recv()))                      # session.created
        await ws.send(json.dumps({"type": "response.create", "input": "hi"}))
        while True:
            ev = json.loads(await ws.recv())
            if ev["type"] == "response.output_text.delta":
                print(ev["delta"], end="", flush=True)
            elif ev["type"] in ("response.completed", "response.failed", "error"):
                print("\n", ev["type"]); break

asyncio.run(main())
```

## 9. CORS and browser clients

The router emits **no CORS headers** on any surface, for any origin. Cross-origin browser JS cannot
read `/v1`, admin API, or SSR responses. Preflights to `/v1` paths get `404 endpoint_not_supported`
from the catch-all; admin paths get `405`. Browser clients carrying `Authorization` require a
preflight, so they are blocked by construction. Server-side clients are unaffected.

This mirrors OpenAI's posture: client keys are bearer secrets and embedding one in page JavaScript
makes it public. The admin UI is same-origin SSR and relies on `HttpOnly`, `SameSite=Lax` session
cookies (`Secure` behind TLS), CSRF tokens, and the origin check, not CORS. Realtime WebSockets bypass
preflight, so the same key-server-side rule applies there.

To enable a browser client, set boot-only `BUNCHA_AI_CORS_ALLOW_ORIGINS` (#118) to a JSON list of
explicit origins, e.g. `'["https://app.example.com"]'`. No wildcard is allowed. It grants those
origins `GET`/`POST`/`PUT`/`PATCH`/`DELETE` with `Authorization`, `Content-Type`, and `X-Priority`,
without credentials. Granted-origin preflights succeed; others get 400. An empty or unset list mounts
no middleware.

## 10. Anthropic Messages door — `POST /v1/messages` (#163)

The router speaks two client wires on `/v1`: OpenAI-shaped routes and Anthropic Messages. v1 is
**same-protocol pass-through**: Anthropic clients reach only Anthropic-speaking servers; bodies and
SSE streams relay unchanged; no translation happens between wires. The request's `model` is rewritten
to the resolved concrete id, and a JSON answer echoes the client's requested name. Engine status and
body relay unchanged. Design record: [`anthropic.md`](anthropic.md); tests:
`tests/test_anthropic_passthrough.py`.

**Visibility:** candidates are protocol-filtered (#192). Only servers whose probe reports `anthropic`
are eligible; family names cannot predict whether a deployment answers `/v1/messages`. `protocols` is
not editable (#239); undecidable origins stay ineligible until a re-probe (`POST
/admin/api/v1/servers/{id}/refresh` or the next fingerprint cycle). A model on OpenAI-only servers is
invisible here and returns 404; it still routes on the OpenAI door.

**Auth:** both `Authorization: Bearer sk-lr-…` and `x-api-key: sk-lr-…` work; Bearer wins. Credentials
never reach engines; the router injects the engine's own key in the wire's shape (Anthropic engines get
both `x-api-key` and `Authorization`). `anthropic-version` and `anthropic-beta` ride through unchanged;
query strings are not routed.

**Model names:** concrete ids and `username/profile` virtual models resolve as in §4. JSON responses
echo the requested name, so a profile named `claude-sonnet-4-5-20250929` lets Claude Code use Claude
names while the engine sees the concrete id (RequestLog records both, #33; alias recipe:
[`anthropic.md`](anthropic.md) §10). Stream events relay untouched; the OpenAI door keeps echoing the
resolved id.

**Listing:** `GET /v1/models` returns Anthropic shape (`{"data":[{"type":"model","id":…}]}`, sorted by
id, concrete ids only, Anthropic-eligible servers only) when `anthropic-version` is present. That
header selects the door (#64): `GET /v1/models/{model}` uses the Anthropic shape and candidacy, so an
OpenAI-only model or a virtual model returns 404 `not_found_error`.

Every entry in both shapes carries `capabilities`, `context_length`, and `architecture` for the door
(#64, #800): declared tag over door observation over engine floor. `context_length` is the effective
window, with operator declaration over engine value (#1071); null means unknown. `architecture` is the
engine's modality object. A qualified id reports its own server; a bare id or profile reports what
every host offers: capability claimed only when all answering hosts claim it, modality listed only
when all publish it, window the smallest across hosts (#573: routing never narrows by context). This
is stricter than the hot path, which picks a capable member per request. `{}` and `null` mean nobody
said. On this door, a fingerprinted server always reports `embedding: false` (the wire has no
embeddings route); a declared tag can outrank it but still cannot serve an embedding. Per-door shapes:
[`anthropic.md`](anthropic.md) §11a.

**`count_tokens`:** routed like generation with the same warm gate and failover (its probe rides
`/v1/messages`, so a count never loads a JIT model). `max_tokens` is not required. If no eligible
engine implements it, the router returns `{"input_tokens": N, "estimated": true}`. Missing-route
includes 404/405/406/501 and, on this route only, a 200 with a top-level `error` object (#231). A
stored route verdict that excludes every host also yields the estimate (#327). The attempt row keeps
the engine's real 200 as `unsupported_error_body`, shown under `unsupported`, not `errors` (#234). The
estimate writes a 200 row with NULL token columns and `error_class = router_estimate` (#617): counted
as traffic, not served usage, latency, or machine error.

**Errors:** router-generated errors use the Anthropic envelope
`{"type":"error","error":{"type":…,"message":…}}`: 400 `invalid_request_error`, 401
`authentication_error`, 403 `permission_error`, 404 `not_found_error`, 413 `request_too_large`, 429
`rate_limit_error`; 503 capacity errors (`model_unavailable`, `model_warming`, `model_load_failed`
#312) become 529 `overloaded_error` with `Retry-After`; router 500s (`server_misconfigured` #247)
become 500 `api_error` with no `Retry-After`. Engine errors relay byte-for-byte.
