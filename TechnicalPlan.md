# Technical Plan

## Architecture Overview

```
┌─────────────────────────────────────────────────────────────────┐
│                        PUBLIC INTERNET                           │
│                                                                  │
│   LLM Clients ───────────────────────────────────────┐           │
│                                                      │           │
│   Admin Panel Users ──────────────────────────────┐  │           │
│                                                    │  │           │
└────────────────────────────────────────────────────┼──┼───────────┘
                                                     │  │
                    ┌────────────────────────────────┼──┼────────┐
                    │         Router (Public VPS)     │  │        │
                    │                                 │  │        │
                    │  ┌──────────┐  ┌────────────┐   │  │        │
                    │  │ FastAPI  │  │ frps (7000)│   │  │        │
                    │  │ App      │  │ (control)  │   │  │        │
                    │  │ (80/443) │  └────────────┘   │  │        │
                    │  └────┬─────┘                   │  │        │
                    │       │                         │  │        │
                    │  ┌────┴─────────────────────────┼──┼───┐    │
                    │  │  Tunnel Channel (encrypted)   │  │   │    │
                    │  └───────────────────────────────┼──┼───┘    │
                    └──────────────────────────────────┼──┼────────┘
                                                       │  │
                    ┌──────────────────────────────────┼──┼────────┐
                    │         Inference Servers          │  │        │
                    │         (behind NAT/firewall)      │  │        │
                    │                                    │  │        │
                    │  ┌──────────────┐  ┌────────────┐ │  │        │
                    │  │ frpc (client)│  │ frpc       │ │  │        │
                    │  │ (outbound)   │  │ (outbound) │ │  │        │
                    │  └──────┬───────┘  └────┬───────┘ │  │        │
                    │         │                │         │  │        │
                    │  ┌──────┴───────┐  ┌────┴───────┐ │  │        │
                    │  │ LLM Engine   │  │ LLM Engine │ │  │        │
                    │  │ (Ollama etc) │  │ (vLLM etc) │ │  │        │
                    │  └──────────────┘  └────────────┘ │  │        │
                    └────────────────────────────────────────────────┘
```

## Core Components

### 1. FastAPI Application

The main application providing:
- **OpenAI-compatible API endpoint** (`/v1/chat/completions`, `/v1/models`, etc.)
- **Admin web interface** (Jinja2 server-side rendered templates)
- **Admin REST API** (for AI agent configuration and frontend communication)

### 2. frp Tunneling

- **frps (server)** runs on the router machine, listening on port 7000 for inbound frp client connections
- **frpc (client)** runs on each inference server as a Docker container, connecting outbound to the router
- Traffic is encrypted over the tunnel — inference server endpoints are never publicly accessible
- The router's FastAPI app accesses inference servers via `localhost` on a designated port with `Host` header routing

### 3. SQLite Database (WAL mode)

Data models:
- **User** — id, username, email, password_hash, is_admin, created_at
- **ClientKey** — id, user_id, key (hashed), name, priority (low/medium/high), privacy_mode (can route to shared endpoints?), created_at
- **Server** — id, owner_id, name, status (online/offline), max_concurrent_requests, node_type (fast/slow), share_scope (none/private/all), allowed_users, created_at
- **ServerConnection** — id, server_id, token (hashed), frp_proxy_name, connected_at, last_heartbeat, frp_client_version
- **RequestLog** — id, key_name, user_id, server_name, model, status_code, latency_ms, tokens_sent, tokens_received, created_at
- **ServerMetrics** — id, server_id, avg_latency_ms, error_rate, tokens_per_second, active_connections, last_updated
- **ConnectionPin** — id, key_name, model, server_id, created_at, expires_at (TTL-based, no DB cleanup job needed — just query `WHERE expires_at > NOW()`)

### 4. Routing Engine

**Priority system** (multi-dimensional):
- Each request has a priority: low, medium, or high
- Each client key has a priority: low, medium, or high
- Combined priority for queue ordering:
  1. High-priority client + high-priority request → highest
  2. High-priority client + medium-priority request
  3. Medium-priority client + high-priority request
  4. Medium-priority client + medium-priority request
  5. Low-priority client + high-priority request
  6. Medium-priority client + low-priority request
  7. Low-priority client + medium-priority request
  8. Low-priority client + low-priority request → lowest
