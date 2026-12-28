# buncha.ai

**A powerful AI router in front of all your inference servers — one API endpoint for every model,
with priorities and pooling built for friends and groups to share hardware.**

- Open-source AI router
- Designed for locally hosted AI
- Any inference engine: llama.cpp, oMLX, Strata, Basalt
- API compatibility: OpenAI & Anthropic
- Supports text, images, audio, decision models
- Multi-user: pool and share servers and models with friends
- Virtual models: pool models and servers under one name so apps go to whatever is available
- Powerful web UI: configure it all, usage analytics, leaderboards and more
- User management: signup controls, invite codes, admin approval
- Configure it with agents: a REST API, an MCP server at `/mcp`, and a CLI (`buncha`)
- Up to 6× faster multi-agent workflows on single-concurrency servers
- Owner Priority: your servers serve you first, you only share idle capacity
- Key Priorities: background jobs don't starve your agents or chat bots

buncha.ai is an async FastAPI reverse proxy in front of your OpenAI-compatible engines — LM Studio,
oMLX, vLLM, llama.cpp, Strata, and others. It exposes the OpenAI-compatible `/v1` API and the
Anthropic Messages API on one address, and handles routing, priorities, load balancing, private
connectivity, monitoring, and administration.

It is built for self-hosted inference: machines go offline, engines unload models when idle, and
one box may be fast but small while another is slow but large. The router prefers warm models,
fails over before the first byte, keeps prompt caches hot, and does not assume a static datacenter.

## Who it is for

- **Self-hosters** who want one API endpoint instead of juggling IPs, ports, and per-machine
  quirks.
- **People pooling engines** — households, friend groups, homelab communities — where each owner
  keeps control over what their hardware shares, who may use it, and their own priority.
- **Small teams and businesses** sharing GPU workstations across projects, with per-key priorities,
  concurrency caps, analytics, and API automation while prompts and models stay on their hardware.

## What it does for you

- **Share your hardware, keep priority access.** A server left unshared serves only you. When
  shared, it donates only idle capacity to others, while your own queued requests keep priority.
- **Take a server offline quietly.** Disabling a server stops new requests immediately while
  in-flight streams finish; re-enabling restores it without restarting its agent.
- **Control who shares what.** Share scopes (owner-only, named people, or everyone), share windows,
  and per-key priorities let you contribute a GPU without losing control of it.
- **Run it for a team.** Give each project or client its own client key with a priority and privacy
  mode, cap each engine's concurrency, and drive everything through the admin REST API or
  config-as-code.
- **Keep private work private.** A client key with *privacy mode* keeps its requests on your
  hardware — never on shared servers.
- **Cut prefill thrash on agentic turns.** Connection pinning and conversation residency keep a long
  agent chain on the same server and model, single-model batching serves queued turns for the
  resident model ahead of a swap, and the warm-handoff gate avoids cold or mid-swap engines — so
  long prompts are re-prefilled far less often.
- **Reach engines behind NAT.** No port forwarding or third-party tunnels: a small agent container
  opens one outbound WebSocket, and the engine is never exposed publicly.
- **Use the SDK you already have.** OpenAI SDKs work unchanged: point `base_url` at the router for
  chat completions, the Responses API (including `previous_response_id` chains), embeddings, images,
  audio, moderations, and model listings.

## Key features

**Routing and load balancing**
- **Virtual models**: `any` (least-loaded), `preferred_order` / `best` (curated ranking), `fastest`
  (measured throughput), and `custom`, editable in the UI, with optional per-model cost tie-breaking.
- Priority queues per server: low / medium / high client-key tiers and request priorities,
  dispatched in strict rank order, with an owner-priority pass.
- **Connection pinning** for prompt caching: follow-up requests from the same key and model return
  to the same server while the KV cache is hot.
- **Warm-model preference**: per-model `ready` / `loading` / `unloaded` state is tracked, warm
  models beat cold ones, and cold engines are signalled rather than silently hit.
- **Sticky Responses routing**: a `previous_response_id` returns to the engine that produced it.
- **Enable/disable per server**: an operator switch independent of health probes. A server stopped
  by a guard (`disabled_by_guard`) returns only when its guard clears.
