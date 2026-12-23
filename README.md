# buncha.ai

**One endpoint, two doors — OpenAI-compatible and Anthropic Messages — in front of all your inference engines.**

Formerly **LLM Router**. The product was renamed in December 2026, and history is not rewritten:
commit messages and issue threads written before that say `LLM Router` and mean this product, so
a reference you follow from outside the tree still resolves.

buncha.ai is a fully async FastAPI reverse proxy that sits in front of many OpenAI-compatible
engines — LM Studio, oMLX, vLLM, llama.cpp, Strata, whatever you have running — and exposes two
client doors on one address: the OpenAI-compatible /v1 API and the Anthropic Messages API. It is
not an inference engine or a cluster: it is the smart layer between your apps and your hardware,
handling routing, priorities, load balancing, private connectivity, monitoring, and administration.

It is built for the messy reality of self-hosted inference: your PCs shut down, engines unload
models when idle, one box is fast but small and another is slow but huge. The router prefers
warm models, fails over before the first byte, keeps prompt caches hot, and never assumes a
static datacenter behind it.

## Who it's for

- **Self-hosters** running inference on their own hardware — a desktop with LM Studio, a Mac
  with oMLX, a GPU box running vLLM — who want one clean API endpoint instead of juggling IPs,
  ports, and per-machine quirks.
- **People who share and pool their engines** — households, friend groups, homelab communities —
  where machines from several people form one shared pool, and each owner keeps full control over
  what their hardware shares, who may use it, and how their own requests get priority on it.
- **Small businesses and teams** managing inference resources internally: a handful of GPU
  workstations shared across projects and departments, with per-key priorities, concurrency
  caps, usage analytics, and automation via API — while prompts, data, and models never leave
  your own infrastructure.

## Why you'd want this

- **Need your local model reserved for you?** Set a server's share scope to *owner-only* and it
  serves only you — and your queued requests dispatch ahead of everyone else's **on your own
  hardware**, without preempting a request already running. Nothing is reserved in the other
  direction: a server you *have* shared gives its spare capacity to whoever may route to it, and an
  owner-only server's idle slots stay idle until you share it. No reservation ceremony, no
  reclamation step.
- **Server too loud at night?** Flip its enable switch off in the admin UI and the box leaves
  rotation immediately — new requests stop going there no matter how healthy it is, while
  in-flight streams finish gracefully. Flip it back on in the morning and it rejoins the pool.
