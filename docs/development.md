# Developing buncha.ai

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

The same commands are wrapped by the root **Makefile**, so a full gate is one line: `make sync`
(`uv sync`), `make lint`, `make fix`, `make typecheck` (mypy), `make tycheck` (ty), `make test`
(the whole suite), `make test-quick` and `make test-long` (#354's two sets), and `make check` —
lint → mypy → ty → tests, in that order. Bare `make` prints the target list. Run it from the repo
root. **`make check` is the gate to pass before committing** — it runs the whole suite, not the
quick set. `make mirror` is not part of any gate: it pushes every branch to the GitHub mirror (#418),
and it never pushes tags, because a **release** tag is a deliberate act and the repository carries stray
tags that must not reach the mirror by accident. That is not to say mirroring builds nothing — Gitea runs
no Actions runner, so the mirror is the only place `images.yml` can run, and #420 made it trigger on a
`v*` tag **or** a push to `dev` (or `main`), which publishes the `dev` / `latest` family the deployed router is meant to pull
(`docs/deployment.md` §5). A mirror left behind therefore means no image exists for current code: #653
measured 28 commits and 3 migrations with no build at all.

`[tool.pytest.ini_options] pythonpath = ["."]` is load-bearing (#256): the docwriter suite imports the
repo-root `scripts` package, and pytest's default `prepend` import mode only puts `tests/` on `sys.path`.
Without that line every command above aborts during collection with
`ModuleNotFoundError: No module named 'scripts'` and **zero tests run** — which reads like a broken
checkout rather than a path gap.

The router entry point is `buncha_ai.main:run` (`[project.scripts] buncha-ai`); the app object
is `buncha_ai.main:app` (what `TestClient` imports). `run` is a dispatcher (#287): with no arguments it
starts the server, exactly as before, and `buncha-ai restore-preflight <backup.db>` runs the read-only
restore check packaged beside it. It is a subcommand rather than a script in `scripts/` because
`Dockerfile.router` ships the virtualenv, the Alembic scripts and the entrypoint only — an operator inside
a container has no repo checkout, and the check needs the same secret resolution `engine_keys.py` does.

### Lint & type-check

[Ruff](https://docs.astral.sh/ruff/), [mypy](https://mypy-lang.org/), and
[ty](https://docs.astral.sh/ty/) (Astral's Rust-based type checker) are configured in the root
`pyproject.toml` (`[tool.ruff]`, `[tool.mypy]`, `[tool.ty]`) and live in the `dev` group. All three
are green across all three packages; keep them green before committing.

- **Ruff** runs a curated rule set aimed at real bugs and import hygiene, not formatting churn —
  `select = ["E4","E7","E9","F","I","UP","B","C4","SIM","ASYNC","RET","RUF"]` (`[tool.ruff.lint]` in
  `pyproject.toml`); `ruff format` is deliberately *not* wired in so the repo's hand-wrapped ~120-col
  style is preserved. Ignored, each with a written reason in the file: `E501` (wrapping is done by hand),
  `B008` (FastAPI `Depends`/`Query` in argument defaults is the DI idiom here), `RUF001`/`RUF002`
  (intentional `→`/`×` typography in strings and docstrings), `SIM105` (an explicit `try/except`
  kept over `contextlib.suppress`), `UP042` (SQLModel enums need `str, Enum`, not `StrEnum`).
  Under `tests/**` it also allows `B017`, `B018`, `RET504`, `SIM117`, `RUF012`. Note what is *not*
  ignored: `RUF003` stays live, so a comment or docstring may not use a typographic minus (`−`) —
  write ASCII `-` there.
- **mypy** runs in pragmatic mode (`check_untyped_defs`, `warn_return_any`, `warn_unreachable`,
  `strict_optional`, the official `pydantic.mypy` plugin) rather than `--strict`, so it validates
  function bodies without demanding a full annotation on every FastAPI/SQLModel handler. A scoped
  override disables the codes SQLModel's typing makes unverifiable (`arg-type`, `union-attr`,
  `attr-defined`, `call-overload`, `operator`, `index`, `misc` on `buncha_ai.*`) — SQLModel exposes
  model columns as plain Python types, so query idioms like `Model.col.is_(...)` / `.where(...)` are
  not checkable without a per-line ignore. Genuine issues still surface under the codes kept enabled.
- **ty** runs the same file surface as mypy (`[tool.ty.src] include`) as a second, much faster signal.
  Its baseline mirrors the mypy override: the equivalent SQLModel-noise rule families
  (`invalid-argument-type`, `missing-attribute`, `missing-union-attribute`, `no-matching-overload`,
  `unsupported-operator`, `invalid-assignment`) are ignored *only* under `packages/router/src/buncha_ai/**`;
  the agent/mcp packages and every other ty rule stay enabled. A single inline
  `# ty: ignore[invalid-explicit-return]` (the SQLModel `Model.id: int | None` dict-key idiom in
  `admin/model_capacity.py`) keeps that rule live everywhere else instead of weakening it package-wide.
  Two of those names are recent, and the difference is silent: ty renamed `unresolved-attribute` to
  `missing-attribute` — splitting the `T | None` case out as `missing-union-attribute` — and
  `invalid-return-type` to `invalid-explicit-return` between 0.0.91 and 0.109. An ignore naming a retired
  rule suppresses nothing, which measured as the whole SQLModel baseline reappearing (267 diagnostics
  suppressed, then 0). So the `ty` pin and these names move in one commit: either spelling is wrong for
  exactly one of the two versions (#453).

**The same gates run in CI** (`.github/workflows/checks.yml`, #599): ruff, mypy and ty, plus the quick test
set (#599's ruling 27371), on every push to and every pull request against a branch that ships, each step
calling the Makefile target rather than a
re-typed command, so a flag added to `make lint` locally is the flag CI runs next time. The pull-request half
is #599's ruling read literally — "on a push or a PR" — and it is why the job takes `contents: read` and no
credential: a trigger a stranger can fire is only harmless if the job behind it can reach nothing.
`pull_request_target`, which runs the base branch's workflow with base-level access, is asserted absent in
`tests/test_ci_gates.py` for the same reason. They run **on the mirror**: Gitea has no
Actions runner and none will be provisioned (ruling 27366: the question is moot at go-live, when this repo
goes public on GitHub and the pull requests that occur are GitHub PRs), so a push to `origin dev`
reaches Gitea only and `make mirror` is what moves the ref
that GitHub gates — the same property `images.yml` needs to publish an image at all (the `make mirror`
paragraph above, and `docs/deployment.md` §5). Pre-go-live that means the gate fires after the merge, which
is the short window the ruling accepted rather than a gap to close with work.

**The lockfile is the pin, and two commands make that true.** The file holds no version number for any of
the three tools — `pyproject.toml` sets floors, `uv.lock` resolves them, CI obeys the resolution — so a new
ruff rule reaches the gate only through a commit that updates the lock, a change someone made on purpose.
`uv sync --frozen` is the pin (install the lock, never re-resolve), and `uv lock --check` is what refuses a
manifest that has drifted away from it. Both are needed, measured rather than assumed: a frozen install on
a stale lock says `Checked 78 packages` and exits 0, and the gate steps are themselves `uv run`, which
re-resolves a stale lock and rewrites `uv.lock` in the checkout. So the check runs first, the frozen
install second, and both before the first gate; a commit that widens a floor without relocking gets a red
run naming the lockfile as the reason. It is the same freeze the images build with
(`uv sync --frozen --no-dev --no-editable`), so the lock is authoritative in both places.
`tests/test_ci_gates.py` holds the arrangement — the targets read off the Makefile so a rename on either
side goes red, both pin commands required in that order before the first gate, no tool version in the file,
no credential in it, and the split between the two test sets (below).

**The quick set runs in CI on every push and pull request; the long set runs nightly.** #599's ruling 27371
settled the run budget the first version of this ticket left open: `make test-quick` (`-m "not slow"`) is a
step of the per-merge job — measured here at 4,061 tests in 9 m 17 s on 2026-12-20, against seconds for the
three cheap gates — and `make test-long` (`-m slow`) is a separate `slow-suite` job fired by a `schedule`
trigger, with a `workflow_dispatch` escape so an older ref can be re-checked by hand. The slow class is real
sockets and real clocks (residency holds, queue timeouts, backoff windows) and contains the suite's two
intermittent members, so per merge it would gate every commit on its flakiest test; per day it still gets
run. The two sets are disjoint, so together they are the whole suite. The gate workflow's concurrency key
carries `github.event_name` for one reason: without it, a push to `main` during the nightly shares the
run's cancellation key and kills the slow set halfway through.

### Dependency refreshes

`uv.lock` is what ships: both `Dockerfile.router` and `Dockerfile.tunnel` build with
`uv sync --frozen --no-dev --no-editable`, so the lock, not the constraint ranges in the `pyproject.toml`
files, is the dependency set inside the image. Three rules that came out of measuring a full refresh:

- **Scan the lock for advisories before and after**, against OSV's `querybatch` endpoint keyed on
  `package.name` + `package.version`. Its response array is under `results` — a script that reads `data`
  reports a clean bill of health for a lock that has advisories in it, which happened once (#453).
- **One known ceiling, and it has a watcher.** `packages/router/pyproject.toml` caps `sqlalchemy` below 2.1.5:
  2.1.5's pool reordering turns an aborted SQLite session teardown into a hang, through a bug in aiosqlite
  (`omnilib/aiosqlite#403`, fix in its PR #404, unmerged), and 0.22.1 — the newest aiosqlite — contains it.
  #456 owns lifting the ceiling when upstream releases, and `python -m scripts.upstream_watch` is what asks
  the question: it reads PyPI and the upstream issue/PR and answers `hold`, `check` or `lift`. The watch has a
  deadline enforced by the suite — `tests/test_upstream_watch.py` goes red once a ceiling has gone 60 days
  without a live read — because this repository has nothing else that can hold a date: the Gitea primary runs
  no Actions runner (#599's open half), and GitHub's `schedule:` trigger only fires from a default branch that
  carries no workflow here. A ceiling with no watcher survives every later refresh by inertia, which is how
  four advisories sat in the shipped lock until someone asked (#453). Read #453 before touching that line:
  the trace of why is there, and the ordering that avoids the hang on 2.1.4 is luck rather than design.
  That same aborted teardown has a second half #454 fixes in the router instead of upstream: it used to
  strand the pool connection for the life of the process, and `db.py`'s teardown now hands any slot it is
  still holding back under its own deadline. `tests/test_session_teardown_pool_return.py` is the
  machine-speed check of that path (1.6 s, quick set), so it is the first one to run against a candidate
  SQLAlchemy, and `tests/test_session_cancel_teardown.py` (slow) is the same shape against a real lock.
- **A dependency commit does not share an image with a measurement.** The router's routing behaviour is read
  from the live ledger, and a refresh that moves 36 packages makes a before/after ledger comparison
  meaningless. Land the refresh on its own, and keep anything that has to be attributable on a pinned
  `dev-<sha>` tag.

### The migration gotcha (read this before any schema change)

At startup the app checks the schema instead of forward-filling it (#257):
[`schema_gate.ensure_schema`](../packages/router/src/buncha_ai/schema_gate.py) creates the tables
when the database file is empty and stamps that revision, and otherwise refuses to boot when a table
or a column this build needs is missing, naming the revision in the database, the revision the code
wants, and the command to run. `create_all` no longer runs against an existing database — it used to
create a release's new **tables** while leaving its new **columns** absent, because `create_all` never
`ALTER`s an existing table, and that half-applied release is what made a skewed database
unrecoverable.

So adding a column to a model in `models.py` does **not** appear in an already-created database — you
must add an Alembic migration, and a database that has fallen behind has to be migrated before it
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
chain off the current head — check `alembic current` for the head `down_revision` to point at. The
test world is built from the models and stamped at the chain head (`tests/conftest.py`), so tests
exercise the *model* while the migration keeps the *dev/production* database in sync. Keep both
consistent: a model change needs a matching migration.

**A revision never assumes the database is exactly what its predecessor left.** Write every change
through [`buncha_ai.schema_migrations`](../packages/router/src/buncha_ai/schema_migrations.py) —
`create_table_if_missing`, `add_column_if_missing`, `create_index_if_missing` (with `partial_where`
for #142's partial unique indexes, which Alembic cannot express), `create_unique_constraint_if_missing`,
`create_foreign_key_if_missing`, and their `*_if_present` counterparts — instead of `op.create_table`,
`op.add_column`, `op.create_index`, `batch_op.*`, or raw `CREATE`/`DROP INDEX`. Each one reads the
live schema, applies only what is missing, and prints `#257 skipped …` when it declines to touch an
object that is already there. That is what makes `upgrade head` able to repair a database rather than
die on it: a release applied as "tables yes, columns no" used to abort the upgrade with
`table sessionepoch already exists`, leaving no way back (#257). `tests/test_migration_recovery.py`
pins both halves — `base` and back, and the repair of a forward-filled file — and one test there
asserts that no revision calls an unguarded Alembic operation.

## Repo layout

```
pyproject.toml                 # uv workspace root (members: packages/router, packages/tunnel, packages/mcp)
packages/
  router/  src/buncha_ai/     # the router application (importable as buncha_ai)
    alembic/                   #   migrations (alembic.ini lives in packages/router/)
    locale/                    #   committed catalogs, one <lang>/messages.po each (#353); the
                               #   messages.pot sync writes here is a local artifact, not tracked
    templates/                 #   Jinja2 templates; the translatable corpus for extraction
  tunnel/  src/buncha_ai_tunnel/ # the tunnel agent (importable as buncha_ai_tunnel)
  mcp/     src/buncha_ai_mcp/ # MCP server wrapping the admin API as agent tools
scripts/
  locale/                      # the extract → merge → fill → coverage pipeline (#353), and the
                               # terminology guide it reads (#538)
tests/                         # pytest suite (asyncio_mode = "auto")
data/                          # SQLite (WAL) + config.yaml (gitignored)
docs/                          # api.md, admin-api.md, anthropic.md, extensibility.md, mcp.md,
                             # deployment.md, settings.md, security.md, authentication.md,
                             # terminology.md, this file
```

Two things are named `tunnel`, and they are not the same thing: `packages/tunnel/` is the **client**
that runs on the inference host and dials out, while `packages/router/src/buncha_ai/tunnel/` is the
router's own WebSocket endpoint and server registry that it dials. #941 renamed the client half,
which was `packages/agent/`; the router's module was already `tunnel`, so the two never shared a
name.

### Where each concern lives inside `buncha_ai`

| Area | Path | What goes here |
|---|---|---|
| App / wiring | `main.py`, `config.py`, `db.py`, `bootstrap.py` | FastAPI factory, lifespan, settings, engine/session factory, admin bootstrap |
| Schema | `models.py` | All SQLModel tables (`Server`, `User`, `ClientKey`, `VirtualProfile`, `RequestLog`, …) + enums |
| Proxy (client `/v1`) | `proxy/router.py` + `proxy/{eligibility,transport,discovery,backoff,errors,multipart,ratelimit,ssrf,wire,protocols,realtime,requirements,engine_state,engine_fingerprint,engine_enrich}.py` + `proxy/engines/` | OpenAI-compatible endpoints and the Anthropic Messages door, protocol-selected wire adapters (#163/#192), realtime sessions (#100), candidate selection, SSE/streaming, upstream transport, engine-family fingerprinting and capability enrichment, per-family adapters (llama.cpp, LMStudio, Ollama, oMLX, Strata, vLLM) |
| Routing decisions | `routing/{scheduler,priority,scoring,pins,sticky,virtual,metrics,log_writer,conversation,residency,warmth,startability,prewarm,last_used,claims}.py` | Queues, priority ranking, server scoring, model pins, virtual pools, conversation identity and residency (#165), the warm-handoff gate (#103) and its four cooldowns — probe/load failure (`warm_cooldown_s` #312), mid-swap re-check (`warm_busy_cooldown_s` #181), model-thrash hold and swap-rate cap (`model_swap_cooldown_*` #333), plus the health cool-off for a machine that is failing — the one-way projection of that gate's residency, hold and refusal state the dispatcher may read without importing it, and the pair's own load-cost median (`startability.py`, #397) — the idle-time pre-warm that spends a load on a machine doing nothing else (`prewarm_*`, #334) — last-used-model stickiness (#34), EWMA metrics, background log writer — and the bounded-claim primitive the affinity records share, which holds no keys, TTLs or invalidation rules of its own: a claim's shortest bound returned with its name, a deadline that expires or is ended by whoever owns it, and the one arithmetic that prices rebuilding a prefix (`claims.py`, #476) |
| Tunnel | `tunnel/{endpoint,protocol,registry,transport}.py` | WebSocket protocol (`hello`, `ping`/`pong`, `req`/`res`), connection registry |
| Admin REST API | `admin/{api,servers,keys,users,virtual,models_catalog,model_costs,model_params,model_capabilities,model_capacity,sharing,name_checks,snippets,engine_policy,analytics,cascade,config_io}.py` | `/admin/api/v1/...` JSON endpoints (bearer token): model params and capability declarations, per-model capacity, share grants and the admin-narrowing rule (#141), slug/name checks (#200), shared code snippets, the engine-URL guard's markers and the `disabled` / `guard off` / `address off` badge wording every page reads (#277, #289, #348) |
| Admin UI (SSR) | `admin/web.py` + `templates/*.html` + `static/` | Server-rendered pages under `/`, Jinja2 templates, `style.css` + `share-picker.js`. One Jinja environment, with gettext installed into it at import; `render()` resolves the request's locale (`i18n.locale_source`, the chain `?lang=` → `User.locale` → `lr_locale` cookie → `Accept-Language` → `ui_locale` → `en`) into a context var the template callables read, and also passes the language and whether anybody chose it so the top bar's language control can show what is in force. `static/fonts/` is the vendored Allo 1.1.0 face the UI renders in — the vendor's own WOFF2 files, byte for byte, with `OFL.txt` beside them, since OFL clause 3 would take the Reserved Font Name away from a subset (#479). Allo draws no CJK, so `style.css` gives `:lang(zh)` its own stack — Allo for the Latin, then the OS gothics for the Han — and says emphasis is weight, not a slant (#484) |
| UI localization | `i18n.py` + `locale/` + `babel.cfg` + `scripts/locale/` + `docs/terminology.md` | The locale chain (`?lang=` → `User.locale` → `lr_locale` cookie → `Accept-Language` → `ui_locale` → `en`), catalog loading and coverage, the three catalogs this build ships (`en`, `pir`, and `zh-Hans` — the first real language, #558), and the extract/fill pipeline that keeps them current (#353, widened by its follow-up comment 10979). English is the source language: `gettext` for `en` is the identity, so a catalog cannot re-word the product. Every non-English word is ruled once in `docs/terminology.md`, which is parsed by `scripts/locale/terminology.py` in both directions — English → target when a catalog or a translated doc is written, target → English when a report written in Chinese has to be logged as English project text (#538) |
| Monitoring | `monitor/{analytics,ledger_reader,health,retention,slow_log,thrash}.py` + `notify/{manager,providers,channels,events,detector,restart}.py` | Dashboard/analytics queries, health checks, log retention, slow-response guard (#221), model-churn thrash report (#190), notification bus with Gotify provider and spike detection (#110/#111), the per-account channel provider that decides which events are about somebody (#683), and the restart rule that keeps a router deploy off the operator's phone (#703) |
| Auth | `auth/{deps,sessions,keys,csrf,tokens,serializers,flash}.py` | Session + bearer auth, client keys, CSRF, token hashing, flash messages |
| Cross-cutting | `logging_config.py`, `names.py`, `net.py`, `security.py`, `settings_runtime.py`, `capabilities.py`, `genparams.py`, `command.py`, `email_validation.py` | structlog, slug/name rules, IP/CIDR helpers, password hashing + Fernet encryption of upstream keys, runtime settings overrides, capability precedence (declared > observed door > engine floor, #64), generation-parameter plumbing, the generated agent `docker run` command, signup email deliverability checks |

## Conventions the codebase already enforces

Match these when adding code; several are backed by DB constraints or shared helpers.

- **Namespaced ids.** Virtual models and discovered models are namespaced (e.g. `server/model`)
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
- **The background writer.** The hot path never writes the DB synchronously. Completion calls
  `routing.log_writer.enqueue_log({...})`, and one background task performs every queued write — it
  bulk-inserts `RequestLog` rows and upserts the pin rows `routing/pins.py` coalesced
  (`pin_table.flush_pending()`, also called by `flush_logs`/`flush_pins` at shutdown) every couple of
  seconds. Keep it that way: a file-backed SQLite deployment has one write slot, so a second writer
  opened inside a request contends with that request's own open session and loses — the pin persist
  did, on 1.2 % of served requests (#396). If you add a request field, add it to the row dict *and*
  the model *and* a migration.
- **Two error envelopes — do not mix them.** The proxy (`/v1`) returns the OpenAI error envelope so
  SDKs parse it blindly. The admin API (`/admin/api/v1`) returns FastAPI's `{"detail": "..."}`.

## Testing

The suite lives in `tests/` and runs with `asyncio_mode = "auto"` (async test functions just work).

**Never ask whether to add tests — add them.** A change that needs a proof ships with its proof in the
same commit, and a fix that lands without one is incomplete rather than reviewable-with-a-note. Asking
"should I add a test?" — in a ticket comment or in a reply — is not a step here; the only question worth
asking about a test is one the repo has not yet answered about *behaviour* (a policy choice, not a check).
The other half of the same rule is where the test goes: a test whose cost is a real clock or more than
about a second joins the long set below, so the quick set stays usable and the long set still runs it.
Dropping a slow proof to speed up the inner loop is not what the split is for.

### Quick set and long set (#354)

The whole suite is one undifferentiated run of 2 256 tests and costs about **9.5 minutes**. Its time
is *not* concentrated in a handful of slow tests: a `--durations=0` run measured 560 s of test time,
of which the slowest 30 tests account for only 95 s, while the 293 calls above 0.5 s account for
320 s. Two kinds of cost make up that spread, and neither can be shortened without weakening what
the test actually verifies:

- **Real argon2 hashing.** `security.py` uses the OWASP parameters: 45 ms to hash a password, 89 ms
  to verify one. An admin-UI module that creates an account and signs in per test therefore pays
  ~0.6 s of pure hashing on top of the page render. Cheaper parameters would make the suite fast by
  testing a hash nobody deploys.
- **Real clocks.** The warm gate's probe interval, `queue_wait_timeout_s`, the failover backoff
  window, the SSE keep-alive, and the latency a stub engine is told to have. A test that asserts
  "the second request waits, then is admitted" cannot run in zero time, and cutting the interval it
  waits on is changing the premise, not the speed.

So there are two sets, selected by the `slow` marker registered in `pyproject.toml`
(`--strict-markers` is in `addopts`, so a misspelled marker fails instead of doing nothing):

| Command | Selection | What it is | Measured |
|---|---|---|---|
| `uv run pytest -q -m "not slow"` (`make test-quick`) | 1 648 tests | the inner loop while editing | **3:42** |
| `uv run pytest -q -m slow` (`make test-long`) | 608 tests in 32 files + 10 tests | the expensive half, run less often | **5:40** |
| `uv run pytest` (`make test`, inside `make check`) | 2 256 tests | **the gate** — the only thing that proves the long half | **9:29** |

The quick set is a convenience, not a gate: `-m "not slow"` says nothing about the routing timing,
credential, and streaming behaviour the long half pins, so the full suite still runs before a commit
and before a release. Targeted work ignores the split anyway — `uv run pytest tests/test_warm_guard.py -q`
runs that file whether or not it is marked. CI covers both halves since #599's ruling 27371 — the quick set
on every push and pull request, the long set nightly — so a change that skipped `make check` locally is still
read, though the long half of it may land a day after the merge rather than before it.

Tagging is by measurement rather than by feel. A file joins the long set when the **whole file**
measured >= 5 s (`pytestmark = pytest.mark.slow` at module level); a single test joins when it
measured >= 1 s inside a cheaper file. Each mark carries its measured seconds and the reason in a
comment. conftest watches for drift — any untagged test that crosses 1 s is listed at the end of a
run as a long-set candidate (suppressed when you pass `--durations`, which already lists them). When
the split starts to feel wrong, re-measure with `uv run pytest -q --durations=0` and re-tag from that
table; the numbers above are from the 2026-11-06 run recorded on #354.

- **`conftest.py` sets the environment before the app is imported**: an isolated temp data dir
  (`/tmp/opencode/buncha_ai_tests/<checkout-slug>-<8-hex>`, one per checkout — override with
  `BUNCHA_AI_TEST_DATA_DIR`), a deterministic bootstrap admin (`admin` / `admin-pass-123`),
  a fixed secret key, disabled email deliverability, a short keep-alive, and `env_file` disabled so a
  developer's real `.env` cannot leak in. It also tombstones leftover active servers after each test
  so reused fixed names never collide. Tests read the bootstrap creds from
  `os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_*"]`.
- **One pytest session per data directory (#148).** conftest takes an exclusive `flock` on
  `.pytest.lock` inside that data dir and holds it for the process lifetime; a second concurrent run
  **on the same directory** exits immediately with `another pytest session is using …`. The directory
  is keyed on the checkout's path, so two agents working in two worktrees run at the same time and
  only queue against each other when they are in the same checkout. Do **not** wrap `pytest` in an
  outer `flock` on the same file — the lock is already held, so the wrapper conflicts with itself.
- **A fresh world per test module (#148).** Before each module the schema is dropped and recreated
  and every in-memory structure keyed by server id is cleared — scheduler, metrics, last-used,
  conversation, residency, pins, warmth (including its event-loop-bound locks), health failure state —
  then the bootstrap admin is re-seeded through the app's own `bootstrap_admin()`, and the log
  writer's buffer is reset first so an unflushed row from the previous module cannot land in this
  module's counts. The live `Settings` object is reset with them (#1019): a runtime setting is applied
  by `setattr` on the one `lru_cache`d instance, so a test that saves `server_name=Galloping` through
  `POST /settings` and never restores it would leave that name in charge for whichever module runs
  next — the repro was #546's page guard reporting an undeclared English word in the landing page's
  `h1`, on a template nobody had changed. Rebuilding the database alone was not enough because the
  stored row went and the applied value stayed.
  A module therefore behaves exactly as it would when run alone: that is why a test
  that passes alone must also pass in the full run, and why an order-dependent failure is a bug in
  the test rather than an artefact of the suite.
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
  `lstrip_blocks`, so a template's block-tag lines never reach the HTML. `tests/test_page_payload.py`
  measures the four heaviest admin pages against budgets declared in that file; those numbers are review
  tripwires, not caps — when intended content pushes a page past its budget, raise the constant rather
  than shortening tooltips or cutting explanations to make it pass.
- **Query-layer tests** seed rows directly through the session factory and call the `monitor.analytics`
  functions (see `tests/test_analytics_usage.py`, `tests/test_cached_tokens.py`).
- **Proxy / streaming tests** run the router and a mock engine in one loop with uvicorn
  (`tests/test_proxy.py`, `tests/test_streaming.py`), and advertise port-unique model ids so servers never
  collide. Start those servers with `tests/live_uvicorn.py` — `live = await live_uvicorn.start(app)`, then
  connect to `live.port`, then `await live_uvicorn.stop(live)`; a test that never reads the number unpacks
  `server, task, _ = await live_uvicorn.start(app)`. **Do not pick a port yourself**: binding `0`,
  reading the number, closing the socket and handing that number to uvicorn leaves a window in which another
  process takes it, and the failure is not "address in use" — uvicorn raises `SystemExit` inside its task,
  which cancels the loop's other awaits, so the test dies as `CancelledError` around a cause nobody sees
  (#935, #226 comment 5773). Because the number only exists after startup, **start the engine before writing
  the `engine_url` row that points at it**, not after. A test that drives the router synchronously and
  needs its engine on a real HTTP loop of its own uses `live = live_uvicorn.start_blocking(app)` and
  `live_uvicorn.stop_blocking(live)` — the same guarantee, with `.task` the thread (#939). A test that wants
  the absence of an engine — a row pointing at a port that refuses, so the router sees a transport failure —
  holds one with `sock = live_uvicorn.hold_unused_port()` and closes it in the same `finally`; a released
  number is not that, because anything on the box can answer there. The rule covers harness modules as well
  as test modules (`tests/sim_fleet.py` was #939's last offender), and `tests/test_live_server_ports.py`
  checks the sequence rather than a helper's name: a socket bound to `0` and then closed, in a module that
  builds a uvicorn server.
  `tests/test_live_server_ports.py` is the fence: nothing pre-picks on `dev`, and a module that starts
  again fails with its own name. Where a harness module owns the picking for others, its borrowers are
  guarded with it — #939's first conversion of `test_engine_adapters.py` broke nine tests in
  `test_audio_engines.py`, which had been calling the host's helpers from outside.
- **Seeding helpers** create users/keys/servers directly via `get_session_factory()` when a test
  does not need the HTTP surface.

Run the full suite before committing; it is the contract for behaviour, copy, and alt-text.

### Load-testing against a live router (`scripts/loadtest`)

Where the pytest suite pins *behaviour*, `scripts/loadtest` puts *load* on a live router: probe /
stress / soak / batchsoak / features / reasoning / realtime against `/v1`, with reports that name
the feature each run exercised, per-transport splits (#126), an opt-in read-only admin-analytics
attribution sample, and a selectable offered-load *shape* — per-worker stickiness (gate churn) vs one
resident model per shared phase, which is the only shape a single-model fleet can reach 10 req/min on
(#363). It is how queue-stress findings like #104 are reproduced and how routing changes
get verified against a real fleet. Load profiles, the full flag reference, metric interpretation,
requestlog reconciliation, and a worked queue-stress example live in
[`scripts/loadtest/README.md`](../scripts/loadtest/README.md); AGENTS.md links it too.

### Rewriting interface prose and docs copy (`scripts/docwriter`)

The wording half of the work has its own tool (#109): it takes a block of writing — a UI string, a
markdown paragraph, a section, a whole article, or any text you type or pipe in — sends it to a Gemma with
a note about what the text is for, runs deterministic checks on the answer, and replaces the original only
when you pass `--apply`. Choose the block yourself, the way you would hand a paragraph to a sub-agent;
`list` is a starting point, not a limit. There is no built-in endpoint: pass `--base-url` or set
`DOCWRITER_BASE_URL` / `BUNCHA_AI_BASE_URL`, and the default model is `auto` — the preferred
`gemma-4-26B-A4B-it-MLX-8bit`, then `gemma-4-31B-it-MLX-8bit`, then any chat-capable Gemma that endpoint
serves (never an embedding model, which the name alone cannot tell apart) — so the copy pass does not
depend on the instance this checkout builds.
`DOCWRITER_BASE_URL` / `DOCWRITER_API_KEY` / `DOCWRITER_MODEL` / `DOCWRITER_KEY_FILE` move it; the key
itself lives in `secure_content/`, which git ignores.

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

Two read commands, and two write commands that never touch a model's output. `list` prints the candidates it
can extract from templates and markdown; `scan` (#458) reports the whole corpus — those, plus the 278
operator-facing strings written as literals in `settings_catalog.py` — with each string's review state from
the `copy ok` / `copy keep` marker beside it (#457), whether anything explains it (#460), and the test files
quoting it verbatim, because a page test asserts on exact phrases and a nicer sentence can otherwise apply
cleanly and break the suite. `scan` makes no model call, so it needs no key and runs anywhere the tests do.
`note` (#460) writes or removes the `copy note: …` comment that says what one string is *for*; `rewrite`
then sends that comment to the model as context by itself, and says in its report that it did.

A write is a claim, and the claim is the reason the tool can be run twice on the same page. `--apply` on one
string writes `copy ok <fingerprint> #<ticket>` directly above it, in that file's own comment syntax, which is
why `--ticket` is required for a single-string selection: the marker is part of the diff you read before you
apply it. `scan` then reports `todo` / `ok` / `keep` / `drift` / `markup`, and a string whose text still
matches its marker is refused by `rewrite` unless you pass `--force` — reviewed prose is not put in front of a
model again. `--keep` records the verdict that would otherwise leave no trace (read, checked, left exactly as
it stands) without changing a character or calling a model. A hand edit since the review changes the
fingerprint, so the string reopens as `drift` and the next write replaces the stale claim instead of stacking
a second one beside it; so does rewriting the note beside it, because the fingerprint covers the explanation
the reviewer actually read (#460). Lines another file generates are refused outright: `docs/settings.md`'s
tables come from `settings_catalog.py`, and editing the generated half of them is a divergence the generator's
own test catches.

The checks are what make a template safe to hand to a model: a `{{ … }}` or `<code>` span must come
back exactly once, ticket numbers / route paths / `BUNCHA_AI_*` names / plain numbers must survive, a
`title="…"` rewrite may not add markup the original did not have, and CJK is refused because translations
are produced *from* the English source, never in place of it. A document adds layout: every fenced example
comes back byte-for-byte in the same place and the heading spine keeps its count and levels, so a rewrite
cannot drop a section or invent a code block. Text with no markup contract runs under `--guard plain`
(quotes, braces and backticks are allowed, but names, numbers and length are still checked) — and
`--guard ui` forces the template rules on text auto cannot tell the difference about. `--context` is
required — it is the only thing that separates "make this clearer" from a rewrite that invents behaviour —
unless something is already filed beside the string, in which case `note` wrote it once and every later
rewrite is briefed by it (#460). `--context-file` is where the verified code facts go. `--candidate` runs
the same
checks on text you wrote yourself, which is the honest path when a node carries too many placeholders for a
model to hold (a 198-word legend with 14 spans) or when the change is to a word the model is told to keep.
`--raw` prints only the rewrite on stdout, for copy that is not going anywhere (a changelog line, a ticket
comment): the checks are unchanged, the report goes to stderr, and it refuses `--apply` because a write is
gated on reading the diff.

Step 3 is still your judgment: read the printed diff against the code the text describes before
`--apply`, and put the before/after wording in the ticket comment. Page tests quote exact phrases from
templates, so run the UI tests after applying (`tests/test_server_detail_visibility.py`,
`tests/test_speed_surfaces.py`, …). Details in
[`scripts/docwriter/README.md`](../scripts/docwriter/README.md).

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
7. **Docs** — the same commit updates the documentation the change moved: a new route appears in
   `docs/admin-api.md` or `docs/api.md`, a new setting joins the catalogue (and therefore
   `docs/settings.md`), a new MCP tool joins `docs/mcp.md`, and a change to how a request is
   eligible, ordered, admitted, warmed or abandoned rewrites [`docs/routing.md`](routing.md) (the
   routing current state) and appends a dated log entry to #309, the decision history. A change that
   *implements or contradicts a ruled queueing behaviour* also moves its entry — status, `Today`, and
   what proves it — in [`docs/routing-spec.md`](docs/routing-spec.md), and, if the ruling itself changed,
   the wording in [`docs/routing-principles.md`](docs/routing-principles.md). Both entries carry the same
   `SPEC-*` id as `tests/test_design_*.py`, `scripts/queue_guard.py` (run it as
   `python -m scripts.queue_guard` — the file form dies on import shadowing, #527) and the policy bullet in
   `docs/routing.md` §11. See the next subsection — the guards notice it when you forget.

For a UI-only feature, the loop is usually: template (`templates/*.html`) → `static/style.css` or a
`static/*.js` enhancement → a `TestClient` test asserting the rendered markup. Keep the no-JS path
working and the submitted field contract unchanged.

### Documentation currency (per change, and at milestone close)

The maintainer's rule on #109, 2026-10-31: *"this should be an ongoing thing. Somewhat regular
documentation currency reviews, especially before releases."* #291 turned the derivable half of that
into a guard, so "the docs drifted again" is something the suite says rather than something a reader
notices.

**What the suite checks** (`tests/test_docs_currency.py`, all reading the live app instead of a
hand-written list):

| Claim | Truth it is read from | Fails when |
|---|---|---|
| Every `/admin/api/v1/...` operation is named in `docs/admin-api.md`, and the guide names no operation the app does not offer | `app.openapi()` | a route ships undocumented, or the guide documents a route that has gone (#280 found `GET /admin/api/v1/live`, which answered 404) |
| Every `/v1` endpoint the app serves is named in `docs/api.md`, and the guide's "Not implemented" table stays true | `app.openapi()`, plus the WebSocket routes | a new proxy endpoint is missing from the surface table, or a served path is listed as unsupported |
| Every runtime setting is renderable by the Settings page, and every boot-only one is named in `docs/deployment.md` or declared startup state | `settings_runtime.RUNTIME_SETTINGS`, `config.Settings`, `settings_catalog` | a field is added with no label, or a boot-only secret is settable but named nowhere an operator looks |
| The variables `docs/deployment.md`'s tables and `.env.example` name both exist | `config.Settings` + deployment.md's "Names that look like settings but are not" | a guide or the starter file grows a variable nothing reads — `.env` ignores unknown names, so a typo runs on the default forever |
| Every registered MCP tool is in `docs/mcp.md`'s tools table, and the table names no tool that is not registered | `build_server(...).list_tools()` | a tool ships with no entry, or the guide promises a tool nobody registered |
| The packaged entry points and the `buncha-ai` subcommands are what the docs name | each package's `[project.scripts]`, `buncha_ai.cli` | the docs name a command that does not exist (#287's subcommand question is why this is guarded before it matters) |
| The version is one number everywhere it is stated | `packages/*/pyproject.toml`, `buncha_ai.__version__`, the published OpenAPI | a release bumps some of them and leaves the docs and `/openapi.json` on the old one |

Two things the guard deliberately does **not** do, because both were measured to be wrong:

* **It does not grep templates for setting keys.** 74 of the runtime keys appear nowhere in
  `templates/*.html` — the Settings page renders its cards from `settings_catalog.py` — so a
  template-based check would be red about the page being undocumented while the page is fine.
* **It does not match a path's parameter name.** `docs/api.md` writes `GET /v1/responses/{id}` where
  the schema says `{response_id}`, and `GET /v1/models/{model}` where it says `{model_id}`; matching
  literal schema strings reports three documented endpoints as undocumented. Matching is on the path
  shape with every `{…}` collapsed.

The same file proves the guards are not vacuous: it re-runs each matcher against a doctored copy of the
guide (an operation deleted, a route invented) and asserts the matcher *reports* it. A guard written to
pass on today's docs proves nothing until it is shown to fail on a stale one.

**The practice, per change** — after the tests pass:

1. Run the guards (`uv run pytest tests/test_docs_currency.py tests/test_settings_reference.py
   tests/test_settings_catalog.py tests/test_routing_spec_currency.py -q`, or the whole suite, which
   includes them). `test_routing_spec_currency.py` does not read the running app: it checks that
   the rules file, the status file, the design corpus, `scripts/queue_guard.py` and `docs/routing.md` §11
   still agree on which `SPEC-*` ids exist, that every status entry names a proof or says what is missing,
   and that every principle is short enough to quote and names the case it settles.
2. Run `scripts/docwriter` on the interface prose the change touched (§ *Rewriting interface prose and
   docs copy*) rather than retyping it: it refuses a rewrite that renames or invents an identifier.
   The documents it works on are `docs/api.md`, `docs/admin-api.md`, `docs/deployment.md`,
   `docs/settings.md`, `docs/mcp.md`, `docs/routing.md` and the UI templates.
3. Read the prose those files describe and fix only what the change made false. Prose is not derivable,
   so this half stays a human read — the guards exist to stop the derivable half from drifting silently.
4. **If routing behaviour moved** — eligibility, ordering, admission, queueing, the warm handoff,
   disconnect handling, or any rule in § *Routing, queueing and prioritisation* — rewrite
   `docs/routing.md` in this same commit and append one dated log entry to #309, the decision history.
   The file is the current state and the ticket is the history; a commit that moves behaviour and
   updates neither leaves the routing document describing a router that no longer exists.

**The practice, at milestone close** — the same three steps over the milestone's diff instead of one
ticket's, which is what #109 does when it lands a pass. #108's census is the record of what the docs
cover today; #291 is what keeps that census from quietly going stale. The release procedure below runs
this pass as one of its steps.

### Translating UI copy (#353): extract → merge → author → coverage

AGENTS.md's language rule says English is the source of truth and every other language is *translated
off it*, never a parallel copy. #353 makes that mechanical: the message ids a page asks for are
extracted from the templates, each language is a gettext catalog of those ids, and coverage is a
measured number rather than a claim.

| Piece | What it is |
|---|---|
| `packages/router/src/buncha_ai/i18n.py` | The runtime half: the locale chain, catalog loading, `gettext`/`ngettext`, coverage |
| `packages/router/src/buncha_ai/locale/` | One `messages.po` per language — committed, because a catalog is authored work. The `messages.pot` `sync` writes alongside them is a local build artifact: `*.pot` is ignored and it has never been tracked, and the English catalog is the committed corpus a reviewer diffs, holding every message id as both msgid and msgstr (#392) |
| `babel.cfg` (repo root) | What extraction reads: the wrapped templates only |
| `scripts/locale/extract.py` | The corpus walk: what the templates actually ask for |
| `scripts/locale/sync.py` | Merge and report: extracts, merges new ids into every locale, prints coverage. Writes no translations, writes the header's `POT-Creation-Date` as a constant rather than a clock so two branches cannot conflict on it (#789), and **refuses to write at all** when the merge would replace a non-empty `msgstr` with a shorter or empty one — naming the entries, and reporting `N entries lost translation` even once a person has confirmed the re-authoring with `--allow-loss` (#647) |
| `scripts/locale/briefs.py` | One `Brief` per machine-authored locale — its voice, register, the terms that are not prose, its examples, its catalog header. **The only place a locale's style is written down** |
| `scripts/locale/author.py` | The catalog author: a Gemma translates the corpus into the brief's language and code checks every answer before it is written (#498). Every entry it writes carries `# authored-by: scripts/locale/author.py`, the marker #565's provenance rules read to tell the tool's own entries from a person's — and the same marker the loss guard reads: an answer that would shorten an entry the tool did not author is refused, `--allow-loss` overriding that per run (#647). `--verify-model` hands every answer the checks accepted to
a second, different model before it counts as accepted (#647). It writes the same header date `sync`
writes, because `sync` then `author` is the documented order and the last writer is what lands (#794) |
| `scripts/locale/page_gaps.py` | The guard that reads the **served page** instead of the catalog: every Latin word on a rendered page, tagged with the *Kept shapes* rule that permits it, and the page's declared gaps checked against it (#546) |
| `packages/router/src/buncha_ai/locale_gaps.py` | The declaration table on the product side: which regions of which page still print English, how many words each may, and why — the same table `base.html` renders the reader's notice from (#546) |
| `templates/base.html` + `admin/web.py:switch_locale` | Where the language switch lives: the top bar, on every page including the ones a stranger sees. It writes this browser's `lr_locale` cookie and, for a signed-in visitor, `User.locale` too; the Profile page's form writes the same pair (#353's follow-up, comment 10979) |

Two commands, in this order:

```bash
uv run python -m scripts.locale.sync            # extract, merge new ids, report coverage
uv run python -m scripts.locale.author --locale pir   # translate what is blank, checking every answer
```

`sync` never calls a model and never rewrites a finished entry, so it runs anywhere and a run of it is
a reviewable diff of *structure*. `--check` reports coverage and catalog drift without writing.
`tests/test_ui_locale.py` holds both directions of agreement between the catalogs and the corpus, so a
template string nobody was told about is a failing test rather than an untranslated hole.

**A merge that would take translation away writes nothing (#647).** A run whose merge replaced a
non-empty `msgstr` with a shorter or empty one used to finish with a percentage line and no more: two
shipped sentences came back from it with clauses missing in both `pir` and `zh-Hans`. The guard is
`translation_loss`, beside `silently_english` in `scripts/locale/sync.py`, and the run refuses rather
than warns — the confirmation it wants is per entry ("this sentence was meant to be shorter", "that one
was four clauses of explanation somebody had already paid for"), so it names them and stops. Say
`--allow-loss` once that judgement has been made, and the run writes **and still prints**
`N entries lost translation`: the line the refusal replaced is the line the confirmed run owes you. A
newly `fuzzy` entry is reported the same way and never refused — that flag is Babel correctly saying the
English moved, and the page falls back to English until someone confirms the form.

**The author reads the same rule, and what differs is what it does about it.** Re-wording is the
author's job, so it refuses one entry rather than a whole run: `sync.shortened` is imported, not
re-derived — the ruling's point is that the two tools must not answer "is this run taking translation
away?" in two directions — and an answer that would shorten an entry carrying
`# authored-by: scripts/locale/author.py` stands, because that sentence is the tool's to re-write. An
answer that would shorten one without the marker is refused like any other failed answer, the entry
keeps its text, and `--allow-loss` is the person's yes for the run. Both cases reach the summary's
`N entries lost translation`, which is the line the ruling asks for even once the re-authoring was
confirmed.

**The second model, when there is one (#647).** `--verify-model` names a model that did **not** write the
translation, and every answer the checks accepted is put in front of it before it counts as accepted: one
numbered verdict per pair, and a verdict that is not a plain yes is a complaint sent back into the same
retry, so the author answers the objection at a hotter temperature rather than being overruled after its
attempts are spent. What the reviewer is asked is whether a user may read this answer instead of the
English — a clause dropped, a claim added, a line that answers a different question, English left standing
— and explicitly not whether it would have phrased it another way, because a reviewer told to prefer is a
run that refuses its own catalog to the last attempt. Its refusal is a *check's* refusal, so the entry
lands `fuzzy` and #565's provenance rule decides whether the next run re-authors it: two judges, one rule
about what "settled" means. It is opt-in because it is a second cost on a second model, and it refuses to
run when the two names resolve to the same model — one model checking its own output is not an argument.
`--verify-base-url` points it somewhere else, `LOCALE_AUTHOR_VERIFY_MODEL` and
`LOCALE_AUTHOR_VERIFY_API_KEY` are the environment's versions, and `--report` plus the summary line say
what the reviewer read, overruled, and cost.

**Adding a language is three edits, and no render change:** one entry in `i18n.SUPPORTED_LOCALES`, a
`locale/<lang>/messages.po` (the sync creates the directory untranslated, so it starts at 0 % and rises
as its translator works), and — if it is to be filled by a model rather than by a person — a `Brief` in
`scripts/locale/briefs.py`. A locale with no brief is a person's catalog: `sync` merges new ids into it,
leaves them blank, and names the command that would fill them. That is how `zh-Hans` arrived (#558): the
pipeline still knows nothing about Chinese, and the only language-shaped thing in `i18n.py` is the pair of
default-subtag tables that say which script a bare tag means (`zh` and `zh-CN` are Simplified here,
`zh-TW`/`zh-HK` are Traditional and have no catalog, so that reader gets English rather than a script they
did not ask for). A listed locale is not a finished locale: coverage is the number that says how far it got.

Two things that locale decides for itself, neither of which needs a render change (#539):

* **How many plural forms it has.** The catalog's own `Plural-Forms` header is the answer, read via
  `Catalog.num_plurals`, and one form or two are what the render honours: `ngettext` picks a form by
  counting the forms the entry carries, so a language with a single form — Chinese, Japanese — answers
  every count with its one string, and the author asks one line per plural site instead of two. Three and
  six forms (Russian, Arabic) are still refused at merge time, as #353 scoped them.
* **The spelling Babel receives.** The product exposes BCP 47 (`zh-Hans`: what `Accept-Language` sends,
  what `?lang=` carries, what `<html lang>` states). Babel's `Locale.parse` wants `zh_Hans` and raises
  `ValueError` on a script subtag after a hyphen — which is *not* the `UnknownLocaleError` its catalog
  setter catches, so `pir` has always worked and a script-subtag tag would not. `i18n.babel_tag` is the
  single crossing, applied only where a locale is handed to Babel; the catalog directory keeps the tag a
  reader sees. `normalize_locale` keeps the script subtag on the way in, because dropping it is what made a
  `zh-Hans` catalog unreachable: a Chinese reader's `zh-Hans-CN` used to arrive asking for `zh`, which no
  `SUPPORTED_LOCALES` entry could name (#540, shipped by #558).

Eight rules that are the design, not details:

* **English is the identity, not a catalog read.** `i18n.gettext` returns the message id for `en`, so
  `locale/en/messages.po` is the record of the corpus at 100 % and cannot change what an English page
  says — a hand-edit of a generated file is not a way to re-word the product. Wrapping a template in
  `{% trans %}` must leave English byte-for-byte as it was, which is why the copy change that does
  *not* belong here is a ticket of its own.
* **A missing entry falls back to the English id, never to a blank label**, so a partly translated
  language ships as a working page plus a coverage number. `fuzzy` entries are not rendered: that flag
  means a person has to confirm the guess.
* **A present entry must never equal the English.** `sync` refuses to write a machine-authored catalog
  holding one (`silently_english` is the list), because a complete catalog that renders English is the
  exact thing a pseudo-locale exists to make impossible — and it is not a hypothetical: #388 found 51 of
  the 91 entries doing it, including every tile on the maintainer's dashboard, because the guard used to
  allow identical copy on a named list of ids. Nothing is exempt now. What #498 changed is the rule
  *around* it: the older generator also required the English word to survive byte-for-byte inside a
  decoration (`Ye Olde Servers`), and reviewing the first model output the maintainer relaxed that —
  *"No vessels in the fleet is fine. Yer Keys would be fine"*. So renaming what a label names, and any
  flavour, are free; **what must not happen is copy that says nothing**, and a label that grew into a
  paragraph. That is the maintainer's policy, stated as the acceptance test for the whole locale: *"to
  be ovious that it is working as expected while being usable for me where i don't speak another
  language"*. `tests/test_ui_locale.py` asserts both against the committed file — and it names *message
  ids*, never translations, so re-running the author cannot break a guard that had quietly become a
  quotation of last week's flavour (#391's `_branding_card` lesson, applied here). Its mechanical half is
  a single guard that runs the author's own `check_pair` over every entry of the shipped file, so a rule
  added to the author judges the catalog in the same commit it lands in. That file used to hold four
  guards, each carrying its own copy of one rule, and the copy for keep-terms looked only one way — which
  is how twelve entries sat in a catalog reporting 100 % while claiming a rate where the English counted.
* **A backquoted span is a byte no locale may change, so it is only for literals.** Refusal codes,
  environment variables, door paths and `server_id:reason` pairs stay backquoted and stay Latin in every
  language. A word the page prints as a chip or a header is *not* a literal — it has a message id, and the
  locale answers it — so prose pointing at such a word names it in typographic quotes (`&#8220;…&#8221;`),
  which a translator renders into the chip's own word. Quoting a chip in backquotes makes the chip
  untranslatable and leaves the page explaining a word it no longer prints; #537 removed those quotations,
  and `tests/test_terminology.py` refuses any new one, allowing only the two tooltips that must spell an
  admission reason code exactly as the ledger row does.
* **An answer in another script must say the line, not carry it.** `Error rate 错误率` is the English
  sentence with one Chinese word bolted on, and it looks translated to a rule that walks ASCII words —
  which is both flourish rules, so the entry passed and the page rendered English. `#533`'s decision 2
  refuses it in `check_pair`, on the **answer's own script** rather than on a locale flag: a Latin answer
  cannot trigger it, so Pirate's front-inserted flavour (#498's ruling, 85 shipped entries) stands.
  Protected spans and the declared keep-terms are lifted from both sides before the comparison, so
  `OpenAI /v1` and `平均 TTFT (ms)` are accepted; the refusal names the words still standing in English,
  because the alternative fix is declaring a term rather than drawing the answer again. What this makes
  load-bearing: any Latin word a non-Latin answer keeps must be **declared** — on the brief's `keep_terms`
  or on the guide's *Kept Latin* list — or it counts as the English surviving. #533's decision 6 rules that
  list against the whole corpus before a language pass, not as refusals arrive during one.
* **A ruling the judge does not read is not a ruling** (#538). `docs/terminology.md` was already in the ask
  through `glossary_block`, which is how a model learns the product's words; a prompt that *shows* a ruling
  while `check_pair` ignores it is exactly the drift that file exists to prevent. So three of its columns
  bind in the judge. A *Ruled entries* row is the **required** wording for that id — a synonym is refused
  with the ruled wording named, because two names on one thing is a defect the catalog cannot see. A *Never
  in the catalog* word is refused wherever the answer writes it. A row's *Never write* word is refused on a
  line that says the English word it is wrong for, unless that same line says another word whose ruling *is*
  that word: 请求 is the ruling for `request` and the wrong answer for `call`, and a sentence naming both may
  use it. Chinese has no word boundaries, so both matches compare character offsets — 目录 is banned, and a
  ruled answer that merely contains those two characters is not a translator who wrote it. The keep list is
  read **per id**: *Kept Latin* is the locale-wide half and the *Overrides* column subtracts from it, because
  `token` names a metered figure in `Total tokens` and a credential in `Your tokens`, and one list can only
  rule one of them. `tests/test_terminology.py` now runs every answer the guide rules through the judge that
  answer will be sent to — which is how it found that the guide's own credential copy was being refused by
  the keep rule the guide feeds the author.
* **A page may show English only where it has declared a gap** (#546). Coverage over the ids extraction
  found is not the state of a translated build: #543 measured the copy that never became an id — 115 setting
  labels and 9,285 words of help prose in `settings_catalog.py`, 91 flash strings in route handlers, 38 bare
  `title="…"` tooltips. So `scripts/locale/page_gaps.py` reads every page a request can answer — the signed-out
  landing, login and signup pages, an index, and a detail page addressed by a row's id — under a locale that
  answers in another script, and refuses the English no declaration permits;
  `test_the_pages_the_router_renders_are_the_pages_the_guard_judges` reads the page list out of the route source,
  so a new template cannot join the build unjudged. A gap is declared in
  `buncha_ai.locale_gaps.PAGE_GAPS` — the regions, a word **ceiling**, and a reason naming the ticket that
  ruled it — and the same table is what `base.html` renders the reader's notice from (`p.locale-gap-notice`),
  because a gap the reader cannot see is a page claiming it is translated, which is the claim #388 was filed
  against. Reading the page rather than the catalog is what makes the half-translated line visible:
  `signup.html`'s deletion warning is a wrapped message id the catalog *does* answer, with
  `admin/web.py`'s `erase_consequence` interpolated into it, so coverage reports it translated while the reader
  sees English. The guard refuses more English than was declared (new unwrapped copy is caught even inside a region
  someone has already given up on), refuses a declaration whose English is gone, and knows no exemptions of its
  own: what may stay Latin is the guide's *Kept shapes*, implemented in the guard and checked against the guide
  by `tests/test_terminology.py`, so an exemption cannot be invented in code.
* **The chain is `?lang=` → `User.locale` → `lr_locale` cookie → `Accept-Language` → `ui_locale` →
  `en`, and it never refuses.** An unknown language is an English page, not a 400, because a browser
  extension appending `?lang=fr` must not break the admin UI. The two middle rungs came from #353's
  follow-up (comment 10979), which asked for a per-session switch and *"try and autodetect the best
  language, defaulting to english, when one is not manually selected"*. #353's original refusal of a
  cookie was about the **account's** preference — two machines would read two languages, and clearing
  the cookie would undo a choice — and this cookie does not touch that: it covers the visitor who has
  no account to hold a choice on, and both write paths (the top-bar control and the Profile page) move
  the cookie and, when there is an account to hold it, `User.locale`, together so the two cannot
  disagree. Detection only ever names a locale
  this build ships a catalog for, so a browser full of untranslated languages changes nothing, and it
  sits below every explicit choice and above `ui_locale`: a pick must not be undone by a header, and
  the default is the thing autodetect replaces for people who never picked.

#### The catalog author (#498)

Pirate used to be written by `scripts/locale/gen_pirate.py`: 1,014 lines of word-substitution rules
(`you`→`ye`, `cost`→`plunder`) plus ~430 message ids hand-named into six decoration groups so a
substitution could not rename a column header. It was a glosser rather than a translator — every rule
was English→Pirate, so no real language could reuse any of it, and every wrapped page added bookkeeping.
#498 replaced it with a model, on the maintainer's condition that *"all future translations will also
use an LLM workflow, so this will also test the same workflow"*. So the author is locale-agnostic and a
locale's voice is data: `Brief` in `briefs.py`.

```bash
uv run python -m scripts.locale.author --locale pir            # fill what is blank
uv run python -m scripts.locale.author --locale pir --reauthor # re-author what the tool authored
uv run python -m scripts.locale.author --only "Tok/s"          # re-run one refusal
uv run python -m scripts.locale.author --only "Tok/s" --only "Latest 100 requests."   # several
```

The model is the docwriter's: `scripts/docwriter/gemma.py`, the same endpoint, the same
`LOCALE_AUTHOR_*`/`DOCWRITER_*` key resolution, the same `--model auto` list-matching. A run reads like
this:

1. **Corpus** from `extract.py`, exactly as `sync` sees it, merged with the locale's existing catalog.
   What the run asks for is chosen by provenance (#565): the blank entries, and the entries the tool
   marked `# authored-by: scripts/locale/author.py` that today's checks refuse — "settled" means
   *translated and passing*, so an answer a new rule refuses is asked again instead of surviving the
   next two runs. A person's settled entry is never asked for, and before the ask the scan flags the
   person's settled entries whose stored answer today's checks now refuse, so a rule change surfaces
   them instead of letting them read as settled work. An id the guide's *Ruled entries* table already
   answers word for word is written from the table here,
   before any ask: `check_pair` refuses every other wording for that id anyway, and asking is how
   `ready` → 就绪 came back blank on four runs running while the row that settles it sat in the guide
   (#558). The ruling still goes through the step-4 checks before it is written, and a ruling they refuse
   falls back to asking — so a contradiction inside the table surfaces as a refusal somebody has to read,
   rather than as a catalog quietly carrying a row no answer could pass.
2. **Spans lifted** — every `%(name)s`, numeric format spec, HTML entity and tag, and each whole
   `<code>` element, replaced by `[[Pn]]` before the model sees the line (`scripts/docwriter/spans.py`'s
   discipline). `<em>` and `<strong>` keep only their tags, because the words between them *are* the copy.
3. **Batched ask** — 16 entries per call (a 2,200-character budget gives the corpus's 1,381-character
   tooltip a call of its own), at `temperature 0.85`; the brief's voice is the system prompt and the
   protected spans are spelled out in a legend, so a marker is not a mystery glyph.
4. **Deterministic check** of each answer, without a model: the span contract is per kind (#560's
   ruling, comment 23240 — a deliberate, recorded reversal of the one-sentence contract). Tags,
   entities and `<code>` elements come back byte-identical and in the English order, because they
   carry meaning by where they sit — a `<code>fastest</code>` under the column that means *cheapest*
   is a page that lies. Named placeholders (`%(name)s`) come back with every name the line had and
   no name it did not, free to move: the name travels with its value, so its position cannot hold
   the wrong thing, and the first real language says the window before the count. No span invented
   and none whose *contents* moved, and no span quoted twice — the corpus
   quotes a name with `&#8220;…&#8221;` entities whose *contents* are prose, so an answer may restate them,
   but wrapping the span in 「」 as well prints 「“无此路由”」, and 19 of #558's accepted entries did that in
   one nesting order or the other (`&#8220;「窗口」&#8221;`). A bracket around a name the English does not
   quote — 「错误 / 不支持」这一列 — is one pair of quotes, so the rule matches a bracket *touching* a
   quotation mark rather than bracket use, every figure kept, nothing identical to
   the English and nothing that carries the English sentence *as well as* the translation (the shape a
   model hedges with on a long tooltip — two wordings on two lines, which the answer parser joins into
   one entry), nothing that is the English with a flavour word bolted on (`Error rate, matey` — see the
   flourish rule below), a length bound that depends on whether the id reads as a label or a sentence, and
   the entry's keep terms neither lost nor introduced. A figure is a run of digits, not a numeric word:
   `24h` and `24 小时` are the same measurement, and a rule that saw a number appear where the English had
   none refused the guide's own ruling (#538). The two directions of that rule are **not symmetric**, and
   merging them is the mistake that then refused `one waiter … and at twenty` for adding 1 and 20 (#564):
   a figure the English wrote in digits may not be lost, while the digits an answer may add are the ones the
   English stated — in digits *or in words*, because 127 of the 1,145 ids spell a count out (`one hour`,
   `per thousand characters`) and every target language writes it as 1 小时 — or the ones a *Ruled entries*
   row states for that id (#567: `Last hour` is ruled `最近 1 小时`, and the digit is the table's,
   read as data the way the keep list is). The word reading is not used on
   the lost side: 三十五 is that language's own numeral, and demanding digits there would be the check
   choosing a register instead of protecting a measurement. 3 for `a few requests` is still an invention, and
   so is 24 on an `Errors` header. The keep terms are the brief's `keep_terms` plus the guide's
   *Kept Latin* list for the locale, minus what this id's *Ruled entries* row overrides — `token` names a
   figure in one id and a credential in another, and only a per-id list can hold both. Keeping is what a
   column says it holds: a `Tok/s` where the English said "tokens" prints a rate under a count.
   `Brief.abbreviations` is the one exception, because the difference is real and only a person can state
   it — `tokens per second` may become `Tok/s`, `Tokens` may not, so each keep term that is short for
   something carries that phrase.
   The ask and the check state the **same** contract, and since #560's ruling (comment 23240) that
   contract has two kinds: tags, entities and `<code>` elements come back in the order the English
   has them, because they carry meaning by where they sit, while named placeholders come back with
   every name the line had — free to move, because the name travels with its value and its position
   cannot hold the wrong thing. They used to state opposite ones — the system prompt invited the model
   to put each marker "wherever it reads best" while `check_pair` refused any move — and the first
   `zh-Hans` run (#558) lost 16 entries to that contradiction, because Chinese naturally fronts the
   window in `在最近 %(hours)s h 内先要有 %(need)s 个…`. #558 fixed the ask to match the check; #560
   then ruled the check itself on the same contradiction: 44 corpus ids carry more than one named
   placeholder, and keeping them English to defend an invariant that does not exist for named spans
   is the shortcut the ruling refuses. `test_the_ask_states_the_marker_order_the_check_enforces`
   pins both halves — the prompt grants what the judge accepts and refuses what it refuses.
5. **Retry with the reason** up to three rounds, re-asking only the lines that failed. A plural entry's
   two forms are checked *together* too, because that is the only way to see the two failures the per-
   line checks cannot: both forms answering one sentence, and one sentence wearing two flourishes
   (`… models …, yarrr` / `… models …, arrr` passes every per-line check and still prints `1 models`). A
   failure that survives the retries **leaves the entry as it was and is reported** — the text stays,
   and a stored form gains the `fuzzy` flag so it stops reading as settled work (#565) — and the command
   exits non-zero: a locale missing one string is a smaller bug than a page with a re-worded
   interpolation on it. The report names **what the model wrote** beside the reason — in the log
   (`refused '<id>': <why>` then `wrote '<candidate>'`) and in the `--report` table's `refused_wrote`
   / `refused_why` columns (#562). A reason that quotes a word — "the guide rules a different word:
   均值 (say 平均)" — cannot be read without the answer it quotes, and #558's fix turned on whether the
   model wrote 均值 or 平均值; reconstructing that cost a probe and four more model calls. An entry the
   endpoint never answered (a 503, a timeout) is reported with no candidate rather than an invented one.
6. **Cache** in `.cache/locale-author/<locale>.json`, keyed on (model, brief fingerprint, the version of
   the checks, English source) and saved after every batch, so an interrupted run resumes and a re-run
   pays only for what changed. A change to a brief reopens every entry by design — an answer obtained
   under the old voice is not an answer to the new one. A change to a **check** does not have to reopen
   them, because `load_cache` runs the current checks over every stored answer and drops the ones that no
   longer pass: a rule added after a run cannot be bypassed by text that arrived before it, which is
   #388's exemption-list failure in a different file. `RULES_VERSION` stays as the cheap wholesale gate
   for a change the stored pair alone does not describe.

`--reauthor` is the switch #388 introduced, and #565 narrowed it to what it always protected: without
it, a change of flavour could never reach a committed catalog, because every entry in it is "settled".
With it, every entry **this tool authored** — the ones carrying the `# authored-by:` marker — is
re-authored, and only those. An entry a person settled is never overwritten: that rule is #353's and it
binds for a locale whose translator is a person, and the hero sentence below survives the pass
untouched because it carries no marker.

**Two permissions a brief declares by id, and only by id.** A flavour locale's cheapest wrong answer is
the English it was given with a decoration word bolted on the end — `Error rate, matey` refuses nothing
the "is this the English?" check can see, and translates nothing either. Two structural rules find that
shape: `flourish_tail` splits an answer into the English and the tail of words the English never used, and
`english_head` catches the two variants that walk past a tail walk — an answer that *begins* with the whole
English and goes on (`Engine API key` → `Engine API key the engine's secret code`), and one that repeats
the English instead of translating it (`Pin` → `Pin The Pin`). Neither depends on a vocabulary of flavour
words, which is why there is no list of them; both compare wording with the markup and interpolations
lifted, and with the source's terminal punctuation given up on both sides.

What *is* a list is the two things the ruling permits, both `frozenset`s of message ids on the brief:

| Field | Grants | Why a list rather than a shape |
|---|---|---|
| `Brief.unit_headers` | Answering a **measurement and its unit** as the English plus a tail — `Avg TTFT (ms), arrr` | A column header is what the column says it holds. Renaming `Prefill tok/s` makes a table claim a figure it does not carry, so these are kept and the rest re-worded |
| `Brief.name_ids` | Answering a **protocol or printed format** with exactly the English, nothing added — `OpenAI /v1` | There is nothing to re-word, and the flavour version is a third protocol the reader goes looking for. Without this the model obeys "never the English" by stamping on |

Being a permission, each is audited from outside the brief by its own test in `tests/test_ui_locale.py`:
a declared `unit_header` has to name a quantity and a unit, a declared `name_id` has to have no lowercase
common word in it, both have to be ids the catalog really answers, and at least one entry has to use each
permission so the lists cannot go stale. An exemption nobody checks grows into a way to ship English.

`name_ids` is also the first list a real language needs, not just a flavour one: `zh-Hans` keeps `LLM
Router`, model ids and protocol names in Latin script for the same reason, and the author would otherwise
spend its whole retry budget trying to translate words that must not move.

**The summary says what the run cost**, in `wall clock … N authored at M/min of model time`. Calls and
minutes come apart enough that both are needed: the first pass over Pirate's 1,124 ids was ~80 calls and
about twenty minutes on a quiet endpoint, while a warm pass over the last few refusals asks a tenth of
that and can still take longer, because its minutes go to waiting behind the load the run itself puts on
the router. Cached entries are excluded from the rate, so the figure is time the model spent. This is
also why `--timeout` stays above `queue_wait_timeout_s`: the author is a client like any other, and a
run that hangs up mid-queue leaves the server's half burning.

**A run that exits non-zero is an ordinary run, not a broken one.** Sampling variance leaves a percent
or so of a full corpus refusing all three asks — a two-word label the model answers with its own
English — and every one of those entries is worth re-asking in a pass of its own. Re-run the same
command: the good answers come from the cache at no cost, only the refusals hit the endpoint, and the
smaller batch asks them out of the neighbourhood that swamped them. Two or three passes land 100 %.
When it is a **check** that changed rather than the luck of one draw, the catalog guard names the ids it
refuses and `--only` accepts them as a list, so the re-ask is those entries and nothing else.

A retry asks at a **warmer sampler** than the ask before it (`TEMPERATURES`). The entries that refuse all
three asks are nearly always one failure the model repeats into itself — it copies the line it was given,
is told the copy is a copy, and copies it again — and a second ask that changes nothing but the feedback
line usually reproduces the same copy. Moving the sampler is the one other thing the retry carries.

**One entry in the Pirate catalog was not written by the model.** The landing page's hero sentence came
back as the English with `arrr` on it, or as the English with its `<strong>` markers dropped, on nine asks
in a row. `--reauthor` cannot be allowed to lose an entry, so it was written by hand once and is marked in
the file with a comment saying exactly that. #565 made that absence load-bearing: the entry carries no
`# authored-by:` marker, so a `--reauthor` pass reads it as a person's and leaves it alone, and
`test_the_one_line_a_person_wrote_says_so_beside_itself` keeps the comment in place — a catalog whose
header tells a reader not to hand-edit has to be one where every entry can say who wrote it, whether the
answer is "by hand" or the tool's own marker.

Out of scope in #353, and each its own follow-up: the remaining templates (**#391**, now shipped: all
20 carry `{% trans %}`/`_()`, measured 0 of 20 holding none — the pages a signed-out visitor sees are
wrapped with them), `settings_catalog`'s labels (the reference stays English, being
operator-facing documentation), the flash strings handlers redirect with, JS-written labels,
`msgctxt`/`pgettext` for words like `active` and `revoked` that
need a context to be translated well, and any language whose plural rule has more than two forms
(`sync` refuses such a catalog rather than rendering wrong copy).

## Working with tickets

Work is tracked as Gitea issues on `boristsr/buncha.ai`. The lifecycle an agent follows:

- A ticket is scheduled when it carries **`development-approved`**. Unscheduled backlog carries
  **`future-idea`**, which means *not scheduled* — and so it carries **no milestone**: putting an idea
  on a milestone is the maintainer's act, and doing that is what adds `development-approved` to it.
  (#337 removed `awaiting-action` from 18 `future-idea` tickets that were being read as stalled
  approved work.)
- Add **`in-progress`** when you start, **remove it** when you close (keep `development-approved` on
  closed tickets).
- Area labels describe where the change lands: `area:ui`, `area:api`, `area:admin`, `area:routing`,
  `area:monitor`, `area:tunnel`, `area:security`, `area:infra`, `area:deploy`. `phase` groups the
  milestone's build phases.
- **`decision` is the only label that means "waiting on the maintainer"** — AGENTS.md's triage rule
  makes it the one place he reads to find what waits on him. A ticket needing a design call carries it,
  and its comment states the question being answered. Nothing else on a ticket means that.
- **Finish one ticket and take the next.** #737 records the maintainer's rule of 2026-12-11 — work the
  queue until it is done or until something genuinely stops you — in AGENTS.md § Working the queue to
  completion. Stopping after one ticket to ask whether to continue is what that rule removes.
- **Blocked is a comment, not a label.** A ticket that cannot proceed says in a comment what it waits
  for, who has to act, and what clears it. When that someone is the maintainer, the ticket gets
  `decision` as well. **`awaiting-action` is deprecated** (#337): the label object stays so closed
  tickets keep their history, and nothing new receives it.
- **One ticket per commit.** A commit implements or advances exactly one ticket and names it in the
  message; a large fix is a *series* of self-contained commits that all reference the same ticket.
  Never bundle two tickets into one commit, even when they touch the same file.
- Commit messages are Conventional-Commits style (`feat(ui): …`, `feat(analytics): …`) and reference
  the issue number. Comment on the ticket with the commit hash.
- **Finished work stays open for review.** When the change is committed, add **`done`** and
  **`awaiting-review`** and leave the ticket open — the maintainer closes it. When the change shipped
  but coverage is still owed, add **`needs-more-testing`** as well and leave it open, which is the same
  rule AGENTS.md states for a live pass that has not been run yet.

## Releasing a version

Nothing in the tree builds or publishes a release: there are no pipeline files, and the only tag
(`clusterA-old`) predates this repo's layout. So a release is the steps below, in this order, run by a
person. #316 is the ticket that turns them into a blocking check, and it is deliberately later — a
gate that refuses a tag nobody has yet produced would be written against a version that does not exist.

1. **Version bump.** `version` in `packages/router/pyproject.toml`, `packages/tunnel/pyproject.toml`
   and `packages/mcp/pyproject.toml`, and `buncha_ai.__version__` — the three packages ship together,
   and the published `/openapi.json` reports the same number. A release that bumps some of them leaves
   the API documentation and the footer describing a build that is not the one running:
   `tests/test_docs_currency.py` fails when those four numbers disagree, so step 1 is checked rather
   than trusted.
2. **Rehearse the migration from the previous release.** Take a database stamped at the head the last
   release ran, and climb it with
   `uv run alembic -c packages/router/alembic.ini upgrade head`. This is the one step no test stands in
   for: `tests/test_warm_gate_ledger.py` proves the revision chain is linear with a single head, and
   #257's schema gate makes an app that is ahead of or behind its database **refuse to boot** rather
   than half-work (§ *The migration gotcha*, and `docs/deployment.md` §6). Neither says the climb from
   *last release's* head succeeds — and that failure appears in someone's deployment, after the tag
   exists, where the schema gate refuses to boot and names the revision in the database, the revision
   this build needs, and the command to run.
3. **Refresh the shipped support matrix (#329).** The router ships what each engine family mounts at each
   version this project has measured, and a release is the only moment that table can move. Re-run the
   route battery against the machines you own at the versions they now run
   (`scripts/loadtest/probe` and `POST /admin/api/v1/servers/{id}/refresh` both re-ask), and add a
   `KnownBand` for each answer under the family's adapter in `proxy/engines/` — the version it was measured
   at, the host and date in its `evidence`, one entry per registry route, and `None` for every surface the
   battery could not decide. Do **not** widen an existing band to cover a build nobody asked: a band scoped
   past its measurement is the claim #330 refuses to let cost a machine its traffic, and the fail-open
   answer for an unknown version is a full battery, not a guess. Since **#330** a shipped `unsupported` is
   not only a card entry — it takes that host out of candidacy for the surface, so widening a band's
   *content* moves traffic and is the maintainer's call, which is why Strata 0.1.45's seven unkeyed
   negatives are still waiting on #359 rather than being folded into the next release. A family whose
   version the router cannot read keeps its `RouteKnowledge(reason=…)` and pays the battery until it has
   a version to scope a band to. That is LM Studio, and **#358** settled that it is not a parser gap: on
   2026-11-05 and again on 2026-11-07, against both LM Studio machines still in the fleet,
   `/api/v0/models`, LM Studio's native `/api/v1/models` and the OpenAI `/v1/models` publish no version
   at the top level or on the model objects, the response headers carry none, and every other plausible
   path answers LM Studio's own "Unexpected endpoint or method" sentence — while the vendor's API
   changelog up to 0.4.1 adds no version endpoint either. The finding is written where the adapter lives
   (`proxy/engines/lmstudio.py`) so nobody re-derives it; whether a family's measured evidence may be
   carried *without* a version is the steering half, and it waits on **#376**.
   `tests/test_route_knowledge.py` holds these rules, including that every family states a position and
   that no band rules a host out for a build it has not measured.
4. **Run the gate on the release commit.** `make check` — lint, mypy, ty, then the full suite. The
   suite carries a live-pass exception: several tickets stay open with `needs-more-testing` because
   their check needs real hardware (a loaded model on a single-model machine, `secprobe` against a
   deployment). Name in the release notes which of those the release ships unverified rather than
   implying the suite covered them.
5. **Run the documentation currency pass** — the subsection above, over the release's diff: the guards,
   then `scripts/docwriter` on the interface prose the release touched, then reading the prose it
   changed. This is #109's recurring review, and a release is the moment an operator reads the docs.
   Routing is checked against one named target rather than a general scan: if the release moved
   eligibility, ordering, admission, queueing, the warm handoff or disconnect handling, `docs/routing.md`
   is rewritten to the shipped behaviour and #309 — the decision history — carries a dated log entry for
   each move. A release whose routing document describes a previous build is the failure #335 exists to
   prevent, and `tests/test_docs_currency.py` checks the file's shape and its knob defaults, not whether
   its prose still reads true. That half is this step.
6. **Tag, then build the images.** `git tag -a vX.Y.Z` on the commit that passed steps 4 and 5, push it,
   then build and publish `Dockerfile.router` and `Dockerfile.tunnel` (`docs/deployment.md` §1 and §5).
   Images built from a different commit than the tag make the version in the footer a claim about code
   nobody shipped. The publish run does not stop at building: a job after the matrix asks GHCR whether
   **both** packages received the tag, because a two-image matrix with `fail-fast: false` reports
   router-published/agent-missing as a green run, and the pair is what a tunnel host needs (#625). A red
   **the registry has both packages** job is a report, not a rollback (§5 says what it means and what to
   re-run).
7. **Say what changed.** Release notes written from the milestone's tickets, and the tickets themselves
   carry the commit hash and `done`. A release whose notes are a file diff is a release nobody can
   upgrade against.
