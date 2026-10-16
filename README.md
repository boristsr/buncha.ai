# LLM Router

A fully async **FastAPI** reverse-proxy router that sits in front of many OpenAI-compatible
LLM inference engines and exposes a single OpenAI-compatible API — with priority-aware load
balancing, connection pinning for prompt caching, virtual models, outbound WebSocket tunnels
for privately hosted engines (direct connections for public ones), performance monitoring, and
a server-side-rendered admin panel.

- Requirements: [`ProjectRequirements.md`](ProjectRequirements.md)
- Architecture: [`TechnicalPlan.md`](TechnicalPlan.md)
- API surface: [`docs/api.md`](docs/api.md)
- Deployment: [`docs/deployment.md`](docs/deployment.md)
- Security: [`docs/security.md`](docs/security.md)
- Tracking: Gitea issues under milestone **v1.0** (phases #1–#10, decisions #18–#23)

## Status

Under active development on branch `devnext`.

- ✅ **Phase 1 — Scaffold** (uv workspace, config, async DB + Alembic, app factory, `/healthz`)
- ✅ **Phase 2 — Auth & admin core** (users, argon2, signed-cookie sessions, CSRF, admin tokens)
- ✅ **Phase 3 — Tunnel** (WS endpoint + registry + protocol, agent client, server registration)
- ✅ **Phase 4 — Proxy core** (transport selection, `/v1` chat/completions/embeddings/models, discovery)
- ✅ **Phase 5 — Streaming** (SSE passthrough, keep-alive, cancellation, failover-before-first-byte)
- ✅ **Phase 6 — Routing** (priority queue, scoring, pinning, virtual models, sticky routing)
- ✅ **Phase 7 — Monitoring** (health checks, EWMA metrics, request logs, dashboard + analytics)
- ✅ **Phase 8 — Admin completion** (servers/keys/users/virtual/settings pages, REST API, config import/export)
- ✅ **Phase 9 — Deployment** (Dockerfiles, Compose + `tls` profile, Coolify runbook, agent image)
- ✅ **Phase 10 — Hardening** (SSRF guard, log redaction, per-key rate cap, error-envelope audit, drain-aware readiness, security docs)
- ✅ **OpenAI API surface** (images / audio / moderations, Responses retrieve · cancel · delete · compact, model retrieve, multipart + binary passthrough, engine-capability failover) — [`docs/api.md`](docs/api.md)

## Layout (uv workspace)

```
pyproject.toml            # uv workspace root (members: packages/router, packages/agent)
Dockerfile.router         # router image (multi-stage uv build, non-root, healthcheck)
Dockerfile.agent          # agent image (tunnel client)
docker-compose.yml        # router service + optional `tls` profile (nginx + certbot)
docker-entrypoint.sh      # runs `alembic upgrade head`, then starts the router
deploy/nginx/             # nginx site template for the standalone `tls` profile
docs/api.md               # /v1 endpoint matrix, body + error semantics, engine capability gaps
docs/deployment.md        # Compose / Coolify / bare-metal runbook
docs/security.md          # secrets, SSRF guard, log redaction, rate cap, hardening checklist
packages/
  router/                 # main application  (importable as llm_router)
    src/llm_router/       #   config, db, models, logging, main, admin, proxy, routing, tunnel, monitor
    alembic/              #   migrations (async engine, SQLite batch mode)
  agent/                  # inference-server agent (importable as llm_agent)
tests/
data/                     # SQLite (WAL) + config.yaml  (gitignored)
```

## Development

Requires [uv](https://docs.astral.sh/uv/). Python is pinned to **3.13** (3.14 lacks wheels for
argon2 / other C deps).

```bash
uv sync                              # create .venv, install all workspace members
cp .env.example .env                 # then set LLM_ROUTER_SECRET_KEY
uv run alembic -c packages/router/alembic.ini upgrade head   # create schema
uv run llm-router                    # serve on 0.0.0.0:8000  (GET /healthz, /readyz)
uv run pytest                        # tests
```

## Deployment (Docker)

The recommended path is Docker Compose; Coolify is the primary managed deployment. Full
runbook: [`docs/deployment.md`](docs/deployment.md).

```bash
cp .env.example .env                 # set LLM_ROUTER_SECRET_KEY
docker compose up -d router          # HTTP on :8000; front it with your own TLS proxy
```

Behind TLS, set `LLM_ROUTER_PUBLIC_URL=https://router.example.com` and
`LLM_ROUTER_COOKIE_SECURE=true` so agent commands advertise `wss://` and cookies are `Secure`.
An optional standalone TLS stack (nginx + certbot) is available via
`docker compose --profile tls up -d`. Tunneled inference servers run a small agent container
(`Dockerfile.agent`) that makes only an outbound WSS connection; the router prints a
copy-paste `docker run` command at registration.

## References

- LMStudio API: https://lmstudio.ai/docs/developer
- oMLX: http://omlx.ai/
- Strata: https://github.com/Niko1221/Strata
