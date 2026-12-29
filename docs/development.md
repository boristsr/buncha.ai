# Developing buncha.ai

This is the **contributing** guide: how to change the code safely. It complements
[`AGENTS.md`](../AGENTS.md), which covers *operating* a running router over its API (servers, keys,
virtual models, settings). Configuring a live instance? Read `AGENTS.md`. Editing this repository?
Read this file.

Everything here reflects the actual code, not an idealised layout.

## Tooling & quickstart

Python **3.14** (`requires-python = ">=3.14,<3.15"`), managed with [uv](https://docs.astral.sh/uv/)
as a workspace. The upper bound is deliberate (#42): Python 3.15 has no patch release yet, and
`pyyaml` ships no cp315 wheel (it would build from source and need libyaml headers the slim images
lack). FastAPI, SQLModel and uvicorn also still classify 3.14 as their ceiling. None of 3.15's
removals touch this codebase (`importlib.resources.files(package=)`, `sre_*`,
`PurePath.is_reserved` are absent; `models.py` uses `datetime.now(timezone.utc)`). Revisit the pin
when pyyaml ships cp315 wheels **and** FastAPI/SQLModel/uvicorn support 3.15 **and** 3.15.1 exists.
Until then, 3.14 (set in #41) is the target.

Install once:

```bash
uv sync                      # creates .venv and installs the workspace + dev group
```

Run from the repo root:

```bash
cp .env.example .env                                          # set BUNCHA_AI_SESSION_SECRET and
                                                              # BUNCHA_AI_ENGINE_SECRET (#247)
uv run alembic -c packages/router/alembic.ini upgrade head    # create/upgrade the schema
uv run buncha-ai                                             # dev router → http://:8000, IPv4 + IPv6
uv run pytest                                                 # the whole suite (~9.5 min) — the gate
uv run pytest -q -m "not slow"                                # quick set (#354), ~3.8 min
uv run pytest -q -m slow                                      # long set (#354), ~5.7 min
uv run pytest tests/test_proxy.py -q                          # one file
uv run ruff check .                                           # lint (Ruff)
uv run ruff check . --fix                                     # lint + safe autofixes
uv run mypy                                                   # type-check (mypy)
uv run ty check                                               # type-check (ty)
```

The same commands are wrapped by the root **Makefile** (run from the repo root):

- `make sync` (`uv sync`), `make lint`, `make fix`, `make typecheck` (mypy), `make tycheck` (ty)
- `make test` (whole suite), `make test-quick`, `make test-long` (#354's two sets)
- `make check` — lint → mypy → ty → tests, in that order

Bare `make` prints the target list. **`make check` is the gate before committing** — it runs the
whole suite, not the quick set.

`make mirror` is not part of any gate: it fetches Gitea and pushes only the two shipping branches,
`main` and `dev`, to the GitHub mirror (#418), never with `--all` or `--prune` so feature branches and
GitHub-only branches are left alone. It never pushes tags, because a **release** tag is a deliberate act
and stray tags must not reach the mirror by accident. The mirror is not only a copy: Gitea runs no
Actions runner, so the mirror is the only place `images.yml` can run. Since #420 it triggers on a `v*`
tag **or** a push to `dev` (or `main`),
publishing the `dev` / `latest` image families the deployed router pulls (`docs/deployment.md` §5).
A mirror left behind therefore means no image exists for current code — #653 measured 28 commits
and 3 migrations with no build.

`[tool.pytest.ini_options] pythonpath = ["."]` is load-bearing (#256): the docwriter suite imports
the repo-root `scripts` package, and pytest's default `prepend` import mode only puts `tests/` on
`sys.path`. Without that line every command above aborts during collection with
`ModuleNotFoundError: No module named 'scripts'` and **zero tests run** — which looks like a broken
checkout rather than a path gap.

The router entry point is `buncha_ai.main:run` (`[project.scripts] buncha-ai`); the app object is
`buncha_ai.main:app` (what `TestClient` imports). `run` is a dispatcher (#287): with no arguments it
starts the server; `buncha-ai restore-preflight <backup.db>` runs the read-only restore check
packaged beside it; `buncha-ai top` (#1159) renders a realtime terminal dashboard of a live
instance — the same picture the web dashboard shows, polled from the same admin API, with
`--once`/`--json` for scripts and a non-terminal stdout. They are subcommands, not scripts in
`scripts/`, because `Dockerfile.router` ships only the virtualenv, Alembic scripts and entrypoint.
An operator inside a container has no repo checkout, and the check needs the same secret
resolution as `engine_keys.py`.

Two other packages publish commands of their own: `buncha-ai-tunnel` (the agent that runs on an
inference host) and `buncha-ai-mcp` (the MCP server). The fourth, `buncha`, is not part of any
deployment: it is the CLI a person installs on their own machine (#977), and its guide is
[`docs/cli.md`](docs/cli.md). `tests/test_docs_currency.py` imports every `[project.scripts]` target
in all four packages, so a renamed or deleted entry point fails the suite instead of failing
somebody's first command.

### Lint & type-check

[Ruff](https://docs.astral.sh/ruff/), [mypy](https://mypy-lang.org/), and
[ty](https://docs.astral.sh/ty/) are configured in the root `pyproject.toml` (`[tool.ruff]`,
`[tool.mypy]`, `[tool.ty]`) and live in the `dev` group. All three are green across all four
packages; keep them green before committing.

- **Ruff** runs a curated rule set aimed at real bugs and import hygiene, not formatting churn:
  `select = ["E4","E7","E9","F","I","UP","B","C4","SIM","ASYNC","RET","RUF"]`
  (`[tool.ruff.lint]`). `ruff format` is deliberately not wired in, preserving the hand-wrapped
  ~120-column style. Ignored, each with a written reason: `E501` (wrapping by hand), `B008`
  (FastAPI `Depends`/`Query` defaults are the DI idiom), `RUF001`/`RUF002` (intentional `→`/`×`
  typography), `SIM105` (explicit `try/except` over `contextlib.suppress`), `UP042` (SQLModel enums
  need `str, Enum`, not `StrEnum`). Under `tests/**` it also allows `B017`, `B018`, `RET504`,
  `SIM117`, `RUF012`. Note what is *not* ignored: `RUF003` stays live, so a comment or docstring may
  not use a typographic minus (`−`) — write ASCII `-` there.
- **mypy** runs in pragmatic mode (`check_untyped_defs`, `warn_return_any`, `warn_unreachable`,
  `strict_optional`, the official `pydantic.mypy` plugin) rather than `--strict`, so it validates
  function bodies without demanding full annotations on every FastAPI/SQLModel handler. A scoped
  override disables the codes SQLModel's typing makes unverifiable (`arg-type`, `union-attr`,
  `attr-defined`, `call-overload`, `operator`, `index`, `misc` on `buncha_ai.*`): SQLModel exposes
  model columns as plain Python types, so `Model.col.is_(...)` / `.where(...)` are not checkable
  without per-line ignores. Genuine issues still surface under the codes kept enabled.
- **ty** runs the same file surface as mypy (`[tool.ty.src] include`) as a second, faster signal.
  Its baseline mirrors the mypy override: the equivalent SQLModel-noise rules
  (`invalid-argument-type`, `missing-attribute`, `missing-union-attribute`, `no-matching-overload`,
  `unsupported-operator`, `invalid-assignment`) are ignored *only* under
  `packages/router/src/buncha_ai/**`; the tunnel/mcp packages and every other ty rule stay enabled.
  A single inline `# ty: ignore[invalid-explicit-return]` (the SQLModel `Model.id: int | None`
  dict-key idiom in `admin/model_capacity.py`) keeps that rule live everywhere else. Two names are
  recent and fail silently if wrong: ty renamed `unresolved-attribute` to `missing-attribute` (split
  `T | None` into `missing-union-attribute`) and `invalid-return-type` to `invalid-explicit-return`
  between 0.0.91 and 0.109. An ignore naming a retired rule suppresses nothing — measured as the
  whole SQLModel baseline reappearing (267 diagnostics, then 0). So the `ty` pin and these names
  move in one commit: either spelling is wrong for one of the two versions (#453).

**The same gates run in CI** (`.github/workflows/checks.yml`, #599): ruff, mypy, ty and the quick
test set, on every push to and pull request against a branch that ships (`main`). Each step calls
the Makefile target rather than a re-typed command, so a flag added to `make lint` locally is the
flag CI runs next time. The pull-request half is #599's ruling read literally — "on a push or a PR"
— and that is why the job takes `contents: read` and no credential: a trigger a stranger can fire
is only harmless if the job behind it can reach nothing. `pull_request_target` is asserted absent
in `tests/test_ci_gates.py` for the same reason. The workflow runs **on the mirror**: Gitea has no
Actions runner and none will be provisioned (ruling 27366: the question is moot at go-live, when
this repo goes public on GitHub), so a push to `origin dev` reaches Gitea only; `make mirror` moves
the ref GitHub gates, the same property `images.yml` needs to publish. Pre-go-live, a gate therefore
fires after the merge (or after `make mirror`), the short window the ruling accepted.

**The shipped code is scanned separately** (`.github/workflows/codeql.yml`, #914 item 3): CodeQL over
Python and the console's own browser scripts, on a push to `main`, on a pull request against it, and on a
nightly clock of its own. It is a different question from the gate above — the gate asks whether the change
is well-formed and tested, the scanner asks whether the tree lets a request field reach a server-side dial
or a path built from a parameter — and it answers it whether or not anyone reviewed the change. The job
holds no credential: it takes `contents: read` at workflow level and `security-events: write` on the job,
which is the grant that files an alert and nothing else, so the trigger a stranger can fire cannot reach a
secret. That is also why it runs where prguard (#911) cannot. One honest limit: GitHub gives a fork's pull
request a read-only token, so the analyzer uploads on pushes, the nightly, a manual run, and this
repository's own pull requests, and on a fork's it analyzes without uploading — otherwise every fork
pull request reads as a broken scanner rather than a clean one. Two input names here are load-bearing and
both are easy to write wrongly: `upload` takes the action's own `always`/`never` literals rather than a
boolean, because `analyze` reads the string `"false"` as `failure-only` and still posts a debugging SARIF
on a failed run; and the results go where `analyze`'s `output` input points, inside the checkout, because
`sarif-output` is the action's *output* and GitHub ignores an unknown `with:` key, which would leave a
fork's only copy of the analysis in `../results` where nothing can read it.
`tests/test_codeql_workflow.py` pins the branch lists, the absent `pull_request_target`, the grants, the
no-upload-on-fork expression and its literals, the result path, and that each matrix language really has
source files to analyze — because a scanner fails by reporting nothing, and a run that reports nothing is
green.

**The lockfile is the pin, enforced by two commands.** The file holds no version number for the
three tools — `pyproject.toml` sets floors, `uv.lock` resolves them, CI obeys the resolution — so a
new ruff rule reaches the gate only through a commit that updates the lock. `uv sync --frozen`
installs the lock and never re-resolves; `uv lock --check` refuses a manifest drifted from it. Both
are needed: a frozen install on a stale lock says `Checked 78 packages` and exits 0, while the gate
steps themselves are `uv run`, which re-resolves a stale lock and rewrites `uv.lock`. So the check
runs first, the frozen install second, both before the first gate. A commit that widens a floor
without relocking gets a red run naming the lockfile. The images build use the same freeze
(`uv sync --frozen --no-dev --no-editable`), so the lock is authoritative in both places.
`tests/test_ci_gates.py` holds the arrangement: Makefile targets read from the Makefile, both pin
commands required in order before the first gate, no tool version in the workflow, no credential,
and the split between the two test sets.

**CI runs the quick set on every push/PR and the long set nightly.** #599's ruling 27371 settled the
budget: `make test-quick` (`-m "not slow"`) is a step of the per-merge job, and `make test-long`
(`-m slow`) is a separate `slow-suite` job fired by a `schedule` trigger, with `workflow_dispatch`
so an older ref can be re-checked by hand. The slow class is real sockets and real clocks
(residency holds, queue timeouts, backoff windows) and contains the suite's two intermittent
members, so per merge it would gate every commit on its flakiest test; per day it still runs. The
two sets are disjoint, so together they are the whole suite. The gate workflow's concurrency key
carries `github.event_name`: without it, a push during the nightly shares the cancellation key and
kills the slow set halfway through.

### Dependency refreshes

`uv.lock` is what ships: both `Dockerfile.router` and `Dockerfile.tunnel` build with
`uv sync --frozen --no-dev --no-editable`, so the lock — not the `pyproject.toml` constraint ranges —
is the dependency set inside the image. Three rules from measuring a full refresh:

- **Scan the lock for advisories before and after**, against OSV's `querybatch` endpoint keyed on
  `package.name` + `package.version`. Its response array is under `results`; a script that reads
  `data` reports a clean bill for a lock with advisories (#453).
- **One known ceiling, and it has a watcher.** `packages/router/pyproject.toml` caps `sqlalchemy`
  below 2.1.5: 2.1.5's pool reordering turns an aborted SQLite session teardown into a hang through
  an aiosqlite bug (`omnilib/aiosqlite#403`, fix in PR #404, unmerged), and 0.22.1 — the newest
  aiosqlite — contains it. #456 owns lifting the ceiling when upstream releases, and
  `python -m scripts.upstream_watch` asks the question: it reads PyPI and the upstream issue/PR and
  answers `hold`, `check` or `lift`. The watch has a deadline enforced by the suite —
  `tests/test_upstream_watch.py` goes red once a ceiling has gone 60 days without a live read —
  because nothing else here can hold a date: Gitea runs no Actions runner (#599's open half), and
  GitHub's `schedule:` trigger only fires from a default branch carrying no workflow here. A
  ceiling with no watcher survives every later refresh by inertia, which is how four advisories sat
  in the shipped lock until someone asked (#453). Read #453 before touching that line. The same
  aborted teardown has a second half, fixed in the router by #454: it used to strand the pool
  connection for the life of the process, and `db.py`'s teardown now hands any slot it still holds
  back under its own deadline. `tests/test_session_teardown_pool_return.py` is the machine-speed
  check (1.6 s, quick set) and the first to run against a candidate SQLAlchemy;
  `tests/test_session_cancel_teardown.py` (slow) is the same shape against a real lock.
- **A dependency commit does not share an image with a measurement.** Routing behaviour is read
  from the live ledger, and a refresh that moves 36 packages makes a before/after ledger comparison
  meaningless. Land the refresh on its own, and keep anything that must be attributable on a pinned
  `dev-<sha>` tag.

### The migration gotcha (read this before any schema change)

At startup the app checks the schema instead of forward-filling it (#257):
[`schema_gate.ensure_schema`](../packages/router/src/buncha_ai/schema_gate.py) creates the tables
when the database file is empty and stamps that revision; otherwise it refuses to boot when a table
or column this build needs is missing, naming the database revision, the revision the code wants,
and the command to run. `create_all` no longer runs against an existing database — it used to
create a release's new **tables** while leaving its new **columns** absent, because `create_all`
never `ALTER`s an existing table, and that half-applied release made a skewed database
unrecoverable.

Adding a column to a model in `models.py` therefore does **not** appear in an already-created
database. Add an Alembic migration; a database that has fallen behind must be migrated before it
boots again.

```bash
# 1. edit models.py (add the column)
# 2. autogenerate against the live dev DB (env.py targets SQLModel.metadata, batch mode for SQLite)
uv run alembic -c packages/router/alembic.ini revision --autogenerate -m "short description"
# 3. review the generated file in packages/router/alembic/versions/, then apply
uv run alembic -c packages/router/alembic.ini upgrade head
uv run alembic -c packages/router/alembic.ini current        # confirm the new head
```

Migrations use `render_as_batch=True` (SQLite needs batch mode to add/drop columns). New revisions
chain off the current head — check `alembic current` for the `down_revision` to point at. The test
world is built from the models and stamped at the chain head (`tests/conftest.py`), so tests
exercise the *model* while the migration keeps the *dev/production* database in sync. Keep both
consistent: a model change needs a matching migration.

**A revision never assumes the database is exactly what its predecessor left.** Route every change
through [`buncha_ai.schema_migrations`](../packages/router/src/buncha_ai/schema_migrations.py):
`create_table_if_missing`, `add_column_if_missing`, `create_index_if_missing` (with `partial_where`
for #142's partial unique indexes, which Alembic cannot express),
`create_unique_constraint_if_missing`, `create_foreign_key_if_missing`, and their `*_if_present`
counterparts — never `op.create_table`, `op.add_column`, `op.create_index`, `batch_op.*`, or raw
`CREATE`/`DROP INDEX`. Each helper reads the live schema, applies only what is missing, and prints
`#257 skipped …` when it declines to touch an existing object. That lets `upgrade head` repair a
database rather than die on it: a release applied as "tables yes, columns no" used to abort with
`table sessionepoch already exists`, leaving no way back (#257).
`tests/test_migration_recovery.py` pins both halves — `base` and back, and repair of a
forward-filled file — and asserts no revision calls an unguarded Alembic operation.

## Repo layout

```
pyproject.toml                 # uv workspace root (members: packages/router, packages/tunnel, packages/mcp, packages/cli)
packages/
  router/  src/buncha_ai/     # the router application (importable as buncha_ai)
    alembic/                   #   migrations (alembic.ini lives in packages/router/)
    locale/                    #   committed catalogs, one <lang>/messages.po each (#353); the
                               #   messages.pot sync writes here is a local artifact, not tracked
    templates/                 #   Jinja2 templates; the translatable corpus for extraction
  tunnel/  src/buncha_ai_tunnel/ # the tunnel agent (importable as buncha_ai_tunnel)
  mcp/     src/buncha_ai_mcp/ # MCP server wrapping the admin API as agent tools
  cli/     src/buncha_ai_cli/ # the `buncha` command line (#977): sign in, keys, tokens, model list,
                               #   launch opencode|pi|codex. Installs on a user's machine; its API
                               #   client is `buncha_ai_mcp.client`, shared, not copied
scripts/
  locale/                      # the extract → merge → fill → coverage pipeline (#353), and the
                               # terminology guide it reads (#538)
  loadtest/                    # probe / stress / soak / batchsoak / features / …
  docwriter/                   # interface prose and docs copy rewrite tool (#109)
tests/                         # pytest suite (asyncio_mode = "auto")
data/                          # SQLite (WAL) + config.yaml (gitignored)
docs/                          # operator and contributor guides: admin-api.md, api.md, anthropic.md,
                               # authentication.md, deployment.md, quickstarts, routing*.md, security.md,
                               # settings.md, terminology.md, tunnel-agent.md, this file
```

Two things are named `tunnel`, and they are not the same: `packages/tunnel/` is the **client** that
runs on the inference host and dials out, while `packages/router/src/buncha_ai/tunnel/` is the
router's own WebSocket endpoint and server registry that it dials. #941 renamed the client half,
which was `packages/agent/`; the router's module was already `tunnel`.

### Where each concern lives inside `buncha_ai`

| Area | Path | What goes here |
|---|---|---|
| App / wiring | `main.py`, `config.py`, `db.py`, `bootstrap.py` | FastAPI factory, lifespan, settings, engine/session factory, admin bootstrap |
| Schema | `models.py`, `schema_gate.py`, `schema_migrations.py` | All SQLModel tables (`Server`, `User`, `ClientKey`, `VirtualProfile`, `RequestLog`, …), enums, startup schema check and guarded migration helpers |
| Proxy (client `/v1`) | `proxy/router.py` + `proxy/{eligibility,transport,discovery,backoff,errors,multipart,ratelimit,ssrf,wire,protocols,realtime,requirements,engine_state,engine_fingerprint,engine_enrich}.py` + `proxy/engines/` | OpenAI-compatible endpoints and the Anthropic Messages door, protocol-selected wire adapters (#163/#192), realtime sessions (#100), candidate selection, SSE/streaming, upstream transport, engine-family fingerprinting and capability enrichment, per-family adapters (llama.cpp, LMStudio, Ollama, oMLX, Strata, vLLM, Kokoro, Parakeet, llama-swap) |
| Routing decisions | `routing/{scheduler,priority,scoring,pins,sticky,virtual,metrics,log_writer,conversation,residency,warmth,startability,prewarm,last_used,claims}.py` | Queues, priority ranking, server scoring, model pins, virtual pools, conversation identity and residency (#165), the warm-handoff gate (#103) and its cooldowns — probe/load failure (`warm_cooldown_s` #312), mid-swap re-check (`warm_busy_cooldown_s` #181), model-thrash hold and swap-rate cap (`model_swap_cooldown_*` #333) — plus the health cool-off, the one-way projection of residency/hold/refusal state the dispatcher reads, the pair's load-cost median (`startability.py`, #397), idle-time pre-warm (`prewarm_*`, #334), last-used-model stickiness (#34), EWMA metrics, background log writer, and the bounded-claim primitive (`claims.py`, #476): a claim's shortest bound with its name, a deadline ended by its owner, and the arithmetic for pricing a rebuilt prefix |
| Tunnel | `tunnel/{endpoint,protocol,registry,transport}.py` | WebSocket protocol (`hello`, `ping`/`pong`, `req`/`res`), connection registry |
| Admin REST API | `admin/{api,servers,keys,users,virtual,models_catalog,model_costs,model_params,model_capabilities,model_capacity,sharing,name_checks,snippets,engine_policy,analytics,cascade,config_io}.py` | `/admin/api/v1/...` JSON endpoints (bearer token): model params and capability declarations, per-model capacity, share grants and the admin-narrowing rule (#141), slug/name checks (#200), shared code snippets, engine-URL guard markers and badge wording (#277, #289, #348) |
| MCP on the router | `admin/mcp_endpoint.py` | `POST /mcp` (#1160): the admin API's 36 agent tools over streamable HTTP, on the router's own port. `CallerAuth` validates the bearer through `auth/deps.get_current_user`, `CURRENT_CALLER` carries that credential and the caller's own Host into the tool handlers, and `InProcessTransport` hands each tool's REST call back to this app as that caller — so ownership is decided by the routes above and a snippet card still names the published address (#450). The tools themselves live in `packages/mcp`; this file owns the door, the lifespan, and the verbs the route accepts |
| Admin UI (SSR) | `admin/web.py` + `templates/*.html` + `static/` | Server-rendered pages under `/`, Jinja2 templates, `style.css` and JS enhancements. One Jinja environment with gettext installed at import; `render()` resolves the request's locale (`i18n.locale_source`: `?lang=` → `User.locale` → `lr_locale` cookie → `Accept-Language` → `ui_locale` → `en`) into a context var and passes the language and whether anyone chose it so the top bar's language control shows what is in force. `static/fonts/` vendors the Allo 1.1.0 face with `OFL.txt` (#479). Allo draws no CJK, so `style.css` gives `:lang(zh)` its own stack — Allo for Latin, OS gothics for Han — and uses weight, not slant, for emphasis (#484) |
| UI localization | `i18n.py` + `locale/` + `babel.cfg` + `scripts/locale/` + `docs/terminology.md` | The locale chain, catalog loading and coverage, the three shipped catalogs (`en`, `pir`, `zh-Hans` — the first real language, #558), and the extract/fill pipeline (#353). English is the source language: `gettext` for `en` is the identity, so a catalog cannot re-word the product. Every non-English word is ruled once in `docs/terminology.md`, parsed by `scripts/locale/terminology.py` in both directions — English → target when writing copy or a translated doc, target → English when logging a Chinese report as English project text (#538) |
| Monitoring | `monitor/{analytics,ledger_reader,health,retention,slow_log,thrash}.py` + `notify/{manager,providers,channels,events,detector,restart}.py` | Dashboard/analytics queries, health checks, log retention, slow-response guard (#221), model-churn thrash report (#190), notification bus with Gotify and Discord providers and spike detection (#110/#111, #683), per-account channel routing, and the restart rule that keeps a router deploy off the operator's phone (#703) |
| Auth | `auth/{deps,sessions,keys,csrf,tokens,serializers,flash}.py` | Session + bearer auth, client keys, CSRF, token hashing, flash messages |
| Cross-cutting | `logging_config.py`, `names.py`, `net.py`, `security.py`, `settings_runtime.py`, `capabilities.py`, `genparams.py`, `command.py`, `email_validation.py` | structlog, slug/name rules, IP/CIDR helpers, password hashing + Fernet encryption of upstream keys, runtime settings overrides, capability precedence (declared > observed door > engine floor, #64), generation-parameter plumbing, the generated agent `docker run` command, signup email deliverability checks |

## Conventions the codebase already enforces

Match these when adding code; several are backed by DB constraints or shared helpers.

- **Namespaced ids.** Virtual models and discovered models are namespaced (e.g. `server/model`)
  so the same bare model name on two servers stays distinct. Reuse the existing helpers rather than
  hand-rolling separators.
- **Surrogate ids.** Internal entities get an integer autoincrement primary key — SQLite's rowid
  alias, the cheapest and most local index (monotonic append, ≤ 8-byte keys). Numeric ids are safe
  because every id-keyed surface (`/admin/.../{id}` API and SSR paths) sits behind owner-or-admin
  auth while `/v1` identifies models by **name**, never internal id. Objects whose identity exists
  *outside* the database take a string natural key instead (`response_state.response_id` is
  engine-issued, `invite_code.code`, `setting.key`). If a feature needs a client-visible
  unguessable id (share links, public webhooks), add a per-table `uuid.uuid7()` external column
  (stdlib since Python 3.14; time-ordered, so index-local) rather than replacing the rowid pk — the
  scheme was evaluated and kept in #119.
- **Slug names + active-scoped uniqueness.** Server / username / profile names are slugs
  (`[A-Za-z0-9_.-]`) and unique **among active rows** (partial unique indexes like
  `ix_server_name_active` or `ix_virtual_profile_owner_name_active`, #168 gap 2). Deleting
  tombstones the row (`deleted_at`) so the name frees up; do not bypass `names.py` checks.
- **Ownership is owner-or-admin.** Every object is scoped to its owner unless the actor is an
  admin. Use `require_user` / `require_admin` from `auth/deps.py` and the same scoping in queries
  (`monitor/analytics._window`, server eligibility).
- **Share scopes.** `Server.share_scope` is `owner` / `all` / `specific`; `specific` grants named
  users via `ServerUser`. The picker UI is covered by `static/share-picker.js`.
- **SSR + progressive enhancement.** Pages must work without JavaScript. Render the real control
  server-side (e.g. a checkbox fallback) and let JS *enhance* it (`share-picker.js` reads the
  fallback, removes it, rebuilds as a search box). Keep the submitted form contract stable so
  handlers stay unchanged. Respect `prefers-reduced-motion` for animations.
- **structlog.** Use `get_logger("area")` from `logging_config.py`; log structured key/value pairs,
  not f-strings.
- **The background writer.** The hot path never writes the DB synchronously. Completion calls
  `routing.log_writer.enqueue_log({...})`, and one background task performs every queued write — it
  bulk-inserts `RequestLog` rows and upserts the pin rows `routing/pins.py` coalesced
  (`pin_table.flush_pending()`, also called by `flush_logs`/`flush_pins` at shutdown) every couple of
  seconds. Keep it that way: a file-backed SQLite deployment has one write slot, so a second writer
  opened inside a request contends with that request's own session and loses — the pin persist did,
  on 1.2 % of served requests (#396). If you add a request field, add it to the row dict, the model
  and a migration.
- **Two error envelopes — do not mix them.** The proxy (`/v1`) returns the OpenAI error envelope so
  SDKs parse it. The admin API (`/admin/api/v1`) returns FastAPI's `{"detail": "..."}`.

## Testing

The suite lives in `tests/` and runs with `asyncio_mode = "auto"` (async test functions just work).

**Never ask whether to add tests — add them.** A change that needs a proof ships with its proof in
the same commit; a fix without one is incomplete, not reviewable-with-a-note. The only question
worth asking about a test is one the repo has not answered about *behaviour* (a policy choice, not
a check). The other half of the rule is where it goes: long-running tests go in the long set below,
so the quick set stays usable and the long set still runs it. Dropping a slow proof to speed up the
inner loop is not what the split is for.

### Quick set and long set (#354)

The whole suite is one undifferentiated run of about **5,917 tests** and costs about **9.5
minutes**. Its time is *not* concentrated in a handful of slow tests: a `--durations=0` run
measured 560 s of test time, of which the slowest 30 tests accounted for only 95 s, while the 293
calls above 0.5 s accounted for 320 s. Two kinds of cost make up that spread, and neither can be
shortened without weakening what the test verifies:

- **Real argon2 hashing.** `security.py` uses the OWASP parameters: 45 ms to hash a password, 89 ms
  to verify one. An admin-UI module that creates an account and signs in per test pays ~0.6 s of
  pure hashing on top of the page render. Cheaper parameters would test a hash nobody deploys.
- **Real clocks.** The warm gate's probe interval, `queue_wait_timeout_s`, the failover backoff
  window, the SSE keep-alive, and the latency a stub engine is told to have. A test that asserts
  "the second request waits, then is admitted" cannot run in zero time, and cutting the interval
  changes the premise, not the speed.

So there are two sets, selected by the `slow` marker registered in `pyproject.toml`
(`--strict-markers` is in `addopts`, so a misspelled marker fails instead of doing nothing):

| Command | Selection | What it is | Approx. time |
|---|---|---|---|
| `uv run pytest -q -m "not slow"` (`make test-quick`) | 4,868 tests (1,049 deselected) | the inner loop while editing | **3.7 min** |
| `uv run pytest -q -m slow` (`make test-long`) | 1,049 tests | the expensive half, run less often | **5.7 min** |
| `uv run pytest` (`make test`, inside `make check`) | 5,917 tests | **the gate** — the only thing that proves the long half | **9.5 min** |

The quick set is a convenience, not a gate: `-m "not slow"` says nothing about the routing timing,
credential and streaming behaviour the long half pins, so the full suite still runs before a commit
and before a release. Targeted work ignores the split anyway — `uv run pytest tests/test_warm_guard.py -q`
runs that file whether or not it is marked. CI covers both halves since #599's ruling 27371 — the
quick set on every push and pull request, the long set nightly — so a change that skipped
`make check` locally is still read, though the long half may land a day after the merge.

Tagging is by measurement rather than feel. A file joins the long set when the **whole file**
measured ≥ 5 s (`pytestmark = pytest.mark.slow` at module level); a single test joins when it
measured ≥ 1 s inside a cheaper file. Each mark carries its measured seconds and reason in a
comment. `conftest.py` watches for drift: an untagged test crossing 1 s is listed at the end of a
run as a long-set candidate (suppressed by `--durations`, which already lists them). When the split
starts to feel wrong, re-measure with `uv run pytest -q --durations=0` and re-tag.

- **`conftest.py` sets the environment before the app is imported**: an isolated temp data dir
  (`/tmp/opencode/buncha_ai_tests/<checkout-slug>-<8-hex>`, one per checkout — override with
  `BUNCHA_AI_TEST_DATA_DIR`), a deterministic bootstrap admin (`admin` / `admin-pass-123`), a fixed
  secret key, disabled email deliverability, a short keep-alive, and `env_file` disabled so a
  developer's real `.env` cannot leak in. It also tombstones leftover active servers after each test
  so reused fixed names never collide. Tests read the bootstrap creds from
  `os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_*"]`.
- **One pytest session per data directory (#148).** `conftest.py` takes an exclusive `flock` on
  `.pytest.lock` inside that data dir and holds it for the process lifetime; a second concurrent run
  **on the same directory** exits immediately with `another pytest session is using …`. The directory
  is keyed on the checkout's path, so two agents in two worktrees run at the same time and only
  queue when in the same checkout. Do **not** wrap `pytest` in an outer `flock` on the same file —
  the lock is already held, so the wrapper conflicts with itself.
- **A fresh world per test module (#148).** Before each module the schema is dropped and recreated
  and every in-memory structure keyed by server id is cleared — scheduler, metrics, last-used,
  conversation, residency, pins, warmth (including its event-loop-bound locks), health failure state
  — then the bootstrap admin is re-seeded through the app's own `bootstrap_admin()`, and the log
  writer's buffer is reset so an unflushed row from the previous module cannot land in this module's
  counts. The live `Settings` object is reset too (#1019): a runtime setting is applied by `setattr`
  on the one `lru_cache`d instance, so a test that saves `server_name=Galloping` through
  `POST /settings` and never restores it would leave that name in charge for the next module. A
  module therefore behaves exactly as it would when run alone: a test that passes alone must also
  pass in the full run, and an order-dependent failure is a bug in the test.
- **SSR / admin-UI tests** use `TestClient(app)` and the CSRF login pattern:

  ```python
  def _login(client: TestClient) -> None:
      client.get("/login")
      token = client.cookies.get("lr_csrf")
      r = client.post(
          "/login", data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token}, follow_redirects=False
      )
      assert r.status_code == 303
  ```

  POST a form with `csrf_token=client.cookies.get("lr_csrf")`, then `GET` the page and assert on
  substrings. Jinja auto-escapes apostrophes — assert on substrings without `'`.
- **Page weight (#228)**: the Jinja environment in `admin/web.py` runs with `trim_blocks` +
  `lstrip_blocks`, so template block-tag lines never reach the HTML. `tests/test_page_payload.py`
  measures the four heaviest admin pages against budgets declared there; those numbers are review
  tripwires, not caps — when intended content pushes a page past its budget, raise the constant
  rather than cutting copy to pass.
- **Query-layer tests** seed rows directly through the session factory and call the
  `monitor.analytics` functions (see `tests/test_analytics_usage.py`, `tests/test_cached_tokens.py`).
- **Proxy / streaming tests** run the router and a mock engine in one loop with uvicorn
  (`tests/test_proxy.py`, `tests/test_streaming.py`), and advertise port-unique model ids so servers
  never collide. Start those servers with `tests/live_uvicorn.py`:
  `live = await live_uvicorn.start(app)`, connect to `live.port`, then `await live_uvicorn.stop(live)`;
  a test that never reads the number unpacks `server, task, _ = await live_uvicorn.start(app)`.
  `stop` also takes back the SIGINT/SIGTERM handler uvicorn installed for that server. Left behind, it
  points at a stopped server whose `should_exit` is `True` — and `sse_starlette` reads exactly that as "the
  server is shutting down", cancelling every streamed answer that follows into headers with an empty body
  (#1165). Two overlapping servers leak it without any cancellation: the second captures the first's
  handler and hands it back when it stops.
  **Do not pick a port yourself**: binding `0`, reading the number, closing the socket and handing
  that number to uvicorn leaves a window another process can take. The failure is not "address in
  use" — uvicorn raises `SystemExit` inside its task, cancelling the loop's other awaits, so the
  test dies as `CancelledError` around an unseen cause (#935, #226 comment 5773). Because the number
  exists only after startup, **start the engine before writing the `engine_url` row that points at
  it**, not after. A synchronous test that needs its engine on a real HTTP loop uses
  `live = live_uvicorn.start_blocking(app)` and `live_uvicorn.stop_blocking(live)` — same guarantee,
  with `.task` the thread (#939). A test that wants the *absence* of an engine — a row pointing at a
  port that refuses, so the router sees a transport failure — holds one with
  `sock = live_uvicorn.hold_unused_port()` and closes it in the same `finally`; a released number
  is not that, because anything on the box can answer there. The rule covers harness modules as well
  as test modules (`tests/sim_fleet.py` was #939's last offender), and
  `tests/test_live_server_ports.py` checks the sequence rather than a helper's name: a socket bound
  to `0` and then closed, in a module that builds a uvicorn server. Where a harness module owns the
  picking for others, its borrowers are guarded with it (#939's first conversion of
  `test_engine_adapters.py` broke nine tests in `test_audio_engines.py`).
- **Two routers on one wire (#1212)**: `tests/live_router.py` starts an app in a **child process** over
  TLS and reports the port uvicorn bound, so a test can point a real router at another real router. A
  second router cannot live in the same interpreter — `config.get_settings()`, the session factory and
  the engine are module singletons — which is why peering was testable only from one side of a
  `MockTransport` until this existed. `spawn(name, "buncha_ai.main:app", tmp_path, cert=cert)` returns a
  box with `.base_url` and a verifying `httpx.AsyncClient`; `make_tls(tmp_path)` mints a throwaway CA
  for `127.0.0.1` that is passed to uvicorn, to the driver, and to each router as `SSL_CERT_FILE` so
  both sides verify each other. The child is `tests/live_router_child.py`, and the port arrives through a
  port file rather than a picked number (#935's rule holds: nobody here chooses a port, so there is no
  interval to lose one in). `tests/live_engine.py` is the same child serving
  `scripts/loadtest/fake_engine` with its advertised ids named from `LIVE_ENGINE_MODELS`, whose
  `[model] prompt` echo is how a test tells which box answered. Anything using this is long-set
  (`pytest.mark.slow`): three child processes cost tens of seconds.
- **Seeding helpers** create users/keys/servers directly via `get_session_factory()` when a test
  does not need the HTTP surface.

Run the full suite before committing; it is the contract for behaviour, copy, and alt-text.

### Load-testing against a live router (`scripts/loadtest`)

Where the pytest suite pins *behaviour*, `scripts/loadtest` puts *load* on a live router: probe /
stress / soak / batchsoak / features / reasoning / realtime against `/v1`, with reports naming the
feature each run exercised, per-transport splits (#126), an opt-in read-only admin-analytics
attribution sample, and a selectable offered-load *shape* — per-worker stickiness (gate churn) vs
one resident model per shared phase, the only shape a single-model fleet can reach 10 req/min on
(#363). It reproduces queue-stress findings like #104 and verifies routing changes against a real
fleet. Load profiles, the full flag reference, metric interpretation, requestlog reconciliation and
a worked queue-stress example live in
[`scripts/loadtest/README.md`](../scripts/loadtest/README.md); AGENTS.md links it too.

### Rewriting interface prose and docs copy (`scripts/docwriter`)

The wording half of the work has its own tool (#109): it takes a block of writing — a UI string, a
markdown paragraph, a section, a whole article, or any text you type or pipe in — sends it to a
Gemma with a note about what the text is for, runs deterministic checks on the answer, and replaces
the original only when you pass `--apply`. Choose the block yourself, the way you would hand a
paragraph to a sub-agent; `list` is a starting point, not a limit. There is no built-in endpoint:
pass `--base-url` or set `DOCWRITER_BASE_URL` / `BUNCHA_AI_BASE_URL`, and the default model is
`auto` — the preferred `gemma-4-26B-A4B-it-MLX-8bit`, then `gemma-4-31B-it-MLX-8bit`, then any
chat-capable Gemma the endpoint serves (never an embedding model) — so the copy pass does not depend
on the instance this checkout builds. `DOCWRITER_BASE_URL` / `DOCWRITER_API_KEY` / `DOCWRITER_MODEL`
/ `DOCWRITER_KEY_FILE` move it; the key itself lives in `secure_content/`, which git ignores.

```bash
python -m scripts.docwriter list --kind title,intro,hint --json      # the #223 work list
python -m scripts.docwriter scan                                     # every string, its review state, and which test quotes it (#458)
python -m scripts.docwriter scan --path packages/router/src/buncha_ai/settings_catalog.py --state todo
python -m scripts.docwriter scan --explained none                     # every string a rewrite would be guessing at (#460)
python -m scripts.docwriter note --path packages/router/src/buncha_ai/settings_catalog.py \
  --key queue_per_key_depth --kind help --text "what this knob actually does, worked out from the code" --apply
python -m scripts.docwriter rewrite --path <template> --line <n> --kind title \
  --context "what this text is for, and what must not change" --max-words 30 --ticket <n>
python -m scripts.docwriter rewrite --path packages/router/src/buncha_ai/settings_catalog.py \
  --key queue_per_key_depth --kind help --keep --ticket <n>       # read, left as it stands
python -m scripts.docwriter rewrite --path packages/router/src/buncha_ai/settings_catalog.py \
  --key queue_per_key_depth --kind help --ticket <n>              # no --context: the note filed it (#460)
python -m scripts.docwriter rewrite --document docs/deployment.md --heading "Tunnel agent" \
  --context "how an operator starts the tunnel container" --context-file facts.md
echo 'any sentence worth rewriting' | python -m scripts.docwriter rewrite --text - \
  --context "who reads this, and what it must stay true to"          # text from anywhere
echo 'any sentence worth rewriting' | python -m scripts.docwriter rewrite --text - --raw \
  --context "…"                                                     # stdout holds the text alone
python -m scripts.docwriter rewrite --path <template> --line <n> --kind title \
  --context "…" --candidate my-text.txt --ticket <n> --apply          # your own wording, no model call
```

Two read commands (`list`, `scan`) and two write commands (`note`, `rewrite`):

- `list` prints candidates extracted from templates and markdown.
- `scan` (#458) reports the whole corpus — those plus the 278 operator-facing strings written as
  literals in `settings_catalog.py` — with each string's review state from the `copy ok` /
  `copy keep` marker beside it (#457), whether anything explains it (#460), and the test files
  quoting it verbatim (so a nicer sentence does not break a page test). `scan` makes no model call,
  needs no key, and runs anywhere the tests do.
- `note` (#460) writes or removes the `copy note: …` comment saying what one string is *for*;
  `rewrite` then sends that comment to the model as context by itself and says so in its report.

A write is a claim, which is why the tool can be run twice on the same page. `--apply` on one
string writes `copy ok <fingerprint> #<ticket>` directly above it, in that file's comment syntax —
hence `--ticket` is required for a single-string selection: the marker is part of the diff you read
before applying. `scan` reports `todo` / `ok` / `keep` / `drift` / `markup`; a string whose text
still matches its marker is refused by `rewrite` unless you pass `--force` — reviewed prose is not
put in front of a model again. `--keep` records "read, checked, left as it stands" without changing
a character or calling a model. A hand edit changes the fingerprint, so the string reopens as
`drift` and the next write replaces the stale claim; so does rewriting the note beside it, because
the fingerprint covers the explanation the reviewer read (#460). Lines another file generates are
refused outright: `docs/settings.md`'s tables come from `settings_catalog.py`, and editing the
generated half is a divergence the generator's own test catches.

The checks make a template safe to hand to a model: a `{{ … }}` or `<code>` span must come back
exactly once, ticket numbers / route paths / `BUNCHA_AI_*` names / plain numbers must survive, a
`title="…"` rewrite may not add markup the original lacked, and CJK is refused because translations
are produced *from* the English source, never in place of it. A document adds layout: every fenced
example returns byte-for-byte in the same place and the heading spine keeps its count and levels.
Text with no markup contract runs under `--guard plain` (quotes, braces and backticks are allowed,
but names, numbers and length are still checked); `--guard ui` forces the template rules on text
auto cannot tell apart. `--context` is required — it separates "make this clearer" from a rewrite
that invents behaviour — unless a note is already filed beside the string (#460). `--context-file`
holds the verified code facts. `--candidate` runs the same checks on text you wrote yourself, which
is the honest path when a node carries too many placeholders for a model to hold or when the change
is to a word the model is told to keep. `--raw` prints only the rewrite on stdout (report to
stderr) and refuses `--apply`, because a write is gated on reading the diff.

Step 3 is still your judgment: read the printed diff against the code the text describes before
`--apply`, and put the before/after wording in the ticket comment. Page tests quote exact phrases
from templates, so run the UI tests after applying (`tests/test_server_detail_visibility.py`,
`tests/test_speed_surfaces.py`, …). Details in
[`scripts/docwriter/README.md`](../scripts/docwriter/README.md).

## Adding a feature end-to-end

The shortest path, using **cached vs uncached input tokens (#66)** as the worked example:

1. **Model** — add the column to `models.py`. Make it nullable when "unknown" is a real state, and
   keep `NULL` distinct from a meaningful `0` (`RequestLog.cached_tokens`).
2. **Migration** — `alembic revision --autogenerate` (or hand-write it), review, `upgrade head`.
   Existing rows stay `NULL`.
3. **Capture on the hot path** — extract the value in `proxy/router.py` for *both* the
   non-streaming (`_complete_success`) and streaming (`_scan_sse_usage` → `on_usage`) paths, thread
   it through `_log_row`, and add it to the `enqueue_log` row dict.
4. **Analytics** — surface it in `monitor/analytics.py` (`summary`, `usage_by_user`, `usage_by_key`,
   `recent_requests`). The admin REST layer (`admin/analytics.py`) mirrors these dicts verbatim, so
   no change is needed there.
5. **Templates** — render it in `analytics.html`, `requests.html`, `dashboard.html`.
6. **Tests** — unit-test the pure helper, seed rows to assert aggregation, and (where it matters)
   assert end-to-end capture through a mock engine. See `tests/test_cached_tokens.py`.
7. **Docs** — the same commit updates the documentation the change moved: a new route appears in
   `docs/admin-api.md` or `docs/api.md`, a new setting joins the catalogue (and therefore
   `docs/settings.md`), a new MCP tool joins `docs/mcp.md`, and a change to how a request is
   eligible, ordered, admitted, warmed or abandoned rewrites [`docs/routing.md`](routing.md) (the
   routing current state) and appends a dated log entry to #309, the decision history. A change that
   *implements or contradicts a ruled queueing behaviour* also moves its entry — status, `Today`,
   and what proves it — in [`docs/routing-spec.md`](docs/routing-spec.md), and, if the ruling itself
   changed, the wording in [`docs/routing-principles.md`](docs/routing-principles.md). Both entries
   carry the same `SPEC-*` id as `tests/test_design_*.py`, `scripts/queue_guard.py` (run it as
   `python -m scripts.queue_guard` — the file form dies on import shadowing, #527) and the policy
   bullet in `docs/routing.md` §11. The guards below notice when you forget.

For a UI-only feature, the loop is usually: template (`templates/*.html`) → `static/style.css` or
a `static/*.js` enhancement → a `TestClient` test asserting the rendered markup. Keep the no-JS
path working and the submitted field contract unchanged.

### Documentation currency (per change, and at milestone close)

The maintainer's rule on #109, 2026-10-31: *"this should be an ongoing thing. Somewhat regular
documentation currency reviews, especially before releases."* #291 turned the derivable half into a
guard, so "the docs drifted again" is something the suite says rather than something a reader
notices.

**What the suite checks** (`tests/test_docs_currency.py`, all reading the live app instead of a
hand-written list):

| Claim | Truth it is read from | Fails when |
|---|---|---|
| Every `/admin/api/v1/...` operation is named in `docs/admin-api.md`, and the guide names no operation the app does not offer | `app.openapi()` | a route ships undocumented, or the guide documents a route that has gone (#280 found `GET /admin/api/v1/live`, which answered 404) |
| Every `/v1` endpoint the app serves is named in `docs/api.md`, and the guide's "Not implemented" table stays true | `app.openapi()`, plus the WebSocket routes | a new proxy endpoint is missing from the surface table, or a served path is listed as unsupported |
| Every runtime setting is renderable by the Settings page, and every boot-only one is named in `docs/deployment.md` or declared startup state | `settings_runtime.RUNTIME_SETTINGS`, `config.Settings`, `settings_catalog` | a field is added with no label, or a boot-only secret is settable but named nowhere an operator looks |
| The variables `docs/deployment.md`'s tables and `.env.example` name both exist | `config.Settings` + deployment.md's "Names that look like settings but are not" | a guide or starter file grows a variable nothing reads — `.env` ignores unknown names, so a typo runs on the default forever |
| Every registered MCP tool is in `docs/mcp.md`'s tools table, and the table names no tool that is not registered | `build_server(...).list_tools()` | a tool ships with no entry, or the guide promises a tool nobody registered |
| The packaged entry points and the `buncha-ai` subcommands are what the docs name | each package's `[project.scripts]`, `buncha_ai.cli` | the docs name a command that does not exist (#287's subcommand question is why this is guarded before it matters) |
| The version is one number everywhere it is stated | `packages/*/pyproject.toml`, `buncha_ai.__version__`, the published OpenAPI | a release bumps some of them and leaves the docs and `/openapi.json` on the old one |

Two things the guard deliberately does **not** do, because both were measured to be wrong:

- **It does not grep templates for setting keys.** 115 of the runtime keys appear nowhere in
  `templates/*.html` — the Settings page renders its cards from `settings_catalog.py` — so a
  template-based check would be red while the page is fine.
- **It does not match a path's parameter name.** `docs/api.md` writes `GET /v1/responses/{id}` where
  the schema says `{response_id}`, and `GET /v1/models/{model}` where it says `{model_id}`; matching
  literal schema strings reports three documented endpoints as undocumented. Matching collapses every
  `{…}` segment.

The same file proves the guards are not vacuous: it re-runs each matcher against a doctored copy of
the guide and asserts the matcher *reports* it.

**The practice, per change** — after the tests pass:

1. Run the guards (`uv run pytest tests/test_docs_currency.py tests/test_settings_reference.py
   tests/test_settings_catalog.py tests/test_routing_spec_currency.py -q`, or the whole suite, which
   includes them). `test_routing_spec_currency.py` does not read the running app: it checks that the
   rules file, status file, design corpus, `scripts/queue_guard.py` and `docs/routing.md` §11 agree
   on which `SPEC-*` ids exist, that every status entry names a proof or says what is missing, and
   that every principle is short enough to quote and names the case it settles.
2. Run `scripts/docwriter` on the interface prose the change touched (§ *Rewriting interface prose
   and docs copy*) rather than retyping it: it refuses a rewrite that renames or invents an
   identifier. The documents it works on are `docs/api.md`, `docs/admin-api.md`,
   `docs/deployment.md`, `docs/settings.md`, `docs/mcp.md`, `docs/routing.md` and the UI templates.
3. Read the prose those files describe and fix only what the change made false. Prose is not
   derivable, so this half stays a human read — the guards stop the derivable half from drifting
   silently.
4. **If routing behaviour moved** — eligibility, ordering, admission, queueing, the warm handoff,
   disconnect handling, or any rule in § *Routing, queueing and prioritisation* — rewrite
   `docs/routing.md` in this same commit and append one dated log entry to #309, the decision
   history. The file is the current state and the ticket is the history; a commit that moves
   behaviour and updates neither leaves the routing document describing a router that no longer
   exists.

**The practice, at milestone close** — the same steps over the milestone's diff instead of one
ticket's, which is what #109 does when it lands a pass. #108's census records what the docs cover
today; #291 keeps that census from quietly going stale. The release procedure below runs this pass
as one of its steps.

### Translating UI copy (#353): extract → merge → author → coverage

AGENTS.md's language rule says English is the source of truth and every other language is
*translated off it*, never a parallel copy. #353 makes that mechanical: message ids a page asks for
are extracted from the templates, each language is a gettext catalog of those ids, and coverage is
a measured number rather than a claim.

| Piece | What it is |
|---|---|
| `packages/router/src/buncha_ai/i18n.py` | The runtime half: locale chain, catalog loading, `gettext`/`ngettext`, coverage |
| `packages/router/src/buncha_ai/locale/` | One `messages.po` per language — committed, because a catalog is authored work. The `messages.pot` `sync` writes alongside is a local build artifact (`*.pot` ignored, never tracked); the English catalog is the committed corpus a reviewer diffs, holding every message id as both msgid and msgstr (#392) |
| `babel.cfg` (repo root) | What extraction reads: the wrapped templates only |
| `scripts/locale/extract.py` | The corpus walk: what the templates actually ask for |
| `scripts/locale/sync.py` | Merge and report: extracts, merges new ids into every locale, prints coverage. Writes no translations, writes the header's `POT-Creation-Date` as a constant rather than a clock so two branches cannot conflict (#789), and **refuses to write at all** when the merge would replace a non-empty `msgstr` with a shorter or empty one — naming the entries and reporting `N entries lost translation` even once confirmed with `--allow-loss` (#647) |
| `scripts/locale/briefs.py` | One `Brief` per machine-authored locale — its voice, register, terms that are not prose, examples, catalog header. **The only place a locale's style is written down** |
| `scripts/locale/author.py` | The catalog author: a Gemma translates the corpus into the brief's language and code checks every answer before it is written (#498). Every entry it writes carries `# authored-by: scripts/locale/author.py`, the marker #565's provenance rules read to tell the tool's entries from a person's, and the marker the loss guard reads: an answer that would shorten an entry the tool did not author is refused, `--allow-loss` overriding per run (#647). `--verify-model` hands every accepted answer to a second, different model before it counts as accepted (#647). Writes the same header date `sync` writes, because `sync` then `author` is the documented order (#794) |
| `scripts/locale/page_gaps.py` | The guard that reads the **served page** instead of the catalog: every Latin word on a rendered page, tagged with the *Kept shapes* rule that permits it, and the page's declared gaps checked against it (#546) |
| `packages/router/src/buncha_ai/locale_gaps.py` | The declaration table on the product side: which regions of which page still print English, how many words each may, and why — the same table `base.html` renders the reader's notice from (#546) |
| `templates/base.html` + `admin/web.py:switch_locale` | Where the language switch lives: the top bar, on every page including the signed-out ones. It writes this browser's `lr_locale` cookie and, for a signed-in visitor, `User.locale`; the Profile page's form writes the same pair (#353's follow-up, comment 10979) |

Two commands, in this order:

```bash
uv run python -m scripts.locale.sync            # extract, merge new ids, report coverage
uv run python -m scripts.locale.author --locale pir   # translate what is blank, checking every answer
```

`sync` never calls a model and never rewrites a finished entry, so it runs anywhere and a run is a
reviewable diff of *structure*. `--check` reports coverage and catalog drift without writing.
`tests/test_ui_locale.py` holds both directions of agreement between catalogs and corpus, so a
template string nobody was told about is a failing test rather than an untranslated hole.

**A merge that would take translation away writes nothing (#647).** A merge that replaced a
non-empty `msgstr` with a shorter or empty one used to finish with a percentage line and no more:
two shipped sentences came back with clauses missing in both `pir` and `zh-Hans`. The guard is
`translation_loss`, beside `silently_english` in `scripts/locale/sync.py`, and the run refuses
rather than warns — confirmation is per entry, so it names them and stops. Say `--allow-loss` once
that judgement is made, and the run writes and **still prints** `N entries lost translation`: the
line the refusal replaced is the line the confirmed run owes you. A newly `fuzzy` entry is reported
the same way and never refused — that flag is Babel saying the English moved, and the page falls
back to English until someone confirms the form.

**The author reads the same rule, and differs in what it does about it.** Re-wording is the
author's job, so it refuses one entry rather than a whole run: `sync.shortened` is imported, not
re-derived — the two tools must not answer "is this run taking translation away?" differently. An
answer that would shorten an entry carrying `# authored-by: scripts/locale/author.py` stands,
because that sentence is the tool's to re-write. An answer that would shorten one without the
marker is refused like any other failed answer, the entry keeps its text, and `--allow-loss` is the
person's yes for the run. Both cases reach the summary's `N entries lost translation`.

**The second model, when there is one (#647).** `--verify-model` names a model that did **not**
write the translation; every answer the checks accepted goes to it before counting as accepted:
one numbered verdict per pair, and any verdict that is not a plain yes is a complaint sent back
into the same retry, so the author answers the objection at a hotter temperature rather than being
overruled after its attempts are spent. The reviewer is asked whether a user may read this answer
instead of the English — a clause dropped, a claim added, a line answering a different question,
English left standing — and explicitly not whether it would have phrased it another way. Its
refusal is a *check's* refusal, so the entry lands `fuzzy` and #565's provenance rule decides
whether the next run re-authors it. It is opt-in because it is a second cost on a second model, and
it refuses to run when both names resolve to the same model. `--verify-base-url` points it
elsewhere, `LOCALE_AUTHOR_VERIFY_MODEL` and `LOCALE_AUTHOR_VERIFY_API_KEY` are the environment's
versions, and `--report` plus the summary line say what the reviewer read, overruled and cost.

**Adding a language is three edits, and no render change:** one entry in
`i18n.SUPPORTED_LOCALES`, a `locale/<lang>/messages.po` (sync creates the directory untranslated,
so it starts at 0 % and rises as its translator works), and — if filled by a model rather than a
person — a `Brief` in `scripts/locale/briefs.py`. A locale with no brief is a person's catalog:
`sync` merges new ids into it, leaves them blank, and names the command that would fill them. That
is how `zh-Hans` arrived (#558): the pipeline knows nothing about Chinese, and the only
language-shaped thing in `i18n.py` is the pair of default-subtag tables saying which script a bare
tag means (`zh` and `zh-CN` are Simplified here; `zh-TW`/`zh-HK` are Traditional and have no
catalog, so that reader gets English rather than a script they did not ask for). A listed locale is
not a finished locale: coverage says how far it got.

Two things that locale decides for itself, neither needing a render change (#539):

- **How many plural forms it has.** The catalog's own `Plural-Forms` header is the answer, read via
  `Catalog.num_plurals`, and the render honours one or two forms: `ngettext` picks a form by
  counting the forms the entry carries, so a single-form language — Chinese, Japanese — answers
  every count with its one string, and the author asks one line per plural site. Three and six
  forms (Russian, Arabic) are still refused at merge time, as #353 scoped them.
- **The spelling Babel receives.** The product exposes BCP 47 (`zh-Hans`: what `Accept-Language`
  sends, what `?lang=` carries, what `<html lang>` states). Babel's `Locale.parse` wants `zh_Hans`
  and raises `ValueError` on a script subtag after a hyphen — not the `UnknownLocaleError` its
  catalog setter catches, so `pir` always worked and a script-subtag tag would not. `i18n.babel_tag`
  is the single crossing, applied only where a locale is handed to Babel; the catalog directory
  keeps the tag a reader sees. `normalize_locale` keeps the script subtag on the way in, because
  dropping it made a `zh-Hans` catalog unreachable: `zh-Hans-CN` used to arrive asking for `zh`,
  which no `SUPPORTED_LOCALES` entry could name (#540, shipped by #558).

Eight rules that are the design, not details:

- **English is the identity, not a catalog read.** `i18n.gettext` returns the message id for `en`,
  so `locale/en/messages.po` is the record of the corpus at 100 % and cannot change what an
  English page says. Wrapping a template in `{% trans %}` must leave English byte-for-byte as it
  was, which is why the copy change that does *not* belong here is a ticket of its own.
- **A missing entry falls back to the English id, never to a blank label**, so a partly translated
  language ships as a working page plus a coverage number. `fuzzy` entries are not rendered: a
  person has to confirm the guess.
- **A present entry must never equal the English.** `sync` refuses to write a machine-authored
  catalog holding one (`silently_english` is the list), because a complete catalog that renders
  English is the exact thing a pseudo-locale exists to make impossible. Nothing is exempt now. The
  older generator also required the English word to survive inside a decoration (`Ye Olde Servers`);
  #498 relaxed that — *"No vessels in the fleet is fine. Yer Keys would be fine"*. So renaming what
  a label names, and any flavour, are free; **what must not happen is copy that says nothing**, or
  a label that grew into a paragraph. That is the maintainer's acceptance test: *"to be ovious that
  it is working as expected while being usable for me where i don't speak another language"*.
  `tests/test_ui_locale.py` asserts both against the committed file — naming *message ids*, never
  translations, so re-running the author cannot break a guard that became a quotation of last
  week's flavour (#391's `_branding_card` lesson). Its mechanical half runs the author's own
  `check_pair` over every entry of the shipped file, so a rule added to the author judges the
  catalog in the same commit.
- **A backquoted span is a byte no locale may change, so it is only for literals.** Refusal codes,
  environment variables, door paths and `server_id:reason` pairs stay backquoted and Latin in every
  language. A word the page prints as a chip or header is *not* a literal — it has a message id, and
  the locale answers it — so prose pointing at such a word uses typographic quotes (`&#8220;…&#8221;`),
  which a translator renders into the chip's word. Quoting a chip in backquotes makes it
  untranslatable and leaves the page explaining a word it no longer prints; #537 removed those
  quotations, and `tests/test_terminology.py` refuses any new one, allowing only the two tooltips
  that must spell an admission reason code exactly as the ledger row does.
- **An answer in another script must say the line, not carry it.** `Error rate 错误率` is the English
  sentence with one Chinese word bolted on, and it looks translated to a rule that walks ASCII
  words. `#533`'s decision 2 refuses it in `check_pair`, on the **answer's own script** rather than
  on a locale flag: a Latin answer cannot trigger it, so Pirate's front-inserted flavour (#498's
  ruling, 85 shipped entries) stands. Protected spans and declared keep-terms are lifted from both
  sides first, so `OpenAI /v1` and `平均 TTFT (ms)` are accepted; the refusal names the words still
  standing in English. What this makes load-bearing: any Latin word a non-Latin answer keeps must
  be **declared** — on the brief's `keep_terms` or the guide's *Kept Latin* list — or it counts as
  English surviving. #533's decision 6 rules that list against the whole corpus before a language
  pass, not as refusals arrive.
- **A ruling the judge does not read is not a ruling** (#538). `docs/terminology.md` was already in
  the ask through `glossary_block`, which is how a model learns the product's words; a prompt that
  *shows* a ruling while `check_pair` ignores it is the drift that file exists to prevent. Three
  columns bind in the judge: a *Ruled entries* row is the **required** wording for that id (a
  synonym is refused, naming the ruled wording); a *Never in the catalog* word is refused wherever
  the answer writes it; a row's *Never write* word is refused on a line that says the English word
  it is wrong for, unless that line says another word whose ruling *is* that word — 请求 is the
  ruling for `request` and wrong for `call`, so a sentence naming both may use it. Chinese has no
  word boundaries, so both matches compare character offsets: 目录 is banned, but a ruled answer
  merely containing those characters is not a translator who wrote it. The keep list is read **per
  id**: *Kept Latin* is the locale-wide half and the *Overrides* column subtracts from it, because
  `token` names a metered figure in `Total tokens` and a credential in `Your tokens`.
  `tests/test_terminology.py` runs every answer the guide rules through the judge that answer will
  be sent to.
- **A page may show English only where it has declared a gap** (#546). Coverage over extracted ids
  is not the state of a translated build: #543 measured copy that never became an id — 115 setting
  labels and 9,285 words of help prose in `settings_catalog.py`, 91 flash strings in route handlers,
  38 bare `title="…"` tooltips. So `scripts/locale/page_gaps.py` reads every page a request can
  answer — signed-out landing, login and signup, an index, and a detail page addressed by a row's
  id — under a locale that answers in another script, and refuses English no declaration permits.
  `test_the_pages_the_router_renders_are_the_pages_the_guard_judges` reads the page list from the
  route source, so a new template cannot join unjudged. A gap is declared in
  `buncha_ai.locale_gaps.PAGE_GAPS` — regions, a word **ceiling**, and a reason naming the ticket —
  and the same table is what `base.html` renders the reader's notice from (`p.locale-gap-notice`),
  because a gap the reader cannot see is a page claiming it is translated. Reading the page rather
  than the catalog makes the half-translated line visible: `signup.html`'s deletion warning is a
  wrapped message id the catalog *does* answer, with `admin/web.py`'s `erase_consequence`
  interpolated into it, so coverage reports it translated while the reader sees English. The guard
  refuses more English than declared, refuses a declaration whose English is gone, and knows no
  exemptions of its own: what may stay Latin is the guide's *Kept shapes*, implemented in the guard
  and checked against the guide by `tests/test_terminology.py`.
- **The chain is `?lang=` → `User.locale` → `lr_locale` cookie → `Accept-Language` → `ui_locale` →
  `en`, and it never refuses.** An unknown language is an English page, not a 400, because a
  browser extension appending `?lang=fr` must not break the admin UI. The two middle rungs came
  from #353's follow-up (comment 10979), which asked for a per-session switch and *"try and
  autodetect the best language, defaulting to english, when one is not manually selected"*. #353's
  original refusal of a cookie was about the **account's** preference; this cookie covers the
  visitor with no account, and both write paths (top-bar control and Profile page) move the cookie
  and, when an account exists, `User.locale` together so they cannot disagree. Detection only names
  a locale this build ships a catalog for, and sits below every explicit choice and above
  `ui_locale`.

#### The catalog author (#498)

Pirate used to be written by `scripts/locale/gen_pirate.py`: 1,014 lines of word-substitution rules
plus ~430 message ids hand-named into six decoration groups. It was a glosser rather than a
translator, and no real language could reuse any of it. #498 replaced it with a model, on the
maintainer's condition that *"all future translations will also use an LLM workflow, so this will
also test the same workflow"*. So the author is locale-agnostic and a locale's voice is data:
`Brief` in `briefs.py`.

```bash
uv run python -m scripts.locale.author --locale pir            # fill what is blank
uv run python -m scripts.locale.author --locale pir --reauthor # re-author what the tool authored
uv run python -m scripts.locale.author --only "Tok/s"          # re-run one refusal
uv run python -m scripts.locale.author --only "Tok/s" --only "Latest 100 requests."   # several
```

The model is the docwriter's: `scripts/docwriter/gemma.py`, the same endpoint, the same
`LOCALE_AUTHOR_*`/`DOCWRITER_*` key resolution, the same `--model auto` list-matching. A run works
like this:

1. **Corpus** from `extract.py`, exactly as `sync` sees it, merged with the locale's existing
   catalog. What the run asks for is chosen by provenance (#565): blank entries, and entries the
   tool marked `# authored-by: scripts/locale/author.py` that today's checks refuse — "settled"
   means *translated and passing*. A person's settled entry is never asked for, and before the ask
   the scan flags the person's settled entries whose stored answer today's checks now refuse. An id
   the guide's *Ruled entries* table already answers word for word is written from the table before
   any ask: `check_pair` refuses every other wording for that id anyway. The ruling still goes
   through the step-4 checks before it is written, and a ruling they refuse falls back to asking —
   so a contradiction in the table surfaces as a refusal rather than as a catalog carrying a row no
   answer could pass.
2. **Spans lifted** — every `%(name)s`, numeric format spec, HTML entity and tag, and each whole
   `<code>` element, replaced by `[[Pn]]` before the model sees the line
   (`scripts/docwriter/spans.py`'s discipline). `<em>` and `<strong>` keep only their tags, because
   the words between them *are* the copy.
3. **Batched ask** — 16 entries per call (a 2,200-character budget gives the corpus's 1,381-character
   tooltip a call of its own), at `temperature 0.85`; the brief's voice is the system prompt and
   the protected spans are spelled out in a legend.
4. **Deterministic check** of each answer, without a model: the span contract is per kind (#560's
   ruling, comment 23240 — a deliberate reversal of the one-sentence contract). Tags, entities and
   `<code>` elements return byte-identical and in the English order, because they carry meaning by
   where they sit — a `<code>fastest</code>` under the *cheapest* column is a page that lies. Named
   placeholders (`%(name)s`) return with every name the line had and no name it did not, free to
   move: the name travels with its value, so its position cannot hold the wrong thing. No span
   invented, none whose *contents* moved, and no span quoted twice — the corpus quotes a name with
   `&#8220;…&#8221;` entities whose contents are prose, so an answer may restate them, but wrapping
   the span in 「」 as well prints 「“无此路由”」 (#558 saw 19 entries do that). A bracket around a
   name the English does not quote — 「错误 / 不支持」这一列 — is one pair of quotes, so the rule
   matches a bracket *touching* a quotation mark rather than bracket use. Also checked: every figure
   kept, nothing identical to the English, nothing carrying the English sentence *as well as* the
   translation (a model's two-line hedge on a long tooltip), nothing that is the English plus a
   flavour word bolted on (`Error rate, matey`), a length bound depending on whether the id reads as
   a label or sentence, and the entry's keep terms neither lost nor introduced. A figure is a run of
   digits, not a numeric word: `24h` and `24 小时` are the same measurement. The two directions are
   **not symmetric** (#564): a figure the English wrote in digits may not be lost, while digits an
   answer may add are the ones the English stated — in digits *or words*, because 127 of 1,145 ids
   spell a count out (`one hour`, `per thousand characters`) and every target writes it as
   `1 小时` — or the ones a *Ruled entries* row states for that id (#567: `Last hour` → `最近 1 小时`,
   read as data the way the keep list is). The word reading is not used on the lost side: 三十五 is
   that language's numeral. 3 for `a few requests` is still an invention, and so is 24 on an
   `Errors` header. The keep terms are the brief's `keep_terms` plus the guide's *Kept Latin* list
   for the locale, minus what this id's *Ruled entries* row overrides — `token` names a figure in
   one id and a credential in another. Keeping is what a column says it holds: a `Tok/s` where the
   English said "tokens" prints a rate under a count. `Brief.abbreviations` is the one exception:
   `tokens per second` may become `Tok/s`, `Tokens` may not, so each short keep term carries its
   phrase. The ask and the check used to state opposite orders — the prompt allowed moving markers
   while `check_pair` refused any move — costing 16 entries in the first `zh-Hans` run (#558); #558
   fixed the ask and #560 ruled the check. `test_the_ask_states_the_marker_order_the_check_enforces`
   pins both halves.
5. **Retry with the reason** up to three rounds, re-asking only failed lines. A plural entry's two
   forms are checked *together*, because that is the only way to see two failures per-line checks
   cannot: both forms answering one sentence, and one sentence wearing two flourishes (`… models …,
   yarrr` / `… models …, arrr` passes per-line checks and still prints `1 models`). A failure that
   survives the retries **leaves the entry as it was and is reported** — the text stays, and a
   stored form gains the `fuzzy` flag so it stops reading as settled work (#565) — and the command
   exits non-zero. The report names **what the model wrote** beside the reason — in the log
   (`refused '<id>': <why>` then `wrote '<candidate>'`) and in `--report`'s `refused_wrote` /
   `refused_why` columns (#562). An entry the endpoint never answered (503, timeout) is reported
   with no candidate rather than an invented one.
6. **Cache** in `.cache/locale-author/<locale>.json`, keyed on (model, brief fingerprint, checks
   version, English source) and saved after every batch, so an interrupted run resumes and a re-run
   pays only for what changed. A brief change reopens every entry by design. A **check** change does
   not have to reopen them: `load_cache` runs current checks over every stored answer and drops
   ones that no longer pass, so a rule added after a run cannot be bypassed by older text.
   `RULES_VERSION` stays as the cheap wholesale gate for a change the stored pair alone does not
   describe.

`--reauthor` is the switch #388 introduced, narrowed by #565: without it a change of flavour could
never reach a committed catalog, because every entry is "settled". With it, every entry **this tool
authored** — carrying `# authored-by:` — is re-authored, and only those. A person's settled entry is
never overwritten: that rule is #353's, binds for a person-translated locale, and the hand-written
landing-page copy below survives `--reauthor` untouched because it carries no marker.

**Two permissions a brief declares by id, and only by id.** A flavour locale's cheapest wrong
answer is the English with a decoration word bolted on (`Error rate, matey`) — it refuses nothing
the "is this English?" check sees and translates nothing. Two structural rules find that shape:
`flourish_tail` splits an answer into English plus a tail of words the English never used, and
`english_head` catches two variants — an answer that *begins* with the whole English and goes on
(`Engine API key` → `Engine API key the engine's secret code`), and one that repeats the English
instead of translating it (`Pin` → `Pin The Pin`). Neither depends on a flavour vocabulary; both
compare wording with markup and interpolations lifted and terminal punctuation ignored.

What *is* a list is the two things the ruling permits, both `frozenset`s of message ids on the
brief:

| Field | Grants | Why a list rather than a shape |
|---|---|---|
| `Brief.unit_headers` | Answering a **measurement and its unit** as the English plus a tail — `Avg TTFT (ms), arrr` | A column header says what the column holds; renaming `Prefill tok/s` makes a table claim a figure it does not carry |
| `Brief.name_ids` | Answering a **protocol or printed format** with exactly the English, nothing added — `OpenAI /v1` | Nothing to re-word, and a flavoured version is a third protocol the reader looks for |

Being a permission, each is audited from outside the brief by its own test in
`tests/test_ui_locale.py`: a declared `unit_header` names a quantity and a unit, a declared
`name_id` has no lowercase common word, both are ids the catalog really answers, and at least one
entry uses each permission so the lists cannot go stale. `name_ids` is also the first list a real
language needs: `zh-Hans` keeps product names, model ids and protocol names in Latin script for the
same reason, and the author would otherwise spend its retry budget translating words that must not
move.

**The summary says what the run cost**, in `wall clock … N authored at M/min of model time`.
Calls and minutes come apart enough that both are needed: the first pass over Pirate's 1,124 ids
was ~80 calls and about twenty minutes on a quiet endpoint, while a warm pass over the last few
refusals asks a tenth of that and can still take longer because its minutes go to waiting behind
the load the run itself puts on the router. Cached entries are excluded from the rate, so the
figure is time the model spent. This is also why `--timeout` stays above `queue_wait_timeout_s`:
the author is a client like any other, and a run that hangs up mid-queue leaves the server's half
burning.

**A run that exits non-zero is an ordinary run, not a broken one.** Sampling variance leaves a
percent or so of a full corpus refusing all three asks, and every such entry is worth re-asking in
its own pass. Re-run the same command: the good answers come from cache at no cost, only refusals
hit the endpoint, and the smaller batch asks them out of the neighbourhood that swamped them. Two
or three passes land 100 %. When a **check** changed rather than the luck of one draw, the catalog
guard names the ids it refuses and `--only` accepts them as a list.

A retry asks at a **warmer sampler** than the ask before it (`TEMPERATURES`). Entries that refuse
all three asks nearly always repeat one failure — the model copies the line, is told the copy is a
copy, and copies it again — and changing only the feedback usually reproduces the copy; moving the
sampler is the one other thing the retry carries.

**The landing page copy in the Pirate catalog was written by hand.** The earlier hero sentence came
back as the English with `arrr` or with its markup dropped on nine asks in a row, so the refreshed
landing copy was written by hand and each entry is marked in the file with a comment saying so. #565 made that absence load-bearing: the entry carries no `# authored-by:`
marker, so `--reauthor` reads it as a person's and leaves it alone, and
`test_the_one_line_a_person_wrote_says_so_beside_itself` keeps the comment in place.

Out of scope in #353, each its own follow-up: the remaining templates (**#391**, now shipped: all
20 carry `{% trans %}`/`_()`, measured 0 of 20 holding none), `settings_catalog`'s labels (the
reference stays English, being operator-facing documentation), flash strings handlers redirect
with, JS-written labels, `msgctxt`/`pgettext` for words like `active` and `revoked` that need a
context, and any language with more than two plural forms (`sync` refuses such a catalog rather
than rendering wrong copy).

## Working with tickets

Work is tracked as Gitea issues. The lifecycle an agent follows:

- A ticket is scheduled when it carries **`development-approved`**. Unscheduled backlog carries
  **`future-idea`**, meaning *not scheduled*, and therefore carries **no milestone**: putting an
  idea on a milestone is the maintainer's act and adds `development-approved` (#337 removed
  `awaiting-action` from 18 `future-idea` tickets).
- Add **`in-progress`** when you start, **remove it** when you close (keep `development-approved` on
  closed tickets).
- Area labels describe where the change lands: `area:ui`, `area:api`, `area:admin`, `area:routing`,
  `area:monitor`, `area:tunnel`, `area:security`, `area:infra`, `area:deploy`. `phase` groups the
  milestone's build phases.
- **`decision` is the only label that means "waiting on the maintainer"** — AGENTS.md's triage rule
  makes it the one place to find what waits on them. A ticket needing a design call carries it, and
  its comment states the question. Nothing else means that.
- **Finish one ticket and take the next.** #737 records the maintainer's rule of 2026-12-11 — work
  the queue until it is done or genuinely blocked — in AGENTS.md § Working the queue to completion.
  Stopping after one ticket to ask whether to continue is what that rule removes.
- **Blocked is a comment, not a label.** A ticket that cannot proceed says in a comment what it
  waits for, who acts, and what clears it. When that someone is the maintainer, add `decision` too.
  **`awaiting-action` is deprecated** (#337): the label stays for closed-ticket history, and nothing
  new receives it.
- **One ticket per commit.** A commit implements or advances exactly one ticket and names it in
  the message; a large fix is a *series* of self-contained commits all referencing the same ticket.
  Never bundle two tickets into one commit, even when they touch the same file.
- Commit messages are Conventional-Commits style (`feat(ui): …`, `feat(analytics): …`) and reference
  the issue number. Comment on the ticket with the commit hash.
- **Finished work stays open for review.** When committed, add **`done`** and **`awaiting-review`**
  and leave the ticket open — the maintainer closes it. When shipped but coverage is still owed,
  add **`needs-more-testing`** too and leave it open.

## Releasing a version

No pipeline enforces the release steps below; a person runs them in order. `images.yml` builds and
publishes when a `v*` tag reaches the GitHub mirror, and `checks.yml` gates the shipping branch, but
nothing refuses a tag whose version bump, migration rehearsal or docs pass is missing. #316 is the
ticket that turns them into a blocking check, deliberately later — a gate that refuses a tag nobody
has yet produced would be written against a version that does not exist.

1. **Version bump.** `version` in `packages/router/pyproject.toml`, `packages/tunnel/pyproject.toml`
   and `packages/mcp/pyproject.toml`, and `buncha_ai.__version__` — the three packages ship together,
   and the published `/openapi.json` reports the same number. A release that bumps some of them
   leaves the API documentation and footer describing a different build. `tests/test_docs_currency.py`
   fails when those numbers disagree, so step 1 is checked rather than trusted.
2. **Rehearse the migration from the previous release.** Take a database stamped at the head the last
   release ran, and climb it with
   `uv run alembic -c packages/router/alembic.ini upgrade head`. This is the one step no test stands
   in for: `tests/test_warm_gate_ledger.py` proves the revision chain is linear with a single head,
   and #257's schema gate makes an app ahead of or behind its database **refuse to boot** rather
   than half-work (§ *The migration gotcha*, and `docs/deployment.md` §6). Neither says the climb
   from *last release's* head succeeds — a failure appears in someone's deployment, after the tag
   exists, where the schema gate refuses to boot and names the revisions and command to run.
3. **Refresh the shipped support matrix (#329).** The router ships what each engine family mounts at
   each version this project has measured, and a release is the only moment that table can move.
   Re-run the route battery against machines you own at the versions they now run
   (`scripts/loadtest/probe` and `POST /admin/api/v1/servers/{id}/refresh` both re-ask), and add a
   `KnownBand` for each answer under the family's adapter in `proxy/engines/` — the version it was
   measured at, the host and date in its `evidence`, one entry per registry route, and `None` for
   every surface the battery could not decide. Do **not** widen an existing band to cover a build
   nobody asked: a band scoped past its measurement is the claim #330 refuses to let cost a machine
   its traffic, and the fail-open answer for an unknown version is a full battery, not a guess.
   Since **#330** a shipped `unsupported` takes that host out of candidacy for the surface, so
   widening a band's *content* moves traffic and is the maintainer's call — which is why Strata
   0.1.45's seven unkeyed negatives wait on #359 rather than being folded into the next release. A
   family whose version the router cannot read keeps its `RouteKnowledge(reason=…)` and pays the
   battery until it has a version to scope a band to. That is LM Studio, and **#358** settled that
   it is not a parser gap: against both LM Studio machines in the fleet, `/api/v0/models`, its
   native `/api/v1/models` and the OpenAI `/v1/models` publish no version at the top level or on
   model objects, response headers carry none, every other plausible path answers LM Studio's own
   "Unexpected endpoint or method" sentence, and the vendor's API changelog up to 0.4.1 adds no
   version endpoint. The finding is written in `proxy/engines/lmstudio.py`; whether measured
   evidence may be carried *without* a version is the steering half, waiting on **#376**.
   `tests/test_route_knowledge.py` holds these rules, including that every family states a position
   and no band rules a host out for a build it has not measured.
4. **Run the gate on the release commit.** `make check` — lint, mypy, ty, then the full suite. The
   suite carries a live-pass exception: several tickets stay open with `needs-more-testing` because
   their check needs real hardware (a loaded model on a single-model machine, `secprobe` against a
   deployment). Name in the release notes which of those the release ships unverified rather than
   implying the suite covered them.
5. **Run the documentation currency pass** — the subsection above, over the release's diff: guards,
   then `scripts/docwriter` on interface prose the release touched, then reading the prose it
   changed. This is #109's recurring review, and a release is the moment an operator reads the
   docs. Routing is checked against one named target rather than a general scan: if the release
   moved eligibility, ordering, admission, queueing, the warm handoff or disconnect handling,
   `docs/routing.md` is rewritten to the shipped behaviour and #309 — the decision history — carries
   a dated log entry for each move. A release whose routing document describes a previous build is
   the failure #335 exists to prevent, and `tests/test_docs_currency.py` checks the file's shape and
   knob defaults, not whether its prose still reads true. That half is this step.
6. **Tag, then build the images.** `git tag -a vX.Y.Z` on the commit that passed steps 4 and 5, push
   the tag to the GitHub mirror (`git push github vX.Y.Z` — a tag pushed only to `origin` builds
   nothing), then build and publish `Dockerfile.router` and `Dockerfile.tunnel`
   (`docs/deployment.md` §1 and §5). Images built from a different commit than the tag make the
   version in the footer a claim about code nobody shipped. The publish run does not stop at
   building: a job after the matrix asks GHCR whether **both** packages received the tag, because a
   two-image matrix with `fail-fast: false` reports router-published/agent-missing as a green run,
   and the pair is what a tunnel host needs (#625). A red **the registry has both packages** job is
   a report, not a rollback (§5 says what it means and what to re-run).
7. **Say what changed.** Release notes written from the milestone's tickets, and the tickets
   themselves carry the commit hash and `done`. A release whose notes are a file diff is a release
   nobody can upgrade against.