- Owner priority: owner's requests get preference on their own servers when online; capacity returns to shared pool when owner's server is offline
- Queue is non-persistent (inflight connections only)
- Active requests are never terminated for higher-priority arrivals

**Connection pinning** (prompt caching optimization):
- When a request from a client using a certain key has recently been routed to a server for a specific model, subsequent requests from that same key for the same model are routed back to that same server within a configurable time window
- This maximizes KV cache / prompt caching on the inference server
- If the pinned server is unavailable, the request falls back to normal routing logic
- Pin entries are invalidated when the server goes offline or the timeout expires

**Load balancing** considers:
- Server availability (online/offline)
- Performance metrics (latency, error rate, throughput)
- Node type (fast/slow)
- Current concurrency vs. max_concurrent_requests
- Server share scope (only owner, specific users, or all)
- Connection pinning (check pinned server before load balancing)

**Model discovery** (`/v1/models`):
- Returns only models from endpoints the requesting key is authorized to access
- Aggregates models from all online servers the key can reach
- Caches model list, refreshes when servers come/go online

### 5. Health Monitoring

- frp client auto-reconnects on network drop
- Router tracks last heartbeat per server connection
- Server marked offline if no heartbeat within timeout period (configurable, default 5 minutes)
- Server marked online when frp client connects and authenticates
- Optional: active health checks by sending a lightweight request to the LLM engine

### 6. Tunnel Management

**Server registration flow:**
1. User logs into admin panel → "Register Server"
2. User provides: server name, LLM engine port (default 8000), max concurrent requests, node type (fast/slow), share scope (none/private/all), allowed users (if private)
3. Router generates a unique tunnel token (32-byte random hex)
4. Router creates a server record and connection record in the database
5. Router generates a Docker command with the token
6. User runs the command on their server
7. frp client connects → router matches token → server marked online
8. Router discovers models from the new server (if accessible to the owner)

**Generated Docker command:**
```bash
docker run -d --name llm-tunnel --restart unless-stopped \
  snowdreamtech/frpc:latest \
  frpc \
  --server_addr <router-hostname> \
  --server_port 7000 \
  --token <generated-token> \
  --type http \
  --local_ip 127.0.0.1 \
  --local_port 8000 \
  --custom_domain <server-id>.<router-hostname>
```

**Token lifecycle:**
- Token is a 32-byte random hex string
- Stored hashed in the database (never stored in plaintext)
- Long-lived (no expiry) — inference servers may be offline for days
- Revocable from admin panel at any time
- When revoked, the server record is deactivated; user must generate a new command to reconnect
- Token is never logged — only server name, status, and connection metadata are recorded

**Future: TOML config support** — CLI flags are sufficient for v1. TOML config file support can be added later for advanced users.

### 7. Admin Interface

Server-side rendered via Jinja2 templates, served by FastAPI.