- **Pooling hardware with friends or teammates?** Share scopes (owner-only, specific people, or
  everyone), the *hours* a share is in force when you would rather your box were yours overnight
  (#693), per-key priorities, and owner-priority routing mean you can contribute your GPU to a
  shared pool without ever losing control of it — and everyone sees their own usage analytics.
- **Running it for a business?** Give each project, team, or client its own client key with its
  own priority and privacy mode, cap each engine's concurrency, tag boxes as fast or slow nodes,
  and drive the whole system through the admin REST API or config-as-code files — all on hardware
  you own, with no tokens leaving your network.
- **Privacy-sensitive work?** Give a client key *privacy mode* and its requests never leave your
  own servers — no shared hardware, ever.
- **Home server behind NAT and firewalls?** No port forwarding, no Cloudflare tunnels, no third
  parties. A small agent container makes a single **outbound** WSS connection; the engine is
  never publicly exposed.
- **One API for every client.** OpenAI SDKs work unchanged: point `base_url` at the router and
  your apps get chat completions, the Responses API (with stateful `previous_response_id`
  chains), embeddings, images, audio, moderations, and a model catalog — across every engine.

## Key features

**Routing & load balancing**
- Priority queue per server: low / medium / high client keys and request priorities, dispatched
  in strict rank order, with an owner-priority pass on each server's own hardware.
- Scoring from live EWMA metrics — tokens/sec, total latency, the last hour's error rate, free
  capacity, and a node-affinity bonus, applied as a weighted sum; time to first byte is measured and
  reported, but it is not one of the score's terms. Measured, not guessed.
- **Connection pinning** for prompt caching: follow-up requests from the same key for the same
  model return to the same server while the KV cache is hot.
- **Warm-model preference**: per-model load state (`ready` / `loading` / `unloaded`) is tracked,
  warm models beat cold ones, and cold engines are signalled rather than silently hit.
- **Virtual models**: `any` (least-loaded), `best` (admin-curated quality ranking), `fastest`
  (measured throughput), plus custom profiles — editable in the UI, with optional per-model
  cost as a tie-breaker.
- Sticky routing for the stateful Responses API: a `previous_response_id` is hard-routed back to
  the engine that produced it, overriding everything else.
- **Manual enable/disable per server** (web + REST): an operator switch that gates routing
  independent of health probes — disable a box to stop new requests while in-flight streams
  finish, re-enable to restore it instantly, unless a guard owns that row (`disabled_by_guard`):
  #277's `private_engine_urls` returns when the private-engine URL switch returns, and #289's
  `engine_address` — the stored host's DNS answer moved somewhere the policy forbids — returns
  only after the engine URL is re-pointed and its owner enables it.
- Failover before the first byte, capability-gap failover when an engine advertises a model but not
  the endpoint, and cancel-on-disconnect in **both** phases: a queued waiter is dropped (#169) and
  a dispatched non-streaming attempt is closed at the engine with its slot returned at once (#322),
  so a caller who hung up stops holding a machine.

**Connectivity**
- **Tunnel mode**: outbound-only WebSocket tunnel with heartbeat liveness — register a home
  server with a single copy-pasted `docker run` command generated by the admin panel.
- **Direct mode**: the router dials publicly reachable engines directly, with optional
  per-engine API keys (encrypted at rest).
- SSE streaming passthrough with keep-alive comments that survive nginx/Cloudflare/NAT idle
  timeouts; multipart and binary bodies forwarded byte-for-byte.

**Admin & monitoring**
- Server-side-rendered admin panel (Jinja2, no JS framework): dashboard, servers, keys, users,
  virtual models, model costs, analytics, settings.
- Every user — not just admins — can register client keys and servers, and see their own usage
  analytics: request volume over time, per-key / per-server / per-model usage, latency and error
  breakdowns, pin and warm-model effectiveness.
- Signup is **open by default**: a visitor with no invite code creates a pending request an
  admin approves on the Users page (`allow_public_signup = true`, `signup_auto_approve = false`).
  Set `signup_auto_approve` to approve codeless signups immediately, or `allow_public_signup`
  to `false` to gate every account behind an invite code. A code is single-use by default
  (`max_uses = 1`); an admin can mint one with more uses and a name for a campaign.
- Full REST admin API (`/admin/api/v1`) plus JSON/YAML config export/import and first-boot
  seeding from `config.yaml` — the whole system is **configurable by an AI agent**, including a
  bundled **MCP server** that exposes the admin API as agent tools (see [`docs/mcp.md`](docs/mcp.md)).

**Security & hygiene**
- argon2id passwords; client keys, tunnel tokens, and admin API tokens stored as hashes only;
  upstream engine keys encrypted at rest (Fernet).
- Signed-cookie sessions (`HttpOnly`, `SameSite=Lax`, `Secure` behind TLS) + CSRF on every form.
- SSRF guard on direct-mode engine URLs, per-key rate caps, request body caps enforced before
  buffering, log redaction — **no message contents, no secrets, ever logged**.

## Quick start

### Run from source

Requires [uv](https://docs.astral.sh/uv/). Python is pinned to **3.14** (every C dependency ships
cp314 wheels; 3.15 is held back until `pyyaml` publishes cp315 wheels).

```bash
uv sync                                             # install the workspace
cp .env.example .env                                # then set both secrets: BUNCHA_AI_SESSION_SECRET,
                                                    # BUNCHA_AI_ENGINE_SECRET (#247 — two jobs, two secrets)
uv run alembic -c packages/router/alembic.ini upgrade head   # create the schema
uv run buncha-ai                                   # http://:8000 — answers IPv4 and IPv6 (#365)
uv run pytest                                       # tests
```

Open `http://localhost:8000` for the admin panel (bootstrap an admin via env vars or
`data/config.yaml` on first boot), then register a server and a client key
(`sk-lr-…`). Point any OpenAI SDK at `http://localhost:8000/v1`.

### Run with Docker (recommended)

```bash
cp .env.example .env          # set BUNCHA_AI_SESSION_SECRET and BUNCHA_AI_ENGINE_SECRET (#247)
docker compose up -d buncha   # HTTP on :8000; front it with your own TLS proxy
```

Behind TLS, set `BUNCHA_AI_PUBLIC_URL=https://router.example.com` and
`BUNCHA_AI_COOKIE_SECURE=true` so generated agent commands advertise `wss://` and cookies carry
the `Secure` flag. This project issues no certificates (#807): for a box with no managed proxy in
front of it, [`docs/self-host-https.md`](docs/self-host-https.md) runs Caddy beside the router in one
compose file, and Caddy obtains and renews its own. Coolify is the primary managed deployment target.

### Connect a privately hosted engine

Register the server in the admin panel (tunnel mode) and the UI prints a copy-paste command:

```bash
# The generated name is <tunnel_container_name>-<server name>-<id> (command.py:38-55),
# so two servers reusing a friendly name still get distinct containers.
docker run -d --name buncha-ai-tunnel-gpu1-7 --restart unless-stopped \
  --read-only --tmpfs /tmp --cap-drop=ALL --security-opt=no-new-privileges --pids-limit=64 \
  -m 1g --cpus 1.0 \
  --add-host=host.docker.internal:host-gateway \
  -e ROUTER_URL="wss://router.example.com/tunnel" \
  -e TUNNEL_TOKEN="tun-…" \
  -e ENGINE_URL="http://host.docker.internal:8000" \
  <registry>/buncha-ai-tunnel:latest
```

Run it on the inference host. The generated command uses Docker's bridge network, rewriting a loopback
engine URL to `host.docker.internal` (an engine bound only to loopback needs the documented `--network host`
fallback), and it carries hardening flags, resource caps and a warning about the token on the command line.
The agent connects outbound, the server flips online, models are discovered automatically, and nothing on
that machine is exposed to the internet.

## How it works (technical overview)

- **Single async process, one event loop.** The router runs as one FastAPI process — a
  deliberate choice sized for a shared pool of self-hosted engines (tens of concurrent streams)
  — with SQLite (WAL) + Alembic for storage and a background writer for request logs.
- **Transport abstraction.** Every engine is addressed through a uniform `httpx.AsyncBaseTransport`:
  `TunnelTransport` maps HTTP requests onto tunnel frames, direct mode uses stock httpx. Routing
  code is written as a plain HTTP proxy; connectivity is the only mode-specific layer.
- **Request lifecycle.** Key auth → model resolution (namespaced ids: `server/model`,
  `username/profile`) → candidate scoring → priority queue admission → slot → upstream dispatch →
  streaming passthrough → metrics + request log. Queued requests are dispatched strictly by
  priority rank; active requests are never preempted.
- **Tunnel protocol.** A small WebSocket protocol (`hello`, `ping`/`pong`, `req`/`req_data`/`res`)
  multiplexes many concurrent requests over one outbound connection, with chunked frames for
  large bodies and liveness detection that catches half-open sockets.
- **API surface.** The full OpenAI request surface the router implements — including what it
  deliberately does *not* implement and how engine capability gaps are classified — is specified
  in [`docs/api.md`](docs/api.md). A router-generated error carries the envelope of the door it
  happened at: the OpenAI doors answer in the OpenAI shape, so SDKs parse them without knowing the
  router exists, and the Anthropic Messages door answers in Anthropic's own error shape, mapping
  statuses to that wire's vocabulary (`docs/anthropic.md` §7). An engine's own error response is
  relayed unchanged on both doors.

### Stack & layout

Python 3.14 · FastAPI · SQLModel + Pydantic · SQLite (WAL) + Alembic · Jinja2 SSR · uv workspace.

```
pyproject.toml            # uv workspace root (members: packages/router, packages/tunnel, packages/mcp)
Dockerfile.router         # router image (multi-stage uv build, non-root, healthcheck)
Dockerfile.tunnel         # tunnel agent image
docker-compose.yml        # the buncha service; TLS belongs to whatever you put in front (#807)
packages/
  router/                 # main application (importable as buncha_ai)
    src/buncha_ai/       #   config, db, models, admin, proxy, routing, tunnel, monitor, auth
    alembic/              #   migrations
  tunnel/                 # inference-server agent (importable as buncha_ai_tunnel)
  mcp/                    # MCP server wrapping the admin API as agent tools
    src/buncha_ai_mcp/   #   12 agent tools + a REST client for the admin API
tests/
data/                     # SQLite (WAL) + config.yaml (gitignored)
```

## Documentation

- Requirements: [`ProjectRequirements.md`](ProjectRequirements.md)
- Architecture: [`TechnicalPlan.md`](TechnicalPlan.md)
- API surface (client `/v1`): [`docs/api.md`](docs/api.md)
- Authentication model (sessions, admin tokens, client keys, tunnel tokens):
  [`docs/authentication.md`](docs/authentication.md)
- Admin REST API (configure the router, incl. from an AI agent): [`docs/admin-api.md`](docs/admin-api.md)
- MCP server (configure the router via agent tools): [`docs/mcp.md`](docs/mcp.md)
- Agent entry point: [`AGENTS.md`](AGENTS.md)
- Anthropic Messages API (`/v1/messages`): [`docs/anthropic.md`](docs/anthropic.md)
- Adding engines, protocols and strategies: [`docs/extensibility.md`](docs/extensibility.md)
- Development guide (contributing to the code): [`docs/development.md`](docs/development.md)
- Deployment runbook: [`docs/deployment.md`](docs/deployment.md)
- Deploying on Coolify, one screen at a time: [`docs/deploy-coolify.md`](docs/deploy-coolify.md)
- Self-hosting with Compose, plain HTTP: [`docs/self-host-http.md`](docs/self-host-http.md)
- Self-hosting with Compose and TLS from Caddy on the same box: [`docs/self-host-https.md`](docs/self-host-https.md)
- Connecting your own inference server (for the owner of a GPU box, not the router operator):
  [`docs/tunnel-agent.md`](docs/tunnel-agent.md)
- Worked examples — one job, start to finish: [`docs/examples/README.md`](docs/examples/README.md)
- Security & hardening: [`docs/security.md`](docs/security.md)
- Load-testing a live router: [`scripts/loadtest/README.md`](scripts/loadtest/README.md)

## Status

v1 feature-complete on branch `devnext`: scaffold, auth, tunnel, proxy core, streaming, routing,
monitoring, admin, deployment, hardening, and the extended OpenAI API surface (images / audio /
moderations, Responses retrieve · cancel · delete · compact, multipart + binary passthrough) are
all implemented and tracked under Gitea milestone **v1.0**. Post-v1 enhancements are tracked as
open issues — see the Roadmap below.

## Roadmap

Active and planned work, tracked as Gitea issues:

- Model pairing: one logical model split across a fast/small and a slow/large node, routed by
  prompt context size (#27 — the schema and virtual-profile plumbing are already in place).
- Metering & billing: token usage metering and paid quotas on top of the free routing model
  (#37, future idea).
- A branded public landing page (#45).
- Longer-term: smart complexity-based routing — send each request to the smallest model that can
  handle it, keeping the big models free — and the fine-tuning & files control plane (#43).

Recently landed (a sample, not a changelog — the Gitea issue tracker is the record): the
Anthropic Messages front door with same-protocol pass-through and shape-selected listings
(#163, #192), conversation residency so a chat keeps returning to the server holding it (#165),
the warm-handoff gate that refuses requests aimed at a cold or mid-swap model on a single-model
server (#103, #180, #181), per-model capability declarations feeding a routing overlay (#64),
single-model batching affinity with a queue gate (#92-#98), nested-router admission (#139),
refusal analytics split by transport (#133, #215), a model price list (#217), server labels
and shared-prefix name checks (#200, #207), a client-facing realtime session API —
`GET /v1/realtime` WebSocket routed and load-balanced like streaming chat (#100), per-server
model availability control (#99), offline-server model caching with exponential `Retry-After`
backoff (#32), aggregate usage analytics by user and key (#30), starter pools seeded from
`data/config.yaml` that carry the sharing their entry names (#26), and the Python 3.14 upgrade (#41).

## References

- LMStudio API: https://lmstudio.ai/docs/developer
- oMLX: http://omlx.ai/
- Strata: https://github.com/Niko1221/Strata