- Failover before the first byte, capability-gap failover when an engine lacks an advertised
  endpoint, and cancel-on-disconnect for both queued and dispatched requests.
- Scoring from live EWMA metrics: tokens/sec, total latency, error rate over the last hour, free
  capacity, and node affinity. Time to first byte is measured and reported but is not a score term.

**Connectivity**
- **Tunnel mode**: an outbound-only WebSocket agent with heartbeat liveness. Register a home server
  and copy the generated `docker run` command from the admin panel.
- **Direct mode**: the router dials publicly reachable engines, with optional per-engine API keys
  encrypted at rest.
- SSE passthrough with keep-alive comments that survive nginx/Cloudflare/NAT idle timeouts;
  multipart and binary bodies are forwarded byte-for-byte.

**Admin and monitoring**
- Server-rendered admin panel (Jinja2, no JS framework): dashboard, servers, peers, keys, users,
  virtual models, model costs, analytics, and settings.
- A federated peer's catalog row is marked **federated peer** on the Servers page and edited on the
  Peers page: its name is the peer's handle, its address is the peer's own URL, and removing the
  federation is a Peers-page act, so the machine card prints those two values read-only and offers
  no delete.
- Every user can register servers and client keys and see their own analytics: request volume,
  per-key / per-server / per-model usage, latency and error breakdowns, and cache and warm-model
  effectiveness.
- Signup is **gated by default**: a codeless signup creates a pending request an admin must approve
  (`allow_public_signup = true`, `signup_auto_approve = false`). Set `signup_auto_approve` to
  create accounts immediately, or `allow_public_signup = false` to require an invite code. Invite
  codes are single-use by default (`max_uses = 1`) and can be created with more uses and a campaign
  name.
