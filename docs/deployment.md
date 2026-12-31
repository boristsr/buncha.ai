# Deployment

This runbook covers the three supported deployment modes: **Docker Compose** (recommended),
**Coolify** (the primary managed deployment), and direct **`uv run`** for bare metal. One small agent
container runs per *tunneled* inference server; publicly reachable engines are dialed directly by the
router with no agent.

For the security posture and its hardening knobs (secrets, the direct-mode SSRF guard, log redaction,
the per-key rate cap, and TLS/cookie settings), see [`security.md`](security.md). **§14 of that file
is the security-settings reference** — every security-relevant setting with its default and what the
value decides. Read it before changing a security setting.

---

## 1. Build the images

Most deployments need nothing here: GitHub Actions publishes both images to GHCR from a release tag
(cutting the tag is the release — it publishes `vX.Y.Z`, `vX.Y` and `stable`, #1187) and from branch
pushes as tag families — `:dev` for `dev`, `:latest` for `main`, `:prevstable` for the previous
`main` build (§4, §5, `.github/workflows/images.yml`).
Build locally only when developing the image or when a deployment cannot reach the registry.

Both images build from the repo root with the same uv workspace:

```bash
# Router (the single public container)
docker build -f Dockerfile.router -t buncha-ai:latest .

# Agent (one per tunneled inference server)
docker build -f Dockerfile.tunnel -t buncha-ai-tunnel:latest .
```

The router image is multi-stage: the builder resolves the locked dependencies with
`uv sync --frozen --no-editable --package buncha-ai`, and the runtime stage carries only the
virtualenv, the Alembic migration scripts and the entrypoint. It runs as a **non-root** user (uid/gid
`10001`) and exposes port `8000`.

---

## 2. Configuration

Copy the example env file and fill in **both** required secrets — one for browser sessions, one for
stored upstream keys. A **third** secret is optional and only keeps a deleted account's identity
readable for an abuse investigation (#293):

```bash
cp .env.example .env
# Generate a secret:
python -c "import secrets; print(secrets.token_urlsafe(48))"   # -> BUNCHA_AI_SESSION_SECRET
python -c "import secrets; print(secrets.token_urlsafe(48))"   # -> BUNCHA_AI_ENGINE_SECRET
python -c "import secrets; print(secrets.token_urlsafe(48))"   # -> BUNCHA_AI_PII_SECRET, optional (#293)
```

Every `Settings` field reads the environment variable `BUNCHA_AI_` plus the field name in upper case
(`queue_wait_timeout_s` is `BUNCHA_AI_QUEUE_WAIT_TIMEOUT_S`). `.env` is read as a file source and
unknown names are ignored, so a misspelled variable boots silently and does nothing — check
`GET /admin/api/v1/settings` after setting one. `.env.example` is the annotated starter file, not an
index.

Of the 151 settings fields, 126 are runtime-editable — settable on the Settings page or through
`PUT /admin/api/v1/settings` with no restart — and a key outside that set is refused with
`422 Unknown setting: <key>` (`admin/api.py`, whitelist `settings_runtime.py`).
`GET /admin/api/v1/settings` returns exactly the runtime-editable set, so it tells the two apart.
Everything else is boot-only: change it in the environment and restart. (Both counts move as fields
are added; the registry and `config.Settings` are the truth.) One runtime key carries a **credential**
rather than a preference: `notify_gotify_token` (#325), stored encrypted under `ENGINE_SECRET`,
masked on every settings surface and never exported.

**Deploying code or a template is a restart.** The admin UI's Jinja environment uses a
`FileSystemLoader` with `auto_reload` unset (`admin/web.py:182`), so `follow_changes` re-reads a
changed template on the next render. A process left running across a template change renders the new
markup with the older `render()` globals, producing `jinja2.exceptions.UndefinedError` on every page
that extends `base.html` while `/v1` and the admin REST API keep answering. Restart the process when
code or templates move. `tests/test_docs_currency.py` checks the template path's doc claims only where
needed; the operational rule is simple: restart after moving code.

The Settings page shows all 126 in cards grouped by what they govern (#205). Rarely tuned controls
(warm-guard timings, score weights, residency planner and its shadows, upstream timeouts, retention
cadence, database compact interval, `slow_response_log_ms`, notification cadence and spike thresholds)
sit inside a collapsed **Advanced** card at the bottom. That tier is presentation only: all 126 stay
runtime-editable, stay listed by `GET /admin/api/v1/settings`, and keep their tooltip naming the key
and variable whether or not the card is open. Every group splits the same way — the off switch stays
on the default page, tuning constants move to Advanced — so Notifications keeps its event switches
and provider fields (`notify_disabled_providers`, `notify_servers`, Gotify's URL and its masked app
token) and loses only its numbers. Boot-only fields appear nowhere on that page.

`ui_locale` (#353), on the Branding card, sets the default page language. Precedence: `?lang=` on the
URL, then the account's Profile-page choice, then the language switched from the top bar, then the
browser's `Accept-Language`. Only languages with a shipped message catalog are accepted; an unknown
language renders English rather than failing. `docs/development.md` § *Translating UI copy* describes
the catalog pipeline.

Which surface documents which key is a deliberate division (#108, #303): the Settings page carries
the runtime-key wording, this environment table covers the boot-only settings an operator is expected
to set, `.env.example` is a starter file, and [`settings.md`](settings.md) is the exhaustive record —
one row per settings field with variable, default, where to change it and one line of meaning.
A key absent from this table is documented in the reference, not unrecorded. The 20 runtime tuning constants
with researched defaults are deliberately not listed here because a guide naming them reads as advice
to change them; several degrade routing when moved.

Key variables:

| Variable | Default | Notes |
| --- | --- | --- |
| `BUNCHA_AI_SESSION_SECRET` | — | **Required.** Signs the session, CSRF and flash cookies. Generate once, keep stable. Unset, the router generates an ephemeral secret for this process and logs `ephemeral_session_secret`, saying plainly that sessions will not survive a restart. Never leave it unset in production. It encrypts nothing: upstream keys live under `BUNCHA_AI_ENGINE_SECRET` (#247). |
| `BUNCHA_AI_ENGINE_SECRET` | unset | Encrypts each server's upstream API key at rest. Unset, keys are encrypted under a key derived from the session secret (the pre-#247 behaviour) and startup logs `engine_secret_unset` — including that those stored keys become unreadable at the next restart if the session secret is itself ephemeral. Set it and re-encrypt once after upgrading; see "Rotating either secret" below. |
| `BUNCHA_AI_ENGINE_SECRET_PREVIOUS` | `[]` | Retired engine secrets still accepted for decryption, as a JSON list (same shape as `BUNCHA_AI_IP_ALLOWLIST`). This is what turns a rotation into a procedure: keep the old value here until the re-encrypt counts show zero rows on its key id, then drop it. |
| `BUNCHA_AI_PII_SECRET` | unset | Encrypts the deletion vault (#293): the username, email and source addresses an erased account would otherwise leave unreadable, kept for `deleted_account_pii_retention_days` and then purged. Its own secret on purpose — sharing `BUNCHA_AI_ENGINE_SECRET` would couple personal data to the credential-rotation drain above, which does not re-encrypt it. Unset, there is no vault: an erasure anonymizes immediately and keeps nothing, which is #292's behaviour and the safe default. Generate once and keep it stable, like the other two; a database restored under a different value reports its vault rows as unreadable rather than guessing at them. `docs/security.md` §6. |
| `BUNCHA_AI_SESSION_EPOCH` | unset | Sign every browser out at startup (#247). Any value **different from the one last applied** bumps the stored epoch, which refuses every cookie browsers hold — including cookies still signed by a secret this router accepts. An unchanged environment is a no-op, so the variable can stay in the file. Browsers only: client keys, admin API tokens and tunnel agents keep working. |
| `BUNCHA_AI_ENGINE_KEY_MIGRATE_INTERVAL_S` | `30` | Boot-only cadence of the background pass that moves stored upstream keys onto the current engine key (#247). One pass also runs at startup, which is what decouples keys written before the split from the session secret. The Settings page's re-encrypt action does not wait for it. |
| `BUNCHA_AI_SECRET_KEY` | — | **Retired name of `BUNCHA_AI_SESSION_SECRET`** (#247). Still read, so an upgrade that has not renamed its variable does not silently boot with a fresh random secret — `get_settings()` folds it into `session_secret` and startup logs `session_secret_name_retired`. Rename it at your next deploy. |
| `BUNCHA_AI_MODEL_SWAP_QUIET_PERIOD_S` | — | **Retired name of `BUNCHA_AI_MODEL_LEASE_IDLE_RELEASE_S`** (#478, and #400 before it). The key is no longer runtime-editable and no longer has a card on the Settings page, but a value set under the old name is still honoured: startup folds it into `model_lease_idle_release_s` and logs `setting_name_retired`, for the environment and for a stored row alike. Writing the old key through `PUT /admin/api/v1/settings` is refused like any unknown key. Rename it at your next deploy. |
| `BUNCHA_AI_CONV_RESIDENCY_SLICE_FLOOR_REPLIES` | — | **Retired name of `BUNCHA_AI_CONV_RESIDENCY_MIN_REPLIES`** (#668). No longer runtime-editable and no card on the Settings page, but a value set under the old name is still honoured: startup folds it into `conv_residency_min_replies` and logs `setting_name_retired`, and a row stored under it is renamed by #668's migration on the first boot of the new build, so the override an operator chose survives the rename rather than reverting to the default. Rename the variable at the next deploy. |
| `BUNCHA_AI_DATA_DIR` | `./data` | SQLite + `config.yaml` live here. Compose maps it to `/data`. |
| `BUNCHA_AI_HOST` / `BUNCHA_AI_PORT` | empty (both families) / `8000` | The app always serves plain HTTP; TLS is terminated in front of it. The address also decides which protocol families answer: an empty value — the default — binds IPv4 **and** IPv6 on two sockets, `0.0.0.0` is the IPv4 wildcard and answers IPv4 only, and `::` answers IPv6 only — see "Which families the listener answers on" below (#349, #365). In Compose, `BUNCHA_AI_PORT` is the **container-side** listen port (and maps the same port number on the container side); `BUNCHA_AI_HOST_PORT` is the host-side published port. |
| `BUNCHA_AI_HOST_PORT` | `8000` | Compose only: the host port published by `docker-compose.yml`, never read by the app. Set this when the host-side port must be non-8000 rather than changing `BUNCHA_AI_PORT`, which now stays the inside-container listen port (#1100). |
| `BUNCHA_AI_PUBLIC_URL` | (derived from request) | **Set this behind TLS** so generated agent commands advertise `wss://…/tunnel` instead of `ws://`. Behind a reverse proxy, set it because with it blank the generated agent command's `ROUTER_URL` derives from the request's `Host` header, whatever host arrives (#1004); the Servers card and `connect-instructions` warn when the printed address came from the request. |
| `BUNCHA_AI_COOKIE_SECURE` | `false` | Set `true` behind TLS so session/CSRF cookies carry the `Secure` flag. |
| `BUNCHA_AI_TUNNEL_IMAGE` | `ghcr.io/boristsr/buncha-ai-tunnel:latest` | **Runtime-editable.** Image reference used in the generated agent `docker run` command — `latest` on purpose, so a server owner never maintains a pin against somebody else's router; set a version if you want the command to name one. A deployment on its own registry points this at that registry (§5). |
| `BUNCHA_AI_TUNNEL_MEMORY_LIMIT` / `BUNCHA_AI_TUNNEL_CPUS` | `1g` / `1.0` | **Runtime-editable.** Docker `-m` memory cap and `--cpus` limit stamped into every generated tunnel command (#1039), alongside the fixed read-only/no-new-privileges/dropped-capability flags. Raise them for an agent that needs more headroom; a value Docker would not accept is refused when saved. |
| `BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME` / `_PASSWORD` | — | Optional first-boot admin account (alternative to `data/config.yaml` seeding). Validated on first boot like every other account-creating path: a value that breaks the slug rule or the username (5) / password (8) minimums **refuses the boot** instead of creating a broken admin (#246, below). |
| `BUNCHA_AI_BOOTSTRAP_PRINT_PASSWORD` | `true` | Prints a generated first-boot password **once, to the console only** — never into the structured JSON logs. Set `false` for headless deploys that seed instead. |
| `BUNCHA_AI_APP_NAME` | `buncha-ai` | Boot-only product name. The instance's display name is the separate runtime setting `server_name`, which the header and landing page show ahead of it. |
| `BUNCHA_AI_SECURITY_CONTACT` | unset | **Runtime-editable** (#281). Where people report a vulnerability to you: `mailto:you@example.com`, or an `https://` URL for a disclosure form or page. Set, the router serves `GET /.well-known/security.txt` with a `Contact:` line and an `Expires:` one year out, recomputed on every response so the file cannot go quietly stale; unset, that path is a 404 exactly like any other unknown path, so a deployment with no stated contact publishes nothing. Anything else is refused — including `http://`, because a disclosure report usually carries a working proof of an unpatched flaw and plain HTTP sends it unencrypted. The path is public and unauthenticated, so whatever you set here is public. On the Settings page it is the **Vulnerability disclosure** card, at the bottom — below the operational cards and just above **Advanced** (#371), because it is filled once and only revisited to retire a contact. |
| `BUNCHA_AI_ALLOW_PRIVATE_ENGINE_URLS` | `true` | Direct-mode SSRF guard (§11, `docs/security.md`). **Runtime-editable**, and the Settings page carries it. Since #277 it is a **revocation switch**, not only a rule about what may be saved: setting it `false` takes every stored direct-mode server whose engine URL resolves to a private or loopback address out of routing — logged, notified, badged `guard off` on its card — and none of those can be enabled by hand while it is off. Setting it back `true` puts back exactly the servers this switch stopped; anything a person had switched off stays off (#194). The same rule is enforced at startup, so a restart with `false` in the environment does not leave rows stored while it said `true` dialable. Link-local, cloud-metadata, multicast and unspecified ranges are blocked regardless. Since #289 the address a stored host resolves to is also re-asked on every health cycle, whatever this switch says: a direct server whose host moves into a forbidden range leaves routing badged `address off`, with `disabled_by_guard = engine_address` and the address in `guard_reason`, and **turning this switch back on does not bring it back** — re-point its engine URL, then its owner enables it. A host that stops resolving is not a policy failure; that stays the health monitor's availability story (`degraded`). |
| `BUNCHA_AI_ALLOW_PUBLIC_SIGNUP` | `true` | Runtime-editable. `true` lets visitors submit a signup with no invite code; `false` gates every account behind an invite code. Beside `BUNCHA_AI_ALLOW_PRIVATE_ENGINE_URLS` on, this is also what lets an account you did not create ask the router what answers inside your private network: the Settings page's **Account signup** card says so while both are open, and `docs/security.md` §6 carries the rule (#451). |
| `BUNCHA_AI_SIGNUP_AUTO_APPROVE` | `false` | Runtime-editable (#39). `true` makes a codeless signup an active account immediately instead of a pending request an admin approves. Invite codes always pre-approve either way. Off is the approval the private-engine default leans on, so turning it on removes the last human check on who may register a server (#451). |
| `BUNCHA_AI_ALLOW_ANONYMOUS_ACCESS` | `false` | Runtime-editable (#208). Serving `/v1` without a client key. Refused while `BUNCHA_AI_RATE_LIMIT_PER_IP_UNAUTH_PER_MIN` is `0`, in both directions, and the read path re-checks the pair per request so an uncapped keyless surface cannot survive a config import or a direct database edit. `docs/security.md` §7 states what a keyless caller may reach. |
| `BUNCHA_AI_EMAIL_CHECK_DELIVERABILITY` | `true` | Boot-only. A signup email's domain must resolve (MX, or an A/AAAA per RFC 5321 §5); fails *open* on a transient DNS error so a resolver outage never blocks a genuine signup. `false` validates syntax only — the right setting for an offline deploy with no DNS. |
| `BUNCHA_AI_CORS_ALLOW_ORIGINS` | unset | Boot-only (#118): the middleware is built at startup, so the Settings page cannot change it. Empty mounts no CORS middleware at all. See `docs/api.md` §9 for what a non-empty list grants, and `.env.example` for the JSON shape. |
| `BUNCHA_AI_MAX_REQUEST_BODY_BYTES` | `67108864` (64 MiB) | Runtime-editable. Oversized bodies are refused with `413` before buffering; interacts with the tunnel (§5, `docs/api.md`). |
| `BUNCHA_AI_ANONYMOUS_MAX_REQUEST_BODY_BYTES` | `1048576` (1 MiB) | Runtime-editable (#208). The body cap for a request that arrives with **no client key**, enforced before routing on every door that accepts keyless traffic. Applies only while `BUNCHA_AI_ALLOW_ANONYMOUS_ACCESS` is on, and only where it is smaller than `BUNCHA_AI_MAX_REQUEST_BODY_BYTES`, which still binds. Its range has no `0`: the smallest accepted value is 1 MiB, because the keyless address cap limits how often a client may ask and never how large one ask is. `docs/security.md` §7. |
| `BUNCHA_AI_MAX_RESPONSE_BODY_BYTES` | `67108864` (64 MiB) | Boot-only (#266). The answer-side counterpart of the cap above: it bounds an upstream answer the router must **hold** in memory — a non-streaming reply, an upstream error or cold-model body relayed on to the caller, realtime's one buffered read — and one over it is refused with `502 response_too_large` instead of being buffered or truncated. Over a tunnel it also bounds the answer frames the router holds *unread*, so an agent whose client has stopped reading cannot grow the process (#266, `docs/api.md` §3). Streamed generations are outside it by design, since they are relayed chunk by chunk and accumulate nothing. Not runtime-editable, unlike the request cap above: widening it means holding more of an engine's answer in RAM, and narrowing it can refuse an answer an in-flight request is already waiting for. `docs/api.md` §3, `docs/security.md` §11. |
| `BUNCHA_AI_BACKOFF_BASE_S` / `BUNCHA_AI_BACKOFF_MAX_S` | `1.0` / `300.0` | Boot-only offline backoff (#32): a request for a model cached only on an unavailable server gets `503` + `Retry-After`, starting at the base and doubling per consecutive failed health probe up to the cap (~5 minutes), until the server is healthy again. Neither is runtime-editable — the wait a caller is told is written into the refusal at the moment routing decides, so changing the ceiling mid-flight would mean a client holding two different promises about the same server. |
| `BUNCHA_AI_NOTIFY_QUEUE_MAX` | `1000` | Boot-only by design (#110): the notification bus queue is sized once at construction, so `PUT /settings` refuses it. Everything else about notifications is a runtime `notify_*` setting (§5 of `docs/admin-api.md`). |
| `BUNCHA_AI_NOTIFY_GOTIFY_URL` / `BUNCHA_AI_NOTIFY_GOTIFY_TOKEN` | unset | Gotify provider (#111 as amended by #325): app URL + app token. Both are **runtime settings whose default is this variable**, so a deployment configured entirely from the environment behaves exactly as before, and pointing alerts at a new server from the Settings page takes effect on the next event rather than at the next restart. The provider is always on the bus and skips an event with one named line when either half is empty. The token is stored as #247's envelope under `ENGINE_SECRET`, shown on the page only as a marker, never returned by the settings API, never exported, and sent in the `X-Gotify-Key` header rather than the URL so it cannot reach stdout through the request-line logger (#274). A URL with a query string is refused at the write. |
| `BUNCHA_AI_LAST_USED_MODEL_TTL_S` | `300` | Boot-only: how long a "last used model" preference for a key survives (#34). |
| `BUNCHA_AI_LOGIN_FAIL_THRESHOLD` / `_WINDOW_S` / `_BACKOFF_MAX_S` / `_IP_LIMIT_PER_MIN` | `3` / `900` / `60` / `60` | Failed-sign-in guard on the admin panel (#244), all runtime-editable. Failures against one username inside the window make further attempts wait, one second **doubling** per extra failure up to the cap; the last figure caps attempts per minute from one source address. Never a lockout — the delay ages out, a correct sign-in clears it, and an admin clears a username on the Users page. `0` disables the delay or the address cap. Details in `docs/security.md` §4. |
| `BUNCHA_AI_SIGNUP_IP_LIMIT_PER_MIN` | `6` | Sign-up submissions accepted per minute from one source address (#290), runtime-editable. Sign-up needs no credential and can create account rows or approval requests, so the bound is per address: no identity exists yet to count against. Charged before the form is validated, because that validation — a mail-server lookup, two uniqueness queries, a password hash — is the work being bounded; a submission that succeeds gets its token back, so several applicants behind one office exit are not punished. Over the cap the form answers `429` with `Retry-After`. `0` turns it off, which also stops the `signup_storm` event. Details in `docs/security.md` §4. |
| `BUNCHA_AI_SIGNUP_GLOBAL_LIMIT_PER_MIN` | `30` | Sign-up submissions accepted per minute **across the whole router**, whichever address they arrive from (#452), runtime-editable. The per-address figure above is the first line of the sign-up throttle; this is the second, and the one a run cannot move by changing source address, because nothing about it is keyed on an address. Past it every submission is refused with `429`, and the `Retry-After` it is told **doubles** per refused attempt up to the cap below, so a name-harvesting run pays the ceiling every time. `0` turns this half off and leaves the per-address cap in place. Details in `docs/security.md` §4. |
| `BUNCHA_AI_SIGNUP_BACKOFF_MAX_S` | `60` | The ceiling on that doubling wait (#452), runtime-editable. `0` keeps the refusals and stops them growing: over-budget attempts are still refused, with the wait a full budget already implies. |

### A renamed setting keeps its old row, and nothing reads it (#941)

`agent_image` and `agent_container_name` became `tunnel_image` and `tunnel_container_name` in #941 as
a hard cutover: no fold, alias or boot-time migration. A stored row under an old name is inert, not
fatal — `_read_rows()` applies only live runtime keys or named retirements, so the router boots, both
tunnel settings show their defaults, `PUT /settings` refuses the old name, and `.env` ignores
`BUNCHA_AI_AGENT_IMAGE`. Read a pinned value off the old panel before upgrading, or delete the stale
rows and re-save. A stored `agent_image` row is ignored at boot and can be deleted with the stale
rows:

```sql
-- sqlite3 data/buncha_ai.db  (stop the router first; back up per §8)
DELETE FROM setting WHERE key IN ('agent_image', 'agent_container_name');
```

The row's primary key is `key`; its value is JSON in `value_json`.

### Which families the listener answers on (#349)

`BUNCHA_AI_HOST` is passed unchanged to `uvicorn.run` (`main.py:serve`), which uses
`loop.create_server(host=…, port=…)`. The value decides how many sockets the process binds and which
families answer. It still serves plain HTTP; TLS terminates in front.

| `BUNCHA_AI_HOST` | What the process binds | Who gets an answer | `requestlog.client_ip` |
| --- | --- | --- | --- |
| empty **(default)** | two sockets, one per family | both — 200 from `127.0.0.1` and from `[::1]` | `127.0.0.1` from a v4 caller, `::1` from a v6 one |
| `0.0.0.0` | one IPv4 socket | IPv4 only — `http://[::1]:PORT/healthz` is refused | `127.0.0.1` |
| `::` | one IPv6 socket | IPv6 only — `http://127.0.0.1:PORT/healthz` is refused | `::1` |

Two consequences are easy to miss:

* **`::` is not the dual-stack value.** Linux would make a v6 socket dual-stack, but asyncio sets
  `IPV6_V6ONLY` on every IPv6 server socket it creates. Binding `::` therefore gives an **IPv6-only**
  router and IPv4 clients get connection refused. The value that serves both families is **empty**;
  uvicorn then prints `Uvicorn running on http://:8000` — the wildcard, not a typo.
* **A peer address is never the IPv4-mapped form** on a direct dual-stack connection (`127.0.0.1`,
  not `::ffff:127.0.0.1`). `net.py` still matches the mapped shape because a trusted proxy's
  `X-Forwarded-For` can bring it in (#443).

**The default is the empty bind: IPv6 answers out of the box (#365).** It replaced `0.0.0.0`. An
operator who wants the old IPv4-only behaviour sets `BUNCHA_AI_HOST=0.0.0.0`; an existing `.env`
carrying that value keeps IPv4-only after an upgrade, because a file value outranks the default.
`tests/test_ipv6_posture.py` measures all three binds.

Where IPv6 arrives depends on what sits in front:

* **A container needs no change.** Docker publishes a bare `-p 8017:8000` on both families and
  forwards to the container's IPv4 address: measured with `http://[::1]:8017/healthz` answering
  `200` and `docker ps` listing both `0.0.0.0:8017->8000/tcp` and `[::]:8017->8000/tcp`. The compose
  default serves v6 clients, and a front-end container published the same way inherits it: the Caddy
  service in [`self-host-https.md`](self-host-https.md) publishes bare `80:80` and `443:443` and
  answers both families with no configuration.
* **A proxy you configure answers only the families you give it.** nginx needs `listen [::]:443 ssl;`,
  Traefik its v6 entrypoint, and Caddy a `bind` directive narrowing it to one family to get this
  wrong. A front end listening on IPv4 alone refuses v6 clients however the router is bound
  (`docs/security.md` §8, §10).
* **`BUNCHA_AI_PUBLIC_URL` should name something clients can reach on the family they use.** It is
  what generated agent commands and links advertise; use a hostname, since neither `0.0.0.0` nor `::`
  is dialable.
* **The tunnel agent needs no change.** It dials `ROUTER_URL` by hostname (§5), so on an IPv6-only
  router host its outbound connection resolves and connects over IPv6 by itself.

The guards speak both families with one asymmetry: `ip_allowlist` accepts v6 addresses and CIDRs, but
**entries are per-family** — `["::1/128"]` admits `::1` and refuses `127.0.0.1`; `["127.0.0.1/32"]`
does the reverse. Serve both families, allow both, and list both. The SSRF tiers (`docs/security.md`
§6) always block AWS's IMDS-over-IPv6 `fd00:ec2::254` and `100::/64` (#262) and carve `::1` out of
the reserved band, so an engine on the IPv6 loopback is savable under `allow_private_engine_urls`
(#302). Rate caps and realtime guards bucket by the resolved address (#212, #270).

### First boot refuses a bad seed (#246)

The first admin comes from `BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME` / `_PASSWORD` or an `admin:` block in
`data/config.yaml`. Bootstrap applies the same validation as sign-up, the admin's create-user form
and `POST /admin/api/v1/users`, and **fails closed**: nothing is created and startup raises, naming
the key and the rule it broke:

```text
first-boot bootstrap refused to create the admin: BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME: Letters,
numbers, dot, dash, or underscore only — no spaces or slashes. Nothing was created; fix the named
key and start the router again.
```

A too-short password names `BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD` (or `data/config.yaml
(admin.password)`) and quotes the minimum. The rejection is logged as `bootstrap_admin_rejected` with
the username and reason, never the password. Bootstrap only runs when the user table is empty, so
this can never stop a running instance. Generated fallbacks are unchanged: no username becomes
`admin`, and no password generates `token_urlsafe(12)` and prints once to the console.

### What the seed file declares, and who can route what it creates (#26)

`data/config.yaml` is read on the **first boot only**, after the admin exists, and each section is
guarded by its table being empty — a restart cannot duplicate a seeded row or overwrite one the
instance acquired later. It applies `settings`, `servers` and `virtual_profiles` through the same
appliers as `POST /admin/api/v1/config`: additive, never deletes, engine URLs checked by the SSRF
guard as it stands. Prices and capability declarations are not seeded, because first boot has no
discovered rows to attach them to.

A wrong-shaped section never stops the boot (#656): `settings` must be a mapping and the other two
lists; a bad section is dropped, logged as `config_seed_section_skipped`, and the rest seeds.
`POST /admin/api/v1/config` refuses the same document whole with a `422`. Per entry (#658), a server
row naming an unknown `node_type`, a profile naming an unknown strategy, or a non-numeric price drops
that entry — logged as `config_seed_entry_skipped` with section, entry, field and value — and the box
boots on the rest. The import route refuses the whole document and names every bad field at once.
Both doors check values before applying so a bad value never leaves earlier entries written.

Cast-proof values carry explicit rules (#787): a switch is `true`/`false`, `0`, `1`, or empty (so
`single_model_mode: "false"` cannot switch it on); a model-name list must be a list of names. A
`name` or `display_name` longer than 120 characters drops that entry (#788, #1014). Non-finite numbers
(#667) such as `.inf` are refused too.

A starter pool is the usual reason to seed:

```yaml
# data/config.yaml — first boot of a fresh install
admin:
  username: admin
  password: "long-enough-password"
virtual_profiles:
  - name: fastest
    strategy: fastest
    share_scope: all
    entries: ["gpu1/llama-3.1-8b", "gpu2/qwen2.5-7b"]
  - name: any
    strategy: any
    share_scope: all
    entries: []
```

Rules for those entries:

- **`share_scope` is honoured when an entry creates the pool (#26).** The bootstrap admin owns
  everything seeded, so a pool left at default `owner` scope is routable only by that account. `all`
  makes `<admin>/fastest` routable by every account from first boot; omitting the field keeps
  `owner` scope.
- **An entry never widens an existing pool.** Replaying an old document must not re-share a narrowed
  pool. A narrowing (`all` → `specific` → `owner`) applies; a widening is skipped and logged as
  `config_profile_share_skipped` (#141's ladder). `owner` in an entry describes whose pool an export
  captured, not who should own the row.
- **`strategy` and `entries` apply only when the entry names them (#301).** Omitting `entries` leaves the contents
  alone; omitting `strategy` leaves the strategy. `"entries": []` clears the pool. `GET /config`
  always exports both keys, so a replay is a no-op.

Entries are concrete model ids (`<server>/<model>`, or a bare engine id) resolved when a request runs,
not when the file is read: an entry matching nothing yet contributes nothing instead of failing the
pool, so declaring pools before the fleet is online is normal.

### Rotating either secret (#247)

Neither secret is a runtime setting, so the environment is the only place to change them.

**The engine secret** (encrypts every server's upstream API key):

1. Set the new `BUNCHA_AI_ENGINE_SECRET` and keep the old value in
   `BUNCHA_AI_ENGINE_SECRET_PREVIOUS` (a JSON list). Restart — nobody is logged out and old rows stay
   readable while the old key is accepted.
2. Re-encrypt: `POST /admin/api/v1/engine-keys/re-encrypt`, or "Re-encrypt stored keys now" on the
   Settings page. The background pass (`BUNCHA_AI_ENGINE_KEY_MIGRATE_INTERVAL_S`) and startup pass do
   the same drain.
3. `GET /admin/api/v1/engine-keys` (or the Settings table) shows each key fingerprint with its row
   count and whether this router can read it. Drop the old entry from the previous list only once its
   count is **zero**; restart again.

A server whose stored key names an unaccepted key answers `500 server_misconfigured` naming that
server, its discovery reports the same fault, and the row is recorded as `decrypt_failed`. Such a row
is never rewritten because the plaintext is gone; re-enter that server's engine API key or restore
the secret to the previous list. The router still boots so it can be fixed from its own UI.

**The session secret** (signs browser sessions, CSRF and flash cookies): rotating it signs every
browser out and invalidates CSRF tokens, and touches nothing else — stored upstream keys are
unaffected. Do it while the router is idle and accept the sign-out.

To sign every browser out **without** changing a credential — a leaked admin password, a restored
database, or a rotation completed in one boot — raise the session epoch:
`POST /admin/api/v1/session-epoch`, "Sign every browser out now" on the Settings page, or a new
`BUNCHA_AI_SESSION_EPOCH` value in the environment. Client keys, admin API tokens and tunnel agent
connections keep working; only browsers are signed out, including the admin who triggered it.

### Names that look like settings but are not

Five `BUNCHA_AI_*` variables are read by things *other than* `Settings`, plus one repo constant:

- `BUNCHA_AI_RUN_MIGRATIONS` — read only by the container entrypoint (`docker-entrypoint.sh:9-12`,
  default `1`), which runs `alembic upgrade head` before the app starts. Not a `Settings` field, so
  `uv run buncha-ai` ignores it — see §9 for why a bare restart migrates by hand.
- `BUNCHA_AI_BUILD_INFO` — path of the router's build-identity stamp (§ *Build identity*). Published
  images bake it at `/app/build-info.json`; this name is only for a deployment that builds its own
  package and needs to say where its stamp is. It changes nothing about routing and is not shown on
  the Settings page.
- `BUNCHA_AI_TUNNEL_BUILD_INFO` — the same for the tunnel agent's stamp (§ *Build identity*).
  `Dockerfile.tunnel` bakes it at the same default path and `buncha_ai_tunnel/buildinfo.py` reads it;
  the router never consults this name.
- `BUNCHA_AI_OTEL_LOG_LEVEL` — floor for the OpenTelemetry **log** export, default `WARNING`; `none`
  drops the log signal while traces and metrics keep running (§10). Not a `Settings` field: the
  export pipeline is built at app construction, before the settings surface exists. It does not
  change what the router prints — that remains `log_level` (#781).
- `BUNCHA_AI_HOST_PORT` — read only by `docker-compose.yml` for the host-side published port
  (`${BUNCHA_AI_HOST_PORT:-8000}:...`), never by the app; the app's listen port stays the
  container-side port (#1100).
- The landing page's repository link is the source-level constant `REPO_URL` (`config.py:21`),
  deliberately not an environment variable: a fork repoints it in source.

### Model discovery has no interval of its own (#232)

There is no `BUNCHA_AI_DISCOVERY_INTERVAL_S` or `BUNCHA_AI_DISCOVERY_INTERVAL_SECONDS`: model
discovery runs **on connect/reconnect** (a direct server's create, and a tunnel agent's first
connection) and **on the health cycle** — `BUNCHA_AI_HEALTH_CHECK_INTERVAL_S`, default **60 seconds**,
runtime-editable — because the health probe is `GET /v1/models` per server and therefore *is*
discovery. That cycle refreshes the model catalog, engine fingerprint, each model's load state, and
context length and capability flags; what it does not redo is in `docs/admin-api.md` §4.5.

To re-discover now — after loading/unloading a model or swapping a GGUF — call
`POST /admin/api/v1/servers/{id}/refresh` (**"Refresh models"** on the Servers page), which
re-detects the engine family and re-reads every advertised model regardless of cadence.

`single_model_mode` (#98) is inferred once, at the server's first fingerprint, and never again after
a human touches it (#255). Inference runs on fingerprint cycles only (first success and forced
refresh), only ever turns the flag **on**, and needs evidence rather than a family name — llama.cpp
and oMLX publish no load state, so nothing is inferred for them (#440). The verdict and sentence are
shown on the server card and reported by `GET /admin/api/v1/servers/{id}` as `single_model_inferred`,
`single_model_evidence` and `single_model_inferred_at`. Setting the flag by hand — card checkbox,
`PATCH`, MCP call, or a config document naming the key — is final; no later fingerprint touches it,
and lowering an inferred flag is ordinary editing. See `docs/admin-api.md` §4.4b for the per-family
rule.

### Volume permissions (non-root container)

The router writes SQLite to `/data`. For a **bind mount** (`./data:/data`) the host directory must be
writable by uid `10001`:

```bash
mkdir -p data && sudo chown 10001:10001 data
```

A **named volume** (`buncha-ai-data:/data`) inherits the image's ownership automatically:

```yaml
volumes:
  - buncha-ai-data:/data
```

### A server capped in the thousands wants more file descriptors (#995)

A server's `max_concurrent` may be up to **4096** (raised from 64 for metered cloud providers whose
published concurrency is in the thousands). Nothing is pre-allocated by the number; naming 2500 costs
nothing until requests are in flight.

What it does cost is **file descriptors**. The outbound pool for one server is `max_concurrent + 8`
connections (`proxy/transport.py::upstream_limits`; the 8 are for health, warm and benchmark probes),
and each in-flight request also holds one inbound socket. A router with a 2500-slot server wants
about 5008 sockets against the common soft limit of **1024**. Under that limit the symptom is engine
errors when the machine is busy. Raise it for the container:

```yaml
# docker compose
services:
  buncha-ai:
    ulimits:
      nofile: { soft: 65536, hard: 65536 }
```

```text
# systemd
LimitNOFILE=65536
```

Servers capped in the tens need none of this. `0` (unlimited, #697) has the same descriptor
consequence without the router counting anything.

---

## 3. Docker Compose (recommended)

> First deploy? [`self-host-http.md`](self-host-http.md) is the no-TLS walkthrough;
> [`self-host-https.md`](self-host-https.md) runs Caddy beside the router with TLS (#807).

Default mode: the router serves HTTP on `:8000`; put your own reverse proxy in front or expose it on
a private network. A published container port is reachable over IPv6 whatever the container binds, so
this needs no `BUNCHA_AI_HOST` change (§2's "Which families the listener answers on", #349).

**Port names in Compose (#1100).** `BUNCHA_AI_HOST_PORT` is the host-side port Compose publishes;
`BUNCHA_AI_PORT` is the port the router listens on inside the container. The mapping is
`"${BUNCHA_AI_HOST_PORT:-8000}:${BUNCHA_AI_PORT:-8000}"`. An existing `.env` that set
`BUNCHA_AI_PORT` as the host port should move that value to `BUNCHA_AI_HOST_PORT`.

```bash
docker compose up -d buncha
docker compose ps            # healthcheck reports healthy once /healthz returns 200
```

Open `http://<host>:8000/` and log in (bootstrap admin, or register via an invite code).

There are **two compose files for different questions**. The root `docker-compose.yml` builds from
source and is what this section describes. `deploy/compose.ghcr.yml` declares the same service by
`image:` only — no `build:` — for a host that pulls the published image instead of building it, which
is what a managed deployment does (§4).

### What a front proxy does to the router's response headers (#281)

The router writes its browser-facing headers — `X-Content-Type-Options`, `Referrer-Policy`,
`X-Frame-Options`, `Cache-Control: no-store`, and a strict `Content-Security-Policy` — in a middleware
mounted outside everything, so they reach your proxy first and pass through by default. Decide three
things on purpose:

- **Adding your own `Content-Security-Policy` is fine, and usually better.** Browsers enforce the
  **intersection** of two policies, so a stricter front-end policy hardens the response. Do not add
  `'unsafe-inline'` to `script-src`, and do not `proxy_hide_header` the router's policy. Nginx's
  `add_header` inheritance is a related trap: a `location` declaring any `add_header` stops inheriting
  ones declared above it, so put your policy at `server` level or repeat it.
- **Rewriting a value is a finding.** `secprobe` (#195) checks the four headers for their shipped
  values; a proxy that rewrites `x-frame-options` or `cache-control` is reported. It cannot tell a
  replaced CSP from an added one, so if your front end replaces the policy, pin the expected value
  yourself. `buncha_ai/security_headers.py` is the source and `tests/test_security_headers.py`
  asserts it.
- **The font has a long cache (#482).** `/static/fonts/*.woff2` leaves with
  `Cache-Control: max-age=31536000, immutable`; `style.css` and scripts leave with no caching
  instruction so they revalidate. Do not strip the font header or give `style.css` a long `max-age`
  (its bytes change under the same name on upgrade).
- **`Server` is still advertised by your proxy.** The router stops uvicorn's banner
  (`server_header=False`); nginx and Caddy add their own, so set `server_tokens off;` (nginx) or the
  equivalent to be unadvertised end to end.

The router serves `/.well-known/security.txt` when `security_contact` is set. ACME challenges live
under `/.well-known/acme-challenge/`, so the usual TLS config does not overlap — but a
`location /.well-known/ { … }` block answering the whole prefix swallows it. Verify with
`curl -s $BASE/.well-known/security.txt` after proxy changes, and run
`secprobe --base-url "$BASE"` (#195), which asks that path and reports a page served there.

### A front proxy that answers paths itself hides the probe (#445)

On a live instance, `GET /etc/passwd`, `/etc/hosts`, `/dev/null`, `/proc/self/environ`,
`/proc/self/cmdline` and `/bin/sh` came back `200` with no body from the front proxy — nothing was
disclosed, but a blank success is wrong twice over:

- **The probe never reaches the router,** so the request log has no row for traffic an operator wants
  to see.
- **A `200` where `404` is expected is what a scanner records as a hit,** even when the body is empty.

A front-end handler that maps URLs onto a local path (`file_server` / `root` / `try_files` in Caddy,
a `location` with `root` in nginx) can answer a path it should have forwarded, and a later change to
that root decides what it serves. Forward everything; serve files only under a prefix you chose. ACME
is the one legitimate exception on port 80; Caddy answers `/.well-known/acme-challenge/` in its own
handler with no directory to widen. `secprobe` asks this path group as its own section and reports
each blank answer as a finding; see `scripts/loadtest/README.md` § Security probe.

### The client address your front proxy hides (#680, #443)

The router records the TCP peer it accepted the connection from; behind a proxy that peer is the
proxy. One resolved value (`net.client_ip`) decides everything address-based: the request log's
**Client IP** column and dashboard, `ip_allowlist`, the per-address sign-in and sign-up caps
(`login_ip_limit_per_min`, `signup_ip_limit_per_min`), the unauthenticated rate limiter, and the
realtime upgrade (#100).

`trusted_proxy_cidrs` — Settings → Security posture, **"Trusted proxies"**, empty by default — lists
the front proxies whose `X-Forwarded-For` this router reads. Two rules decide the address:

- **The peer must be on the list.** From any other address the header is ignored and the address is
  the TCP peer, which a caller cannot forge. An empty list trusts no header at all.
- **The chain is read from the right.** Proxies append what they see, so the entry your proxy accepted
  the connection from is rightmost and anything a client typed sits to its left. Walking right-to-left
  for the first address not itself a listed proxy makes a forged leftmost entry unreachable. This is
  what `$proxy_add_x_forwarded_for` leaves behind. Repeated `X-Forwarded-For` headers are joined into
  one chain in arrival order before the walk (#965). There is deliberately no "trust the last N hops"
  knob — a count fails open when somebody adds a CDN.

Entries are one address or CIDR per line, same shape and write-time validation as the client IP allow
list; a typo is refused.

**uvicorn's own proxy-header middleware is off.** uvicorn's `ProxyHeadersMiddleware` rewrites the TCP
peer from `X-Forwarded-For` for `forwarded_allow_ips` (default `127.0.0.1,::1`), which would make an
empty list above still believe caller headers behind a same-host proxy. `main.serve()` passes
`proxy_headers=False` (#982): starting with `uvicorn --proxy-headers` or setting
`FORWARDED_ALLOW_IPS` re-enables that rule and silently overrides the list — do neither. Scheme
naming behind a TLS proxy is handled under the same list (`net.client_scheme`, #982): listed proxy
means advertised scheme from `X-Forwarded-Proto`; unlisted caller means the connection's own scheme.
`public_url` still wins over both.

**A worked Caddy example.** Caddy's `reverse_proxy` writes `X-Forwarded-For` automatically, so the
configuration is one line:

```caddyfile
# Caddyfile
router.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

Name where Caddy's connections arrive from, which depends on how the router is published, not where
Caddy runs:

```bash
# Router on the same machine, host network: Caddy is at loopback.
# Host network: BUNCHA_AI_TRUSTED_PROXY_CIDRS=["127.0.0.1/32"]
# Published Docker port (-p 127.0.0.1:8000:8000): Docker's userland proxy rewrites the source of
# host-local connections to the bridge gateway, so loopback never appears as the peer:
GW=$(docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}')
echo "BUNCHA_AI_TRUSTED_PROXY_CIDRS=[\"$GW/32\"]"   # JSON list, like BUNCHA_AI_IP_ALLOWLIST;
# the Settings page asks for the same entries one per line and stores the same normalized list.
```

Caddy in another container uses Caddy's own address or the compose network range; two proxies in a
row (a CDN in front of Caddy) means listing both, because the walk stops at the first address it
cannot name.

**What listing costs and buys.** Every address-based control keys on the header value, so a range
containing strangers lets them choose the address your sign-in cap, allow list and request log use.
List the proxy's arrival address, not the planet: a single `/32`, not `0.0.0.0/0`. The list is
security posture (#279, #443), which is why `POST /admin/api/v1/config` refuses a config document
that *adds* an entry without an acknowledgement, while one that clears it applies.

**Check it in two requests.** Send one call through the proxy, then read what the router kept:

```bash
curl -sS https://router.example.com/v1/models -H "Authorization: Bearer $LR_KEY" -o /dev/null
curl -sS -H "Authorization: Bearer $ADMIN_TOKEN" \
  "$BASE/admin/api/v1/analytics/requests?limit=1" | jq '.items[0].client_ip'
```

Then send a forged chain through the same proxy and confirm it changed nothing:

```bash
curl -sS https://router.example.com/v1/models -H "Authorization: Bearer $LR_KEY" \
  -H 'X-Forwarded-For: 8.8.8.8, 1.2.3.4' -o /dev/null
```

The logged row still names your real address. If it reads `8.8.8.8`, the entry being believed is one
the client wrote and the list needs fixing. Every row from different networks naming one address
means the proxy is not listed or the header never arrived. Caddy and Traefik write the header
themselves; nginx needs `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`. The router
reads the forwarded header, not `X-Real-IP`. A client reaching a published `:8000` directly is not
believed (#443), but it is still a second path to the engine tier: publish the port only to the
proxy, or bind the router to a network only the proxy can reach.

### TLS on this box: Caddy beside the router (#807)

For a VPS with no managed proxy, run Caddy as a second container beside the router:
[`self-host-https.md`](self-host-https.md) runs Caddy in one compose file and Caddy obtains, renews
and holds its own certificates. **This project ships no certificate provisioning** — no front-end
image, no ACME plumbing, and no `BUNCHA_AI_*` variable naming a domain or Let's Encrypt email (#807).

What that gives you:

- **Nothing must be ordered before the first start.** Caddy starts, requests a certificate, and
  serves once it has one — no nginx crash-loop waiting for a first certificate.
- **Streaming and WebSockets need no proxy lines.** Caddy flushes `text/event-stream` responses and
  upgrades `/tunnel` and `/v1/realtime` itself; response timeouts default to none, so a queued caller
  waits on `queue_wait_timeout_s` rather than the front end (§8 of [`docs/api.md`](api.md)).
- **`Strict-Transport-Security` is yours** (#444): Caddy redirects but sends no HSTS of its own; the
  guide's Caddyfile carries the line and `secprobe` reports whether it arrives.
- **Operators who deployed the removed `--profile tls`** lose their front end on upgrade — 80 and 443
  stop being served while `:8000` keeps answering. `self-host-https.md` § *If you upgraded from the
  `tls` profile* covers the move and the old `./certs`.

### Engines that authenticate with cookies (#972)

The router strips the browser's `Cookie` header from every outbound inference hop — on direct
connections and through the tunnel agent, which drops it again on its leg to the local engine. There
is no per-server opt-in: a cookie is the browser's credential for this router, and forwarding the jar
would hand a third party every cookie the browser holds for this origin. An engine expecting cookie
authentication needs a small front that rewrites the intended `Cookie` value into a credential header
the engine accepts (or the engine's own bearer/API-key auth). Put that rewrite at the engine boundary;
the router deliberately offers no `forward_cookies` switch or cookie allow-list.

## 4. Coolify (primary managed deployment)

> Walking through Coolify's UI screen by screen? [`deploy-coolify.md`](deploy-coolify.md) is that
> walkthrough, including failure modes that look like the router's fault.

Coolify runs the router as a service and its Traefik terminates TLS with a Let's Encrypt certificate,
so the router needs no front end of its own — deploy the plain HTTP router and let Coolify front it.

1. **Create the service.** Choose by **whether the Coolify host builds the image or pulls it** and
   **whether the deployment lives in git**:
   - *Docker Compose* from Git, pulling the image: point the resource at `deploy/compose.ghcr.yml`
     (**Build configuration → Docker Compose file location**). Creates an application; a version
     bump is a commit and the webhook pulls the new tag.
   - *Docker Compose Empty*: paste the same content into the compose field. Creates a service whose
     version pin lives in Coolify's UI; **Edit Compose File**, change the tag, redeploy.
   - *Docker Container*: a single container from an image reference typed into the UI.
   The deciding factor is whether the service declares `build:`. Coolify builds every service that
   does, and the root `docker-compose.yml` declares `build: Dockerfile.router` with a locally-tagged
   image — it is the build-from-source path for self-hosters with a shell. Pointed at it, Coolify
   becomes the build machine on a host nobody can log into, for an architecture that may not match.
   Add the registry under **Deploy → Private Container Registry**: username = the GitHub account
   owning the package, password = a **classic** personal access token with only `read:packages`. Name
   an **explicit version tag** (`ghcr.io/OWNER/buncha-ai:v0.2.1`), never `latest`, and confirm §5
   that the registry has that tag. A token that cannot see a private package yields `unauthorized`,
   surfacing as a deploy that never starts.
2. **Domain.** In *Domains*, add `https://router.example.com` and set **Internal port** to `8000`
   (the port inside the container). Coolify renders the pair as `https://router.example.com:8000`;
   forms may ask for the port as a suffix instead — same setting. If left at `80`, the proxy routes
   to nothing and the domain answers with no available server while the container is healthy. Only
   **one** public port is exposed; add no `ports:` mapping, which bypasses domain routing and exposes
   a second unauthenticated path to the panel.
3. **Environment.** Declare variables in compose the way `deploy/compose.ghcr.yml` does so Coolify
   builds its Environment Variables page. `${NAME}` becomes an editable variable; `${NAME:?}` marks
   it required, and Coolify refuses the deploy while empty.
   - `BUNCHA_AI_SESSION_SECRET`, `BUNCHA_AI_ENGINE_SECRET` — required (`:?`). Generate **two different
     values** with §2's command and record them with the §8 backup: they are not in the volume, and
     a database restored without the `engine_secret` that wrote it reports stored upstream keys as
     unreadable. Required because an empty `session_secret` boots with a throwaway key and every
     session dies at the next restart.
   - `BUNCHA_AI_PUBLIC_URL` — the public origin, scheme included and **no port**:
     `https://router.example.com`. It is what generated agent `wss://…/tunnel` commands and client
     snippets advertise; a bare hostname or stale port breaks tunnelling while the panel looks fine.
     Coolify's `SERVICE_URL_ROUTER` can supply it, and the Settings page edits it live (effective from
     the next generated command, no redeploy).
   - `BUNCHA_AI_COOKIE_SECURE` — defaults to `true` in the file, since this is behind Coolify's TLS
     proxy.
   - `BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME` / `_PASSWORD` — optional; blank is the same as unset, and
     first boot prints a generated admin password once to the container logs.
4. **Persistent storage.** SQLite lives here, so it must survive redeploys.
   `deploy/compose.ghcr.yml` declares named volume `buncha-ai-data` mounted at `/data`. Coolify
   parses compose-owned volumes into Persistent Storage (read-only there) and renames the Docker
   volume to `<resource-uuid>_buncha-ai-data`, so the volume is owned by the resource: deleting the
   service with volumes pruned deletes the database. Take §8's backup before deleting anything; if
   data must outlive the resource, add `external: true` and create it on the Coolify host first
   (`docker volume create buncha-ai-data`) so Coolify uses the declared name and a missing volume
   fails the deploy loudly. An instance still on `llm-router-data` needs §8's "Moving the database to
   a renamed volume": editing the name mounts a new empty volume while the database stays behind. On
   a *Docker Container* resource add a *Volumes* entry mounting a persistent path at `/data` instead.
5. **Health & graceful shutdown.** Coolify honours the image `HEALTHCHECK` (`/healthz`). On redeploy
   it sends `SIGTERM`; the app drains in-flight requests, flushes request logs and disposes the DB
   pool before exiting (§7). Set the stop grace period to ≥ 30s so long streams can finish.

Equivalent manual Traefik labels (Coolify injects these) are commented in `docker-compose.yml`. Which
families a client reaches is Traefik's decision — it listens on the entrypoints it is given, not the
container bind (§2's "Which families the listener answers on", #349).

---

## 5. The agent image (tunneled inference servers)

A tunneled inference server sits behind a firewall or NAT and makes only an **outbound** WSS
connection to the router — no inbound ports. Its image must be pullable by that host, so publishing
is part of the release.

GitHub Actions publishes both images from a release tag (#418) and from branch pushes named in the
workflow's family table — `dev` publishes `dev` (#420), `main` publishes `latest` (#943), and the
previous `main` build moves to `prevstable`. They live in **GHCR, private**; see
`.github/workflows/images.yml`. No manual build step: cutting the tag or pushing the branch is the
release.

```bash
# Builds Dockerfile.router and Dockerfile.tunnel for linux/amd64 and linux/arm64, and pushes
# ghcr.io/OWNER/buncha-ai and ghcr.io/OWNER/buncha-ai-tunnel at vX.Y.Z, vX.Y and stable.
git tag vX.Y.Z && git push github vX.Y.Z
```

`:dev` exists because a test box otherwise cannot see fixes until a release is cut. A `dev` branch
push produces three tags, none named `latest`:

* `dev` moves — a permanent reference for a test box.
* `dev-<sha>` is immutable — answers "which build was that" after `dev` moved.
* `dev-<UTC stamp>` (`dev-2026-11-26-1345Z`) is readable and sorts; it is the **commit's** UTC time,
  so both images built in one matrix carry the same stamp.

The same shapes come from any branch in the workflow's table under that branch's family name:

| Branch | Tags it publishes | Why the branch exists |
|---|---|---|
| `dev` | `dev`, `dev-<sha>`, `dev-<stamp>Z` | the ungated bleeding-edge line; the moving tag is what a test box points at |
| `main` | `latest`, `latest-<sha>`, `latest-<stamp>Z` (plus `prevstable` pointing at the previous `main` build) | the gated latest line; PR + required `checks / gates` + admin bypass off; only `main` cuts `v*` release tags |

Two properties matter and fail silently if lost:

* **A branch writes its own family and no other.** A branch missing from the table **fails the run**
  rather than defaulting to a family.
* **Nothing publishes until the ref reaches GitHub.** `origin` is Gitea and runs no Actions runner;
  `git push origin dev` publishes nothing. The push that builds is `git push github <branch>`. Ask
  the registry which tags exist rather than inferring from a green push:

```bash
curl -s -H "Authorization: Bearer <classic read:packages token>" \
  https://ghcr.io/v2/<owner>/buncha-ai/tags/list
```

Release tags publish `vX.Y.Z`, `vX.Y` and `stable` (since #423 fixed the `v` prefix; the moving entry
became `stable` in #1187 — while a release also moved `latest`, the next merge to `main` silently
re-pointed it at a non-release build, so the two channels could not both name one tag). The moving
channels, and who moves them:

| Tag | Moves when | Use it for |
|---|---|---|
| `stable` | a `v*` release is cut | users and the quickstarts: the latest release, and nothing between releases ever lands here |
| `latest` | a gated `main` push | test boxes that want fixes days before a release; PR + `checks / gates`, admin bypass off |
| `dev` | a `dev` push | the ungated bleeding edge |

A version tag (`vX.Y.Z`) is the pinned form of a release, and `vX.Y` tracks its minor line. `stable`
exists only from the first release cut after #1187 — until then the registry's newest release tag is
the closest thing, and the tag-list check below is the witness.

The publish run
itself verifies both packages' tags after the matrix and fails loudly if only one image landed — a
red **the registry has both packages** job means half-published, not rolled back; re-run the named
package/leg. It prefers the repository secret `PACKAGE_READ_TOKEN` (a classic `read:packages` token),
falling back to the run's `GITHUB_TOKEN` if needed.

Package renames create new packages because GHCR has no rename: #582 moved the name to `buncha-ai`
and #941 renamed the tunnel image from `buncha-ai-agent` to `buncha-ai-tunnel`. Things a host owner
needs to know: `buncha-ai-agent` names the retired package and receives no new builds.
`ghcr.io/OWNER/llm-router` still exists and pulls,
and `ghcr.io/OWNER/llm-router-agent` still exists and pulls, but nothing publishes to either;
a host pointed at one quietly stops receiving builds. Sharing is per package: a new package needs
its own access grant (`tunnel-agent.md` §2). Ask the registry which tags a package actually has.

The shipped default names this project's published repository:

```
ghcr.io/boristsr/buncha-ai-tunnel:latest
```

`latest` is a decision about *other people's machines*, not an oversight: a server owner pasting the
generated command will not maintain a version pin they cannot see the point of, and a stale pin fails
quietly weeks later as a server that will not come online. The cost is symmetrical: with `latest`,
the agent can be newer than the router that minted the command, so the tunnel protocol must stay
compatible across that gap, and "which build is that GPU box running" is not answerable from the
command alone. Both are fixable without a redeploy because `tunnel_image` is runtime-editable
(*Tunnel command & deployment*): pin it for answerability, or point it at your own registry (with a
host; a reference without one means Docker Hub). Since #1187 the release-owned moving tag is
`stable`, and one publish run writes the router and the agent together — a deployment that wants the
agent to move only with releases can set `tunnel_image` to `:stable` and the pair stays
version-matched. The old default,
`example-owner/llm-router-agent:latest`, was a Docker Hub name never published under any spelling; a
command built from it failed its pull and looked like the inference host's fault (#418). The router prints:

```bash
# WARNING: TUNNEL_TOKEN is passed on the docker command line: it stays in shell history,
# process args, docker inspect and /proc/<pid>/environ. Regenerate it if this host is shared.
docker run -d --name buncha-ai-tunnel --restart unless-stopped \
  --read-only --tmpfs /tmp \
  --cap-drop=ALL --security-opt=no-new-privileges --pids-limit=64 \
  -m 1g --cpus 1.0 \
  --add-host=host.docker.internal:host-gateway \
  -e ROUTER_URL="wss://router.example.com/tunnel" \
  -e TUNNEL_TOKEN="<shown once at registration>" \
  -e ENGINE_URL="http://host.docker.internal:8000" \
  ghcr.io/OWNER/buncha-ai-tunnel:latest
```

Run that on the inference host. The container runs on Docker's bridge network with hardening flags
and resource caps from `tunnel_memory_limit` / `tunnel_cpus`; a loopback `ENGINE_URL` is rewritten to
`host.docker.internal` (the same-host engine must listen on a bridge-reachable interface). An engine
bound only to loopback needs `--network host` and `ENGINE_URL=http://127.0.0.1:8000`; see
[`tunnel-agent.md`](tunnel-agent.md) §4. If the inference host cannot pull from the private registry,
log in first (`docker login ghcr.io` — username is the GitHub account owning the package, password a
**classic** personal access token with `read:packages`) or build locally with `Dockerfile.tunnel`. A
**fine-grained** token does not work here: its permissions have no package entry for GHCR pulls.
Because the package is private, that login is not optional and cannot be arranged from the router's
side; the token owner must be someone who can see the package. A GHCR package can be made public from
its own settings without rebuilding.

Everything a **server owner** needs — package access, what each registration field means, how the
generated command reaches a same-host engine, and realistic failure modes — is in
[`tunnel-agent.md`](tunnel-agent.md). This section is for whoever publishes the image.

**Direct-mode servers** (publicly reachable engines) need no agent: register them with connection
type *direct* and the engine's public URL, and the router dials them over HTTP. The address behind
that URL is checked when saved and re-asked on every health cycle (#289): if the host's DNS answer
moves somewhere forbidden, the server leaves routing with `address off` on its card and returns only
after being re-pointed and re-enabled by its owner. Storing an engine as an IP literal rather than a
name keeps that verdict yours.

---

## 6. Migrations

The container entrypoint runs `alembic upgrade head` before starting the router
(`BUNCHA_AI_RUN_MIGRATIONS=1` by default). Alembic is the production schema-migration path. At
startup [`schema_gate.ensure_schema`](../packages/router/src/buncha_ai/schema_gate.py) creates tables
and stamps the revision **only when the database file is empty**; otherwise it checks the file and
refuses to boot when a table or column this build needs is missing (#257). Cross-release upgrades
rely on the entrypoint step. To skip migrations (e.g. a read-only replica), set
`BUNCHA_AI_RUN_MIGRATIONS=0`; with them skipped, a build whose schema is ahead of the file refuses to
start rather than serving broken pages.

Run migrations manually against a mounted data dir:

```bash
docker compose run --rm buncha alembic -c packages/router/alembic.ini upgrade head
```

### Upgrade semantics and the bootstrap trap

The revision chain is single-headed and linear. `upgrade head` applies only revisions newer than the
`alembic_version` stamped in the file — a restart of the same image is a clean no-op, and a newer
release applies pending steps in order. The entrypoint's `set -e` makes a failing migration abort the
container before the app starts, so a bad migration surfaces as a failed deploy rather than a
half-migrated schema. Migrations complete in about a second, inside the image's 20 s healthcheck
start period.

Each revision applies only what is missing through
[`schema_migrations`](../packages/router/src/buncha_ai/schema_migrations.py) helpers (#257). So
`upgrade head` repairs a database whose newer tables already exist instead of dying with
`table sessionepoch already exists`, and `downgrade` leaves missing objects alone. Every object it
declines to touch is printed as `#257 skipped create_table on sessionepoch: already present`, so an
upgrade that did nothing is distinguishable from one that fixed the schema.

**Bootstrap trap.** A database built by the app's startup `create_all` code — running `buncha-ai`
directly against a production data dir, or a container booted once with
`BUNCHA_AI_RUN_MIGRATIONS=0` — has every table but no `alembic_version`. At boot, when the file holds every table and column this build
needs and carries no revision row, startup stamps it at the chain head and logs one
`schema_unstamped` warning rather than replaying the baseline `create_table` and dying with
`table modelpair already exists`. It is stamped, not migrated: nothing is added and no row is touched.

Stamp by hand only when the file is *not* what this build expects — an older schema you want under
migration management at its own revision rather than at head:

```bash
docker compose run --rm buncha alembic -c packages/router/alembic.ini stamp head
```

(`stamp head` claims the schema matches current code. For an older schema, stamp the revision matching
that release instead, then `upgrade head`.)

### A database behind the code refuses to boot

A router serving a schema behind its build answers `/healthz` and then 500s on the first query naming
a newer column — and the analytics routes that break are non-admin shapes (#106), so it reads like a
permissions bug. Startup now fails first, with the whole fix in the message: the revision in the
database, the revision this build needs, the command to run, and the database file to run it against.

```bash
# container: migrate the mounted volume, then start normally
docker compose run --rm buncha alembic -c packages/router/alembic.ini upgrade head
# bare metal: same command from the repo root, against ./data by default
uv run alembic -c packages/router/alembic.ini upgrade head
```

The message distinguishes three cases:

- **Behind head** — the stamped revision is on this build's chain and older than its head. Run
  `upgrade head`; tolerant revisions (#257) apply missing columns and skip existing tables. Startup
  does not migrate: a refusal changes no data.
- **A missing table or column** — the forward-filled state, caught even when the stamped revision
  looks fine, named table by table. `upgrade head` repairs it.
- **A revision this build has never heard of** — the database comes from a *newer* build; upgrade the
  build, not the database. Extra columns the models do not describe are warned about
  (`schema_ahead_of_code`) and served: the app never reads them, and §6's downgrade path is the way
  back.

Upgrades are forward-only: the entrypoint never runs `downgrade`. Rolling an image back against a
volume with a newer schema is not supported out of the box — the refusal above reports it, and the
supported path is stamping the older release's revision by hand (§ *Rolling a running instance back
to an older build*). Keep the service at one replica — SQLite is single-writer, and because the
entrypoint migrates before the app starts, a redeploy (old task stops, new starts) has no
concurrent-migration exposure.

**One replica is also what makes every rate guard hold (#244).** Each counts in a per-process
dictionary, so N replicas multiply an attacker's attempt budget by N — every figure in
`docs/security.md` §4 and §7 is stated for one process. The guards are named here by their setting
keys:

* the failed-sign-in guard and its coarse per-address cap — `admin/login_guard.py`,
  `login_ip_limit_per_min`;
* the `/v1` buckets — `proxy/ratelimit.py`, `rate_limit_per_key_per_min`,
  `rate_limit_per_ip_per_min`, `rate_limit_per_ip_unauth_per_min`;
* the sign-up throttle and whole-deployment sign-up budget — #290 `signup_ip_limit_per_min`,
  #452 `signup_global_limit_per_min`;
* the identify door's bound — #793 `key_identify_limit_per_min`;
* the password re-verification doors' bound — #954 `password_verify_limit_per_min`;
* the notification storm guard — `notify_rate_limit_per_min`.

Scaling out correctly needs shared guard and limiter state (an external store, or sticky routing to
one process), which is deliberately unbuilt. Starting more than one process — `uvicorn --workers 4`
or a gunicorn pre-fork — divides guard state and SQLite's single writer slot across processes. Two
caches are process-local and bounded: client-key lookup at ≤60 s (`docs/security.md` §2) and the
parked-owner gate at the same TTL. `tests/test_docs_currency.py` fails when a `*_per_min` setting is
added and this paragraph does not name it.

### Multi-worker deployments are refused at startup (#985)

The router is **one worker process per database**. Starting a second process against the same SQLite
file — `uvicorn --workers N`, a gunicorn pre-fork, or a second replica on the same volume — fails at
startup with `worker_lease_refused` naming the holder's pid, host, worker id and last heartbeat, and
exits before `/readyz` becomes ready or any background loop starts. A singleton `workerlease` row
(official migration `d9b3e7a1c5f2_worker_lease`) is claimed atomically, heartbeated every 2 s, and
deleted on clean shutdown. A crashed worker's heartbeat goes stale after 30 s and the next start may
take over. There is no override.

The refusal sentence names **both** halves of the reason, because the reason is a moving list (#1176
item 7): what #1176 has already shared across workers — the registry, the six fleet-loop leases, the
settings stamp, #839's admission-cache stamp — and what still forces one worker, which is the list below.
An operator who read only the first half would lift `uvicorn --workers` and get N queues, N slot counters
and N × `max_concurrent` on one engine; one who read only the second would keep waiting on work that is
already done. `tests/test_worker_lease.py` fails if the sentence stops naming both.

What breaks under N workers:

* **Settings reach every worker within one tick (#1176 stage 2).** A saved setting or credential used to
  take effect only in the worker that handled the write, and #529's revision counter — the thing that
  retires an outbound client built from an old timeout — was per-process too, so an engine credential, a
  timeout and a log level were true in one process and not in the other with no ceiling on how long that
  lasted. A write to `setting` now bumps a one-row `settingsepoch` stamp (official migration
  `a7d3e5b8c2f4_settings_epoch`) **inside its own transaction**, and every worker compares that stamp
  with what it has applied on its own 2 s tick, re-reading the whole document when they differ: the rows
  another worker wrote, and the rows it deleted, which restore to their env value here as they do on the
  process that reset them. #208's pair rule, #277's private-engine
  guard and #529's revision are re-applied by that reload, so a security knob cannot be off in one process
  and on in the next for longer than the tick.
* **Background work would run N times — six of the seven loops are leader-guarded now (#1176 stage 1).**
  Health checks, metrics snapshots, retention, the notification bus, the engine-key drain and pre-warm
  each run only while their worker holds that loop's `leaderlease` row, so a second process cannot
  deliver an alert twice, probe an engine twice, or contend with itself over `VACUUM`. The request-log
  writer is deliberately not guarded: it drains this process's own queue, so parking it behind a lease
  would strand rows no other worker can flush. The settings tick (#1176 stage 2) is unguarded for the same
  reason — applying settings is work on the process that has to obey them, so a worker standing by on a
  lease would be a worker ignoring the rows it is serving. The notification queue itself is still
  per-process, so guarding its delivery is not the same as delivering a standby worker's queued events —
  that belongs to a later stage of #1176. Boot one-shots (bootstrap admin, config seed, schema check)
  still repeat.
* **Rate and security budgets multiply by N.** Failed sign-in, `/v1` limits, sign-up budgets,
  key-identify, password re-verification, notification storm limits, realtime socket caps and the
  Argon2 semaphore are per-process. Key-cache and parked-owner windows are per worker too.
* **Admission and routing state cannot cross a process.** Fleet-wide queue waiters are in-process
  futures; slot counters admit up to N × `max_concurrent` on one engine; the single-model gate is
  per worker; warmth, residency, conversation identity, last-used and route-gap memory are
  per-process; connection pins are durable but buffered; scores are read at boot only; a tunnel
  agent's WebSocket lives in one worker, so another cannot route to that server. The fleet queue's
  shared-mode backend (#1176 stage 3, `routing/queue_backend.py`) now exists — `queueentry` and
  `slotreserve` rows, reserve-before-grab, award-on-release — but it is dormant groundwork: this
  refusal stays up, so it is never selected in production, and what it must settle before the
  guard lifts is the cross-process slot accounting listed in `SqliteQueueBackend`'s docstring (a
  granted waiter's slot return, the local-dispatch-versus-row-award race, the shared `queue_full`
  depth).
* **SQLite has one writer and N × 40 connections.** Every pool is per-worker while the writer stays
  one; `:memory:` is a different empty database in each process.

Keep one replica and use a front proxy or a single process for throughput; Path B/C multi-worker work
is #1176, whose first three stages have landed: a `workernode` registry naming every live process, a
`leaderlease` row per fleet loop (`health`, `metrics`, `retention`, `notify`, `engine-keys`, `prewarm`),
so those six run in exactly one worker however many are live, a `settingsepoch` stamp every worker
follows on its own 2 s tick, so a Save is the settings of every worker and not only of the one that took
the POST, and the fleet queue's backend seam (#1176 stage 3, `routing/queue_backend.py`) with its shared
`queueentry` / `slotreserve` rows — built and tested, but dormant while this refusal stands, because
`choose_backend` still selects the in-process no-op in every production boot. `GET /admin/api/v1/workers`
shows all of it (`docs/admin-api.md` § *Which workers are serving*).
The guards and admission state above are why the boot refusal stays until that ticket's later stages give
them a shared home. Two caches are bounded across
processes already: admission's read-set since #839 (a `cacheepoch` row bumps in the same transaction and
admission reads it before using a cached entry), and the settings object since #1176 stage 2
(`settingsepoch` bumps the same way, and each worker's 2 s tick re-reads the document from it —
`settings_epoch.py`, `tests/test_settings_epoch.py`).

**Upgrading onto the split secrets (#247)** changes no data: stored keys written before the split
report the session-secret-derived key id and keep reading under it, and `sessionepoch` starts empty
(epoch 0), signing browsers out once at upgrade. Then set `BUNCHA_AI_ENGINE_SECRET` if unset; the
startup drain re-encrypts those rows onto it. Until the drain runs, a stored key is coupled to the
session secret, so do not rotate the session secret first.

**The database filename** is `buncha_ai.db`. If an instance still has only `llm_router.db` and
upgrades to a build that includes #584, stop the router, rename the file and its sidecars yourself
(`mv llm_router.db buncha_ai.db`, plus `-wal` / `-shm`), then start.
Nothing renames `llm_router.db` automatically. Skipping that boots on a fresh
empty schema while history sits in a file nothing reads. A leftover `llm_router.db*` file is inert
and can be removed once verified. Cookie salts were renamed (#580), so that upgrade signs every
browser out once; client keys, tunnel tokens and stored engine keys are untouched. Gotify's event
filter key is `extras.buncha_ai_event` (formerly `llm_router_event`); only a custom filter matching
the old key needs retyping.

### Rolling a running instance back to an older build (#525)

Rolling the **image** back is supported. Rolling the **schema** back by dropping things is available
and almost never what you want: an older build never reads newer columns, so keeping them loses
nothing visible, while `alembic downgrade` deletes measurements and cannot be undone by redeploying
(coming forward recreates them empty).

Two rules in [`schema_gate.ensure_schema`](../packages/router/src/buncha_ai/schema_gate.py) decide
the operation:

| State of the database, as the older build sees it | What the older build does |
|---|---|
| Extra columns its models do not describe | warns once (`schema_ahead_of_code`, naming them) and **serves** — nothing it reads is absent |
| Stamped at a revision its own chain does not contain | **refuses to boot**, naming the revision, and suggests `alembic downgrade` |

So a rollback is one `UPDATE` to the revision row plus a tag change: stamp the revision the *older*
chain ends at, leave every column in place, and the older build's entrypoint `upgrade head` becomes a
clean no-op against a schema it treats as a superset. **Stamp first.** The older image cannot start
against the newer revision, so changing the tag first gives a crash-looping container and a deploy
that reads as a bad image.

**1. Back up, and take four things, not one.**

| What | How | Why this one |
|---|---|---|
| The database | the online backup in §8, run against the running container — or `python -m scripts.backup_sqlite` from a host that can read the volume, which verifies the copy (#604) | the only way back from a stamp you did not mean, safe while traffic flows |
| The configuration | `GET /admin/api/v1/config` saved to a file | the differential restore (§8) needs it, and it shows what the rollback changed |
| `BUNCHA_AI_SESSION_SECRET`, `BUNCHA_AI_ENGINE_SECRET` (and `_PREVIOUS` if set) | Coolify → service Environment Variables | they are **not in the volume**; recreating or moving the resource without them makes stored upstream keys unreadable (§8) |
| Which build is running now | `GET /admin/api/v1/build` with an admin token (#464) — `docker image inspect` for `org.opencontainers.image.revision` only where you have a host shell | gives "back" a starting point; the HTTP read works with no shell |

```bash
# the database, online, from inside the running container (§8)
docker compose exec buncha python -c \
  "import sqlite3; sqlite3.connect('/data/buncha_ai.db').backup(sqlite3.connect('/data/pre-rollback.db'))"
```

Coolify has no host compose file to run `docker compose exec` against; use
`docker exec <container> …` with the name on the resource's containers page.

**2. Read the revision before changing anything.** `GET /admin/api/v1/build`'s `db_revision` is the
same value (#464); with a shell or a container that will not answer HTTP:

```bash
docker compose exec buncha python -c \
  "import sqlite3; print(sqlite3.connect('/data/buncha_ai.db').execute('select version_num from alembic_version').fetchall())"
```

**3. Stamp back to the older build's head** while the newer build is still running (one row write;
SQLite's single writer absorbs it under `busy_timeout`):

```bash
docker compose exec buncha alembic -c packages/router/alembic.ini stamp <older-head>
```

Finish the tag change before that container next restarts: a restart of the newer build runs
`upgrade head` and stamps the file forward again, undoing your step. No data risk exists in that
window, but the stamp is not finished until the older build serves.

**4. Point the deployment at the older image and redeploy.** Name the **pinned** tag
(`<family>-<sha>`), not the moving tag, so a later push cannot change what "back" means. Pulling a
missing tag answers `manifest unknown` after a successful login (§5).

**5. Read the outcome in the logs and not only the UI.** Expect one `schema_ahead_of_code` warning
naming extra columns and no `SchemaSkewError`. Check `/healthz`, the dashboard, a server detail page,
and one proxied request per engine. `GET /admin/api/v1/build` (#464) should show the older
`commit_display` and the `db_revision` you stamped in step 3. Fewer Settings fields are the older
build's knob set, not lost configuration.

**What the older build does with state the newer build wrote:**

| Newer-build artefact | Older build's behaviour |
|---|---|
| Extra columns on `requestlog`, `response_state`, `clientkey`, `servermetrics` | warns once and never reads them; they stay and are read when the newer build returns |
| Request rows written by the newer build | ordinary rows — history stays readable across the rollback |
| A `Setting` row naming a knob the older build does not have | skipped when loading; a save on the older build never deletes a key it has never seen. Inert — the older build runs its own default for that behaviour, so a cap raised on the newer build is not in force |
| A knob renamed between the two builds | the older build cannot see the new name and answers to the old one. Write down the value you want in force before crossing a rename |
| New columns as read by newer tooling (e.g. `python -m scripts.queue_guard`) | not a verdict: rows the older build writes have `NULL` there, meaning "never asked", not "nothing happened" |

**Coming forward again is the ordinary upgrade.** Point at the newer tag, redeploy, and the
entrypoint replays the revisions between the two heads through the #257 helpers, skipping existing
columns and stamping the new head.

**`alembic downgrade <revision>` is a real command and not this procedure.** It drops columns and
therefore the residency-bound, displacement, chain and error-window measurements those builds wrote.
Run it against a copy of the §8 backup if you want to see what it does. Which build a pinned tag
contains is settled against the commit, not the timestamp suffix (the stamp is the built commit's
time); `GET /admin/api/v1/build` reports the serving build,
`docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}'` an
unstarted image.

### Build identity (#464)

Three surfaces answer "which build is this", and only one is specific:

| Surface | What it says | Why |
|---|---|---|
| `GET /healthz`, `GET /readyz` | `{"status":"ok"}` / `{"status":"ready"}` — nothing else | an unauthenticated caller learns the router is up, not what is running |
| `/openapi.json` → `info.version` | the **product** release number (`0.2.1`) | coarse on purpose: a schema version, not a revision |
| `GET /admin/api/v1/build` | commit, image tag, Actions run, build time, and database Alembic revision | admin credential required |

The split is deliberate: a public build string names the exact vulnerable build to an attacker before
they hold a credential, while an operator auditing a deployment needs the revision from outside the
host. `docs/admin-api.md` § *Build identity* documents the fields.

The identity is written **at build time**, making it a fact rather than a claim:

- The publish job passes its checkout SHA, publishing tag, run URL and build clock to the image build
  (`GIT_COMMIT`, `GIT_BRANCH`, `IMAGE_VERSION`, `IMAGE_REF`, `BUILD_URL`, `BUILD_TIME`, `GIT_DIRTY`).
- `Dockerfile.router` bakes them into `/app/build-info.json`; `Dockerfile.tunnel` bakes the same
  values at the same path in its image (#626 — each container has its own `/app`). A build given no
  `GIT_COMMIT` — a plain local `docker build .` — bakes nothing, so no identity has an empty commit.
- `buncha_ai/buildinfo.py` reads that file and `GET /admin/api/v1/build` serves it with
  `source: "baked"`.

Two weaker sources, each honest about it:

- **`source: "runtime-git"`** — running the repository directly (`uv run buncha-ai`). The commit is
  read from checkout `HEAD`, following a linked worktree's `gitdir:` pointer; `dirty` is `null`
  because a checkout cannot know about uncommitted edits at runtime.
- **`source: "unknown"`** — nothing baked, no checkout. Typed fields are `null` and `commit_display`
  is the literal **`unknown git`**. An honest "we do not know" beats guessing from the product
  version or reporting a previous build's digest.

To stamp a package this project did not build, write JSON where the router will find it and point
`BUNCHA_AI_BUILD_INFO` at it (default `/app/build-info.json`):

```bash
printf '{"git_commit":"%s","git_branch":"%s","built_at":"%s","dirty":false}\n' \
  "$(git rev-parse HEAD)" "$(git rev-parse --abbrev-ref HEAD)" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  > /var/lib/buncha-ai/build-info.json
```

Unknown keys are ignored and an unparseable file is discarded with a `build_info_malformed` line — a
half-read stamp is a fabricated one. `source` tells a reader which of the three it was. A Change
Request's "version the box answers now" line quotes `commit_display`, or `image_version` when
published; `image_digest` is `null` on a published image (the stamp is written during the build), so
compare the platform digest against `image_ref` for "same tag, different bytes".

**The tunnel agent's build is a different kind of fact (#626).** `Dockerfile.tunnel` bakes the same
stamp, and the agent reads it at start and puts it in its `hello` frame, so the server card shows
**`agent <build>`** for a connected server. That value is **telemetry, not attestation**: it was
written by the machine it describes and anyone controlling the container controls it. The router's own
stamp came from the builder and may settle a question; an agent's report may settle nothing — no
routing decision, admission refusal or gate consults it, and `tests/test_agent_build_report.py`
fails if a routing or admission module starts importing it. An agent whose image carries no stamp
reports `unknown`; a connection whose agent predates the field shows no tag rather than an empty one.

---

## 7. Health, readiness, and graceful shutdown

- `GET /healthz` — liveness: `200` whenever the process is up (stays `200` while draining). Used by
  the Docker `HEALTHCHECK` and Coolify health checks. Carries **no** build or version information,
  deliberately.
- `GET /readyz` — readiness: `503` once shutdown has begun, so front proxies stop sending new
  traffic while the app drains.
- On `SIGTERM`/`SIGINT` the lifespan sets a draining flag, stops startup background loops (the
  health-discovery loop — one loop, since probing `GET /v1/models` is also discovery (#232) — metrics
  snapshots, request-log writer, retention pruning, notification bus and upstream-key drain, #247),
  flushes buffered request logs to SQLite, and disposes the engine pool. Give orchestrators a **≥ 30s**
  stop grace period so in-flight inference and SSE streams finish.

**A restart of the router is not a fleet event (#703).** A tunnel server's liveness is its WebSocket
(§5, §11 of the routing guide), so restarting drops every tunnel link and agents reconnect a few
seconds later. Neither half is announced twice:

- **The link this process ended.** uvicorn closes every tunnel with close code **1012 (service
  restarted)**; the tunnel handler mutes that resulting `offline` event. Any other close — dropped
  socket, heartbeat silence — is genuinely gone and announced.
- **The link this process inherited.** At startup the router remembers tunnel machines whose rows
  had connected at least once before it began and mutes the first return of each (not asking whether
  the row said `online`, since status is what a restart makes untrustworthy).

The status **write** is never muted: the row records what the link is doing, and every muted event
still logs `notify_status_muted_after_restart` with `cause` (`websocket_1012` /
`inherited_at_startup`). Two accepted costs: a machine already down when the router restarted gets
no notice for its first return in the new process; a force-killed router (tasks cancelled before any
close code) announces its machines going offline, which is the honest reading of a kill.

**Every health flip writes its own named line (#739).** Every real health-status transition writes
exactly one `server_health_changed` line carrying machine id and name, old and new status, `cause`,
and what that cause knows. Causes: `probe_failures` (with `consecutive_failures` and `threshold`),
`discovery_recovery`, `nested_router_refused`, `tunnel_link_up` / `tunnel_link_down` (`close_code` on
the down edge), and `explicit_write`. The line is the record; a notification is only delivery. Grep
`server_health_changed` beside a machine id to answer "when did this server's health change, and
why" without the request ledger.

**Measuring an outage across a restart (#623).** `/healthz` keeps answering `200` until the process is
told to stop — including while draining — so the last healthy outside probe is before `SIGTERM` and
the first unhealthy one is when the orchestrator removes the container. A fast deploy call is not
evidence about the outage; a recreate can land twenty seconds later. A poller that stops after N
healthy probes exits before the gap. Run for a fixed wall clock and report first-non-`200` and
first-`200`-back from the log.

---

## 8. Backup and restore

Everything durable lives in `BUNCHA_AI_DATA_DIR`, and one thing durable does not:

| What | Where | Does a copy of the data directory cover it? |
|---|---|---|
| The database | `$BUNCHA_AI_DATA_DIR/buncha_ai.db` (+ `-wal` / `-shm`) — SQLite in WAL mode | yes, and the only safe way to take that copy is SQLite's online backup (§"Taking the backup"), not `cp`: a WAL database copied under a running writer is neither the old state nor the new one |
| The first-boot seed | `$BUNCHA_AI_DATA_DIR/config.yaml` | yes, though it is a seed and not the running configuration — settings, servers and profiles live in the database and export separately below |
| The two signing secrets | `BUNCHA_AI_SESSION_SECRET`, `BUNCHA_AI_ENGINE_SECRET` (and `_PREVIOUS` if set) — the **environment**, not the volume | **no.** A backup of the directory plus the loss of these two variables is a copy nobody can restore: every stored upstream engine key in it is unreadable and every session cookie invalid |

### What counts as a backup (#604)

Four rules, each one a maintainer ruling on that ticket:

1. **A machine-level backup is the floor, not the requirement.** A VM or host snapshot (Proxmox
   backup, hypervisor image, block copy of the disk) makes the *machine* recoverable. It is not this
   application's backup: it returns the database only as part of a whole machine, as of the snapshot
   instant, and nothing about it can be checked before you need it. Every deployment must **also**
   hold an application-level copy of `buncha_ai.db`.
2. **Every deployment holding a database is in scope — by data class, not by which machine is
   called production.** A single-machine install, a development router that writes `requestlog`, a
   box holding one server entry somebody spent an afternoon on: if the file holds rows you would
   miss, it needs a backup.
3. **The restore procedure in this section is required as written — and no deployment of this
   router has ever rehearsed it.** The procedure is written in full, and its checkable part is
   checked by `buncha-ai restore-preflight`; nobody has run the whole sequence end to end against a
   real backup (#604 decision 3).
4. **An off-host copy is optional, and this is what its absence costs.** A backup on the same volume
   as the database survives a bad write, a mistaken delete, and a migration you wish you had not
   applied. It does not survive the volume: **host loss, disk loss, and a delete that took the
   directory** take the database and its backup together. Copying the verified dump to a second
   location closes those three, and nothing else.

### Taking the backup

Which recipe you can run depends on whether you have a shell that can read the data directory.

| How you reach the machine | The recipe | What that route cannot do |
|---|---|---|
| A host with this repo checked out and a path to `$BUNCHA_AI_DATA_DIR` — bare metal, plain `docker compose`, or the container host itself | `python -m scripts.backup_sqlite` below: the whole chain in one command | nothing; this is the full rule |
| Only a container exec, with no repo in the image — `docker compose exec`, a Coolify exec, any platform whose terminal lands inside the container | the two commands further below: the online dump, then `buncha-ai restore-preflight` on it | retention. Nothing prunes, and a schedule rewriting one fixed name beside the database eventually fills the volume that holds it |
| No shell at all — the machine is reachable only through its tunnel agent | there is no recipe: nothing runs | **no backup exists on this route.** That is written on the record with what it costs, not left assumed |

Where the repo is present (bare metal, or any host with a checkout and a path to the data directory),
one command runs the whole chain:

```bash
uv run python -m scripts.backup_sqlite --data-dir /data                  # dumps to /data/backups, keeps 7
uv run python -m scripts.backup_sqlite --data-dir /data --keep 14 \
  --dest /mnt/nas/buncha-ai                                              # plus the optional off-host copy
uv run python -m scripts.backup_sqlite --skip-dump /data/backup.db       # audit a file you already hold
```

| Stage | What it proves |
|---|---|
| `dump` | SQLite's online backup against a live router: a consistent snapshot, the source opened read-only, a stamped filename, so no run overwrites a backup it did not just write |
| `verify` | `PRAGMA quick_check` on the copy, and that this application's tables are in it — a well-formed copy of the *wrong directory* passes `quick_check` perfectly |
| `preflight` | the packaged preflight (#287) run against the copy: schema revision, engine-key readability, row counts, how far back it goes |
| `off-host copy` | the dump copied to `--dest` and hashed on both sides — deliberately **after** the checks, so a dump this build cannot restore is never spread to a second location and kept there as if it were protection |
| `retention` | the newest `--keep` dumps kept in both locations; only files named `buncha_ai-backup-*.db` are ever removed |

The exit code is the verdict — `0` verified, `1` a stage failed (the report names which), `2` bad
arguments — because a schedule's log carries one number.

Inside a container there is no repo checkout: `Dockerfile.router` ships the virtualenv, the Alembic
scripts and the entrypoint, and `scripts/` is not in the image. The same run is two commands there:

```bash
docker compose exec buncha python -c \
  "import sqlite3; sqlite3.connect('/data/buncha_ai.db').backup(sqlite3.connect('/data/buncha_ai-backup.db'))"
docker compose exec buncha buncha-ai restore-preflight /data/buncha_ai-backup.db
```

The second is packaged because its sharpest check — whether *this* environment can read the engine
keys the file holds (#247) — needs the container's own secret resolution. That pair does no
retention: use a stamped name or run the script from the host that mounts the volume.

§6's rollback procedure starts with the same dump and also writes down the config export below, the
two signing secrets, and the revision the file currently carries.

Configuration (settings, servers, virtual models, model costs) exports as JSON/YAML via
`GET /admin/api/v1/config` and re-imports with `POST /admin/api/v1/config` (never secrets, users, or
logs — see `TechnicalPlan.md` §10.2). Re-importing with `?restore=true` (#286) is the
*differential* restore: it writes configuration back across the owner boundary and leaves history,
users and keys untouched.

A database backup is **not** restorable on its own: stored upstream API keys are encrypted under
`BUNCHA_AI_ENGINE_SECRET`, so the environment that produced them must still be in force (or that
value in `BUNCHA_AI_ENGINE_SECRET_PREVIOUS`). Restoring an old database after rotating the engine
secret leaves those servers answering `server_misconfigured` until keys are re-entered — and raise
the session epoch afterwards so restored cookies cannot be replayed (#247). The deletion vault (#293)
depends on `BUNCHA_AI_PII_SECRET`: rows written under a different value become unreadable, reported
as `409` naming the key id it wants.

### Before a deployment is called production (#604)

One line, filed with the deployment's own notes, that whoever takes it over can be asked for:

> **This deployment has a backup.** It runs **<what, and how often>**; the newest copy this build has
> verified is **<file, its timestamp, and the preflight verdict>**; a restore was last rehearsed
> **<date, or "never">**.

"The VM is snapshotted" answers the first clause with the floor rather than the requirement (rule 1).
The second clause cannot be answered from a machine image at all — nothing about it is verified until
a copy of the database is checked, which is what `python -m scripts.backup_sqlite --skip-dump <file>`
exists for. The third clause records the gap decision 3 states: no deployment of this router has
rehearsed a restore, so `"never"` is the honest answer right now.

### Which restore is the right tool (#286 vs #287)

| What went wrong | Use |
|---|---|
| A configuration change you regret — a cap, a node preference, a hidden model, a price, a capability declaration | `POST /admin/api/v1/config?restore=true` (#286). Configuration only: request history, users, passwords, client keys and tunnel tokens stay as they are. |
| The database itself — the file is lost or damaged, or the instance is being rebuilt on another machine | Replace `buncha_ai.db`, the procedure below. It takes history, users and keys back with it. |

The config route is deliberately *not* a backup: a file restore cannot fix configuration the backup
already contains wrong, and a config restore cannot repair a damaged database.

### Restoring a database backup

The durable state is one directory, so the restore is one file swap — with steps around the copy that
are easy to skip and each is a different failure. Run them in order:

1. **Stop the router.** SQLite here is single-writer (WAL, `busy_timeout=5000`, bounded connection
   pool, §2.3), so replacing the file under a live process leaves it holding a database that changed
   underneath it.
2. **Write down what is live now** — `GET /admin/api/v1/config`, `GET /admin/api/v1/engine-keys`,
   `GET /admin/api/v1/session-epoch`. A restore is irreversible; these answers tell you what it took.
3. **Check the backup before overwriting anything.** It ships as a subcommand of the router's own
   entry point, so it runs inside the container as well as from the repo:

   ```bash
   docker compose exec buncha buncha-ai restore-preflight /data/backup.db
   # bare metal: uv run buncha-ai restore-preflight data/backup.db
   ```

   It opens the file read-only (`mode=ro`), never opens the live database, and writes no database
   content, so it cannot damage a backup or a running deployment. A WAL reader registers its read
   marker in `-shm`; that is SQLite's own read path, holds no database content, and step 5 deletes
   the pair anyway. The report covers the schema revision against this build, engine-key ids its
   server rows name and whether *this* environment can read them, row counts, the newest timestamp
   (how far back you are about to go), and whether the `-wal`/`-shm` deletion is pending. It exits
   non-zero when the file cannot be read, its schema is behind this build, or a stored engine key is
   unreadable here — fix what it names before step 4.
4. **Replace the file**, keeping the backup as the backup: `cp /data/backup.db /data/buncha_ai.db`.
5. **Delete the `-wal` and `-shm` pair beside it.** A WAL and shared-memory pair written against the
   *replaced* database reconciles against a main file it was never written against; that is the
   classic corruption source and why the copy alone is not a restore.
6. **Align the engine secret (#247).** Rows name the key that encrypted them (`lrk1:<key-id>`), so
   if the backup's servers were written under a secret since rotated, put that value back in
   `BUNCHA_AI_ENGINE_SECRET` or list it in `BUNCHA_AI_ENGINE_SECRET_PREVIOUS` *before* starting. The
   preflight names the key ids; `GET /admin/api/v1/engine-keys` names the counts per id afterwards.
7. **Bring the schema forward before the app starts.** The container entrypoint runs `alembic upgrade
   head` before uvicorn (§6), so a container restart does this for you; a bare `buncha-ai` launch does
   not run migrations (§9) and #257's startup gate **refuses to boot** a schema behind the code —
   that is the migration step asking for itself, not a broken restore. Migrations read the same
   `BUNCHA_AI_DATA_DIR` and `.env` as the app, or you migrate the wrong database:

   ```bash
   uv run alembic -c packages/router/alembic.ini upgrade head
   ```

8. **Start the router**, then read `GET /admin/api/v1/engine-keys`. Any server still on a key id this
   environment cannot read answers `server_misconfigured` until its engine key is re-entered — the
   router boots anyway, because a router that will not start cannot be fixed from its own UI (#247).
9. **Raise the session epoch** — `POST /admin/api/v1/session-epoch`. Browsers signed in before the
   backup's point hold cookies the restored file still accepts; this makes them refuse to replay.
10. **Verify:** `/healthz`, the dashboard, a server's detail page, and one proxied request per engine.

**What a restore rolls back.** It returns users, accounts, passwords, client keys, admin tokens,
tunnel tokens, request history, pins and route-gap memory — and, in words, because none looks like a
bug from the restored dashboard:

- an account created after the backup **disappears**, with its servers and keys;
- a password changed after the backup **reverts**, and the sessions that change invalidated (#276)
  and admin tokens and client keys it retired (#288) come back valid — a restore can re-open
  credentials an operator deliberately killed;
- a rotated engine secret **reverts in effect** — rows name the old key id, so the environment must
  be back on that secret (step 6);
- **#243's audit rows roll back**, so an administrator's foreign edit made after the backup is gone
  from its owner's trail and the owner cannot see that the history itself was replaced. This is the
  sharpest consequence of a file restore;
- window analytics restart from the restored point, so a dashboard comparison reads as a collapse
  rather than a rewind;
- anything the retention job had pruned — request logs and server metrics older than
  `request_log_retention_days` — **comes back**; restore the file and prune again rather than
  restoring into a long-running instance;
- **the daily summaries come back with them** (#716). `requestdaystats` holds each pruned day's
  totals, so a restored file re-adds days already folded and deleted as raw rows, and the next
  retention run folds the restored rows on top. Read `GET /admin/api/v1/analytics/history` before and
  after and compare one day's `requests`: a day whose count grew has both readings. A day
  double-folded cannot be undone by deleting rows; restore the file and prune again;
- **deleted accounts' vaulted identities come back too** (#293). A row retention had purged is in the
  older file, so restoring it re-creates PII the router promised to delete — only the
  `BUNCHA_AI_PII_SECRET` in force at the backup's point can read it. Read
  `GET /admin/api/v1/users/{id}/pii-vault` after a restore to see what came back and when each row is
  due again, and hold or wait out the window rather than editing rows by hand. In a restored row,
  `addresses` are only the ones the ledger had committed when erasure ran, so an empty list is not
  evidence the account carried no traffic (#389, `docs/security.md` §2).

Back up before restoring if the live database is still readable: the online backup in this section is
safe while the router runs and is the only way back from a restore you did not want.

### The database file is bigger than the rows in it (#716)

Retention prunes and the file stays. `DELETE` returns pages to SQLite's free list, not the filesystem,
so a router that has pruned 30 days of traffic keeps a file the size of its busiest week. Two settings
and one route address it:

- `db_vacuum_interval_s` is how often retention rewrites the file so freed pages return. It runs only
  while **nothing is queued or in flight** (because `VACUUM` takes an exclusive lock), and only when
  free space is worth copying the file for. `0` leaves it to the operator.
- `POST /admin/api/v1/database/compact` runs the same housekeeping now and reports which of the two
  reasons declined (`traffic_in_flight` means retry later). It is admin-only because it can hold the
  database file.
- `PRAGMA optimize` and the write-ahead log fold run on every retention pass regardless; the `-wal`
  file is the other thing an operator notices growing.

In WAL mode `VACUUM` leaves the main file at its old size and puts the rebuilt database in the log.
The bytes return to the filesystem at the next checkpoint truncating the log, which the job does
immediately after the rewrite. If you vacuum with your own `sqlite3` shell, checkpoint afterwards or
`ls` will disagree.

### Moving the database to a renamed volume (#582)

The data volume was called `llm-router-data` before the product rename. Renaming it is a
**deploy-time** change: compose owns a volume by name, so changing the name mounts a **new, empty**
volume while the old one — holding the database — is left behind. Nothing treats that as damage:
`ensure_schema` creates and stamps tables in the empty file (§6), the container reports healthy, and
the panel opens with nobody in it. Copy first:

1. **Back up** with the online backup at the top of this section, and copy the file **off the volume**
   onto the host. A copy inside the volume survives a redeploy but not deleting the service.
2. **Stop the service.**
3. **Create the volume under the name the renamed compose declares** — on Coolify that is
   `<resource-uuid>_buncha-ai-data`, so create it before the deploy and Coolify uses the name it finds
   — and put the backup into it as `/data/buncha_ai.db`, following the restore steps from step 4
   (replace, delete the `-wal`/`-shm` pair, align the engine secret, migrate, start).
4. **Deploy.** The old volume still holds the original database, so rollback is putting the volume's
   name back in the compose file. Keep it until step 5.
5. **Delete the old volume** only after the new one has served real traffic.

The same steps apply when moving a deployment between hosts: the file is what matters, and the volume
is only what holds it.

---

## 9. Bare metal (`uv run`)

```bash
uv sync
cp .env.example .env          # set BUNCHA_AI_SESSION_SECRET and BUNCHA_AI_ENGINE_SECRET
uv run alembic -c packages/router/alembic.ini upgrade head
uv run buncha-ai             # serves http://:8000 — the default empty bind answers IPv4 and IPv6 (§2)
```

Run it behind your own nginx/caddy/Traefik for TLS, and set `BUNCHA_AI_PUBLIC_URL` /
`BUNCHA_AI_COOKIE_SECURE` accordingly. On a bare process the bind is the family boundary: an IPv6
client is refused unless `BUNCHA_AI_HOST` is empty or `::` (§2, #349). A container is not — its
published port answers both families either way.

### Manual (non-container) restarts

The container entrypoint runs `alembic upgrade head` before the app starts (§6), so container
redeploys never boot schema-skewed. A **bare `buncha-ai` launch does not run migrations**, and since
#257 it cannot boot skewed either: startup compares the file with what the build needs and refuses,
naming the current revision, the wanted revision and the command. Before that, a restart onto a
newer build could boot healthy-looking and then fail every health cycle with
`OperationalError: no such column: server.allow_nested_router`. The safe restart order:

```bash
lsof -ti:8000 -sTCP:LISTEN | xargs -r kill     # kill only the listener: bare -ti:8000 also matches
                                               # client sockets and can kill unrelated processes
uv run alembic -c packages/router/alembic.ini upgrade head   # BEFORE launching the new build
uv run buncha-ai
```

If the refusal names a revision this build's chain does not contain, the database is from a newer
build than the code you are starting (§6's refusal cases) — restore the newer image rather than
migrating backwards. `upgrade head` is safe against a file already at head (a clean no-op) and
repairs one half-brought forward, so it is always the right step before a restart (#257).

Then confirm the first health cycle (one `health_check_interval_s` after boot) logs clean —
`health_recovered` / `discovery_ok` per online server, no schema errors.

## 10. Telemetry export (OpenTelemetry) (#685)

The router can ship **logs, metrics and traces** to an OpenTelemetry collector over OTLP. It does
nothing until you point it at one: the pipeline is built inside the app factory, so a batch processor
with nowhere to send spawns a worker thread and reports export failures in every process that builds
an app — including the test suite. **An endpoint is the switch**: `OTEL_EXPORTER_OTLP_ENDPOINT`, or
one of its signal-specific forms below. `OTEL_TRACES_EXPORTER=console` alone is not the switch; with
no endpoint the default exporters have nowhere to go.

Nothing about the export is a `Settings` field, and there is no `BUNCHA_AI_OTEL_*` endpoint (ruled in
#685): a collector address is the same configuration for every service in a fleet. One name of this
repo's own exists — `BUNCHA_AI_OTEL_LOG_LEVEL` — as the privacy floor below.

### The variables this build reads

| Variable | Default | What it does |
| --- | --- | --- |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset | The collector base — `http://otel:4318` is the usual value — and the switch. Unset means off here, whatever the exporters would default to on their own. |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`, `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT` | unset | One signal's collector. A signal-specific endpoint wins over the shared one, as the spec says, and naming only one is configuration rather than a half-set-up. |
| `OTEL_TRACES_EXPORTER`, `OTEL_METRICS_EXPORTER`, `OTEL_LOGS_EXPORTER` | `otlp` | `otlp` sends to the endpoint, `console` prints to the router's stdout, `none` switches that signal off. An unrecognised word is treated as the default `otlp` and named once in the log as `otel_exporter_unrecognised`, with the variable and the value it read: a typo here is otherwise a deployment quietly printing spans to stdout. |
| `BUNCHA_AI_OTEL_LOG_LEVEL` | `WARNING` | The floor for exported log events: `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`, or `none` to drop the log signal and keep traces and metrics. |
| `OTEL_TRACES_SAMPLER` | `parentbased_always_on` | The spec's sampler set: `always_on`, `always_off`, `traceidratio`, and the `parentbased_` forms. A name this build does not know falls back to the default with one warning. |
| `OTEL_TRACES_SAMPLER_ARG` | unset | The ratio for the two `traceidratio` names. A value that is not a number falls back to `1.0` with one warning — traces at the full rate beat no traces. |
| `OTEL_SERVICE_NAME` | `buncha-ai` | What all three signals arrive labelled as. |
| `OTEL_RESOURCE_ATTRIBUTES` | unset | Extra resource attributes, `deployment.environment.name=lab` and friends. |
| `OTEL_PYTHON_FASTAPI_EXCLUDED_URLS` | `/healthz` and `/readyz` | Which paths produce no span, as a regex. The standard variable **replaces** the default instead of adding to it, so an operator who wants the probes traced can remove them. |
| `OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST`, `…_SERVER_RESPONSE` | unset | Opt in and the instrumentation puts named request or response headers on the span. Off by default; when on, the credential headers are always redacted (below). |

Everything else under `OTEL_EXPORTER_OTLP_*` — headers for an authenticated collector, timeout,
compression, TLS certificate — is read by the exporters themselves.

Two non-standard properties, stated so they are not discovered from a silent dashboard:

* **The transport is OTLP over HTTP with protobuf bodies.** `OTEL_EXPORTER_OTLP_PROTOCOL=grpc` changes
  nothing, because only the `otlp-proto-http` exporters are installed. The router logs
  `otel_otlp_protocol_unsupported` at boot.
* **`OTEL_SERVICE_NAME` beats `service.name` written inside `OTEL_RESOURCE_ATTRIBUTES`.** The
  specification says that order, but this build's `Resource.create` honours the reverse when handed
  both, so the router applies the precedence. Neither set still gives `buncha-ai` — otherwise
  `unknown_service:python` labelled every signal.

### What each signal carries

**Traces** are one server span per request from standard FastAPI/ASGI instrumentation: method, route,
status, URL, peer. The router emits no spans of its own, so a routing decision is a log event and a
request-log row, not a span. `/healthz` and `/readyz` produce nothing, because probes would dominate
a span index (§7).

**Metrics** are the four HTTP instruments of the same instrumentation: `http.server.duration`,
`http.server.active_requests`, `http.server.request.size`, `http.server.response.size`. Routing
state — queue depth, refusals by code, per-model latency, pin hits — is **not** exported as metrics;
it lives in the request log and Analytics page (#685 deferred a Prometheus scrape endpoint and CSV
export rather than rejecting either).

**Logs** are events the router writes through its own logger at or above `BUNCHA_AI_OTEL_LOG_LEVEL`.
Each event's fields travel as **attributes**, not one flattened string, so a backend can filter on
`server`, `model` or `key_id`. The log half is the router's own bridge because the router writes
through structlog's print logger, which never enters `logging`'s handler tree. The default floor
WARNING matters because the router logs routing decisions, warmth changes and health transitions at
INFO continuously. A Settings-page log-level change (#781) rebuilds the pipeline in place.

### What never leaves the process

* **Request and response bodies, and any text inside them.** #704's rule — the router never writes
  proxied text into any durable surface, table or log (`docs/security.md` §5) — holds for telemetry.
  The instrumentation is configured not to read bodies, and `tests/test_otel_export.py` sends a
  distinctive prompt through `/v1` and fails if it turns up anywhere in captured spans.
* **Header values, including client keys and the admin session cookie.** Capturing headers is a
  standard opt-in (`OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST` and its response twin),
  and the instrumentation's own sanitize default is *nothing*, so `.*` would put `sk-lr-…` into a
  span attribute. The router always passes its own redaction set (#274's, the one `redact_headers`
  uses) **merged with** the operator's, and `tests/test_otel_export.py` turns capture on with `.*` and
  fails if a credential shows up in a span.
* **uvicorn's access log.** It never enters the structlog chain, so it is not exported — also the
  privacy answer, since that line carries the full request target and query string which
  `logging_config.redact_url` strips elsewhere (#274).
* **Probe traffic**, by the default exclusion above.

### Shutdown flushes

A batch span processor holds finished spans for its schedule delay and a metric reader holds a
window, so graceful shutdown (§7) flushes and stops the exporters before exit. A deploy that skipped
this would lose the last few seconds — the part most likely to hold the failure being chased.

### Compose fragment

```yaml
services:
  buncha-ai:
    environment:
      OTEL_EXPORTER_OTLP_ENDPOINT: http://otel:4318
      OTEL_SERVICE_NAME: buncha-ai-edge
      OTEL_TRACES_SAMPLER: parentbased_traceidratio
      OTEL_TRACES_SAMPLER_ARG: "0.1"
      BUNCHA_AI_OTEL_LOG_LEVEL: INFO   # the router's INFO routing lines, deliberately
```

The router needs nothing from the collector and the collector needs nothing from the router beyond
port 4318; an exporter that cannot reach its endpoint logs and retries rather than failing the boot.

Anything answering an HTTP response slower than `slow_response_log_ms` (default **300 ms**) logs one
`slow_response` line with method, path, status and time-to-first-byte (#221) — where an admin page or
REST handler regression shows up, since those surfaces have no per-request log otherwise.
`PUT /admin/api/v1/settings {"slow_response_log_ms": 50}` tightens the guard without a restart. `0`
turns it off. Two surfaces are out of scope: long-lived streaming responses (the guard measures first
byte, not the stream) and the `/v1` proxy, whose durations the request log records.
