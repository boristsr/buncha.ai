# Technical Plan — LLM Router

## 1. Overview

A single **fully async FastAPI** service that sits in front of many OpenAI-compatible LLM inference engines and exposes one OpenAI-compatible API. It provides priority-aware load balancing, connection pinning for prompt caching, virtual models, outbound tunnels for privately hosted engines (direct connections for public ones), performance monitoring, and a server-side-rendered admin panel.

**v1 scope**

- OpenAI-compatible passthrough: `/v1/chat/completions` (streaming + non-streaming), `/v1/models`. Tool calling, images/multimodal content, and other OpenAI features pass through untouched (no body rewriting beyond model resolution and usage extraction).
- No translation to other API standards (Anthropic etc.) — but the upstream layer is abstracted so adapters can be added later.
- SQLite (WAL) via SQLModel/Pydantic, Jinja2 admin UI.
- Deployment: Docker Compose (recommended), Coolify for the main deployment, direct `uv run` for bare metal. One small agent container per *tunneled* inference server; publicly reachable engines are dialed directly (no agent).

**Non-goals for v1**: model pairing and smart/complexity routing (schema + extension points designed now, implemented later), multi-engine-per-server, rate-limit billing.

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
- Over the socket, the router forwards HTTP requests to the agent; the agent proxies them to the local engine (`http://127.0.0.1:<port>`) via `httpx` and streams responses back. The engine is never publicly reachable.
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
- Single uvicorn worker: the app is I/O-bound and SQLite is single-writer anyway; more workers would just multiply queue state.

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
2. **Agent** — small Python container on each *tunneled* inference server: WS client with reconnect/heartbeat, HTTP proxy to the local engine. Direct-mode engines (public hosts) need no agent — the router dials them over HTTPS.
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
  | router → agent | `req_data` | `{id, data: <base64>, fin: bool}` |
  | agent → router | `res` | `{id, status, headers: [[k,v],…]}` |
  | agent → router | `res_data` | `{id, data: <base64>, fin: bool}` |
  | router → agent | `cancel` | `{id}` (client disconnected) |
  | either | `error` | `{id?, code, message}` |

  LLM payloads are text at KB/s scale, so base64-in-JSON is acceptable and keeps the protocol trivially debuggable. A binary-framing upgrade path is noted for the future if throughput ever demands it.

- **Flow**: router sends `req` + `req_data*` (fin) → agent streams the call to the engine via `httpx` → `res` + `res_data*` (fin). SSE chunks flow through as small `res_data` messages.
- **Liveness**: WS-level pings + app-level `ping`/`pong` every 15 s; a server is marked **offline** after 45 s of silence even if the socket is nominally open (half-open detection).
- **Reconnect**: agent uses exponential backoff 1 s → 60 s with jitter. On (re)connect the router re-runs model discovery.
- **Limits**: max message 16 MB; per-server in-flight requests capped at the server's `max_concurrent`.

---

## 5. Request Lifecycle (async)

