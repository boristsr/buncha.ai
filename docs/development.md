# Developing LLM Router

This is the **contributing** guide — how to change the code safely. It complements
[`AGENTS.md`](../AGENTS.md), which is about *operating* a running router over its API
(registering servers, keys, profiles, settings). If you are configuring a live instance, read
`AGENTS.md`; if you are editing this repository, read this file.

Everything here reflects the actual code, not an idealised layout.

## Tooling & quickstart

Python **3.14** (`requires-python = ">=3.14,<3.15"`) managed with [uv](https://docs.astral.sh/uv/)
as a workspace. The ceiling on the pin is a deliberate hold, not an oversight (#42): 3.15.0 has no
patch release and the wheels aren't there yet — `pyyaml` ships none for cp315 (it would build from
sdist, needing libyaml headers the slim images lack; PyYAML is pulled in directly *and* via
`uvicorn[standard]`), and FastAPI / SQLModel / uvicorn classifiers still stop at 3.14. None of 3.15's
removals touch this codebase (`importlib.resources.files(package=)`, `sre_*`, `PurePath.is_reserved`
— all absent; `models.py` already uses `datetime.now(timezone.utc)`). Revisit when pyyaml ships
cp315 wheels **and** FastAPI/SQLModel/uvicorn classify 3.15 **and** a 3.15.1 exists — realistically
December 2026 / January 2027. Until then the 3.14 line established in #41 is the target. Install once:

```bash
uv sync                      # creates .venv and installs the workspace + dev group
```

Run the pieces you need from the repo root:

```bash
cp .env.example .env                                          # set LLM_ROUTER_SECRET_KEY
uv run alembic -c packages/router/alembic.ini upgrade head    # create/upgrade the schema
uv run llm-router                                             # dev router → http://0.0.0.0:8000
uv run pytest                                                 # the whole suite
uv run pytest tests/test_proxy.py -q                          # one file
uv run ruff check .                                           # lint (Ruff)
uv run ruff check . --fix                                     # lint + safe autofixes
uv run mypy                                                   # type-check (mypy)
uv run ty check                                               # type-check (ty)
```

The router entry point is `llm_router.main:run` (`[project.scripts] llm-router`); the app object
is `llm_router.main:app` (what `TestClient` imports).

### Lint & type-check

[Ruff](https://docs.astral.sh/ruff/), [mypy](https://mypy-lang.org/), and
[ty](https://docs.astral.sh/ty/) (Astral's Rust-based type checker) are configured in the root
`pyproject.toml` (`[tool.ruff]`, `[tool.mypy]`, `[tool.ty]`) and live in the `dev` group. All three
are green across all three packages; keep them green before committing.

- **Ruff** runs a curated rule set (`E`,`F`,`I`,`UP`,`B`,`C4`,`SIM`,`ASYNC`,`RET`,`RUF`) aimed at
  real bugs and import hygiene, not formatting churn — `ruff format` is deliberately *not* wired in
  so the repo's hand-wrapped ~120-col style is preserved. `E501` and `B008` (FastAPI `Depends`/`Query`
  in argument defaults) are ignored; see the comments in `pyproject.toml` for the full rationale.
- **mypy** runs in pragmatic mode (`check_untyped_defs`, `warn_return_any`, `warn_unreachable`,
  `strict_optional`, the official `pydantic.mypy` plugin) rather than `--strict`, so it validates
  function bodies without demanding a full annotation on every FastAPI/SQLModel handler. A scoped
  override disables the codes SQLModel's typing makes unverifiable (`arg-type`, `union-attr`,
  `attr-defined`, `call-overload`, `operator`, `index`, `misc` on `llm_router.*`) — SQLModel exposes
  model columns as plain Python types, so query idioms like `Model.col.is_(...)` / `.where(...)` are
  not checkable without a per-line ignore. Genuine issues still surface under the codes kept enabled.
- **ty** runs the same file surface as mypy (`[tool.ty.src] include`) as a second, much faster signal.
  Its baseline mirrors the mypy override: the equivalent SQLModel-noise rule families
  (`invalid-argument-type`, `unresolved-attribute`, `no-matching-overload`, `unsupported-operator`,
  `invalid-assignment`) are ignored *only* under `packages/router/src/llm_router/**`; the agent/mcp
  packages and every other ty rule stay enabled. A single inline `# ty: ignore[invalid-return-type]`
  (the SQLModel `Model.id: int | None` dict-key idiom in `admin/model_capacity.py`) keeps that rule
  live everywhere else instead of weakening it package-wide.

### The migration gotcha (read this before any schema change)

At startup the lifespan calls `SQLModel.metadata.create_all`
([`main.py`](../packages/router/src/llm_router/main.py)). `create_all` **creates missing tables but
never ALTERs an existing one**. So adding a column to a model in `models.py` does **not** appear in
an already-created database — you must add an Alembic migration.

```bash
# 1. edit models.py (add the column)
# 2. autogenerate against the live dev DB (env.py targets SQLModel.metadata, batch mode for SQLite)
uv run alembic -c packages/router/alembic.ini revision --autogenerate -m "short description"
# 3. review the generated file in packages/router/alembic/versions/, then apply
uv run alembic -c packages/router/alembic.ini upgrade head
uv run alembic -c packages/router/alembic.ini current        # confirm the new head
```

Migrations use `render_as_batch=True` (SQLite needs batch mode to add/drop columns). New revisions
chain off the current head — check `alembic current` for the head `down_revision` to point at. The
test DB is created fresh from `create_all`, so tests exercise the *model*, while the migration keeps
the *dev/production* DB in sync. Keep both consistent: a model change needs a matching migration.

## Repo layout

```
pyproject.toml                 # uv workspace root (members: packages/router, packages/agent, packages/mcp)
packages/
  router/  src/llm_router/     # the router application (importable as llm_router)
    alembic/                   #   migrations (alembic.ini lives in packages/router/)
  agent/   src/llm_agent/      # the tunnel agent (importable as llm_agent)
  mcp/     src/llm_router_mcp/ # MCP server wrapping the admin API as agent tools
tests/                         # pytest suite (asyncio_mode = "auto")
data/                          # SQLite (WAL) + config.yaml (gitignored)
docs/                          # api.md, admin-api.md, mcp.md, deployment.md, security.md, this file
```

### Where each concern lives inside `llm_router`

| Area | Path | What goes here |
|---|---|---|
| App / wiring | `main.py`, `config.py`, `db.py`, `bootstrap.py` | FastAPI factory, lifespan, settings, engine/session factory, admin bootstrap |
| Schema | `models.py` | All SQLModel tables (`Server`, `User`, `ClientKey`, `VirtualProfile`, `RequestLog`, …) + enums |
| Proxy (client `/v1`) | `proxy/router.py` + `proxy/{eligibility,transport,discovery,backoff,errors,multipart,ratelimit,ssrf}.py` | OpenAI-compatible endpoints, candidate selection, SSE/streaming, upstream transport, engine errors |
| Routing decisions | `routing/{scheduler,priority,scoring,pins,sticky,virtual,metrics,log_writer}.py` | Queues, priority ranking, server scoring, model pins, virtual pools, EWMA metrics, background log writer |
| Tunnel | `tunnel/{endpoint,protocol,registry,transport}.py` | WebSocket protocol (`hello`, `ping`/`pong`, `req`/`res`), connection registry |
| Admin REST API | `admin/{api,servers,keys,users,virtual,models_catalog,model_costs,analytics,cascade,config_io}.py` | `/admin/api/v1/...` JSON endpoints (bearer token) |
| Admin UI (SSR) | `admin/web.py` + `templates/*.html` + `static/` | Server-rendered pages under `/`, Jinja2 templates, `style.css` + `share-picker.js` |
| Monitoring | `monitor/{analytics,health,retention,slow_log}.py` | Dashboard/analytics queries, health checks, log retention, slow-response guard (#221) |
| Auth | `auth/{deps,sessions,keys,csrf,tokens,serializers,flash}.py` | Session + bearer auth, client keys, CSRF, token hashing, flash messages |
| Cross-cutting | `logging_config.py`, `names.py`, `net.py`, `security.py`, `settings_runtime.py` | structlog, slug/name rules, IP/CIDR helpers, password hashing, runtime settings overrides |

## Conventions the codebase already enforces

Match these when adding code; several are backed by DB constraints or shared helpers.

- **Namespaced ids.** Virtual profiles and discovered models are namespaced (e.g. `server/model`)
  so the same bare model name on two servers stays distinct. Reuse the existing helpers rather than
  hand-rolling separators.
- **Surrogate ids.** Internal entities get an integer autoincrement primary key — SQLite's rowid
  alias, the cheapest and most local index there is (monotonic append, ≤ 8-byte keys), and numeric
  is safe because every id-keyed surface (`/admin/.../{id}` API and SSR paths) sits behind
  owner-or-admin auth while the `/v1` surface identifies models by **name**, never by internal id.
  Objects whose identity exists *outside* the database take a string natural key instead
  (`response_state.response_id` is engine-issued, `invite_code.code`, `setting.key`). If a feature
  ever needs a client-visible unguessable id (share links, public webhooks), add a per-table
  `uuid.uuid7()` external column (stdlib since Python 3.14; time-ordered, so index-local) rather
  than replacing rowid pk — the scheme was evaluated and kept in #119.
- **Slug names + active-scoped uniqueness.** Server / username / profile names are slugs
  (`[A-Za-z0-9_.-]`) and unique **among active rows** (partial unique indexes like
  `ix_server_name_active` or `ix_virtual_profile_owner_name_active`, #168 gap 2). Deleting
  tombstones the row (`deleted_at`) so the name frees up; do not bypass `names.py` checks.
- **Ownership is owner-or-admin.** Every object is scoped to its owner unless the actor is an admin.
  Use `require_user` / `require_admin` from `auth/deps.py` and the same scoping in queries
  (`monitor/analytics._window`, server eligibility).
- **Share scopes.** `Server.share_scope` is `owner` / `all` / `specific`; `specific` grants named
  users via `ServerUser`. The picker UI is covered by `static/share-picker.js`.
- **SSR + progressive enhancement.** Pages must work without JavaScript. Render the real control
  server-side (e.g. a checkbox fallback) and let JS *enhance* it (`share-picker.js` reads the
  fallback, removes it, rebuilds as a search box). Keep the submitted form contract stable so
  handlers stay unchanged. Respect `prefers-reduced-motion` for animations.
- **structlog.** Use `get_logger("area")` from `logging_config.py`; log structured key/value pairs,
  not f-strings.
- **The log-writer queue.** The hot path never writes the DB synchronously. Completion calls
  `routing.log_writer.enqueue_log({...})`; a background task bulk-inserts `RequestLog` rows every
  couple of seconds and on shutdown. If you add a request field, add it to the row dict *and* the
  model *and* a migration.
- **Two error envelopes — do not mix them.** The proxy (`/v1`) returns the OpenAI error envelope so
  SDKs parse it blindly. The admin API (`/admin/api/v1`) returns FastAPI's `{"detail": "..."}`.

## Testing

The suite lives in `tests/` and runs with `asyncio_mode = "auto"` (async test functions just work).

- **`conftest.py` sets the environment before the app is imported**: an isolated temp data dir
  (`/tmp/opencode/llm_router_tests`), a deterministic bootstrap admin (`admin` / `admin-pass-123`),
  a fixed secret key, disabled email deliverability, and a short keep-alive. It also tombstones
  leftover active servers after each test so reused fixed names never collide. Tests read the
  bootstrap creds from `os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_*"]`.
- **SSR / admin-UI tests** use `TestClient(app)` and the CSRF login pattern:

  ```python
  def _login(client: TestClient) -> None:
      client.get("/login")
      token = client.cookies.get("lr_csrf")
      r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                      "csrf_token": token}, follow_redirects=False)
      assert r.status_code == 303
  ```

  POST a form with `csrf_token=client.cookies.get("lr_csrf")`, then `GET` the page and assert on
  substrings. Jinja auto-escapes apostrophes — assert on substrings without `'`.
- **Query-layer tests** seed rows directly through the session factory and call the `monitor.analytics`
  functions (see `tests/test_analytics_usage.py`, `tests/test_cached_tokens.py`).
- **Proxy / streaming tests** run the router and a mock engine in one loop with uvicorn
  (`tests/test_proxy.py`, `tests/test_streaming.py`); each binds its own free port and advertises
  port-unique model ids so servers never collide.
- **Seeding helpers** create users/keys/servers directly via `get_session_factory()` when a test
  does not need the HTTP surface.

Run the full suite before committing; it is the contract for behaviour, copy, and alt-text.

### Load-testing against a live router (`scripts/loadtest`)

Where the pytest suite pins *behaviour*, `scripts/loadtest` puts *load* on a live router: probe /
stress / soak / batchsoak / features / reasoning / realtime against `/v1`, with reports that name
the feature each run exercised, per-transport splits (#126), and an opt-in read-only admin-analytics
attribution sample. It is how queue-stress findings like #104 are reproduced and how routing changes
get verified against a real fleet. Load profiles, the full flag reference, metric interpretation,
requestlog reconciliation, and a worked queue-stress example live in
[`scripts/loadtest/README.md`](../scripts/loadtest/README.md); AGENTS.md links it too.

## Adding a feature end-to-end

The shortest path, using **cached vs uncached input tokens (#66)** as the worked example:

1. **Model** — add the column to `models.py`. Make it nullable when "unknown" is a real state, and
   keep `NULL` distinct from a meaningful `0` (`RequestLog.cached_tokens`).
2. **Migration** — `alembic revision --autogenerate` (or hand-write it), review, `upgrade head`.
   Existing rows stay `NULL`.
3. **Capture on the hot path** — extract the value in `proxy/router.py` for *both* the non-streaming
   (`_complete_success`) and streaming (`_scan_sse_usage` → `on_usage`) paths, thread it through
   `_log_row`, and add it to the `enqueue_log` row dict.
4. **Analytics** — surface it in `monitor/analytics.py` (`summary`, `usage_by_user`, `usage_by_key`,
   `recent_requests`). The admin REST layer (`admin/analytics.py`) mirrors these dicts verbatim, so
   no change is needed there.
5. **Templates** — render it in `analytics.html`, `requests.html`, `dashboard.html`.
6. **Tests** — unit-test the pure helper, seed rows to assert aggregation, and (where it matters)
   assert the end-to-end capture through a mock engine. See `tests/test_cached_tokens.py`.

For a UI-only feature, the loop is usually: template (`templates/*.html`) → `static/style.css` or a
`static/*.js` enhancement → a `TestClient` test asserting the rendered markup. Keep the no-JS path
working and the submitted field contract unchanged.

## Working with tickets

Work is tracked as Gitea issues on `boristsr/buncha.ai`. The lifecycle an agent follows:

- A ticket is scheduled when it carries **`development-approved`**; unscheduled ideas carry
  **`future-idea`**.
- Add **`in-progress`** when you start, **remove it** when you close (keep `development-approved` on
  closed tickets).
- Area labels describe where the change lands: `area:ui`, `area:api`, `area:monitor`, `area:infra`,
  `area:deploy`.
- Commit messages are Conventional-Commits style (`feat(ui): …`, `feat(analytics): …`) and reference
  the issue number. Comment on the ticket with the commit hash and close it.
