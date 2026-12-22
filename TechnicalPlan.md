# Technical Plan — buncha.ai

## 1. Overview

A single **fully async FastAPI** service that sits in front of many OpenAI-compatible LLM inference engines and exposes one OpenAI-compatible API. It provides priority-aware load balancing, connection pinning for prompt caching, virtual models, outbound tunnels for privately hosted engines (direct connections for public ones), performance monitoring, and a server-side-rendered admin panel.

**v1 scope**

- OpenAI-compatible passthrough: `/v1/chat/completions` (streaming + non-streaming), `/v1/models`, `/v1/embeddings`, `/v1/completions` (legacy), and `/v1/responses` (OpenAI Responses API — used by Codex CLI and newer OpenAI tooling). Tool calling, images/multimodal content, structured output (`response_format`), and other OpenAI features pass through untouched (no body rewriting beyond model resolution and usage extraction).
- **Responses API is stateful**: a request carrying `previous_response_id` must return to the server that produced that response. The router tracks response→server ownership and applies **sticky routing** (§6.8) — a hard constraint, unlike the soft connection pin used for prompt caching.
- **OpenAI-format errors**: every router-generated error (auth, `model_not_found`, queue-full `503` + `Retry-After`, queue-timeout `504`, sticky-target-unavailable) uses the OpenAI error envelope `{"error": {message, type, code, param}}` so OpenAI SDKs parse it without special-casing (§7).
- No translation to other API standards (Anthropic etc.) — but the upstream layer is abstracted so adapters can be added later.
- SQLite (WAL) via SQLModel/Pydantic, Jinja2 admin UI.
- Deployment: Docker Compose (recommended), Coolify for the main deployment, direct `uv run` for bare metal. One small agent container per *tunneled* inference server; publicly reachable engines are dialed directly (no agent).

**Non-goals for v1**: model pairing and smart/complexity routing (schema + extension points designed now, implemented later), multi-engine-per-server, rate-limit billing, priority starvation prevention (v1 uses strict priority; aging/boosting is a designed extension point — §6.2, §15), horizontal scaling (single process is the v1 target — §2.3, §13).

---

## 2. Key Architectural Decisions

### 2.1 Tunneling: built-in WebSocket tunnel (instead of frp)

For **privately hosted** servers (behind NAT/firewalls), the requirements — outbound-only connection, no port forwarding, single copy-pasted Docker command, per-server revocable token, encrypted, frequent connect/disconnect — are met **by the router app itself terminating a WebSocket tunnel endpoint**, with a small Python **agent** container on each such server. (Publicly hosted servers need no tunnel at all — §2.4.)

**Why not frp** (the original candidate, listed in an earlier draft of the requirements):