```
POST /v1/chat/completions
 1. AUTH      hash Bearer key → in-memory LRU (TTL 60 s) → SQLite fallback
 2. VALIDATE  pydantic model (OpenAI-compatible, extra fields allowed/passed through)
 3. RESOLVE   virtual model (any/best/fastest/custom) → concrete (server, model) candidates
 4. FILTER    eligibility: key authorization (server share scope × key privacy mode),
              model present, server online & healthy
 5. PIN       (key_id, model) → pinned server? if eligible & has capacity → use it
 6. SLOT      non-blocking semaphore try on chosen server:
              free  → dispatch
              busy  → enqueue (priority queue, FIFO within rank) and await slot future
                      (queue full → 503 + Retry-After · queue timeout → 504)
 7. DISPATCH  httpx.AsyncClient with the server's transport (tunnel or direct, §7)
              stream=true  → SSE passthrough + keep-alive injection
              stream=false → JSON passthrough
              failover: upstream failure BEFORE first byte → retry once on next candidate
 8. COMPLETE  release slot · update EWMA metrics · RequestLog (background writer)
              refresh pin TTL · client disconnect detected → cancel upstream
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

### 6.4 Connection pinning (prompt caching)

- Pin table: `(key_id, model) → server_id, expires_at` (TTL default 10 min, configurable).
- Set/refreshed (TTL reset) on every successful dispatch.
- A pin is used only when the pinned server is online, healthy, hosts the model, the key is authorized, and it has capacity (or its queue is not full).
- Pinned server unavailable or saturated → **fall back to normal routing** (§6.3); pins are a preference, never a hard constraint.
- Pins are invalidated immediately when a server goes offline.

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

### 6.6 Model discovery

- Triggered on server connect (WS `hello` in tunnel mode; first successful health check in direct mode), on reconnect, and every 5 min: `GET /v1/models` via the server's transport.
- Cached per server in `ServerModel` (id, name, context length if reported, raw metadata).
- `/v1/models` for a key = virtual profiles + union of concrete models across servers the key is authorized to access. Nothing from unauthorized endpoints is ever listed.

### 6.7 Ownership

- Every server has an owner (the registering user).
- The dispatcher's owner pass (§6.2) gives the owner's queued requests priority **on their own servers only**.
- When the owner has no queued work, that capacity automatically serves the shared pool in normal priority order — no explicit reservation or reclamation step needed.

---

## 7. Upstream Proxying

- **Transport selection** — every server is addressed through a uniform `httpx.AsyncBaseTransport`:
  - *Tunnel mode*: `TunnelTransport` maps HTTP requests to tunnel `req`/`res` messages and streams responses via `aiter_bytes`.
  - *Direct mode*: the stock httpx HTTP transport dials the engine's public URL, adding the optional upstream API key header.

  Routing/proxy code is therefore written exactly like a plain HTTP proxy; the transport is the only connectivity-specific code.
- **Streaming (SSE)**: chunk-level passthrough; inject an SSE comment (`: keep-alive\n\n`) whenever the upstream is silent for > 15 s (configurable) so long generations survive proxies/NAT; set `X-Accel-Buffering: no`; never buffer the response.
- **Timeouts** (all configurable): connect 5 s; non-stream read 300 s; stream idle 300 s (per chunk).
- **Client disconnect**: detected via request-disconnect check / stream close → `cancel` sent to the agent (tunnel mode) / upstream request aborted (direct mode) → slot released.
- **Failover**: if the upstream fails (connect error, 5xx) **before the first response byte**, retry once on the next candidate server for the same model. Never retry mid-stream (tokens already emitted).
- **Bodies**: request bodies forwarded byte-for-byte (images, tool calls, etc. — no parsing beyond extracting `model`, `stream`, and usage). Responses forwarded as-is with `model` rewritten to the resolved model.
- **Usage/metrics**: from the `usage` field (non-stream); for streams, request `stream_options: {"include_usage": true}` when the engine supports it, else estimate from delta counts.

---

## 8. Monitoring & Health

- **Liveness**: tunnel-mode servers — WS connected + heartbeat (§4), offline after 45 s of silence. Direct-mode servers have no persistent connection, so liveness is derived from the health check below (offline after 3 consecutive failures).
- **Health**: periodic `GET /v1/models` — through the tunnel, or directly for direct-mode servers (default every 60 s); 3 consecutive failures → server marked `degraded` (excluded from routing) until it recovers.
- **Per-request metrics**: TTFB, total latency, prompt/completion tokens, status, error class → EWMA in memory + one `RequestLog` row.
- **Snapshots**: one `ServerMetrics` row per server per 60 s (history for analytics).
- **Dashboard**: servers online, active/queued requests, per-server latency/throughput/error charts, request volume over time.

---

## 9. Data Model (SQLModel, SQLite WAL)

```
User(id, username UNIQUE, email, password_hash[argon2id], is_admin, created_at)

ClientKey(id, user_id→User, name, key_hash[sha256 UNIQUE], key_prefix,
          priority[low|medium|high], privacy_mode[bool], created_at, revoked_at)

Server(id, owner_id→User, name, connect_mode[tunnel|direct], engine_url,
       tunnel_token_hash[sha256 UNIQUE, nullable], engine_api_key_enc[nullable, Fernet],
       status[offline|online|degraded], node_type[fast|slow|auto],
       max_concurrent, share_scope[owner|specific|all], created_at, last_seen_at)

ServerUser(server_id→Server, user_id→User)          -- share_scope = specific

ServerModel(server_id→Server, model_id, meta_json, context_length, updated_at)

RequestLog(id, ts, key_id, user_id, server_id, model_requested, model_resolved,
           virtual_profile, status, error_class, latency_ms, ttft_ms,
           prompt_tokens, completion_tokens, key_priority, request_priority, streamed)

ServerMetrics(id, server_id, ts, ewma_ttfb_ms, ewma_latency_ms, ewma_tps,
              error_rate_1h, active, queued)

ConnectionPin(key_id→ClientKey, model, server_id→Server, expires_at,
              PRIMARY KEY (key_id, model))

VirtualProfile(name UNIQUE, strategy, entries_json[ordered {model, servers?}])

ModelPair(id, primary_model, secondary_model, context_threshold, enabled)
                                                 -- schema only in v1 (future pairing)

AdminApiToken(id, user_id, token_hash, name, created_at, last_used_at)

