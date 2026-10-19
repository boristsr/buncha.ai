# API surface

What the router's `/v1` API implements, what it deliberately does not, and what happens when
the engine behind a model does not implement an endpoint. This is the contract clients rely
on; the routing behaviour it describes is enforced by `tests/test_api_surface.py`.

The router is a **proxy**, not an engine. It implements the OpenAI request surface — routing,
auth, queuing, failover, streaming, body handling — and forwards the actual inference to
whichever engine you have registered. An endpoint being listed here means the router accepts
it and knows how to route it; whether a request succeeds still depends on the engine.

This document covers the **client** (`/v1`) surface inference callers hit. To configure the
router itself — register servers, keys, virtual profiles, settings, including from an AI agent —
see the admin REST API guide, [`docs/admin-api.md`](admin-api.md).

---

## 1. Supported endpoints

| Endpoint | Body | Notes |
|---|---|---|
| `POST /v1/chat/completions` | JSON | Streaming and non-streaming. |
| `POST /v1/completions` | JSON | Legacy text completions. |
| `POST /v1/embeddings` | JSON | |
| `POST /v1/responses` | JSON | Responses API, including `previous_response_id` chains (§6.8). |
| `GET /v1/responses/{id}` | — | Retrieve. Routed to the server that produced the response. |
| `DELETE /v1/responses/{id}` | — | Delete. Also drops the router's routing record for that id. |
| `POST /v1/responses/{id}/cancel` | — | Cancel a background response. |
| `POST /v1/responses/compact` | JSON | Compaction; a `previous_response_id` pins it to the owning server. |
| `GET /v1/models` | — | Namespaced catalog: `server/model` and `username/profile`. Models blocked by a server's availability control (#99) are not listed. |
| `GET /v1/models/{model}` | — | Retrieve one model. Answered from the router's catalog, not proxied. |
| `POST /v1/images/generations` | JSON | |
| `POST /v1/images/variations` | JSON | |
| `POST /v1/images/edits` | multipart | File part forwarded byte-for-byte. |
| `POST /v1/audio/speech` | JSON | JSON in, audio out; the response body is not touched. |
| `POST /v1/audio/transcriptions` | multipart | |
| `POST /v1/audio/translations` | multipart | |
| `POST /v1/moderations` | JSON | `model` optional — see §4. |

Anything else under `/v1` gets an OpenAI-format 404 with `code: "endpoint_not_supported"`,
never FastAPI's `{"detail": "Not Found"}`:

```json
{"error": {"message": "This router does not support /v1/realtime",
           "type": "invalid_request_error", "param": null, "code": "endpoint_not_supported"}}
```

## 2. Not implemented

| Endpoint | Why |
|---|---|
| `POST /v1/realtime` (and the WebSocket it upgrades to) | A bidirectional audio protocol, not a proxied HTTP request. It needs its own multiplexed frame protocol, its own auth, and its own session lifecycle — a protocol-version change, not a route. |
| `/v1/fine_tuning/jobs*`, `/v1/files*`, `/v1/uploads*` | Control plane, not inference. These create long-lived jobs and stored artifacts on one specific engine; routing them across a pool of engines has no coherent meaning, and the router's model catalog says nothing about who can train what. |
| `GET /v1/batches`, `/v1/evals*`, `/v1/assistants*`, `/v1/vector_stores*` | Batch/agent-platform features that belong to a single provider's account, not to a router in front of many engines. |

A client calling any of these gets the 404 above. It is a clean, machine-readable "this
deployment does not offer that", which is what an OpenAI SDK needs to report it usefully.

---

## 3. Bodies

**JSON** bodies are forwarded with one edit: the `model` field is rewritten from the public
namespaced id (`apoc/qwen3.8-next`) to the engine's own bare id (`qwen3.8-next`). An engine
never sees the router's namespace.