**Pages/Features:**
- **Login** — username/password authentication
- **Dashboard** — overview of system status: total servers online, active requests, recent activity
- **Servers** — list of registered servers with status, connection info, model discovery, health metrics. Actions: generate command, revoke token, edit settings, delete
- **Users** — (admins only) list, create, edit, delete users. Set admin flag
- **Client Keys** — list keys by user, create new keys with priority and privacy settings, revoke keys
- **Analytics** — request volume over time, per-key usage, per-server usage, latency distributions, error rates
- **Settings** — system configuration (Let's Encrypt domain, SSL cert path, frp ports, health check intervals)
- **Profile** — change password

**Security:**
- Passwords hashed with bcrypt/argon2
- Client keys hashed (stored as hash, never plaintext)
- Tunnel tokens hashed (stored as hash, never plaintext)
- No message contents logged
- No raw tokens in any logs or UI

### 8. Request Logging & Analytics

**Logged per request:**
- Timestamp
- Client key name (not the secret key itself)
- User ID/name
- Server name (not IP)
- Model requested
- HTTP status code
- Latency (ms)
- Tokens sent
- Tokens received
- Request priority

**Not logged:**
- Message contents (user prompts, assistant responses)
- Raw client keys
- Tunnel tokens
- Sensitive headers

### 9. SSL/TLS

- Let's Encrypt auto-provisioning via ACME
- Router needs a public domain with DNS pointing to the router's IP
- Certificates auto-renewed
- HTTP→HTTPS redirect on the main API endpoint
- Admin panel served over HTTPS
- The frp tunnel itself provides encryption between router and inference servers (frp has built-in TLS for the control channel)

### 10. Project Structure

Monorepo, single FastAPI app with internal modules:

```
llm_router/
├── main.py                  # FastAPI app entry point
├── config.py                # Settings (env vars, TOML)
├── database.py              # SQLite connection, WAL mode setup
├── models/                  # SQLModel database models
│   ├── user.py
│   ├── client_key.py
│   ├── server.py
│   ├── server_connection.py
│   ├── request_log.py
│   ├── server_metrics.py
│   └── connection_pin.py
├── schemas/                 # Pydantic schemas for API validation
│   ├── user.py
│   ├── client_key.py
│   ├── server.py
│   └── request.py
├── auth/                    # Authentication & authorization
│   ├── login.py
│   ├── key_auth.py          # OpenAI key authentication for API routes
│   └── permissions.py       # Admin vs. user permissions
├── routing/                 # Request routing logic
│   ├── router.py            # Main routing decision engine
│   ├── priority.py          # Priority queue management
│   ├── load_balancer.py     # Server selection logic
│   ├── health.py            # Health monitoring
│   └── upstream.py          # frp tunnel communication
├── api/                     # OpenAI-compatible API endpoints
│   ├── chat.py              # /v1/chat/completions
│   ├── models.py            # /v1/models
│   └── audio.py             # /v1/audio/* (future)
├── admin/                   # Admin API endpoints
│   ├── users.py
│   ├── keys.py
│   ├── servers.py
│   ├── analytics.py
│   └── settings.py
├── templates/               # Jinja2 templates
│   ├── base.html
│   ├── login.html
│   ├── dashboard.html
│   ├── servers.html
│   ├── users.html
│   ├── keys.html
│   ├── analytics.html
│   └── profile.html
├── static/                  # CSS, JS, images
├── frp/                     # frp integration
│   ├── server.py            # frps management
│   ├── client.py            # frp client command generation
│   └── tunnel.py            # Tunnel communication layer
├── migrations/              # Database migrations
├── tests/
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml
└── uv.lock
```

### 11. Deployment

**Docker Compose** (recommended):
```yaml
services:
  llm-router:
    build: .
    ports:
      - "80:80"
      - "443:443"
      - "7000:7000"   # frp control channel
    volumes:
      - ./data:/app/data          # SQLite database, config
      - ./certs:/etc/letsencrypt  # Let's Encrypt certs
    environment:
      - DOMAIN=router.yourdomain.com
      - SMTP_HOST=...
      - SMTP_PORT=...
    restart: unless-stopped

  # frp client for inference servers runs as separate containers
  # on each inference server, not in this compose file
```

**Coolify** deployment:
- Deploy the Docker Compose stack via Coolify
- Coolify handles the public domain, reverse proxy, and initial SSL
- The app handles its own Let's Encrypt certs for the frp tunnel endpoint

**Direct Python** (alternative):
- `uv run python -m main`
- Requires system-level SSL cert management

### 12. Future Architecture Considerations

**Model Pairing:**
- Design routing engine with an abstract `RouterStrategy` interface
- Current implementation: simple priority + performance-based routing
- Future implementation: context-length-aware routing that pairs small/fast with large/slow models
- The abstraction layer means pairing can be plugged in without changing the core routing code

**Smart Routing:**
- Design routing engine to accept a "complexity score" as a routing factor
- Future component: a lightweight classifier (potentially JEV style decision model) that scores request complexity before routing
- The classifier output feeds into the existing priority/selection logic

**API Standard Translation:**
- Design upstream communication with an abstract `UpstreamAdapter` interface
- Current implementation: direct OpenAI-compatible HTTP passthrough
- Future implementation: adapters for Anthropic, custom APIs, etc.