- Full REST admin API (`/admin/api/v1`), JSON/YAML config export and import, first-boot seeding from
  `config.yaml`, and a bundled **MCP server** that exposes the admin API as agent tools
  ([`docs/mcp.md`](docs/mcp.md)). The router serves those tools on its own port at **`/mcp`** (#1160),
  authenticated with the caller's own admin API token, so a harness points at the instance it already
  knows; the standalone `buncha-ai-mcp` process stays available when you want a separate MCP port and
  inbound token (#272). A **`buncha` command line** installs on your own machine to sign in, manage
  keys and API tokens, and launch OpenCode, Pi or Codex against the router
  ([`docs/cli.md`](docs/cli.md)).

**Security and hygiene**
- argon2id passwords; client keys, tunnel tokens, and admin API tokens stored only as hashes;
  upstream engine keys encrypted at rest (Fernet).
- Signed-cookie sessions (`HttpOnly`, `Secure` behind TLS), CSRF tokens on forms, and a same-origin
  check on session-authenticated admin writes.
- SSRF guard on direct-mode engine URLs, per-key rate caps, request body caps enforced before
  buffering, and log redaction — **no message contents or secrets are ever logged**.

## Quick start

Three ways to get an instance running, each tested end to end. Each method is a minimal
copy-paste block; the linked guide goes deeper.

### 1. Docker (recommended) — internal LAN

Plain HTTP on a private box: the simplest setup — no TLS, no DNS, no clone.

```bash
cat > buncha.env <<EOF                                  # run once — re-running breaks stored keys
BUNCHA_AI_SESSION_SECRET=$(openssl rand -hex 32)
BUNCHA_AI_ENGINE_SECRET=$(openssl rand -hex 32)
EOF
chmod 600 buncha.env
docker volume create buncha-ai-data
docker run -d --name buncha-ai --restart unless-stopped \
  -p 8000:8000 -v buncha-ai-data:/data --env-file buncha.env \
  ghcr.io/boristsr/buncha-ai:stable
timeout 150 bash -c 'until docker inspect -f "{{.State.Health.Status}}" buncha-ai 2>/dev/null | grep -q healthy; do sleep 2; done'
docker logs buncha-ai 2>&1 | grep -A6 "First-boot bootstrap"   # the one-time admin password
```

Sign in at `http://localhost:8000` — or `http://<machine's-IP>:8000` from another machine — as
`admin` with that password. Port 8000 taken? Change the *left* side of `-p 8000:8000`.
`:stable` is the latest *release* — it moves only when a release is cut (`:latest` is the gated
`main` line and `:dev` the pre-release one; channel table:
[`docs/deployment.md`](docs/deployment.md) §5). It first appears with the release cut after #1187 —
until then, pull the newest version tag (`:v0.2.1` at the time of writing).
**More detailed quickstart:** [`docs/quickstart-http.md`](docs/quickstart-http.md) — the full
guide, Compose variant included.

### 2. Docker (recommended) — public deployment, HTTPS with Caddy

The same image behind Caddy, with a real certificate it fetches and renews itself. Point a DNS
A record for `router.example.com` at the machine first, then replace the name everywhere:

```bash
cat > buncha.env <<EOF                                  # run once — re-running breaks stored keys
BUNCHA_AI_SESSION_SECRET=$(openssl rand -hex 32)
BUNCHA_AI_ENGINE_SECRET=$(openssl rand -hex 32)
BUNCHA_AI_PUBLIC_URL=https://router.example.com
BUNCHA_AI_COOKIE_SECURE=true
EOF
chmod 600 buncha.env
docker volume create buncha-ai-data
docker run -d --name buncha-ai --restart unless-stopped \
  -p 127.0.0.1:8000:8000 -v buncha-ai-data:/data --env-file buncha.env \
  ghcr.io/boristsr/buncha-ai:stable
cat > Caddyfile <<EOF
router.example.com {
    reverse_proxy 127.0.0.1:8000
}
EOF
docker run -d --name caddy --restart unless-stopped --network host \
  -v "$PWD/Caddyfile:/etc/caddy/Caddyfile:ro" -v caddy_data:/data -v caddy_config:/config \
  caddy:latest
timeout 150 bash -c 'until docker inspect -f "{{.State.Health.Status}}" buncha-ai 2>/dev/null | grep -q healthy; do sleep 2; done'
docker logs buncha-ai 2>&1 | grep -A6 "First-boot bootstrap"   # the one-time admin password
```

Caddy asks Let's Encrypt for the certificate on first start — the record must resolve here and
ports 80/443 must be free. Sign in at `https://router.example.com`. **More detailed quickstart:**
[`docs/quickstart-caddy.md`](docs/quickstart-caddy.md) — the full guide, Compose variant
included; its LAN variant covers a private box that wants TLS without a public name.

### 3. Directly with UV, without Docker

Requires [uv](https://docs.astral.sh/uv/) and Python **3.14** (3.15 is held back until `pyyaml`
publishes cp315 wheels). From a clone of the repo:

```bash
uv sync                                             # install the workspace
cp .env.example .env                                # set BUNCHA_AI_SESSION_SECRET and
                                                    # BUNCHA_AI_ENGINE_SECRET
uv run alembic -c packages/router/alembic.ini upgrade head   # create the schema
uv run buncha-ai                                   # http://:8000 — answers IPv4 and IPv6
```

Open `http://localhost:8000` for the admin panel — bootstrap an admin via environment variables
or `data/config.yaml` on first boot.
**More detail:** [`docs/development.md`](docs/development.md).

## How it works

- **One async process, one event loop.** A single FastAPI process sized for a shared pool of
  self-hosted engines (tens of concurrent streams), with SQLite (WAL) + Alembic and a background
  request-log writer.
- **Transport abstraction.** Every engine uses an `httpx.AsyncBaseTransport`: `TunnelTransport`
  maps HTTP requests onto tunnel frames; direct mode uses stock httpx. Routing is written as a plain
  HTTP proxy; connectivity is the only mode-specific layer.
- **Request lifecycle.** Key auth → model resolution (`server/model`, `username/profile`) →
  candidate scoring → priority queue admission → slot → upstream dispatch → streaming passthrough →
  metrics and request log. Queued requests dispatch in priority order; active requests are never
  preempted.
- **Tunnel protocol.** A small WebSocket protocol (`hello`, `ping`/`pong`, `req`/`req_data`/`res`)
  multiplexes concurrent requests over one outbound connection, with chunked frames for large
  bodies and liveness detection for half-open sockets.
- **API surface.** The implemented OpenAI surface and its documented gaps are in
  [`docs/api.md`](docs/api.md). Router-generated errors use the envelope of the door where they
  happened: OpenAI shape on the OpenAI doors, Anthropic shape on the Messages door
  ([`docs/anthropic.md`](docs/anthropic.md) §7). Engine errors are relayed unchanged.

### Stack and layout

Python 3.14 · FastAPI · SQLModel + Pydantic · SQLite (WAL) + Alembic · Jinja2 SSR · uv workspace.

```
pyproject.toml            # uv workspace root (members: packages/router, packages/tunnel, packages/mcp, packages/cli)
Dockerfile.router         # router image (multi-stage uv build, non-root, healthcheck)
Dockerfile.tunnel         # tunnel agent image
docker-compose.yml        # the buncha service; TLS belongs to whatever you put in front
packages/
  router/                 # main application (importable as buncha_ai)
    src/buncha_ai/        #   config, db, models, admin, proxy, routing, tunnel, monitor, auth
    alembic/              #   migrations
  tunnel/                 # inference-server agent (importable as buncha_ai_tunnel)
  mcp/                    # MCP server wrapping the admin API as agent tools
    src/buncha_ai_mcp/    #   36 agent tools + a REST client for the admin API
  cli/                    # the `buncha` command line (importable as buncha_ai_cli) — installs on a
    src/buncha_ai_cli/    #   user's machine, not on the server, on the MCP package's API client
tests/
data/                     # SQLite (WAL) + config.yaml (gitignored)
```

## Documentation

- Requirements: [`ProjectRequirements.md`](ProjectRequirements.md)
- Architecture: [`TechnicalPlan.md`](TechnicalPlan.md)
- Client API (`/v1`): [`docs/api.md`](docs/api.md)
- Authentication model: [`docs/authentication.md`](docs/authentication.md)
- Admin REST API: [`docs/admin-api.md`](docs/admin-api.md)
- MCP server: [`docs/mcp.md`](docs/mcp.md)
- The `buncha` command line: [`docs/cli.md`](docs/cli.md)
- Agent entry point: [`AGENTS.md`](AGENTS.md)
- Anthropic Messages API (`/v1/messages`): [`docs/anthropic.md`](docs/anthropic.md)
- Adding engines, protocols, and strategies: [`docs/extensibility.md`](docs/extensibility.md)
- Development guide: [`docs/development.md`](docs/development.md)
- Deployment runbook: [`docs/deployment.md`](docs/deployment.md)
- Deploying on Coolify: [`docs/deploy-coolify.md`](docs/deploy-coolify.md)
- Quick start (no clone, published image), plain HTTP: [`docs/quickstart-http.md`](docs/quickstart-http.md)
- Quick start (no clone, published image), HTTPS behind Caddy: [`docs/quickstart-caddy.md`](docs/quickstart-caddy.md)
- Self-hosting with Compose, plain HTTP: [`docs/self-host-http.md`](docs/self-host-http.md)
- Self-hosting with Compose and Caddy TLS: [`docs/self-host-https.md`](docs/self-host-https.md)
- Connecting your own inference server: [`docs/tunnel-agent.md`](docs/tunnel-agent.md)
- Peering with another router: [`docs/peering.md`](docs/peering.md)
- Worked examples: [`docs/examples/README.md`](docs/examples/README.md)
- Security and hardening: [`docs/security.md`](docs/security.md)
- Load-testing a live router: [`scripts/loadtest/README.md`](scripts/loadtest/README.md)

## License

buncha.ai is free software, released under the **GNU Affero General Public License v3.0 only**
(`AGPL-3.0-only`). Copyright (C) 2026 Philip Edwards. The full text is in
[`LICENSE`](LICENSE), and each published package carries a copy so the terms travel with the wheel.

The Affero clause is the difference that matters for a router: if you run a modified version and
let people use it over a network, you must offer those users the source of your modification too.
Sharing unmodified buncha.ai, or running it only for yourself and your group, is unaffected.

Every page states the copyright and the licence in its footer, including the sign-in page a visitor
reads before they have an account, so these terms are visible in a running router and not only in a
repository somebody had to think to open.

## References

- LM Studio API: https://lmstudio.ai/docs/developer
- oMLX: http://omlx.ai/
- Strata: https://github.com/Niko1221/Strata

---

*Formerly LLM Router. The product was renamed in December 2026; older commits and issues use
`LLM Router` and mean this product.*