**Multipart** bodies (file uploads) are also forwarded byte-for-byte, and only the `model`
part is edited — the replacement is spliced into the existing part in place rather than
re-encoding the form, so binary file parts, boundaries, and every other field survive
unchanged. Send the model as a plain form field named `model`; if it cannot be found the
request is rejected with 400 rather than forwarded with a namespaced id an engine would
reject.

**Size.** `LLM_ROUTER_MAX_REQUEST_BODY_BYTES` (default 64 MiB, runtime-editable on the
Settings page) caps a request body. It is checked against `Content-Length` *before* the body
is read, so an oversized request is refused with 413 instead of being buffered into memory:

```json
{"error": {"message": "Request body exceeds the 64 MB limit",
           "type": "invalid_request_error", "param": null, "code": "request_too_large"}}
```

Tunneled servers carry bodies as a run of 4 MB `req_data` frames (§4), so this setting — not
the 16 MB tunnel frame cap — is what bounds a request. Before frame chunking, a single
base64 frame capped tunneled bodies at roughly 12 MB and going past it dropped the whole
WebSocket, killing every other request multiplexed on it.

---

## 4. Model resolution

- `server/model` pins to that server's copy of the model.
- `username/profile` resolves a virtual profile.
- A bare id matches concrete models first, then a uniquely-named shared profile.
- **Virtual profiles prefer the model last used on a server** (#82). Models unload on engines over
  time, so when a profile resolves to a concrete model on a given server, the router biases toward the
  model that most recently served a request successfully there (a short-lived signal, TTL
  `last_used_model_ttl_s`, default 300s) when that model is still offered by the server — falling back
  to normal pool order when the signal is absent, aged out, or not part of the server's offering. This
  reduces failed/unload surprises without overriding the profile's strategy across servers.
- Ids the router cannot resolve at all are a 404 with `code: "model_not_found"`.
- A model the router *knows* — it is cached on a server the key is authorized to use — but whose
  only hosts are currently offline / degraded / disabled is a **503** with `code: "model_unavailable"`
  and a `Retry-After` header (the shortest wait across those unavailable servers). The router keeps
  the model in the catalog while its server is down and backs off exponentially instead of pretending
  the model vanished (#32).
- **Server model availability control (#99):** a server can blocklist, allowlist, or fully disable
  models without unregistering anything (server side: `docs/admin-api.md` §4.4a). A model that its
  server currently blocks is treated as if it did not exist *on that server*: it is absent from
  `GET /v1/models`, cannot be retrieved, is never routed to, and any request for it is a **404**
  with `code: "model_not_found"` — never a 503, even when the hosting server is live. Selections
  survive re-discovery, so a deliberately blocked model is never silently re-enabled.

`POST /v1/moderations` is the one endpoint that does not need a resolvable model. If the
body names a model the router can resolve, it is routed normally. Otherwise the router routes
on the **endpoint** instead: every authorized live server becomes a candidate, ordered by the
same scoring as a model request, and the body's own `model` value is forwarded untouched. In
the request log such a request is recorded against the endpoint path with no resolved model.

---

## 5. When the engine does not have the endpoint

This is the common real-world case: an engine advertises a model in `/v1/models` but does not
implement `/v1/audio/speech`, or implements `/v1/responses` but not retrieve. The router
classifies the engine's answer before it reaches the client.

| Engine answer | Router behaviour |
|---|---|
| `503` + `Retry-After` | Model is cold (§6.9). Forwarded verbatim, not counted against the server. (Distinct from a router-generated `503` + `Retry-After` with `code: model_unavailable`, which means the model's only authorized servers are unavailable — see §4 / #32.) |
| `404` / `405` / `406` / `501` on a proxied endpoint | **Capability gap.** Try the next candidate server. Logged as `unsupported_endpoint`, **not** counted in the server's error rate, and **no pin** is created — a server that cannot do speech is still a fine server for chat, and pinning a key to the server that just 404'd would send every follow-up there too. |
| Any other `4xx` (`400`, `409`, `413`, `422`, `429`, …) | The engine's real answer to this request. Forwarded verbatim. Latency is sampled, but **no success or failure verdict** is recorded and **no pin** is created: a rejected request says nothing about the server's health, and counting it as a success would make a server that refuses half its traffic look healthier than one that serves it. |
| `5xx` (other than cold) or a transport failure | Fail over to the next candidate, counted as an error. At most one retry per §7. |
| `2xx` / `3xx` | Success: metrics, request log, pin refresh. |

If every candidate reports a capability gap, the client gets:

```json
{"error": {"message": "No authorized server implements /v1/audio/speech for model 'apoc/tts'",
           "type": "invalid_request_error", "param": null, "code": "endpoint_not_supported"}}
```

Retrieve-style calls (`GET`/`DELETE /v1/responses/{id}`, `GET /v1/models/{model}`) are the
exception: there a 404 is a legitimate answer — that response or model does not exist — so it
is answered directly instead of being failed over.

Model requests try at most two candidates (first choice + one failover, §7). Capability
endpoints may walk up to four, because they are searching for a server that implements the
route rather than load-balancing between two that both do.

---

## 6. Responses API state

`previous_response_id` chains are hard-routed to the server that produced the response,
overriding scoring and load balancing (§6.8). The router records `response_id → (server, key,
model)` only — it never stores the response body — so retrieve, cancel, and delete work
against the engine that owns the chain.

- A chain is honored only when the follow-up names the **same model** — bare (`gpt-4`) or
  server-qualified to the owning server (`server/gpt-4`). A follow-up that requests a
  **different model**, or names a different server, is treated as a fresh request for that
  model: the router respects the client's model choice and drops `previous_response_id`
  instead of overriding the model back to the chain's.
- Records expire after `LLM_ROUTER_RESPONSE_STATE_TTL_S` (default 3600 s); an expired chain is
  a 400 with `code: "previous_response_id_not_found"`.
- Records are key-scoped. Another key asking for the same id gets 404 `response_not_found`,
  because confirming that an id exists under someone else's key would leak it.
- `DELETE /v1/responses/{id}` drops the router's record as well, closing the chain.
- If the owning server is offline: 503 `sticky_target_unavailable`. If the chain's model was
  blocked on that server since (#99): 404 `model_not_found` — sticky routing never serves around
  the availability control.

Retrieving a model (`GET /v1/models/{model}`) is answered from the router's own catalog,
which is what discovery read from the engine's `/v1/models`. It works for every advertised
model even when the engine implements no retrieve route, and it costs no queue slot or
upstream round-trip.

---

## 7. Errors

Every router-generated error uses the OpenAI envelope, so OpenAI SDKs parse it without
knowing the router exists. Upstream errors are forwarded unchanged, so an engine's own error
code reaches the client.

| `code` | Status | Meaning |
|---|---|---|
| `endpoint_not_supported` | 404 | Path outside the API surface, or no authorized server implements it. |
| `model_not_found` | 404 | No authorized server hosts that model — or its host blocks it under the #99 availability control (§4), or a sticky chain's model was blocked after the chain was created. |
| `model_unavailable` | 503 | Model is cached on a server the key may use, but that server is currently offline / degraded / disabled; `Retry-After` gives the next retry time (#32). |
| `response_not_found` | 404 | Unknown (or another key's) `response_id`. |
| `previous_response_id_not_found` | 400 | Chain expired, never recorded, or owned by another key. |
| `request_too_large` | 413 | Body over `max_request_body_bytes`. |
| `sticky_target_unavailable` | 503 | The server that owns the response chain is offline. |
| `upstream_error` | 502 | Every candidate failed at the transport level. |
| `rate_limit_exceeded` | 429 | Per-key cap (`LLM_ROUTER_RATE_LIMIT_PER_KEY_PER_MIN`). |

In a streaming response, a mid-stream upstream failure is delivered as a terminal SSE `error`
event rather than a status code, because the status line has already been sent.