Setting(key PK, value_json)
```

- `engine_url` means the *local* engine URL as seen by the agent in tunnel mode, or the public URL in direct mode. `tunnel_token_hash` is null for direct servers; `engine_api_key_enc` is used only by direct-mode engines that require their own auth.
- **Indexes**: `RequestLog(ts)`, `RequestLog(key_id, ts)`, `RequestLog(server_id, ts)`, `ServerModel(server_id, model_id)`.
- **WAL mode** + `synchronous=NORMAL`; `RequestLog` written through a background batch writer (queue → flush every 0.5 s or 50 rows) to keep the hot path free of write contention.
- **Migrations**: Alembic with the async engine.
- **Retention**: `RequestLog` pruned nightly (default 30 days, configurable).

---

## 10. Administration

### 10.1 Web UI (Jinja2, server-side rendered)

| Page | Access | Contents |
|---|---|---|
| Login | public | username/password |
| Dashboard | all users | servers online, active/queued, recent activity, top charts |
| Servers | owner/admin | list + detail: status, connection type (tunnel/direct), models, metrics, settings (max concurrent, node type, share scope), **generated Docker command** (tunnel mode), revoke/regenerate token, delete |
| Users | admin | create/edit/delete, set admin flag |
| Client Keys | self (admin: all) | create (name, priority, privacy mode), list by name+prefix, revoke |
| Virtual Models | admin | edit pools: add/remove models, reorder |
| Analytics | self (admin: all) | request volume over time, per-key / per-server / per-model usage, latency & error breakdowns |
| Settings | admin | system config (timeouts, weights, TTLs, retention, TLS mode) |
| Profile | self | change password |

- **Sessions**: signed cookie (itsdangerous), 12 h expiry; CSRF double-submit token on all forms.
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
   docker run -d --name llm-router-agent --restart unless-stopped \
     --network host \
     -e ROUTER_URL="wss://router.example.com/tunnel" \
     -e TUNNEL_TOKEN="tun-…" \
     -e ENGINE_URL="http://127.0.0.1:8000" \
     <registry>/llm-router-agent:latest
   ```

   (`--network host` lets the agent reach the engine however it is hosted on that machine; attaching to the engine's Docker network is the alternative.)
3. **Direct mode**: no token or command — the server goes `online` as soon as the first health check succeeds.
4. User runs the command on their machine → agent connects outbound → server `online` → model discovery runs.
5. **Revoke** (tunnel): token deactivated, live WS closed, server marked offline. **Regenerate** issues a fresh token/command.

---

## 11. Security & Logging

- **Passwords**: argon2id. **Client keys / tunnel tokens / admin tokens**: high-entropy random, stored as SHA-256 hashes only (slow hashing unnecessary for high-entropy secrets).
- **Client key format**: `sk-lr-<43 base64url chars>`; the full key is shown **once** at creation; UI shows name + prefix.
- **Upstream API keys** (direct-mode engines that require their own auth): encrypted at rest (Fernet, key derived from the app secret), sent only to that engine, masked in the admin UI, never logged.
- **Logging**: structured JSON (structlog) with header redaction (`authorization`, `x-api-key`, tunnel tokens). **No request/response bodies** in logs or DB. Agent logs metadata only.
- **Tunnel**: wss:// (TLS), token auth at handshake, 16 MB message cap, one connection per server, in-flight cap per server.
- **Rate limiting**: optional per-key request-rate cap + queue caps (§6.2), configurable in settings.
- **CORS**: none on `/v1` (API clients use the Authorization header; browsers are not the target audience). Admin API is same-origin.

---

## 12. Project Structure (uv workspace)

```
llm_router/
├── pyproject.toml               # uv workspace root
├── packages/
│   ├── router/                  # main application
│   │   └── src/llm_router/
│   │       ├── main.py          # app factory + lifespan (db, tasks)
│   │       ├── config.py        # pydantic-settings (env + config.yaml)
│   │       ├── db.py            # async engine, WAL setup, sessions
│   │       ├── models/          # SQLModel tables (§9)
│   │       ├── schemas/         # Pydantic API schemas
│   │       ├── auth/            # key auth, admin sessions, admin tokens
│   │       ├── api/             # /v1/* OpenAI-compatible endpoints
│   │       ├── admin/           # SSR pages + /admin/api/v1 REST
│   │       ├── routing/         # queue, dispatcher, balancer, pins, virtual, discovery
│   │       ├── tunnel/          # WS endpoint, server registry, TunnelTransport
│   │       ├── monitor/         # health checks, EWMA metrics, log writer, cleanup
│   │       ├── templates/       # Jinja2
│   │       └── static/          # CSS, Chart.js
│   └── agent/                   # inference-server agent
│       └── src/llm_agent/
│           ├── main.py          # CLI (typer), env config
│           ├── client.py        # WS connect, backoff, heartbeat, reconnect
│           └── proxy.py         # req/res handling → httpx to local engine
├── tests/                       # unit + integration (mock engine)
├── Dockerfile.router
├── Dockerfile.agent
├── docker-compose.yml           # router (+ optional "tls" profile: nginx + certbot)
└── docs/
```

---

## 13. Deployment

- **Default — behind Coolify (recommended)**: Coolify deploys the `router` service; its Traefik terminates TLS (Let's Encrypt) and routes the public domain to `:8000` (HTTP + WebSocket upgrade). One exposed port. The `tls` compose profile is off.
- **Standalone TLS (optional)**: activate the `tls` compose profile → `nginx` (80/443; `proxy_buffering off`, long `proxy_read_timeout`, WS upgrade headers) + `certbot` (webroot, auto-renewal) in front of the app.
- **Direct Python**: `uv run llm-router` for dev or bare-metal.
- **Agent**: one container per *tunneled* inference server, launched from the admin-panel-generated command (§10.3). Direct-mode engines need no agent — the router reaches them over the public internet.
- **Volumes**: `./data` (SQLite, config.yaml), `./certs` (TLS profile only).
- **Sizing**: single uvicorn worker; SQLite WAL; state that must survive restarts is in SQLite, everything else (queue, EWMA, pins) is rebuilt in memory.

---

## 14. Testing

- **Unit**: priority rank table (all 9 levels + the three requirement rules), scoring/weights, pin expiry & invalidation, virtual model resolution, tunnel protocol framing, token hashing/redaction.
- **Integration** (pytest-asyncio): in-process mock OpenAI engine, reached both via an in-process agent over the real WS endpoint and via direct HTTP → full path: auth, eligibility, routing, queueing & priority ordering (including owner pass), pinning, streaming SSE, failover-before-first-byte, client-disconnect cancellation, server offline/online transitions (both connectivity modes).
- **Contract**: OpenAI request passthrough (tools, images, extra fields) and response shape.
- **Load**: asyncio script driving N mock engines through the router; assert queue fairness by rank, no slot leaks, and correct 503/504 behavior at caps.

---

## 15. Future Extension Points (designed now, implemented later)

- **`RoutingStrategy` ABC**: `async def select(ctx: RequestContext) -> Selection | None`. v1 ships `ScoredLoadBalancingStrategy`. All routing decisions flow through this interface.
- **Model pairing**: `ModelPair` table exists in the v1 schema. Future `ContextLengthStrategy`: estimate prompt length (heuristic, e.g. chars/4, or `max_tokens` hints); below the pair's threshold → primary (small/fast node), above → secondary (large/slow node).
- **Smart routing**: a `ComplexityEstimator` hook in the strategy chain (v1 = neutral no-op); later a lightweight classifier (JEV-style or better) whose score feeds the same selection logic.
- **API translation**: `UpstreamAdapter` interface (v1 = `OpenAIAdapter` passthrough); later Anthropic/custom adapters.
- **Multi-engine per server**: `Server.engine_url` would become a `ServerEndpoint` table; the tunnel protocol already carries arbitrary paths, so nothing else changes.

---

## 16. Implementation Phases

1. **Scaffold** — uv workspace, config, async DB + Alembic, app factory, `/healthz`.
2. **Auth & admin core** — users, argon2, sessions, login UI, admin API tokens.
3. **Tunnel** — WS endpoint + registry + protocol; agent (connect/heartbeat/reconnect); server registration + Docker command generation.
4. **Proxy core** — transport selection (`TunnelTransport` + direct HTTP); non-streaming `/v1/chat/completions`; `/v1/models`; model discovery.
5. **Streaming** — SSE passthrough, keep-alive injection, cancellation, failover-before-first-byte.
6. **Routing** — priority queue + dispatcher (owner pass), scoring/load balancing, connection pinning, virtual models.
7. **Monitoring** — health checks, EWMA metrics, RequestLog writer, ServerMetrics snapshots, dashboard + analytics pages.
8. **Admin completion** — servers/keys/users/virtual/settings/profile pages; REST API; config import/export (JSON/YAML).
9. **Deployment** — Dockerfiles, compose (+ optional `tls` profile), Coolify runbook, agent image.
10. **Hardening** — full test suite, log-redaction audit, rate limits, docs.

---

## 17. Open Questions

- Default queue wait timeout (60 s) and caps (10× per server / 256 global) — validate against real client SDK timeout behavior.
- JSON/base64 tunnel framing is fine for LLM-scale traffic; confirm no need for binary framing before finalizing the agent image.
- Agent image registry/org name (e.g. `ghcr.io/<org>/llm-router-agent`).
- Whether low-priority requests should ever be *rejected* when fast nodes are busy but slow nodes are free (v1: no — scoring deprioritizes them instead).