- frp authentication is a **single global token per frps instance**. Per-client tokens is an open, unimplemented feature request (fatedier/frp#3855).
- frps has **no server-side API to add/remove proxies dynamically** (the "Store" dynamic proxy management is a frpc-client feature), so revoking one server without affecting others means running **one frps process per registered server**, each with its own public control port.
- Server online/offline state would have to be inferred from frps logs or dashboard polling instead of being a first-class in-process event.

**How the WebSocket tunnel works**

- The router exposes `GET /tunnel` (WebSocket upgrade) on its normal HTTPS port.
- The agent (one Docker container per inference server) opens an **outbound** `wss://` connection, authenticating with a per-server tunnel token. It listens on nothing — no ports, no public IP needed.
- Over the socket, the router forwards HTTP requests to the agent; the agent proxies them to the local engine (`http://127.0.0.1:<port>`) via `httpx` and streams responses back. The engine is never publicly reachable. The agent is endpoint-agnostic — it forwards any `/v1/*` path (chat, responses, completions, embeddings, models), so adding endpoints needs no agent change.
- TLS is inherited from the app's HTTPS termination (wss://) — no separate certificate or port.

**Benefits**

- Per-server tokens are trivial: validated at WS handshake; revocation is immediate (close socket + deactivate record).
- Connect/disconnect are in-process events → server availability state is exact and instant (important for desktop PCs that reboot).
- Only **one public port** (the app's HTTP/HTTPS port) — no port ranges to open in Coolify/firewalls.
- No external binary to package, supervise, or version. The whole system is one Python codebase, fully async, matching the rest of the stack.
- The agent is small (~300–500 lines): WS client + httpx proxy.

**Alternatives considered**

| Option | Verdict |
|---|---|
| frp, one frps instance per server | Works with stock frp, but N public control ports, N supervised processes, state inferred from logs. Rejected. |
| Self-hosted Headscale + Tailscale clients | Solid and encrypted, but a full extra control plane (Headscale + Postgres) and mesh semantics we don't need. Overkill. |
| SSH reverse tunnels (`ssh -R`) | Mature, but per-server port allocation and weak connect/disconnect semantics. |
| **Built-in WS tunnel** | **Chosen.** |

### 2.2 TLS: optional, deployment-dependent

- **Default mode — behind a proxy**: the app serves plain HTTP on `:8000`. TLS is terminated by whatever fronts it (Coolify's Traefik, or a user-managed nginx/caddy). This is the recommended Coolify deployment; Coolify handles the Let's Encrypt certificate.
- **Optional standalone TLS**: a `tls` Docker Compose profile adds an `nginx` container (80/443) plus a `certbot` sidecar (Let's Encrypt, webroot, auto-renewal) in front of the app. Activated by an environment variable / compose profile; when disabled, nothing extra runs and the app can be exposed directly.
- The tunnel endpoint uses the same TLS (wss://) in both modes — no separate cert or port.

### 2.3 Everything is async

- `aiosqlite` under SQLAlchemy 2.0 async + SQLModel for the database.
- `httpx.AsyncClient` for all upstream traffic (via a custom async transport, §7).
- `asyncio` primitives for the priority queue, slot semaphores, dispatcher, and background tasks.
- Single uvicorn worker: the app is I/O-bound and SQLite is single-writer anyway; more workers would just multiply queue state. **Single process is the deliberate v1 target scale** (tens of concurrent streams). To keep a future scale-up from being a rewrite, the queue, slot manager, and pin table sit behind small interfaces so a multi-worker deployment can swap them for a shared backend (Redis / Postgres / sticky routing) without touching the routing logic (§13, §15).
- **Async guarantees on the hot path** (so nothing blocks the event loop): the new sticky-routing lookup (§6.8) and model load-state read (§6.9) are served from in-memory maps (response→server, model→state) refreshed by background tasks, never a synchronous DB call inside a request; the Responses `response_id→server` write and model-state updates go through the same background batch writer as `RequestLog` (§9); the tunnel WS endpoint and `TunnelTransport` are fully async (`aiter_bytes` streaming, §7). The agent is async too (asyncio WS client + `httpx`), so streaming never occupies a thread.

### 2.4 Endpoint connectivity: tunnel or direct

Engines may sit behind NAT (home desktops) **or** on a public host. Both are first-class, chosen per server at registration:

- **Tunnel mode** (§4): agent container + outbound WebSocket tunnel. For engines behind NAT/firewalls — no public IP or open ports needed on the engine's side.
- **Direct mode**: the router dials the engine's public URL over HTTP(S) with the stock httpx transport. For engines on a public VPS/cloud instance.

The mode is a per-server setting (`Server.connect_mode`). Everything downstream of transport selection — auth, eligibility, priority queue, scoring, pinning, virtual models, metrics, logging — is identical, because routing code talks to a uniform `httpx.AsyncBaseTransport` interface (§7). Direct-mode servers may carry an optional upstream API key (encrypted at rest) for engines that require their own auth. Note this is orthogonal to *sharing scope*: a public engine can still be private to its owner, and a tunneled engine can be shared with everyone.

---

## 3. System Architecture

```
                         PUBLIC INTERNET
                              │
        LLM clients ──────────┤            Admin users ─────────┐
        (OpenAI SDKs)         │            (browser)            │
                              ▼                                 ▼
   ┌──────────────────────────────────────────────────────────────────┐
   │  ROUTER (single container, Coolify / VPS)                        │
   │                                                                  │
   │  [optional: nginx + certbot — only in "tls" compose profile]     │
   │                              │                                   │
   │  ┌───────────────────────────▼───────────────────────────────┐   │
   │  │ FastAPI app (async, :8000)                                │   │
   │  │                                                           │   │
   │  │  /v1/*            OpenAI-compatible API                   │   │
   │  │  /tunnel          WebSocket tunnel endpoint               │   │
   │  │  /admin/*         Jinja2 SSR admin UI                     │   │
   │  │  /admin/api/v1    REST API (UI + AI-agent config)         │   │
   │  │                                                           │   │
   │  │  Routing engine: queue · dispatcher · balancer · pins     │   │
   │  │  Background: monitor · metrics · discovery · log writer   │   │
   │  └──────┬──────────────────────────────┬─────────────────────┘   │
   │         │                              │                         │
   │  ┌──────▼──────┐                ┌──────▼──────┐                  │
   │  │ SQLite (WAL)│                │ in-memory   │                  │
   │  │ ./data      │                │ state (EWMA,│                  │
   │  └─────────────┘                │ queue, pins)│                  │
   └─────────────────────────────────┼────────────────────────────────┘
                                     │  tunnel mode: wss:// (outbound, encrypted,
                                     │  per-server token) · direct mode: HTTPS
        ┌────────────────────────────┼────────────────────────────┐
        ▼                            ▼                            ▼
  ┌───────────┐                ┌───────────┐                ┌───────────┐
  │ Home PC A │                │ Home PC B │                │ Public VPS│
  │ agent ctr │                │ agent ctr │                │ (direct)  │
  │   │       │                │   │       │                │           │
  │   ▼ local │                │   ▼ local │                │           │
  │ Ollama /  │                │ vLLM /    │                │ vLLM /    │
  │ vLLM / …  │                │ OMLX / …  │                │ Ollama /… │
  └───────────┘                └───────────┘                └───────────┘
```

**Components**

1. **Router app** — the FastAPI service: OpenAI API, tunnel endpoint, admin UI + REST API, routing engine, background tasks.
2. **Agent** — small Python container on each *tunneled* inference server: WS client with reconnect/heartbeat, HTTP proxy to the local engine (any `/v1/*` path). Direct-mode engines (public hosts) need no agent — the router dials them over HTTPS.
3. **SQLite (WAL)** — all persistent state, in `./data`.
4. **nginx + certbot** — optional, only when running standalone with self-provisioned Let's Encrypt.

---

## 4. Tunnel Protocol

Applies to servers in **tunnel mode**. Direct-mode servers are dialed over plain HTTP(S) with no tunnel (§2.4).

- **Endpoint**: `GET /tunnel` — WebSocket upgrade with `Authorization: Bearer tun-…`.
- **Token**: 32 random bytes, base64url, `tun-` prefix. Stored as SHA-256 hash only; rendered once, inside the generated Docker command. Long-lived (servers may be offline for days); revocable at any time.
- **One connection per server.** A second connection for the same server closes the first.
- **Multiplexing**: many in-flight requests per connection, correlated by request `id`.
- **Framing (v1: all-JSON messages)**:

  | Direction | Message | Payload |
  |---|---|---|
  | agent → router | `hello` | `{v, agent_version, engine_url}` |
  | router → agent | `welcome` | `{server_id, heartbeat_interval}` |
  | both | `ping` / `pong` | `{ts}` (every 15 s) |
  | router → agent | `req` | `{id, method, path, headers: [[k,v],…]}` |
  | router → agent | `req_data` | `{id, data: <base64>, fin: bool}` — one frame per 4 MB of body |
  | agent → router | `res` | `{id, status, headers: [[k,v],…]}` |
  | agent → router | `res_data` | `{id, data: <base64>, fin: bool}` |
  | router → agent | `cancel` | `{id}` (client disconnected) |
  | either | `error` | `{id?, code, message}` |

  LLM payloads are text at KB/s scale, so base64-in-JSON is acceptable and keeps the protocol trivially debuggable. A binary-framing upgrade path is noted for the future if throughput ever demands it.

- **Flow**: router sends `req` + `req_data*` (fin) → agent streams the call to the engine via `httpx` → `res` + `res_data*` (fin). SSE chunks flow through as small `res_data` messages.
- **Liveness**: WS-level pings + app-level `ping`/`pong` every 15 s; a server is marked **offline** after 45 s of silence even if the socket is nominally open (half-open detection).
- **Reconnect**: agent uses exponential backoff 1 s → 60 s with jitter. On (re)connect the router re-runs model discovery.
- **Limits**: max message 16 MB; per-server in-flight requests capped at the server's `max_concurrent`. Request bodies travel as a run of `req_data` frames of at most 4 MB raw each, so base64 inflation (4/3) stays far inside the message cap: the effective body limit is the router's `max_request_body_bytes` setting (§7), not the frame cap. Sending a whole body in one frame caps tunneled bodies at ~12 MB, and exceeding it drops the WebSocket and every request multiplexed on it.

---

## 5. Request Lifecycle (async)

```
POST /v1/{chat/completions | responses | completions | embeddings}
 1. AUTH      hash Bearer key → in-memory LRU (TTL 60 s) → SQLite fallback
 2. VALIDATE  pydantic model (OpenAI-compatible, extra fields allowed/passed through)
 3. STICKY    Responses API: previous_response_id present → hard-route to the originating
              server (§6.8); skip resolve/filter; unavailable → OpenAI-format 400/503
 4. RESOLVE   virtual model (any/best/fastest/custom) → concrete (server, model) candidates
 5. FILTER    eligibility: key authorization (server share scope × key privacy mode),
              model present & ready (prefer warm over cold/loading — §6.9), server online & healthy
 6. PIN       (key_id, model) → pinned server? if eligible & has capacity → use it
 7. SLOT      non-blocking semaphore try on chosen server:
              free  → dispatch
              busy  → enqueue (priority queue, FIFO within rank) and await slot future
                      (queue full → 503 + Retry-After · queue timeout → 504)
 8. DISPATCH  httpx.AsyncClient with the server's transport (tunnel or direct, §7)
              stream=true  → SSE passthrough + keep-alive injection
              stream=false → JSON passthrough
              failover: upstream failure BEFORE first byte → retry once on next candidate
 9. COMPLETE  release slot · update EWMA metrics · RequestLog (background writer)
              refresh pin TTL · record response_id→server for Responses API (§6.8)
              client disconnect detected → cancel upstream
```

---

## 6. Routing Engine

### 6.1 Priority model

- **Key priority**: low / medium / high (set when the key is created; default medium).
- **Request priority**: `x-priority` header (low / medium / high; default medium when absent).
- **Combined rank** — 9 levels, lower number dispatches first:

| rank | key priority | request priority |
|:---:|:---:|:---:|
| 1 | high | high |
| 2 | high | medium |
| 3 | medium | high |
| 4 | medium | medium |
| 5 | low | high |
| 6 | high | low |
| 7 | medium | low |
| 8 | low | medium |
| 9 | low | low |

This satisfies all three requirements rules:

- High- and medium-priority requests from high-priority keys (ranks 1–2) always beat every task from low-priority keys (ranks 5, 8, 9).
- High-priority requests beat lower-priority ones at every key level (1<2, 3<4, 5<8, and 1,3,5 < 6,7,9).
- A low-priority request from a high-priority key (rank 6) ranks **below** a high-priority request from a low-priority key (rank 5).

### 6.2 Queue & dispatcher

- The queue holds **in-flight connections not yet assigned to an engine** — in-memory only, never persisted.
- Structure: `heapq` keyed by `(rank, enqueue_time, seq)`; FIFO within a rank.
- **Slot manager per server**: `asyncio.Semaphore(max_concurrent)` + active/queued counters.
- **Dispatcher** — when a slot frees on server S, pick in two passes:
  1. **Owner pass**: highest-rank queued request from S's owner that is eligible for S.
  2. **Shared pass**: highest-rank queued request eligible for S.
- **No preemption, ever**: the queue only orders *new* assignments; an active request is never terminated for a higher-priority arrival.
- **Caps & timeouts** (configurable): per-server queue depth (default 10× max_concurrent), global queue depth (default 256), queue wait timeout (default 60 s → 504).
- **`max_concurrent` vs engine batching**: `max_concurrent` is a router-side admission cap, independent of the engine's internal batching. Some engines get *faster* per-token under concurrency (oMLX continuous batching, up to ~8×; Strata `"parallel": N`), others serialize (Strata default). The router does not model batching directly — it measures realized throughput via EWMA and feeds that into scoring (§6.3), so a batching engine's effective capacity is learned, not assumed.

### 6.3 Server selection (load balancing)

Candidate scoring (v1; weights live in settings):

```
score = w_tps   · norm(ewma_tokens_per_sec)
      + w_lat   · (1 − norm(ewma_latency))
      + w_err   · (1 − error_rate_1h)
      + w_load  · headroom (free slots / max_concurrent)
      + w_node  · node_affinity
```

- **Metrics**: EWMA (α ≈ 0.2) of TTFB, total latency, tokens/sec, error rate — kept in memory, snapshotted to DB every 60 s.
- **node_affinity**: high-priority requests get a strong bonus for `fast` nodes; low-priority requests get a bonus for `slow` nodes *when they have headroom* (preserving fast capacity for high-priority work); medium is neutral.
- **node_type**: `fast` / `slow` (manual, set in admin) or `auto` (inferred from EWMA throughput vs. a threshold — the "online monitoring also assesses this independently" requirement).
- **Tie-break**: fewest active requests, then random.
- **No candidates**: 404 `model_not_found` (model unavailable to this key) — 503 only when the queue is full.
- **Warm-model preference**: models report a load-state (§6.9); `ready` models score above `loading`/`unloaded` ones so a warm node is chosen over a cold one when both are eligible.

### 6.4 Connection pinning (prompt caching)

- **Why it matters (grounded in the reference engines):** oMLX persists KV cache blocks to SSD and restores them across requests *and server restarts*; Strata resumes a repeated prompt from its prompt cache and reads only the new tail; llama.cpp/LM Studio keep an in-memory prompt cache. Pinning a key+model to the same server is what lets those caches hit, which is the single biggest latency win for the multi-turn agent traffic this router targets.
- Pin table: `(key_id, model) → server_id, expires_at` (TTL default 10 min, configurable).
- Set/refreshed (TTL reset) on every successful dispatch.
- A pin is used only when the pinned server is online, healthy, hosts the model **in a `ready` state** (§6.9), the key is authorized, and it has capacity (or its queue is not full).
- Pinned server unavailable or saturated → **fall back to normal routing** (§6.3); pins are a preference, never a hard constraint.
- Pins are invalidated immediately when a server goes offline.
- **Context-length caveat:** a very large prompt can evict or miss the cache regardless of pinning. Pinning is a strong default, not a guarantee of a cache hit; it is orthogonal to the future model-pairing feature (§15), which routes by prompt size.

### 6.5 Virtual models

Profiles `any`, `best`, `fastest` (plus optional custom profiles). Each profile = an **ordered pool** of model names (optionally scoped to specific servers) + a resolution strategy:

| profile | strategy |
|---|---|
| `any` | least-loaded (server, model) in the pool (round-robin bias) |
| `best` | first available entry in pool order (admin-curated quality ranking) |
| `fastest` | highest EWMA tokens/sec (lowest latency) in the pool |

- Resolution happens per-request at routing time; the OpenAI response's `model` field reports the **resolved concrete model**.
- Admin UI: add/remove models from each pool and reorder entries.
- Virtual profiles are always advertised in `/v1/models`.
- **Optional cost tie-breaker**: when an admin sets a per-model price (§9 `cost_*_per_mtok`, §10 *Model Cost* page), `fastest` and `best` can use it as a tie-breaker among otherwise-equal candidates; with no cost set, behavior is purely throughput/latency (the default).

### 6.6 Model discovery

- Triggered on server connect (WS `hello` in tunnel mode; first successful health check in direct mode), on reconnect, and every 5 min: `GET /v1/models` via the server's transport. Discovery also captures each model's **load-state** and metadata (context length, cost if set — §6.9, §9).
- Cached per server in `ServerModel` (id, name, context length if reported, raw metadata).
- `/v1/models` for a key = virtual profiles + union of concrete models across servers the key is authorized to access. Nothing from unauthorized endpoints is ever listed.

### 6.7 Ownership

- Every server has an owner (the registering user).
- The dispatcher's owner pass (§6.2) gives the owner's queued requests priority **on their own servers only**.
- When the owner has no queued work, that capacity automatically serves the shared pool in normal priority order — no explicit reservation or reclamation step needed.

### 6.8 Sticky routing (Responses API)

- The OpenAI Responses API is **stateful**: a follow-up carrying `previous_response_id` is only valid on the server that produced that response (the conversation state lives on that engine).
- On dispatch of a `/v1/responses` request, the router records `response_id → (server_id, key_id, model, expires_at)` (`ResponseState`, §9) via the background writer.
- A later request with `previous_response_id` **hard-routes** to the owning server — this is a constraint, not the soft pin of §6.4, and it overrides virtual-model resolution, scoring, and load balancing.
- If the owning server is offline/degraded, or the id is unknown/expired, the router returns an OpenAI-format error (`400` unknown id, or `503` + `Retry-After` if the server is temporarily down). It never silently reroutes a stateful follow-up, because that would lose the conversation state.
- `store: false` Responses requests are stateless and follow normal routing.
- Sticky routing is keyed by `response_id`, so it composes with (but takes precedence over) connection pinning.
- The sub-resources — `GET`/`DELETE /v1/responses/{id}`, `POST /v1/responses/{id}/cancel`, `POST /v1/responses/compact` — follow the same ownership record: each is relayed to the owning server with no candidate search, no queue slot, and no failover, because there a `404` is the engine's real answer rather than a capability gap (§7).
- Ownership is **key-scoped**: another key asking for the same id gets `404 response_not_found`, since confirming that an id exists under someone else's key would leak it. `DELETE` drops the router's record as well, closing the chain. The router stores the mapping only, never the response body — so these routes work against engines that implement retrieve themselves, and 404 cleanly against those that do not.

### 6.9 Model availability & cold start

- Engines such as Strata, llama.cpp, LM Studio, and oMLX **unload models when idle** and report them as `unloaded` in `/v1/models`, returning `503` + `Retry-After` or a slow first token while they reload (Strata: ~30–90 s to reload a large model; LM Studio "Idle TTL / Auto-Evict"; oMLX LRU eviction).
- The router tracks a per-model **load-state** (`ready` / `loading` / `unloaded`) parsed from `/v1/models` when the engine reports it, otherwise inferred from engine responses (`503`/`Retry-After`, cold TTFB).
- Scoring strongly prefers `ready` models (§6.3). If only a cold model is available, the router either routes to it and lets the engine load it (slower first token, but correct) or surfaces `503` + `Retry-After` when the engine provides one — preferring warm over cold when both are eligible.
- Load-state is engine-specific and **best-effort**: not every engine reports it, so the router degrades gracefully (treats all models as `ready`) rather than assuming a uniform schema.

---

## 7. Upstream Proxying

- **Transport selection** — every server is addressed through a uniform `httpx.AsyncBaseTransport`:
  - *Tunnel mode*: `TunnelTransport` maps HTTP requests to tunnel `req`/`res` messages and streams responses via `aiter_bytes`.
  - *Direct mode*: the stock httpx HTTP transport dials the engine's public URL, adding the optional upstream API key header.

  Routing/proxy code is therefore written exactly like a plain HTTP proxy; the transport is the only connectivity-specific code.
- **Streaming (SSE)**: chunk-level passthrough; inject an SSE comment (`: keep-alive\n\n`) whenever the upstream is silent for > 15 s (configurable) so long generations survive proxies/NAT; set `X-Accel-Buffering: no`; never buffer the response. The heartbeat interval must stay **below the ~60 s idle timeout** common to intermediaries (nginx/Caddy/Cloudflare/NAT gateways) — the very timeout that silently stalls long reasoning turns — so it defaults to 15 s and is configurable. On a mid-stream upstream failure, emit a terminal error event (an SSE error payload) so clients record the turn as a system failure rather than a user interrupt.
- **Timeouts** (all configurable): connect 5 s; non-stream read 300 s; stream idle 300 s (per chunk).
- **Client disconnect**: detected via request-disconnect check / stream close → `cancel` sent to the agent (tunnel mode) / upstream request aborted (direct mode) → slot released.
- **Failover**: if the upstream fails (connect error, 5xx) **before the first response byte**, retry once on the next candidate server for the same model. Never retry mid-stream (tokens already emitted).
- **Capability gaps**: an engine that advertises a model but answers `404` / `405` / `406` / `501` on the endpoint does not implement that route. That is treated as a failover trigger, not an outage: the next candidate is tried (capability endpoints, which search for a capable server, may walk up to four), the attempt is logged as `unsupported_endpoint`, and it creates **no pin** — a server that cannot do speech is still a good server for chat, and pinning to the server that just 404'd would send every follow-up there too. It is also excluded from the server's health verdict (`_record_failure(..., count_error=False)`) and from every analytics **`errors`** count, where it is reported as its own `unsupported` figure instead (#234). If no candidate implements it, the client gets `404` `endpoint_not_supported` in the OpenAI envelope. The gap is then remembered per `(server, route)` (`proxy/route_gaps.py`) so later requests skip that slot, and nothing ages that memory out (#233, maintainer's decision 2026-10-30): it is dropped when the engine verdict is re-derived and the engine family or version has changed, when a forced re-probe re-derives it and finds the same engine, when the server row is deleted, or when the engine answers that path with anything else; the attempt row records **why** the router asked anyway in `RequestLog.gap_reason` (#234) — never tried, the route answered with something else since, or a remembered gap that was dropped by a changed engine verdict, a forced re-probe, or a deleted server row. On the Anthropic token-count route only, an engine answering that path with `200` and a top-level `error` body is the same gap wearing a success status (#231): it fails over as `unsupported_error_body` — at the engine's real status — rather than being relayed as a served count.
- **Upstream 4xx** (`400`, `409`, `413`, `422`, `429`, …) is the engine's own answer to this request: forwarded verbatim, latency sampled, but with **no success or failure verdict** and no pin. A rejected request says nothing about the server's health, and counting it as a success would make a server that refuses half its traffic look healthier than one that serves it.
- **Bodies**: request bodies forwarded byte-for-byte (images, tool calls, etc. — no parsing beyond extracting `model`, `stream`, and usage). `multipart/form-data` bodies (audio and image uploads) are likewise forwarded intact with only the `model` part spliced in place, so boundaries and binary file parts survive; if the part cannot be located the request is rejected rather than forwarded with a namespaced id. Responses are forwarded as-is with `model` rewritten to the resolved model, except non-JSON bodies (audio, images) which are untouched. `max_request_body_bytes` (default 64 MiB) is checked against `Content-Length` before the body is buffered, so an oversized request is refused with `413` `request_too_large` instead of being read into memory.
- **Usage/metrics**: from the `usage` field (non-stream); for streams, request `stream_options: {"include_usage": true}` when the engine supports it, else estimate from delta counts. Some engines (e.g. Strata `GET /metrics`) expose real per-request tokens/s and hit-rate that can enrich throughput scoring directly rather than inferring it.
- **Error envelope**: router-generated errors use the OpenAI error shape — `{"error": {"message", "type", "code", "param"}}` — for `401` invalid key, `404` `model_not_found`, `400` unknown `previous_response_id`, `503` queue-full / sticky-target-down, `504` queue-timeout. Upstream errors pass through unchanged. This keeps OpenAI SDKs working without special-casing the router. A catch-all route answers every other path under `/v1` with `404` `endpoint_not_supported` in the same envelope, so an endpoint this deployment does not offer is reported as a real 404 rather than as FastAPI's `{"detail": "Not Found"}`.
- **Retry-After passthrough**: when an engine returns `503` + `Retry-After` (cold model, GPU busy — §6.9), the router forwards the status and header to the client and does not count it against the server's error rate for scoring.

---

## 8. Monitoring & Health

- **Liveness**: tunnel-mode servers — WS connected + heartbeat (§4), offline after 45 s of silence. Direct-mode servers have no persistent connection, so liveness is derived from the health check below (offline after 3 consecutive failures).
- **Health**: periodic `GET /v1/models` — through the tunnel, or directly for direct-mode servers (default every 60 s); 3 consecutive failures → server marked `degraded` (excluded from routing) until it recovers.
- **Model health & cold start**: health above is per-server; model **load-state** (§6.9) is per-model and updated from each `/v1/models` body and from engine `503`/`Retry-After` responses. A server can be `online` while individual models are `unloaded`/`loading`; routing prefers `ready` models and surfaces cold models as `503` + `Retry-After` when no warm alternative exists.
- **Per-request metrics**: TTFB, total latency, prompt/completion tokens, status, error class → EWMA in memory + one `RequestLog` row.
- **Snapshots**: one `ServerMetrics` row per server per 60 s (history for analytics).
- **Dashboard**: servers online, active/queued requests, per-server latency/throughput/error charts, request volume over time.

---

## 9. Data Model (SQLModel, SQLite WAL)

```
User(id, username UNIQUE, email, password_hash[argon2id], is_admin, created_at,
     deleted_at[nullable])      -- soft-delete tombstone (§16.8)

ClientKey(id, user_id→User, name, key_hash[sha256 UNIQUE], key_prefix,
          priority[low|medium|high], privacy_mode[bool], created_at, revoked_at)

Server(id, owner_id→User, name, connect_mode[tunnel|direct], engine_url,
       tunnel_token_hash[sha256 UNIQUE, nullable], engine_api_key_enc[nullable, Fernet],
       status[offline|online|degraded], node_type[fast|slow|auto],
       max_concurrent, share_scope[owner|specific|all], created_at, last_seen_at,
       deleted_at[nullable])    -- soft-delete tombstone (§16.8)

ServerUser(server_id→Server, user_id→User)          -- share_scope = specific

ServerModel(server_id→Server, model_id, meta_json, context_length,
            status[ready|loading|unloaded], cost_in_per_mtok, cost_out_per_mtok, updated_at)

RequestLog(id, ts, key_id, user_id, server_id, model_requested, model_resolved,
           virtual_profile, status, error_class, latency_ms, ttft_ms,
           prompt_tokens, completion_tokens, key_priority, request_priority, streamed,
           client_ip, queue_wait_ms, pin_state[hit|created|renewed|sticky],
           model_status[ready|loading|unloaded])

ServerMetrics(id, server_id, ts, ewma_ttfb_ms, ewma_latency_ms, ewma_tps,
              error_rate_1h, active, queued)

ConnectionPin(key_id→ClientKey, model, server_id→Server, expires_at,
              PRIMARY KEY (key_id, model))

VirtualProfile(name UNIQUE, strategy, entries_json[ordered {model, servers?}])

ModelPair(id, primary_model, secondary_model, context_threshold, enabled)
                                                 -- schema only in v1 (future pairing)

AdminApiToken(id, user_id, token_hash, name, created_by, created_at, last_used_at, expires_at)

ResponseState(response_id PK, server_id→Server, key_id→ClientKey, model,
              created_at, expires_at)      -- Responses API sticky routing (§6.8)

InviteCode(code PK, created_by→User, used_by→User nullable, max_uses,
           expires_at, created_at)         -- signup gating (§10)

Setting(key PK, value_json)
```

- `engine_url` means the *local* engine URL as seen by the agent in tunnel mode, or the public URL in direct mode. `tunnel_token_hash` is null for direct servers; `engine_api_key_enc` is used only by direct-mode engines that require their own auth.
- **Soft deletion (§16.8):** deleting a server or user never destroys analytics. Servers and users are *tombstoned* (`deleted_at` stamped, secrets wiped — tunnel token, upstream key, engine URL for servers; username replaced with a unique `deleted-<id>` tombstone, email cleared, password made unverifiable, admin/active flags cleared for users) rather than removed; client keys are *revoked* (`revoked_at`) rather than deleted. Because the parent rows survive, `RequestLog` and `ServerMetrics` keep their server/key/user attribution, and the foreign keys (declared without `ON DELETE cascade`, `PRAGMA foreign_keys=ON`) are never orphaned. Tombstoned rows are excluded from routing/health/discovery and shown badged in the admin UI (with an all/active/deleted filter). There is no permanent-purge path in v1.
- **Indexes**: `RequestLog(ts)`, `RequestLog(key_id, ts)`, `RequestLog(server_id, ts)`, `ServerModel(server_id, model_id)`, `ResponseState(response_id)`, `ResponseState(expires_at)` (cleanup).
- **WAL mode** + `synchronous=NORMAL`; `RequestLog` written through a background batch writer (queue → flush every 0.5 s or 50 rows) to keep the hot path free of write contention.
- **Migrations**: Alembic with the async engine.
- **Retention**: `RequestLog` pruned nightly (default 30 days, configurable).

---

## 10. Administration

### 10.1 Web UI (Jinja2, server-side rendered)

| Page | Access | Contents |
|---|---|---|
| Login | public | username/password |
| Signup | public (gated) | invite code / admin-approval signup (§10.4) |
| Dashboard | all users | servers online, active/queued, recent activity, top charts |
| Servers | owner/admin | list + detail: status, connection type (tunnel/direct), models (+ per-model load-state §6.9), metrics, settings (max concurrent, node type, share scope), **generated Docker command** (tunnel mode), revoke/regenerate token, delete (tombstone — anonymizes, keeps metrics + request attribution §16.8) |
| Users | admin | create/edit/delete (soft — deactivate + anonymize, revokes keys, tombstones servers §16.8), set admin flag |
| Client Keys | self (admin: all) | create (name, priority, privacy mode), list by name+prefix, revoke |
| Virtual Models | admin | edit pools: add/remove models, reorder |
| Model Cost | admin | optional per-model price (per Mtok in/out) used by `best`/`fastest` (§6.5) |
| Analytics | self (admin: all) | request volume over time, per-key / per-server / per-model usage, latency & error breakdowns |
| Settings | admin | system config (timeouts, weights, TTLs, retention, TLS mode) |
| Profile | self | change password |

- **Sessions**: signed cookie (itsdangerous) — `HttpOnly`, `SameSite=Lax`, `Secure` behind TLS — 12 h expiry; CSRF double-submit token on all forms.
- **Charts**: Chart.js vendored locally (no CDN dependency).
- **No secrets anywhere**: keys shown as name + prefix only; tunnel tokens appear only inside the generated command; message contents never displayed or stored.

### 10.2 Admin REST API (`/admin/api/v1`)

Full CRUD for users, client keys, servers (incl. command generation), virtual profiles, settings, and admin API tokens; analytics query endpoints (timeseries, per-key/server/model); and config export/import.

- **Auth**: session cookie (browser UI) **or** `Authorization: Bearer <admin token>` (long-lived, per-user, revocable) — this is what makes the whole system **configurable by an AI agent**.
- **Config as plain text files**: `GET/POST /admin/api/v1/config` exports/imports the full system state as **JSON or YAML**. On first boot, if `data/config.yaml` exists and the DB is empty, it is used to seed the system. An agent can therefore drive configuration through files and/or the API interchangeably.

### 10.3 Server registration flow

1. Any user (admin or not) → *Register server*: name, **connection type** (tunnel or direct), engine URL (default `http://127.0.0.1:8000` for tunnel; public URL for direct), optional upstream API key (direct), max concurrent, node type, share scope (+ user list if `specific`).
2. **Tunnel mode**: router creates the `Server` row + tunnel token and renders the copy-paste command:

   ```bash
   docker run -d --name buncha-ai-tunnel --restart unless-stopped \
     --network host \
     -e ROUTER_URL="wss://router.example.com/tunnel" \
     -e TUNNEL_TOKEN="tun-…" \
     -e ENGINE_URL="http://127.0.0.1:8000" \
     <registry>/buncha-ai-tunnel:latest
   ```

   (`--network host` lets the agent reach the engine however it is hosted on that machine; attaching to the engine's Docker network is the alternative.)
3. **Direct mode**: no token or command — the server goes `online` as soon as the first health check succeeds.
4. User runs the command on their machine → agent connects outbound → server `online` → model discovery runs (capturing per-model load-state — §6.9).
5. **Revoke** (tunnel): token deactivated, live WS closed, server marked offline. **Regenerate** issues a fresh token/command.

### 10.4 Signup & account lifecycle

- **Gated signup** (per the requirements review): new accounts require a valid **invite code** (`InviteCode`, §9) generated by an admin or an existing user, **or** admin approval of a pending request. No open public self-signup in v1.
- Flow: *Signup* page → code validated → user row created (non-admin) → the user can immediately register client keys and servers. Without a code, signup submits a pending request an admin approves on the **Users** page.
- Admins can create accounts directly (bypassing codes), toggle the admin flag, deactivate accounts, and issue/revoke invite codes.
- **First-boot bootstrap**: if no users exist, the config seed (`config.yaml` — §10.2) or an env var creates one initial admin so the system is never lockout-stuck.

---

## 11. Security & Logging

- **Passwords**: argon2id. **Client keys / tunnel tokens / admin tokens**: high-entropy random, stored as SHA-256 hashes only (slow hashing unnecessary for high-entropy secrets).
- **Client key format**: `sk-lr-<43 base64url chars>`; the full key is shown **once** at creation; UI shows name + prefix.
- **Upstream API keys** (direct-mode engines that require their own auth): encrypted at rest (Fernet, key derived from the app secret), sent only to that engine, masked in the admin UI, never logged.
- **Direct-mode SSRF guard**: `engine_url` is user-supplied, so direct-mode URLs are validated against an allow-list and private / loopback / link-local ranges (e.g. `127.0.0.0/8`, `10/8`, `169.254.169.254` cloud metadata) are blocked unless an admin explicitly allows them — otherwise a registered server could pivot the router into internal networks. DNS-resolved IPs are checked, not just the literal string.
- **Logging**: structured JSON (structlog) with header redaction (`authorization`, `x-api-key`, tunnel tokens). **No request/response bodies** in logs or DB. Agent logs metadata only.
- **Tunnel**: wss:// (TLS), token auth at handshake, 16 MB message cap, one connection per server, in-flight cap per server.
- **Rate limiting**: optional per-key request-rate cap + queue caps (§6.2), configurable in settings.
- **Client IP allow list** (§10.1 settings): a runtime-configurable list of client addresses / CIDR ranges (`ip_allowlist`). Empty (the default) accepts every address; when set, every `/v1` inference request is gated in the auth dependency and a disallowed address gets `403 ip_not_allowed`. Matching fails closed (an undeterminable address is rejected once a list exists). `trusted_proxy_cidrs` (#443) names which front proxies may supply the client address: a connection from a listed peer has its `X-Forwarded-For` read from the right (the entry a client typed can never win), and any other connection keeps its unforgeable direct TCP peer. An empty list, the default, reads no header at all. The admin panel is deliberately **not** gated so a bad list cannot lock an operator out of the page that fixes it.
- **Routing analytics** (§9 `RequestLog`): each dispatch records `client_ip`, `queue_wait_ms` (time waiting for a slot), `pin_state` (`hit`/`created`/`renewed`/`sticky`), and the chosen server's `model_status`. Analytics derive prefill time (≈ TTFT), decode time (`latency − ttft`), and prefill / decode / output tokens-per-second, and aggregate **pinning effectiveness** (pin hit rate) and **warm-model effectiveness** (ready-dispatch rate) overall and per server / model. A dedicated `/requests` page and `/admin/api/v1/analytics/{routing,routing/servers,routing/models,requests}` endpoints expose the per-request detail (IP, key name, user, model, server, queue wait, total time, tokens, rates).
- **Priority fairness**: v1 uses **strict** priority (§6.1); under sustained load a low-priority request can wait until the queue timeout (`504`). This is intentional; starvation prevention (aging/boost) is a designed future extension (§15).
- **CORS**: none on `/v1` (API clients use the Authorization header; browsers are not the target audience). Admin API is same-origin.

---

## 12. Project Structure (uv workspace)

```
buncha_ai/
├── pyproject.toml               # uv workspace root
├── packages/
│   ├── router/                  # main application
│   │   └── src/buncha_ai/
│   │       ├── main.py          # app factory + lifespan (db, tasks)
│   │       ├── config.py        # pydantic-settings (env + config.yaml)
│   │       ├── db.py            # async engine, WAL setup, sessions
│   │       ├── models/          # SQLModel tables (§9)
│   │       ├── schemas/         # Pydantic API schemas
│   │       ├── auth/            # key auth, admin sessions, admin tokens
│   │       ├── api/             # /v1/* OpenAI-compatible endpoints
│   │       │   ├── chat.py      # chat completions, completions, embeddings
│   │       │   └── responses.py # Responses API + sticky response-state (§6.8)
│   │       ├── admin/           # SSR pages + /admin/api/v1 REST
│   │       ├── routing/         # queue, dispatcher, balancer, pins, virtual, discovery
│   │       ├── tunnel/          # WS endpoint, server registry, TunnelTransport
│   │       ├── monitor/         # health checks, EWMA metrics, log writer, cleanup
│   │       ├── templates/       # Jinja2
│   │       └── static/          # CSS, Chart.js
│   └── tunnel/                  # inference-server agent (the client; the router's own WS side is buncha_ai/tunnel/)
│       └── src/buncha_ai_tunnel/
│           ├── main.py          # CLI (typer), env config
│           ├── client.py        # WS connect, backoff, heartbeat, reconnect
│           └── proxy.py         # req/res handling → httpx to local engine
├── tests/                       # unit + integration (mock engine)
├── Dockerfile.router
├── Dockerfile.tunnel
├── docker-compose.yml           # router (+ optional "tls" profile: nginx + certbot)
└── docs/
```

---

## 13. Deployment

- **Default — behind Coolify (recommended)**: Coolify deploys the `buncha` service; its Traefik terminates TLS (Let's Encrypt) and routes the public domain to `:8000` (HTTP + WebSocket upgrade). One exposed port. The `tls` compose profile is off.
- **Standalone TLS (optional)**: activate the `tls` compose profile → `nginx` (80/443; `proxy_buffering off`, long `proxy_read_timeout`, WS upgrade headers) + `certbot` (webroot, auto-renewal) in front of the app.
- **Direct Python**: `uv run buncha-ai` for dev or bare-metal.
- **Agent**: one container per *tunneled* inference server, launched from the admin-panel-generated command (§10.3). Direct-mode engines need no agent — the router reaches them over the public internet.
- **Volumes**: `./data` (SQLite, config.yaml), `./certs` (TLS profile only).
- **Graceful shutdown / draining** (matters for Coolify rolling deploys): on `SIGTERM` the router stops admitting new requests (`/readyz` flips unhealthy), lets in-flight requests finish up to a drain timeout, dispatches or fails queued requests fast, closes agent WS connections (agents reconnect to the new instance), and flushes the log writer before exit — so a deploy does not silently drop active generations.
- **Sizing**: single uvicorn worker is the **v1 target scale** (tens of concurrent streams); SQLite WAL; state that must survive restarts is in SQLite, everything else (queue, EWMA, pins) is rebuilt in memory. The queue, slot manager, and pin table sit behind interfaces so a future multi-worker deployment can swap them for a shared backend (Redis/Postgres + sticky routing) without reworking the routing logic (§2.3, §15).

---

## 14. Testing

- **Unit**: priority rank table (all 9 levels + the three requirement rules), scoring/weights, pin expiry & invalidation, virtual model resolution, tunnel protocol framing, token hashing/redaction.
- **Integration** (pytest-asyncio): in-process mock OpenAI engine, reached both via an in-process agent over the real WS endpoint and via direct HTTP → full path: auth, eligibility, routing, queueing & priority ordering (including owner pass), pinning, streaming SSE, failover-before-first-byte, client-disconnect cancellation, server offline/online transitions (both connectivity modes), **Responses-API sticky routing** (`previous_response_id` → same server; unavailable → OpenAI-format error), **model cold-start** (load-state transitions, `503` + `Retry-After`), and **graceful-shutdown draining**.
- **Contract**: OpenAI request passthrough (tools, images, extra fields), response shape, the **OpenAI error envelope** for router-generated errors, and embeddings / legacy-completions passthrough.
- **Security**: direct-mode SSRF guard rejects private / loopback / link-local `engine_url`s; log-redaction audit confirms no bodies, keys, or tunnel tokens leak.
- **Load**: asyncio script driving N mock engines through the router; assert queue fairness by rank, no slot leaks, and correct 503/504 behavior at caps.

---

## 15. Future Extension Points (designed now, implemented later)

- **`RoutingStrategy` ABC**: `async def select(ctx: RequestContext) -> Selection | None`. v1 ships `ScoredLoadBalancingStrategy`. All routing decisions flow through this interface.
- **Model pairing**: `ModelPair` table exists in the v1 schema. Future `ContextLengthStrategy`: estimate prompt length (heuristic, e.g. chars/4, or `max_tokens` hints); below the pair's threshold → primary (small/fast node), above → secondary (large/slow node).
- **Smart routing**: a `ComplexityEstimator` hook in the strategy chain (v1 = neutral no-op); later a lightweight classifier (JEV-style or better) whose score feeds the same selection logic.
- **API translation**: `UpstreamAdapter` interface (v1 = `OpenAIAdapter` passthrough); later Anthropic/custom adapters.
- **Multi-engine per server**: `Server.engine_url` would become a `ServerEndpoint` table; the tunnel protocol already carries arbitrary paths, so nothing else changes.
- **Priority starvation prevention**: a pluggable aging/boost hook in the dispatcher (§6.2) raises the rank of requests that have waited beyond a threshold, so strict priority (§6.1) can be softened later without changing the rank model.
- **Horizontal scaling**: the queue, slot manager, and pin table are already behind interfaces (§2.3, §13); a multi-worker deployment swaps them for a shared backend (Redis/Postgres) plus sticky client→worker routing. The routing/scoring logic itself is unchanged.

---

## 16. Implementation Phases

1. **Scaffold** — uv workspace, config, async DB + Alembic, app factory, `/healthz`.
2. **Auth & admin core** — users, argon2, sessions, login UI, admin API tokens.
3. **Tunnel** — WS endpoint + registry + protocol; agent (connect/heartbeat/reconnect); server registration + Docker command generation.
4. **Proxy core** — transport selection (`TunnelTransport` + direct HTTP); non-streaming `/v1/chat/completions`, `/v1/completions`, `/v1/embeddings`; `/v1/models`; model discovery (incl. load-state).
5. **Streaming** — SSE passthrough, keep-alive injection, cancellation, failover-before-first-byte.
6. **Routing** — priority queue + dispatcher (owner pass), scoring/load balancing, connection pinning, virtual models, Responses-API sticky routing (§6.8).
7. **Monitoring** — health checks, EWMA metrics, RequestLog writer, ServerMetrics snapshots, dashboard + analytics pages.
8. **Admin completion** — servers/keys/users/virtual/settings/profile pages, invite-code signup (§10.4); REST API; config import/export (JSON/YAML).
9. **Deployment** — Dockerfiles, compose (+ optional `tls` profile), Coolify runbook, agent image.
10. **Hardening** — full test suite, log-redaction audit, SSRF guard, error-envelope audit, rate limits, graceful shutdown, docs.

---

## 17. Decisions & Remaining Open Questions

**Resolved in the requirements review:**

- **v1 API surface** (revised after the endpoint audit in #31): chat completions, legacy completions, embeddings, models list + retrieve, the Responses API including `compact`, retrieve, cancel and delete (`/v1/responses*`, sticky routing §6.8), images (generations / variations / edits), audio (speech / transcriptions / translations), and moderations. Excluded deliberately: OpenAI's `realtime` *audio wire* (a bidirectional protocol no engine in this fleet speaks) and the fine-tuning / files / uploads control plane (long-lived jobs and artifacts on one specific engine, which pool routing cannot express). Realtime itself arrived as a router-native turn protocol over `GET /v1/realtime` (#100): JSON events mapping realtime semantics onto the streaming chat surface, documented in [`docs/api.md`](docs/api.md) §8. Everything else under `/v1` answers `404` `endpoint_not_supported`. Full matrix and error semantics: [`docs/api.md`](docs/api.md).
- **Scale**: single process for v1 (tens of concurrent streams); queue/slot/pin state behind interfaces so horizontal scaling is a later swap, not a rewrite (§2.3, §13, §15).
- **Signup**: invite-code / admin-approval gating; no open public signup (§10.4).
- **Model load-state**: tracked per model; routing prefers warm models and surfaces cold models as `503` + `Retry-After` (§6.9, §8).
- **Virtual models**: `best` = admin ranking, `fastest` = throughput/latency, with an **optional** admin-set per-model cost as a tie-breaker (§6.5, §9).
- **Priority**: strict priority in v1; starvation prevention deferred to a designed extension point (§6.1, §11, §15).

**Still open:**

- Default queue wait timeout (60 s) and caps (10× per server / 256 global) — validate against real client SDK timeout behavior.
- JSON/base64 tunnel framing is fine for LLM-scale text, but base64 inflates multimodal **image** payloads ~33%. Chunked `req_data` frames (§4) have settled the *size* half of this — a request body is no longer bounded by the 16 MB message cap — leaving only throughput: confirm whether binary framing is worth the protocol-version bump if image traffic becomes heavy.
- Agent image registry/org name (e.g. `ghcr.io/<org>/buncha-ai-tunnel`).
- Whether low-priority requests should ever be *rejected* when fast nodes are busy but slow nodes are free (v1: no — scoring deprioritizes them instead).
- Model load-state reporting differs per engine (Strata/llama.cpp report `unloaded`; Ollama/vLLM largely do not) — the router normalizes best-effort; confirm the exact `/v1/models` fields to parse per supported engine.
- On router restart, in-flight queued requests are dropped (queue is in-memory by design) — confirm the agent's reconnect + in-flight-abandon behavior is acceptable, and whether `ResponseState` should persist across restarts (so a Responses conversation survives a deploy) or stay in-memory.
