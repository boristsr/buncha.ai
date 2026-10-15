# LLM Router

A fully async **FastAPI** reverse-proxy router that sits in front of many OpenAI-compatible
LLM inference engines and exposes a single OpenAI-compatible API — with priority-aware load
balancing, connection pinning for prompt caching, virtual models, outbound WebSocket tunnels
for privately hosted engines (direct connections for public ones), performance monitoring, and
a server-side-rendered admin panel.

- Requirements: [`ProjectRequirements.md`](ProjectRequirements.md)
- Architecture: [`TechnicalPlan.md`](TechnicalPlan.md)
- Tracking: Gitea issues under milestone **v1.0** (phases #1–#10, decisions #18–#23)

## Status

Under active development on branch `devnext`.

- ✅ **Phase 1 — Scaffold** (uv workspace, config, async DB + Alembic, app factory, `/healthz`)
- ⏳ Phases 2–10 — see Gitea issues

## Layout (uv workspace)

```
pyproject.toml            # uv workspace root (members: packages/router, packages/agent)
packages/
  router/                 # main application  (importable as llm_router)
    src/llm_router/       #   config, db, models, logging, main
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

## References

- LMStudio API: https://lmstudio.ai/docs/developer
- oMLX: http://omlx.ai/
- Strata: https://github.com/Niko1221/Strata
