# Deployment

This runbook covers the three supported deployment modes from `ProjectRequirements.md`:
**Docker Compose** (recommended), **Coolify** (the primary managed deployment), and
direct **`uv run`** for bare metal. One small agent container runs per *tunneled*
inference server; publicly reachable engines are dialed directly by the router with no agent.

For the security posture and its hardening knobs (secrets, the direct-mode SSRF guard, log
redaction, the per-key rate cap, and TLS/cookie settings), see [`security.md`](security.md) — and
**§14 of that file is the settings reference**, every security-relevant setting with its default and
what the value decides, which is the table to read before changing one of them.

---

## 1. Build the images

Nothing here is usually needed: GitHub Actions publishes both images from a release tag to GHCR — cutting the
tag is the release — and from a branch push as that branch's own tag family, `:dev` for `dev` and
`:latest` for `main` (`:prevstable` names the previous `main` build) (§4, §5, `.github/workflows/images.yml`, #418, #420 and #525). This section
is for building locally — developing the image, or a deployment that cannot reach the registry.

Both images are built from the repo root with the same uv workspace.

```bash
# Router (the single public container)
docker build -f Dockerfile.router -t buncha-ai:latest .

# Agent (one per tunneled inference server)
docker build -f Dockerfile.tunnel -t buncha-ai-tunnel:latest .
```

The router image is multi-stage: a builder resolves the locked dependency set with
`uv sync --frozen --no-editable --package buncha-ai`, and the runtime stage carries only
the virtualenv plus the Alembic migration scripts. It runs as a **non-root** user
(uid/gid `10001`) and exposes a single port (`8000`).

---

## 2. Configuration

Copy the example env file and fill in **both** secrets (#247 — one for browser sessions, one for
stored upstream keys). A **third** secret is optional and only needed if you want a deleted account's
identity to stay readable for an abuse investigation (#293):

```bash
cp .env.example .env
# Generate a secret:
python -c "import secrets; print(secrets.token_urlsafe(48))"   # -> BUNCHA_AI_SESSION_SECRET
python -c "import secrets; print(secrets.token_urlsafe(48))"   # -> BUNCHA_AI_ENGINE_SECRET
python -c "import secrets; print(secrets.token_urlsafe(48))"   # -> BUNCHA_AI_PII_SECRET, optional (#293)
```

Every `Settings` field is read from an environment variable named `BUNCHA_AI_` plus the field name in
upper case — `queue_wait_timeout_s` is `BUNCHA_AI_QUEUE_WAIT_TIMEOUT_S` — and `.env` is read as a file
source with **unknown names ignored** (`Settings.model_config`). A misspelled variable therefore never
fails a boot: it silently does nothing, so check `GET /admin/api/v1/settings` after setting one.
`.env.example` is the annotated list of the variables an operator normally touches.

One footnote of history: this product had a different prefix before the rename (#579), and for the one
deploy that landed the rename the old spelling was still read, ranked below every name of this build, so
an instance that had not been renamed yet booted on the values its operator tuned instead of on
defaults. #584 deleted that bridge once the swap had been proven on the live deployments; a leftover
old-prefixed name is now ignored like any other unknown one.

Of the 151 settings fields, 126 are runtime-editable — settable on the Settings page or through
`PUT /admin/api/v1/settings` with no restart — and a key outside that set is refused with
`422 Unknown setting: <key>` (`admin/api.py`, whitelist `settings_runtime.py`).
`GET /admin/api/v1/settings` returns exactly the runtime-editable set, so it is also how you tell the
two apart. Everything else below is boot-only: change it in the environment and restart. (Both counts
move as fields are added — the registry and `config.Settings` are the truth, these numbers are a
signpost.) One runtime key carries a **credential** rather than a preference:
`notify_gotify_token` (#325), stored encrypted under `ENGINE_SECRET`, masked wherever the settings
surface reads it out, and never exported.

**Deploying code is a restart as well, including a template edit.** The admin UI's Jinja environment is
a `FileSystemLoader` with `auto_reload` left unset (`admin/web.py:182`), so Jinja's `follow_changes`
applies and a template whose file changed is re-read on the next render. A process left running across a
template change therefore renders the *new* markup with the globals and context its own older `render()`
supplies, and the result is `jinja2.exceptions.UndefinedError` on every page that extends `base.html`
while `/v1` and the admin REST API keep answering — the panel reads as an internal server error, not an
outage. That is how this machine's panel went to `500` for 3 h 43 m on 2026-11-07 (#380). Restart the
process when the code or templates move; leaving `auto_reload` on is deliberate, since it is what makes a
template edit visible without a restart during development.

The Settings page shows all 126 in cards grouped by what they govern (#205), with the rarely-tuned
ones — warm-guard timings, score weights, the residency planner and #344's eviction shadow, the
pin-displacement shadow (#352), #315's shared-backlog shadow, upstream timeouts, retention cadence
and the database compact interval (#716),
`slow_response_log_ms`, the notification bus's cadence and spike thresholds and a few more (#251) —
inside one collapsed **Advanced** card at the bottom. That tier is presentation only: all 126 stay
runtime-editable, stay
listed by `GET /admin/api/v1/settings`, and keep their tooltip naming the key and the variable below,
whether
or not the card is open. Every group splits the same way — the off switch stays on the default page,
the tuning constants go — so the Notifications card keeps its event switches and its provider fields
(`notify_disabled_providers`, `notify_servers` and Gotify's URL, which say who gets told and where,
plus the app token, which renders as its own masked control — #325) and loses its numbers.
A field that is *not* runtime-editable is env-only and appears nowhere on
that page. One of the runtime keys decides what language the pages themselves speak: `ui_locale`
(#353), on the Branding card, is the default for anyone who has not chosen a language of their own —
a `?lang=` on the URL wins, then an account's own choice on its Profile page, then the language this
browser was switched to from the top bar (#353's follow-up), then what the browser's `Accept-Language`
advertises. Only the
languages this build ships a message catalog for are accepted, so a browser asking only for a language
nothing ships changes nothing, and a language nothing ships renders
English rather than failing; `docs/development.md` § *Translating UI copy* is the pipeline that keeps
those catalogs current.

Which surface documents which key is a rule rather than an accident (#108's answer, written down by
#303): the Settings page carries the wording for the runtime keys, the table below carries the
boot-only settings an operator is expected to set, `.env.example` is a starter file and not an index,
and [`settings.md`](settings.md) is the exhaustive record — one row for every settings field, with its
variable, its default, where you change it and one line of meaning. That division is why this table is
allowed to be partial: the 20 runtime tuning constants with researched defaults (the warm guard's
timings, the score weights, the two upstream timeouts, the tunnel keepalive, the retention cadence and
two conversation-identity internals) are deliberately not listed here, because a guide that names them
reads as advice to move them and several of them degrade routing when moved.
A key absent from this table is documented in the reference, not unrecorded.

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

`agent_image` and `agent_container_name` are `tunnel_image` and `tunnel_container_name` as of #941, and the
rename is a **hard cutover**: no fold, no alias, no boot-time migration. The maintainer ruled it that way
because the software is not launched and one instance exists, so a shim would be debt bought for a single
`docker run`.

What that means on a box that had saved a value under the old names is bounded, and worth stating because
the alternative is the thing people fear. `_read_rows()` applies a stored row only when its key is a live
runtime setting or a named retirement, so a row left under `agent_image` is **inert, not fatal**: the router
boots, both tunnel settings show their new defaults, `PUT /settings` refuses the old name as an unknown
setting, and the Settings page never lists it. The same is true of `BUNCHA_AI_AGENT_IMAGE` in an `.env` —
Pydantic ignores an unpaired variable, so it configures nothing. The one real cost is that a pin someone had
chosen is gone without being re-chosen, so read your value off the old panel before the upgrade, or clear the
rows and re-save on the new one:

```sql
-- sqlite3 data/buncha_ai.db  (stop the router first; back up per §8)
DELETE FROM setting WHERE key IN ('agent_image', 'agent_container_name');
```

The key is the row's primary key and its value is JSON in `value_json`. Delete the rows before starting the
upgraded image if you want the Settings page to be the only account of what is set; leave them and they
simply never answer a read again.

### Which families the listener answers on (#349)

`BUNCHA_AI_HOST` is handed to `uvicorn.run` unchanged (`main.py:serve`), and uvicorn's standard path
is `loop.create_server(host=…, port=…)`. That one call is the whole answer to "does this router speak
IPv6": the value decides how many sockets the process ends up with, and therefore which families it
accepts. Nothing else about the router changes, and it still serves plain HTTP (#284).

Measured on this machine with three throwaway instances, each with its own data directory and a
`scripts/loadtest.fake_engine` behind it so the request reached admission and wrote a request-log row
(a refused request that never reaches admission records nothing):

| `BUNCHA_AI_HOST` | What the process binds | Who gets an answer | `requestlog.client_ip` |
| --- | --- | --- | --- |
| empty **(default)** | two sockets, one per family | both — 200 from `127.0.0.1` and from `[::1]` | `127.0.0.1` from a v4 caller, `::1` from a v6 one |
| `0.0.0.0` | one IPv4 socket | IPv4 only — `http://[::1]:PORT/healthz` is refused | `127.0.0.1` |
| `::` | one IPv6 socket | IPv6 only — `http://127.0.0.1:PORT/healthz` is refused | `::1` |

Two things in that table are the opposite of what you would expect:

* **`::` is not the dual-stack value.** Linux would make a v6 socket dual-stack
  (`/proc/sys/net/ipv6/bindv6only` is `0`), but asyncio turns that off on every IPv6 server socket it
  creates (`asyncio/base_events.py`, `IPV6_V6ONLY` set `True`). Binding `::` therefore gives an
  **IPv6-only** router and every IPv4 client gets a connection refused. The value that serves both
  families is **empty**, and uvicorn then prints `Uvicorn running on http://:8000` — that is the
  wildcard, not a typo.
* **A peer address is never the IPv4-mapped form.** Because each family is its own socket, a v4 caller
  on a dual-stack bind is logged as `127.0.0.1`, not `::ffff:127.0.0.1`. `net.py` still matches that
  mapped shape, because a trusted proxy's `X-Forwarded-For` can bring it in (#443): measured with the
  proxy listed and the allow list on `["127.0.0.1/32"]`, a forwarded `::ffff:127.0.0.1` was admitted and
  a forwarded `::ffff:8.8.8.8` refused.

**The default is the empty bind: IPv6 answers out of the box (#365).** It shipped as `0.0.0.0`, which
answered IPv4 only, and the case for widening it was weighed on 2026-11-07 and decided by the
maintainer: "i want ipv6 to be supported out of the box. there is no existing live deployments, so it's
a safe change to make now." The counter-argument that held it for a day was that an empty bind silently
widens what every existing deployment exposes on hosts whose operator may not want an IPv6 address
reachable at all (#281, #284's posture is written around the default) — true, and outweighed by there
being no deployment to widen. So the trade is recorded rather than hidden: **an operator who wants the
old behaviour sets `BUNCHA_AI_HOST=0.0.0.0`, and an operator who had `.env` carrying that value keeps
being IPv4-only after an upgrade**, because a value in the file outranks the default. `tests/test_ipv6_posture.py`
measures all three binds by actually binding them, so the table above cannot rot.

Where IPv6 actually arrives depends on what sits in front of the process:

* **A container needs no change.** Docker publishes a bare `-p 8017:8000` on both families and
  forwards to the container's IPv4 address: measured on Docker 29 with a container left on the then-default
  `0.0.0.0`, `http://[::1]:8017/healthz` answered `200` and `docker ps` listed both
  `0.0.0.0:8017->8000/tcp` and `[::]:8017->8000/tcp`. So the compose default already serves v6
  clients, and a front-end container published the same way inherits it: the Caddy service in
  [`self-host-https.md`](self-host-https.md) publishes bare `80:80` and `443:443` and answers both
  families with no configuration at all.
* **A proxy you configure yourself answers only the families you give it.** nginx needs its
  `listen [::]:443 ssl;`, Traefik its v6 entrypoint, and Caddy a `bind` directive narrowing it to one
  family to get this wrong; a front end listening on IPv4 alone refuses v6 clients however the router is
  bound. Everything else about the front end is unchanged
  (`docs/security.md` §8, §10).
* **`BUNCHA_AI_PUBLIC_URL` should name something clients can reach on the family they use.** It is
  what generated agent commands and links advertise, so a hostname is the safe form: neither
  `0.0.0.0` nor `::` is an address anybody can dial.
* **The tunnel agent needs no change.** It dials `ROUTER_URL` by hostname (§5), so on an IPv6-only
  router host its outbound connection resolves and connects over IPv6 by itself. There is no
  agent-side family setting to look for.

The guards already speak both families, with one asymmetry worth holding in your head: `ip_allowlist`
takes v6 addresses and CIDRs, but **entries are per-family** — `["::1/128"]` admitted the caller on
`::1` and refused the one on `127.0.0.1`, and `["127.0.0.1/32"]` did the reverse (both measured on the
dual-stack instance). Serve both families, allow both, and list both. The SSRF tiers
(`docs/security.md` §6) always block AWS's IMDS-over-IPv6 `fd00:ec2::254` and `100::/64` (#262) and
carve `::1` out of the reserved band, so an engine on the IPv6 loopback is savable under
`allow_private_engine_urls` (#302). The rate caps and the realtime guards bucket by whatever address
resolves (#212, #270), so a v6 caller is limited exactly as a v4 one is.

### First boot refuses a bad seed (#246)

The seed for the first admin comes from `BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME` / `_PASSWORD` or an
`admin:` block in `data/config.yaml`, and whoever writes either can write it wrong. Bootstrap used to
insert whatever it was given, so a typo could produce an admin whose username breaks the public model
id namespace (`ops/beta` makes that account's profiles address as `ops/beta/fast`, which no client can
resolve) or one whose password is a single character. It now applies the same rule sign-up, the
admin's create-user form and `POST /admin/api/v1/users` apply, and **fails closed**: nothing is
created and startup raises, naming the key and the minimum it broke:

```text
first-boot bootstrap refused to create the admin: BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME: Letters,
numbers, dot, dash, or underscore only — no spaces or slashes. Nothing was created; fix the named
key and start the router again.
```

A password that is too short names `BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD` (or
`data/config.yaml (admin.password)`) and quotes the minimum. The rejection is logged as
`bootstrap_admin_rejected` with the username and the reason, never the password. Because bootstrap
only runs when the user table is empty, this can never stop an instance that is already running — it
is a first-boot guard, not a startup gate. Generated fallbacks are untouched: no username still
becomes `admin`, and no password still generates `token_urlsafe(12)` and prints once to the console.

### What the seed file declares, and who can route what it creates (#26)

`data/config.yaml` is read on the **first boot only**, after the admin above exists, and each section
is guarded by its own table being empty — so a restart can neither duplicate a seeded row nor
overwrite one the instance has since acquired. It applies `settings`, `servers` and
`virtual_profiles` through the same appliers `POST /admin/api/v1/config` uses, so that route's rules
are the seed's rules too: additive, never deletes, an engine URL checked by the SSRF guard as it
stands. Prices and capability declarations are not seeded, because a first boot has no discovered
rows to attach them to.

A section of the wrong shape never stops the boot (#656): `settings` must be a mapping and each
of the other two a list, and a section that is neither is dropped, logged as
`config_seed_section_skipped` naming the section and the type found, and the rest of the file
still seeds. `POST /admin/api/v1/config` refuses the same document whole with a `422`, because
there is a caller watching that import and nobody watching this one — a file edited on the box
it seeds used to raise inside the applier, and uvicorn exited with `Application startup failed`.

One level down, the same rule per entry (#658): a server row naming `node_type: gpu`, a profile
naming a strategy that does not exist, or a price that is not a number is a value no applier can
parse, and it used to brick the boot the same way. That one entry is dropped — the file's other
rows say nothing about each other — logged as `config_seed_entry_skipped` naming the section,
entry, field and value, and the box boots on the rest. `POST /admin/api/v1/config` refuses the
whole document instead, naming every such field at once; both doors check values before anything
is applied, so a bad value no longer leaves the entries before it written.

The fields whose cast cannot fail are checked against a rule instead (#787). `bool()` accepts any
non-empty string, so `single_model_mode: "false"` in a seed file switched the flag ON — and stamped
it as human-owned, so inference no longer corrects it — and `model_selection: 5` raised `TypeError`
out of the same drop helper, which is `Application startup failed. Exiting.` again one field later.
A switch is therefore `true`/`false`, `0`, `1`, or empty; a model-name list must be a list of names.
A `name` longer than the bound the typed route declares — 120 characters for a server or a pool
(#1014) — or a `display_name` over 120 is a third such value (#788): the seed skips that entry, so
one over-long line in the file costs that row and not the boot.

A number that is not finite counts as one of those values too (#667), which is worth saying because
the door's check *is* the applier's cast, and a cast is exactly what cannot see it: `float("inf")`
parses, and `int(inf)` raises `OverflowError`, which the door did not catch. Measured with
`max_concurrent: .inf` on the second entry of an otherwise valid `data/config.yaml`, the box
answered `Application startup failed. Exiting.` with the traceback inside that very drop helper —
#658's own failure mode, one value later. `.inf` is also what `GET /config?format=yaml` writes for a
price that is already infinite, so a poisoned box's backup was the file that bricked the next one.

The section worth writing is a starter pool, which is the reason to seed a file at all:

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

Two facts about those entries, said here so an operator does not have to infer them:

- **`share_scope` is honoured when an entry creates the pool (#26).** The bootstrap admin owns
  everything the seed creates, so a pool left at the default `owner` scope is routable by that one
  account and by nobody else — an install that seeds pools and then shares none of them has
  produced nothing a second user can address. `all` makes `<admin>/fastest` routable by every
  account from the first boot. An entry that omits the field stays `owner`-scoped, which is what a
  file written before #26 means.
- **An entry never widens a pool that already exists.** On a first boot nothing does, because the
  table is empty; the same appliers back the import route, and a config document is an artifact
  people replay, so re-applying an old file must not hand a pool somebody has since narrowed back to
  every account. A narrowing (`all` → `specific` → `owner`) applies; a widening is skipped and
  logged as `config_profile_share_skipped`, naming whatever else the entry carried (#141's ladder).
  `owner` in an entry describes whose pool an export captured — it is never an instruction about who
  should own the row.
- **`strategy` and `entries` apply only when the entry names them (#301).** A seed or import entry is
  read per key, so the one-line edit an operator actually makes — "share this pool" — cannot empty
  the pool it was not touching: an omitted `entries` leaves the contents alone and an omitted
  `strategy` leaves the strategy. `"entries": []` still clears the pool, because writing the empty
  list is a decision rather than an omission. `GET /config` always exports both keys, so a document
  captured from the router re-declares them and stays a no-op when replayed.

Entries are concrete model ids (`<server>/<model>`, or a bare engine id) and are resolved when a
request runs, not when the file is read: an entry that matches nothing discovered yet contributes
nothing to a pool instead of failing it, so declaring pools before the fleet is online is normal.

### Rotating either secret (#247)

Two secrets, one job each, so a rotation is one incident with one remedy — and neither is a runtime
setting, so the environment is the only place to change them.

**The engine secret** (the one that encrypts every server's upstream API key):

1. Set the new `BUNCHA_AI_ENGINE_SECRET` and keep the old value in
   `BUNCHA_AI_ENGINE_SECRET_PREVIOUS` (a JSON list). Restart — nothing is logged out, and old rows
   stay readable while the old key is accepted.
2. Re-encrypt onto the new key: `POST /admin/api/v1/engine-keys/re-encrypt`, or "Re-encrypt stored
   keys now" on the Settings page. The background pass (`BUNCHA_AI_ENGINE_KEY_MIGRATE_INTERVAL_S`)
   and the startup pass do the same drain.
3. `GET /admin/api/v1/engine-keys` — or the Settings page's table — shows each key fingerprint with
   its row count and whether this router can still read it. Drop the old entry from the previous
   list only once its count is **zero**; restart again.

A server whose stored key names a key no longer accepted answers `500 server_misconfigured` naming
that server, its model discovery reports the same fault rather than going quiet, and the row is
recorded as `decrypt_failed` against that server. Such a row is never rewritten — re-encrypting needs
the plaintext, and dropping the key destroyed it — so the fixes are re-entering that server's engine
API key or restoring the secret in the previous list. The router still boots in that state: refusing
to start would make it unfixable from its own UI.

**The session secret** (the one that signs browser sessions, CSRF and flash cookies): rotating it
signs every browser out and invalidates CSRF tokens, and touches nothing else — stored upstream keys
are unaffected. Do it while the router is idle, or keep the old value accepted nowhere (there is no
accepted list for the signing half) and accept the sign-out.

To sign every browser out **without** changing a credential — a leaked admin password, a restored
database, or a rotation you want completed in one boot — raise the session epoch:
`POST /admin/api/v1/session-epoch`, "Sign every browser out now" on the Settings page, or a new
`BUNCHA_AI_SESSION_EPOCH` value in the environment. Client keys, admin API tokens and tunnel agent
connections keep working; only browsers are signed out, including the admin who triggered it.

### Names that look like settings but are not

Five `BUNCHA_AI_*` variables are read by things *other than* `Settings`. The first three are read by the
container entrypoint or by the build, so a bare `buncha-ai` launch ignores them entirely; the fourth is read
by the app but has no page control and no runtime door (#685); the fifth is Compose-only (#1100):

- `BUNCHA_AI_RUN_MIGRATIONS` — read only by the container entrypoint (`docker-entrypoint.sh:9-12`,
  default `1`), which runs `alembic upgrade head` before the app starts. It is not a `Settings` field,
  so `uv run buncha-ai` does not consult it at all — see §9 for why a bare restart must migrate by hand.
- `BUNCHA_AI_BUILD_INFO` — the path of the build-identity stamp this build wrote (§ *Build identity*
  below). Both published images bake it at `/app/build-info.json` and set nothing, so this name is only
  for a deployment that builds its own package and has to say where its stamp is. It is a path, not a
  setting: nothing about routing changes with it, and the Settings page does not show it.
- `BUNCHA_AI_TUNNEL_BUILD_INFO` — the same, for the tunnel agent's stamp (§ *Build identity* below).
  `Dockerfile.tunnel` bakes it at the same default path and `buncha_ai_tunnel/buildinfo.py` reads it; nothing
  on the router consults this name, and the router's name above does not point at the agent's file. It is
  likewise a path, and it changes nothing about routing.
- `BUNCHA_AI_OTEL_LOG_LEVEL` — the floor the OpenTelemetry **log** export applies to the router's own
  events, default `WARNING`, and `none` drops the log signal while traces and metrics keep running (§10).
  Not a `Settings` field on purpose: how much of a fleet's routing chatter leaves the building is decided
  once, by whoever writes the Compose file, and the export pipeline is built at app construction — before
  the settings surface exists — so a page control would promise a change nothing applies. This name is the
  router's own; every other variable in §10 is the standard `OTEL_*` one. It changes nothing about what the
  router *prints* — that remains `log_level` (#781).
- `BUNCHA_AI_HOST_PORT` — read only by `docker-compose.yml` for the host-side published port
  (`${BUNCHA_AI_HOST_PORT:-8000}:...`), never by the app; the app's own listen port field stays the
  container-side port (#1100).
- The landing page's repository link is the source-level constant `REPO_URL` (`config.py:21`),
  deliberately **not** an environment variable: it describes the codebase, so a fork repoints it in
  source and a running instance cannot be talked into pointing somewhere else.


### Model discovery has no interval of its own (#232)

There is no `BUNCHA_AI_DISCOVERY_INTERVAL_S` or `BUNCHA_AI_DISCOVERY_INTERVAL_SECONDS`, and there is
nothing to set: model discovery runs **on connect/reconnect** (a direct server's create, and a tunnel
agent's first connection) and **on the health cycle** — `BUNCHA_AI_HEALTH_CHECK_INTERVAL_S`, default
**60 seconds**, runtime-editable on the Settings page — because the health probe is `GET /v1/models`
per server and therefore *is* discovery. That cycle refreshes the model catalog, the engine fingerprint,
each model's load state, and the context length and capability flags a family publishes natively; what
it deliberately does not redo each cycle is listed in `docs/admin-api.md` §4.5.

To re-discover right now, without waiting for the next cycle — after loading or unloading a model, or
swapping a GGUF — use `POST /admin/api/v1/servers/{id}/refresh` (the **"Refresh models"** button on the
Servers page), which re-detects the engine family and re-reads every advertised model regardless of the
cadence.

One thing that cycle decides rather than reports: **`single_model_mode` (#98) is inferred once, at the
server's first fingerprint, and never again after a human touches it (#255)**. Engines that keep one
model resident have to serialise a server's slots to one model, and the router used to leave that to a
box on the card even when it had already detected the family. Inference runs on fingerprint cycles only
(the first successful one, and a forced refresh), only ever turns the flag **on** — a wrong *on*
silently serialises traffic that nothing absorbs, while a wrong *off* pays a swap window the warm guard
partly covers — and it needs evidence rather than a family name, so llama.cpp and oMLX, which publish no
load state, get nothing inferred. Their family defaults point opposite ways anyway: llama.cpp keeps one
model resident, oMLX keeps more than one up, and neither is worth acting on without an observation (#440). The verdict and the sentence behind it are shown on the server card and
reported by `GET /admin/api/v1/servers/{id}` as `single_model_inferred` and `single_model_evidence`.
That sentence is a snapshot of one fingerprint cycle, so the card prints the cycle's timestamp beside it
(`single_model_inferred_at`) rather than rewriting an older row's observation when a family is
reclassified — an already-fingerprinted server otherwise keeps stating a reason the router no longer
holds until its next fingerprint (#806).
Setting the flag by hand — the card's checkbox, a `PATCH`, an MCP call, or a config document that names
the key — is final: no later fingerprint touches that server's flag, and lowering an inferred flag is
ordinary editing. See `docs/admin-api.md` §4.4b for the rule per engine family.

The two dead names were removed rather than wired up: neither had a reader, neither was runtime-editable,
and neither appeared in `.env.example`, so an operator who set one was changing nothing while the
settings shape published at `/openapi.json` implied otherwise. `pydantic-settings` ignores unknown
variable names, so an existing deployment that still sets `BUNCHA_AI_DISCOVERY_INTERVAL_SECONDS` boots
normally — the variable is simply unused.


### Volume permissions (non-root container)

The router writes SQLite to `/data`. For a **bind mount** (`./data:/data`) the host
directory must be writable by uid `10001`:

```bash
mkdir -p data && sudo chown 10001:10001 data
```

A **named volume** (`buncha-ai-data:/data`) inherits the image's ownership automatically:

```yaml
volumes:
  - buncha-ai-data:/data
```

### A server capped in the thousands wants more file descriptors (#995)

A server's `max_concurrent` may be up to **4096** — the ceiling was raised from 64 so a metered cloud
provider can be capped at the concurrency it publishes (DeepSeek answers ~2500 at once) instead of being
either quarter-used or uncapped with `0`. Nothing is pre-allocated by the number: no queue depth, semaphore,
or array is sized from it, so naming 2500 costs nothing until 2500 requests are actually in flight.

What it does cost is **file descriptors**, and that is the one thing an operator has to set. The outbound
pool for one server is `max_concurrent + 8` connections (`proxy/transport.py::upstream_limits`; the 8 are
for health, warm, and benchmark probes that dial an engine outside the admission count), and each request in
flight also holds one inbound socket. A router with a 2500-slot server therefore wants roughly 5008 sockets
before anything else the process holds, against the common default soft limit of **1024**. Under that limit
the symptom is not a refusal, it is the router failing to open a connection — engine errors at exactly the
moment the machine is busy. Raise it for the container:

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

A router whose servers are all capped in the tens needs none of this; `0` (unlimited, #697) is still the
answer for "the provider's own limit is the engine's business", and it has the same descriptor consequence
without the router counting anything.

---

## 3. Docker Compose (recommended)

> Walking through a first deploy? [`self-host-http.md`](self-host-http.md) is that walkthrough with no TLS, and
> [`self-host-https.md`](self-host-https.md) the same path with Caddy beside the router on this box (#807).

Default mode — the router serves HTTP on `:8000`; put your own reverse proxy in front, or
expose it directly on a private network. A published container port is reachable over IPv6
whatever the container binds, so this needs no `BUNCHA_AI_HOST` change (§2's
"Which families the listener answers on", #349):

**Port names in Compose (#1100).** `BUNCHA_AI_HOST_PORT` is the host-side port Compose publishes and
`BUNCHA_AI_PORT` is the port the router listens on inside the container; the mapping is
`"${BUNCHA_AI_HOST_PORT:-8000}:${BUNCHA_AI_PORT:-8000}"`. An existing `.env` or shell that set
`BUNCHA_AI_PORT` as the *host* port should move that value to `BUNCHA_AI_HOST_PORT` — before the split,
a non-8000 `BUNCHA_AI_PORT` was already broken under Compose because the app listened on it while the
container side still expected 8000.

```bash
docker compose up -d buncha
docker compose ps            # healthcheck reports healthy once /healthz returns 200
```

Open `http://<host>:8000/` and log in (bootstrap admin, or register via an invite code).

There are **two compose files, and they answer different questions**. The root `docker-compose.yml`
builds from source and is what this section describes. `deploy/compose.ghcr.yml` declares the same
service by `image:` only — no `build:` — for a host that pulls the published image instead of building
it, which is what a managed deployment does (§4).

### What a front proxy does to the router's response headers (#281)

The router writes its own browser-facing headers — `X-Content-Type-Options`, `Referrer-Policy`,
`X-Frame-Options`, `Cache-Control: no-store`, and a strict `Content-Security-Policy` — in a middleware
mounted outside everything, so they are on the response before it reaches your proxy and a proxy passes
them through untouched by default. Three things are worth deciding on purpose:

- **Adding your own `Content-Security-Policy` is fine, and usually better.** A browser enforces two
  policies as their **intersection**, so a stricter front-end policy hardens the response rather than
  replacing the router's. What it must not do is add `'unsafe-inline'` to `script-src`, or add one policy
  and then `proxy_hide_header` the router's: that is the one move that makes the header decorative.
  Nginx's `add_header` inheritance has a related footgun — a `location` that declares any `add_header`
  stops inheriting the ones declared above it — so put your policy at the `server` level or repeat it.
- **Rewriting a value is a finding.** `secprobe` (#195) checks those four headers for their shipped
  values on a live run, so a proxy that rewrites `x-frame-options` or `cache-control` is reported. It
  cannot tell a *replaced* CSP from an *added* one — a probe reads one header value, not two — so if your
  front end replaces the policy, pin the expected value yourself. `buncha_ai/security_headers.py` is the
  source of the shipped policy and `tests/test_security_headers.py` asserts it.
- **The font is the one asset here with a long cache (#482).** `/static/fonts/*.woff2` — a megabyte of faces —
  leaves with `Cache-Control: max-age=31536000, immutable`; `style.css` and the scripts leave with no caching
  instruction, so they revalidate every time. Stripping the font's header puts a megabyte of revalidation back
  on the critical path of first paint; adding a long `max-age` to `style.css` is the mistake in the other
  direction, because those bytes change under their own name on every upgrade and a cached copy then outlives
  the release that changed them.
- **`Server` still gets advertised, by your proxy.** The router stops uvicorn's banner
  (`server_header=False`), which is the only header that names the software and release to go hunting
  for; nginx and Caddy add their own, so set `server_tokens off;` (nginx) or the equivalent if you want
  the deployment unadvertised end to end.

One collision to avoid: the router serves `/.well-known/security.txt` when `security_contact` is set.
ACME challenges live under `/.well-known/acme-challenge/`, so the usual TLS front-end config does not
overlap — but a `location /.well-known/ { … }` block that answers the whole prefix does swallow it.
Verify with `curl -s $BASE/.well-known/security.txt` after any proxy change, and run
`secprobe --base-url "$BASE"` (#195), which asks that path too and reports a page served there as a
finding.

### A front proxy that answers paths itself hides the probe (#445)

Measured on the live instance: `GET /etc/passwd`, `/etc/hosts`, `/dev/null`, `/proc/self/environ`,
`/proc/self/cmdline` and `/bin/sh` came back **`200` with no body**, carrying the proxy's own `server:` and
no `via:`. Nothing was disclosed — every one of those responses is `Content-Length: 0`, and a 225-path battery
found no file content anywhere — but a blank success is wrong twice over.

- **The probe never reaches the router,** so its request log has no row for it. Everything built on that
  ledger is blind to exactly the traffic an operator would want to see.
- **A `200` where a `404` is expected is what a scanner and an audit report record as a hit.** Proving these
  were empty took byte counts, `Range`, gzip and double-encoding by hand; nobody outside the deployment can
  tell that from a real local-file inclusion without doing the same work.

The rule is the part that can fail later, not today's behaviour: a front-end handler that can map a URL onto
a local path (`file_server` / `root` / `try_files` in Caddy, a `location` with a `root` in nginx) answers some
path it should have forwarded, and a later change to what that root holds decides what it serves. ACME is
the one legitimate case: whoever is getting the certificate must answer `/.well-known/acme-challenge/` on
port 80. Caddy answers it in its own handler, with no directory on disk to widen by accident; nginx answers
it from a webroot, which is what the `tls` compose profile did until #807 removed the profile. Either way,
keep it narrow — forward everything, and serve files only under a prefix you chose.

`secprobe` now asks this path group as its own section, so the shape shows up in the run's report instead of
being found by a scanner first: each blank answer is a finding, and the run's `server:` / `via:` tally names
which component wrote each response. See `scripts/loadtest/README.md` § Security probe.

### The client address your front proxy hides (#680, #443)

The router records the peer it accepted the connection from, and behind a front proxy that peer is the
proxy. One address decides all of it, because every address-based thing reads the same resolved value
(`net.client_ip`): the request log's **Client IP** column and the dashboard, the client IP allow list,
the per-address sign-in and sign-up caps (`login_ip_limit_per_min`, `signup_ip_limit_per_min`), the
unauthenticated rate limiter, and the realtime (#100) upgrade. So the first thing an operator notices
after putting a proxy in front is that the request log names one address for every caller — which is the
report #680 came from, and not a fault: it is what an untrusted header looks like.

`trusted_proxy_cidrs` — Settings → Security posture, **"Trusted proxies"**, empty by default — is the
list of front proxies whose `X-Forwarded-For` this router will read. Two rules decide the address, and
both are needed:

- **The peer has to be on the list.** A connection from any other address has the header ignored
  entirely, and its address is the TCP peer — which a caller cannot forge. An empty list therefore
  trusts no header at all, which is why empty is the default: a router reachable directly must not
  believe anything its callers type.
- **The chain is then read from the right.** Proxies *append* what they see, so the entry your own
  proxy accepted the connection from is the rightmost one, and anything a client typed sits to its
  left. Walking right-to-left and returning the first address that is not itself a listed proxy is
  what makes a forged leftmost entry unreachable. This is also what `$proxy_add_x_forwarded_for`
  leaves behind: it appends the real peer to whatever the client sent, so the client's invention is
  still there, and the only safe read is the one that starts at the end. The same is true when the
  proxy appends a **second header** rather than comma-merging: every `X-Forwarded-For` header is
  joined into one chain, in the order they arrived, before that walk begins (#965), because the
  caller's entry is the first header and the proxy's append is the last. There is deliberately no
  "trust the last N hops" knob — a count is wrong the moment somebody adds a CDN, and it fails open.

Entries are one address or CIDR range per line, the same shape as the client IP allow list, and the
same write-time validation: a typo is refused rather than silently matching nothing.

**uvicorn's own middleware is off, and it is the one thing that could put this page out of charge.**
uvicorn ships `proxy_headers=True`, and its `ProxyHeadersMiddleware` rewrites the TCP peer from
`X-Forwarded-For` whenever the connection comes from one of its `forwarded_allow_ips` — whose default is
`127.0.0.1,::1`. That happens before this app sees the request, so it is a second trust rule with a
default that names loopback: behind a same-host Caddy or Traefik, an empty list above would still
believe whatever the caller typed. `main.serve()` therefore passes `proxy_headers=False` (#982).
Measured on uvicorn 0.54.0 with a loopback bind and an empty list, that flag is the difference between a
request carrying `X-Forwarded-For: 8.8.8.8` reaching `net.client_ip` as `8.8.8.8` and reaching it as
`127.0.0.1`. Two consequences for an operator: starting the router with `uvicorn --proxy-headers`, or
setting `FORWARDED_ALLOW_IPS`, re-enables that rule and silently overrides the list here — do neither;
and if you never filled this list while your request log was naming real client addresses, those
addresses were uvicorn's doing, and the log goes back to naming your proxy until you list it. The one
thing that middleware was also doing for you is naming the **scheme** behind a TLS proxy, so the URLs
this router hands out — the tunnel agent's `ROUTER_URL` and the client-config base — now read
`X-Forwarded-Proto` under this same list (`net.client_scheme`, #982): listed proxy, advertised scheme;
unlisted caller, the scheme of the connection itself. `public_url` still wins over both.

**A worked Caddy example.** Caddy's `reverse_proxy` writes `X-Forwarded-For` without being told to, so
the whole configuration is the one line that names Caddy to the router:

```caddyfile
# Caddyfile
router.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

```bash
# The router, on the same machine: Caddy is the only peer worth believing. The address
# to name is where Caddy's connections arrive from, and that depends on how the router
# is published, not on where Caddy runs. The usual shape is a published Docker port
# (-p 127.0.0.1:8000:8000): Docker's userland proxy rewrites the source of every
# host-local connection to the bridge gateway, so loopback never appears as the peer
# and a 127.0.0.1/32 entry trusts nothing (measured 2026-12-24: request-log rows read
# the gateway address until the entry named it). Ask Docker for the gateway, then list it:
GW=$(docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}')
echo "BUNCHA_AI_TRUSTED_PROXY_CIDRS=[\"$GW/32\"]"   # the value is a JSON list, exactly as
# `BUNCHA_AI_IP_ALLOWLIST` takes one; the Settings page asks for the same entries one per
# line and stores the same normalized list.
# A router on the host network instead sees Caddy at loopback, and 127.0.0.1/32 is right.
```

Caddy in another container is the same edit with Caddy's own address instead of loopback — inside a
compose network that is its container address, which `docker inspect -f
'{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' caddy` prints; a range like the network's
`172.18.0.0/16` works too and is the wider of the two. Two proxies in a row (a CDN in front of Caddy)
means listing both, because the walk stops at the first address it cannot name: unlisted Caddy in front
of a listed CDN yields Caddy's address, not the caller's.

**What listing an entry buys, and what it costs.** Every address-based control now keys on the value
the header supplied, so a range that strangers sit inside is a range where they can choose the address
your sign-in cap, allow list and request log use. List the proxy's arrival address, not the planet: a
single `/32` — loopback on the host network, the bridge gateway through a published port, or one
container address — not `0.0.0.0/0`. The list is security posture (#279, #443) for that reason, which is
also why a config document that *adds* an entry is refused by `POST /admin/api/v1/config` without an
acknowledgement, while one that clears it applies.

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

The row that call logs still names your real address. If instead it reads `8.8.8.8`, the entry being
believed is one the client wrote, and the entry to fix is on this page. Every row from different
networks naming one address means the proxy is not listed, or the header never arrived. Caddy and Traefik
write it without being told — Caddy's proxy sets or augments `X-Forwarded-For`, `X-Forwarded-Proto` and
`X-Forwarded-Host` on every proxied request — while nginx has to be told:
`proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`. The router reads the forwarded header, not
`X-Real-IP`.

One deployment shape still matters even with the list correctly filled in: `docker-compose.yml`
publishes `:8000`, so a client that reaches the port directly is not behind your proxy. It is no longer
believed — that is what #443 changed — but it is still a second path to the engine tier, and the
cleaner deployment publishes the port only to the proxy, or binds the router to a network the proxy
alone can reach.

Measured on the live instance on 2026-12-13 with the front proxy listed: the last 500 request rows carry
**four distinct client addresses** — three hosts on one LAN/Tailscale subnet and one public address —
while the responses carry `via: 1.1 Caddy`. Real callers are visible once the proxy is named, and are
not before.

### TLS on this box: Caddy beside the router (#807)

For a VPS with no managed proxy in front of it, the answer is a second container, not a compose profile.
[`self-host-https.md`](self-host-https.md) runs Caddy beside this service in one compose file, and Caddy
obtains, renews and holds its own certificate. **This project ships no certificate provisioning at all** —
no front-end image, no ACME plumbing, and no `BUNCHA_AI_*` variable naming a domain or a Let's Encrypt
email (#807, maintainer: *"the project is complex enough without having to handle every which way people
want to handle certs"*).

What that removes, in the order an operator notices it:

* **Nothing has to be ordered before the first start.** The profile needed a first-certificate sequence,
  because nginx reads `ssl_certificate` at configuration parse and treats a missing file as fatal: the
  router came up healthy, nginx crash-looped, and the ACME challenge in step two had no web server left to
  answer it (#424). Caddy starts, asks for the certificate, and serves traffic once it has one.
* **Streaming and WebSockets need no proxy lines.** Caddy's proxy flushes as soon as the upstream answers
  `Content-Type: text/event-stream`, and `reverse_proxy` performs the upgrade to a bidirectional tunnel for
  `/tunnel` and `/v1/realtime` itself; its response timeouts default to none, so a queued caller waits on
  the router's `queue_wait_timeout_s` rather than the front end's (§8 of [`docs/api.md`](api.md)).
* **`Strict-Transport-Security` is still yours** (#444): Caddy redirects but sends no HSTS of its own, and
  the guide's Caddyfile carries the line. `secprobe` reports whether the header actually arrives.
* **An operator who deployed `--profile tls` loses their front end on this upgrade** — 80 and 443 stop being
  served while `:8000` keeps answering, which is easy to mistake for the router's fault. The move is in
  `self-host-https.md` § *If you upgraded from the `tls` profile*, including what to do with the old
  `./certs`.
* #426 (required profile-only variables were interpolated, and the whole file refused to parse, on a *no-TLS*
  deploy) disappears with the profile: there is nothing left to interpolate.

### Engines that authenticate with cookies (#972)

The router strips the browser's `Cookie` header from every outbound inference hop — on direct connections and through the tunnel agent, which drops it again on its leg to the local engine. There is no per-server opt-in: a cookie is the browser's credential for this router, not a credential an engine should receive, and forwarding the whole jar would hand a third party every cookie the browser holds for this origin.

An engine that expects cookie-based authentication therefore needs a small front (for example a proxy that rewrites the intended `Cookie` value into a forwarded credential header the engine accepts, or the engine's own bearer/API-key auth). Put that rewrite at the engine boundary; the router deliberately does not offer a `forward_cookies` switch or a cookie allow-list.

## 4. Coolify (primary managed deployment)

> Walking this through in Coolify's UI, one screen at a time? [`deploy-coolify.md`](deploy-coolify.md) is that
> walkthrough, including the failure modes that look like the router's fault and are not. This section is the
> reference for why each choice is what it is.

Coolify runs the router as a service and its Traefik terminates TLS with a Let's Encrypt
certificate, so the router needs no front end of its own — deploy the plain HTTP router and let
Coolify front it.

1. **Create the service.** Three Coolify paths work, and the choice is not "which one is right" but
   **whether the Coolify host builds the image or pulls it**, and **whether the deployment lives in git**.
   - *Docker Compose* from Git, pulling the image: point the resource at `deploy/compose.ghcr.yml`
     (**Build configuration → Docker Compose file location**), which declares `image:` and no `build:`.
     Creates an *application*; a version bump is a commit and the webhook pulls the new tag.
   - *Docker Compose Empty*: paste the same content into the compose field. Creates a *service* (Coolify
     stores the definition), so the version pin lives in Coolify's UI rather than in git, and no webhook
     applies — **Edit Compose File**, change the tag, redeploy.
   - *Docker Container*: a single container from an image reference typed into the UI.
   **What actually decides the outcome is the presence of `build:` on the service**, not which resource
   type you clicked. Coolify's compose deploy builds every service that declares `build:`, and the root
   `docker-compose.yml` declares `build: Dockerfile.router` with a locally-tagged `image: buncha-ai:latest`
   — it is the build-from-source path, written for self-hosters who do have a shell in front of them.
   Pointed at that file, Coolify is the build machine: on a host nobody can log into to read a build
   failure, building for an architecture that may not match. That is precisely what publishing from a tag
   (#418) removes, which is why there is a second compose file rather than a setting.
   Either way, first: add the registry under **Deploy → Private Container Registry** — username = the
   GitHub account that owns the package, password = a **classic** personal access token with the
   `read:packages` scope and nothing else — and name the image with an **explicit version tag**
   (`ghcr.io/OWNER/buncha-ai:v0.2.0`) rather than `latest`, so a redeploy cannot silently change build —
   and name a tag the registry has, which §5 shows how to check.
   Pulling a private package with a token that cannot see it answers `unauthorized`, and since that happens
   before the container exists it surfaces as a deploy that never starts rather than as an application error.
2. **Domain.** In the service's *Domains* setting, add `https://router.example.com` and set its
   **Internal port** to `8000` — the port *inside the container*, which is the Coolify field for it.
   Coolify stores and renders that pair as `https://router.example.com:8000`, and some forms ask for the
   port as a suffix on the domain instead; the two are the same setting. What matters is that it says
   `8000`: left at the default `80`, the proxy routes to a port nothing listens on and the domain answers
   with no available server while the container is perfectly healthy. Only **one** public port is exposed.
   Add no `ports:` mapping to the compose service — a published host port bypasses domain-based routing and
   puts a second, unauthenticated path to the panel beside the TLS one.
3. **Environment.** Do not type these into the *Environment Variables* page first — declare them the way
   `deploy/compose.ghcr.yml` does and Coolify builds the page for you. A `${NAME}` in a compose service's
   `environment:` becomes an editable variable on that resource, and Coolify passes the value it holds into
   the container; a literal `KEY: value` is passed but never appears as an editable variable, which is why
   the secrets are references rather than values. `${NAME:?}` marks it **required**: Coolify highlights it
   when empty and refuses the deploy until a value is entered.
   - `BUNCHA_AI_SESSION_SECRET`, `BUNCHA_AI_ENGINE_SECRET` — required (`:?`). Generate **two different
     values** with §2's command (`python -c "import secrets; print(secrets.token_urlsafe(48))"`) and record
     them wherever the §8 backup lives: they are not in the volume, and a database restored without the
     `engine_secret` that wrote it reports its stored upstream keys as unreadable. Required rather than
     optional because an empty `session_secret` does not fail: the router mints a throwaway one at startup
     and warns in the logs, so the panel works and every session dies at the next restart.
   - `BUNCHA_AI_PUBLIC_URL` — the public origin, scheme included and with **no port**:
     `https://router.example.com`. The internal port above is how Coolify reaches the container over its
     private network and is not part of the address a browser or an agent uses, so leaving `:8000` here
     makes the panel advertise a URL only the proxy host can reach. It is what the panel bakes into the
     agent's `wss://…/tunnel` command and into the client snippets, so a bare hostname or a stale port
     breaks tunnelling while the panel itself looks fine. Coolify's `SERVICE_URL_ROUTER` magic variable can
     supply it from the wildcard domain instead, and the Settings page edits it live — effective from the
     next generated command, no redeploy.
   - `BUNCHA_AI_COOKIE_SECURE` — defaults to `true` in the file, since this deployment is behind
     Coolify's TLS proxy.
   - `BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME` / `_PASSWORD` — optional; blank is the same to the router as
     unset, and first boot then prints a generated admin password once, to the container logs.
4. **Persistent storage.** This is where SQLite lives, so it must survive redeploys.
   `deploy/compose.ghcr.yml` declares it — a named volume `buncha-ai-data` mounted at `/data`. Coolify
   parses compose-owned volumes into its own **Persistent Storage** page (read-only there) and renames the
   Docker volume to `<resource-uuid>_buncha-ai-data`, which means the volume is **owned by the resource**:
   deleting the service with volumes pruned deletes the router's database. So take §8's backup before
   deleting anything, and if the data has to outlive the resource, add `external: true` to the volume and
   create it on the Coolify host first (`docker volume create buncha-ai-data`) — Coolify then uses the
   declared name unchanged, and a missing volume fails the deploy loudly instead of starting empty.
   A service created while the volume was still called `llm-router-data` needs §8's "Moving the database to a
   renamed volume": editing the declared name alone mounts a *new empty* volume and leaves the database behind
   in the old one, and the container looks healthy while it does that.
   On a *Docker Container* resource there is no compose file, so add a *Volumes* entry mounting a
   persistent path at `/data` instead (Coolify provisions host-persistent volumes).
5. **Health & graceful shutdown.** Coolify honours the image `HEALTHCHECK` (`/healthz`).
   On redeploy Coolify sends `SIGTERM`; the app drains in-flight requests, flushes request
   logs, and disposes the DB pool before exiting (see §7). Set the stop grace period to
   ≥ 30s so long streaming responses can finish.

Equivalent manual Traefik labels (Coolify injects these for you) are shown commented in
`docker-compose.yml`. Which families a client can reach this deployment over is Traefik's decision —
it listens on the entrypoints it is given — and the container's bind is not involved (§2's "Which
families the listener answers on", #349).

---

## 5. The agent image (tunneled inference servers)

A tunneled inference server sits behind a firewall/NAT and makes only an **outbound** WSS
connection to the router — no inbound ports are opened. Its image has to be pullable by that host,
which makes publishing it part of the release rather than an afterthought.

The images are published by GitHub Actions from a release tag (#418), and from a push to a branch named in
the workflow's family table — `dev` publishes `dev` (#420), `main` publishes `latest` (#943), and the previous `main` build moves to `prevstable`
— and live in **GHCR, private** for now; see `.github/workflows/images.yml`. There is no build step to run by
hand; cutting the tag, or pushing the branch, is the release:

```bash
# Builds Dockerfile.router and Dockerfile.tunnel for linux/amd64 and linux/arm64, and pushes
# ghcr.io/OWNER/buncha-ai and ghcr.io/OWNER/buncha-ai-tunnel at vX.Y.Z, vX.Y and latest.
git tag vX.Y.Z && git push github vX.Y.Z
```

`:dev` exists because the alternative was measured and is worse. A deployment that only ever pulls releases
cannot see anything until somebody feels the ceremony of cutting one, so on an instance used for testing,
fixes landed but were never visible — and `:latest` could not fix it, because `latest` is *whichever release
was tagged last*. Three tags come from a `dev` branch push, and none is `latest`:

* `dev` moves, which is what makes it usable as a permanent reference for a test box.
* `dev-<sha>` is the immutable one, for the question "which build was that" asked after `dev` has moved on.
* `dev-<UTC stamp>` (`dev-2026-11-26-1345Z`) is the readable one. A sha does not sort, so two dev tags lying
  side by side in the registry say nothing about which build is newer, and "has pulling `dev` actually moved
  this box" is exactly that judgement. The stamp sorts and answers "roughly when" without a `git log`. It is
  the **commit's** time in UTC rather than the build's wall clock, because the job builds both images in one
  matrix and a clock read per leg could land either side of a minute for a single commit.

The same three shapes come from any branch in the table, under that branch's own family name:

| Branch | Tags it publishes | Why the branch exists |
|---|---|---|
| `dev` | `dev`, `dev-<sha>`, `dev-<stamp>Z` | the ungated bleeding-edge line; the moving tag is what a test box points at |
| `main` | `latest`, `latest-<sha>`, `latest-<stamp>Z` (plus `prevstable` pointing at the previous `main` build) | the gated latest line; PR + required `checks / gates` + admin bypass off; only `main` cuts `v*` release tags |

Two properties of that table are the point of it, and both are silent failures if they are lost:

* **A branch writes its own family and no other.** `dev` belongs to `dev` alone because a deployed router
  reads `:dev` — a branch holding older code that wrote that name would roll production back through an Actions
  run nobody deployed. A branch missing from the table **fails the run** rather than defaulting to a family: the
  alternative is publishing somebody else's tags from a branch nobody meant to build.
* **Nothing publishes until the ref reaches GitHub.** `origin` is Gitea and Gitea runs no Actions runner, so
  `git push origin dev` succeeds and publishes nothing, and a tag pushed only to `origin` looks like a
  release that does not exist. The push that builds is `git push github <branch>`. Ask the registry which tag
  it has (the `curl` below) rather than inferring it from the push that went green in your own terminal.

A `dev` branch build deliberately does not take `latest`; only a gated `main` push or a release tag moves
`latest`, so "this router is on `latest`" still means the checks-passed line — and that string is the only one
an operator can be handed without a qualification attached to it.

What `:dev` does **not** buy is a version number *in the running app*'s public surface. The version stamped into the package is
whatever the tree carried when the build ran, so a `:dev` image of a tree whose last release was `0.1.1` answers
`0.1.1` at `/openapi.json` while running newer code. That is deliberate (§ *Build identity* below: the product
version is a coarse release number, not a revision, and the revision is not for an anonymous caller). The
revision is in the image twice over now. The image's own metadata carries it — a branch build sets
`org.opencontainers.image.version` to `dev-<sha>`, carries `org.opencontainers.image.revision` with
the commit, `org.opencontainers.image.created` with the build time, and a link to the Actions run that produced
it — so `docker image inspect` on the host that pulled it names the commit, the dev version and the build log.
And the container itself knows, because the same build baked it into a file the app reads: **`GET
/admin/api/v1/build`** names the commit from an administrator's credential, which is the half `docker image
inspect` could not reach — a Coolify deployment has no shell to run it in (#464).

The published tags are `vX.Y.Z`, `vX.Y` and `latest` from the release after #423, and **`v`-less before it**.
That is worth knowing before you name a tag, because it has already cost a deploy: `v0.1.0` and `v0.1.1` were
both published as `0.1.0` / `0.1` / `latest` and `0.1.1` / `0.1`, because the workflow asked for the prefixed
spelling with `prefix_pattern=v`, which `docker/metadata-action`'s `type=semver` does not recognise and silently
ignores. The attribute that does it is `prefix=v`. A pull of the documented spelling answers `manifest unknown`
after a successful authentication, which is a refused pull rather than a credential problem and looks like the
pulling host's fault. So the registry is the thing to ask, not the git tag:

```bash
curl -s -H "Authorization: Bearer <classic read:packages token>" \
  https://ghcr.io/v2/<owner>/buncha-ai/tags/list
```

The publish run asks itself that question now, so a human does not have to remember to (#625). A second
job runs after the matrix, derives the tag names this ref should have left, and reads that same endpoint
for **both** packages: `vX.Y.Z`, `vX.Y` and `latest` on a release, the family's moving tag and
`<family>-<sha>` on a branch. It exists because the question the metadata guards ask — "is the tag list you
just computed the one you wanted?" — cannot see a push that never arrived, and because the matrix runs with
`fail-fast: false`: router-published, agent-missing was a green run, and half a pair is the failure that
costs an inference host, which has the router's image and nothing to tunnel with. A red
**the registry has both packages** job therefore means *the release is half-published*, not *the release
failed*: the images that landed stay in the registry, nothing is rolled back or deleted — those packages are
what existing pullers need, and re-cutting a tag is the maintainer's call — and the job's own output names
the package and the leg to re-run. It reads the registry with the run's own `GITHUB_TOKEN`; if that is ever
refused, the fallback the maintainer approved in advance is a `read:packages` **classic** token as the
repository secret `PACKAGE_READ_TOKEN`, which the step prefers and works without. So the repository still
ships with no registry secret configured, and the guard does not depend on one existing.

The packages carry the product's name, and every rename here **created a new package rather than moving the
old one** — GHCR has no rename operation. Two have happened: #582 moved the product name onto `buncha-ai`,
and #941 renamed the tunnel image from `buncha-ai-agent` to `buncha-ai-tunnel`, because `agent` names too
many things to name a container. Things a puller needs to know about that. `ghcr.io/OWNER/llm-router`
and `ghcr.io/OWNER/llm-router-agent` still exist and still pull, as does the intermediate
`ghcr.io/OWNER/buncha-ai-agent`, but nothing publishes to them any more, so a host left pointed at one does
not fail: it quietly stops receiving builds, which is worse than an error. And every renamed package started
empty, so the tags it has are the ones this workflow has written since — naming a tag from an older package's
history is how `manifest unknown` comes back. Sharing is per package too, so the *Manage access* grant
`tunnel-agent.md` §2 describes was given on the package you pulled: a new name means asking for the new
package to be shared as well. The command above is how you avoid
both, and it is the only check that answers, for the same reason #423 gives.

The shipped default names this project's published repository, so a default install generates the command
below. Whether it *pulls* is a separate question, and today the answer is not yet:

```
ghcr.io/boristsr/buncha-ai-tunnel:latest
```

`latest` is published only by the release half of this workflow, from a `v*` tag (#525), and the renamed
packages started empty (#582, and again for this image under #941) — so until the first release under this
name they carry `dev` and `dev-<sha>`
alone, and the shipped default resolves to `manifest unknown` after a successful login. The tag safe to put
in *Settings → Tunnel command & deployment* before that release is `:dev`; the default becomes truthful on
its own when #585 cuts `v0.2.0` (#594).

`latest` there is a decision about *other people's machines*, not an oversight. This string is pasted onto
an inference host by someone who does not own the router and is not going to maintain a version pin they
cannot see the point of; a stale pin fails quietly, weeks later, as a server that will not come online. The
cost is symmetrical and belongs in the open: with `latest`, the agent can be newer than the router that
minted the command, so the tunnel protocol has to stay compatible across that gap, and "which build is
that GPU box running" is no longer answerable from the command alone.

Both are fixable without a redeploy, because `tunnel_image` is runtime-editable on the Settings page
(*Tunnel command & deployment*): pin it there for an operator who wants the answerability, and a deployment
on its own registry points it at that registry. The default is this project's published repository, not a
mirror of yours — and it has to name a host, because a reference without one is Docker Hub. It used to be
`example-owner/llm-router-agent:latest`, a Docker Hub name whose namespace Docker Hub rejects as written
(namespaces are lowercase) and which was never published under any spelling, so every generated command
failed its pull and looked like the inference host's fault (#418).

The router prints a copy-paste command like:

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

Run that on the inference host. The container runs on Docker's bridge network with hardening flags and
resource caps from `tunnel_memory_limit` / `tunnel_cpus`; a loopback `ENGINE_URL` is rewritten to
`host.docker.internal` (the same-host engine must listen on a bridge-reachable interface). An engine bound
only to loopback needs `--network host` and `ENGINE_URL=http://127.0.0.1:8000`; see
[`tunnel-agent.md`](tunnel-agent.md) §4. If the inference host cannot pull from the
registry, log in first (`docker login ghcr.io` — username is the GitHub account that owns the package,
password is a **classic** personal access token carrying `read:packages`) or build the image locally with
`Dockerfile.tunnel`. A **fine-grained** token does not work here: its permission list has no packages
entry that can authorise a GHCR pull, which is the one thing that surprises people who were told
fine-grained is the safer default.
**Because the package is private, that login is not optional, and it cannot be arranged for them from the
router's side**: the token's owner has to be someone who can see the package. That is tolerable while every
inference host is yours, and it is the first thing to revisit when the repository is open-sourced — a GHCR
package can be made public from its own settings without rebuilding or re-tagging anything.

Everything a **server owner** needs to act on that — being let in to a private package, what each field
of the registration form means, how the generated bridge-networked command reaches a same-host engine
(loopback `ENGINE_URL` becomes `host.docker.internal`, with `--network host` as the loopback-only
fallback), and what each realistic failure looks like from their side — is written up for them in [`tunnel-agent.md`](tunnel-agent.md). This section
stays the part only the person who publishes the image needs.

**Direct-mode servers** (publicly reachable engines) need no agent: register them with
connection type *direct* and the engine's public URL, and the router dials them over HTTP. The address behind that URL
is checked where the URL is saved and asked again on every health cycle (#289): if the host's DNS
answer moves somewhere the policy forbids, the server leaves routing with `address off` on its card and
comes back only when it has been re-pointed and its owner enables it. Storing an engine as an IP
literal rather than a name is what keeps that verdict yours — a name can be re-pointed by somebody
else's DNS, and the guard then refuses the row instead of dialling whatever it now means.

---

## 6. Migrations

The container entrypoint runs `alembic upgrade head` before starting the router
(`BUNCHA_AI_RUN_MIGRATIONS=1` by default). Alembic is the production schema-migration path: the
app adds no schema of its own to an existing database. At startup
[`schema_gate.ensure_schema`](../packages/router/src/buncha_ai/schema_gate.py) creates the tables
and stamps the revision **only when the database file is empty**, and otherwise checks what is there
and refuses to boot when a table or a column this build needs is missing (#257). The old
unconditional `create_all` created a release's new *tables* while leaving its new *columns* absent,
because `create_all` never `ALTER`s an existing table — so a skewed deployment looked healthy and
then failed per request. Cross-release upgrades rely on the entrypoint step. To skip migrations
(e.g. a read-only replica), set `BUNCHA_AI_RUN_MIGRATIONS=0`; with them skipped, a build whose
schema is ahead of the file refuses to start (see the refusal below) rather than serving pages that
fail.

Run migrations manually against a mounted data dir:

```bash
docker compose run --rm buncha alembic -c packages/router/alembic.ini upgrade head
```

### Upgrade semantics and the bootstrap trap

The revision chain is single-head and linear, and `upgrade head` applies only the revisions
newer than the `alembic_version` stamped inside the database file — so it replays nothing on a
restart or redeploy of the same image (a clean no-op) and runs pending steps in order when a
newer release lands on a persistent volume. The entrypoint's `set -e` makes a failing migration
abort the container before the app starts, so a bad migration surfaces as a failed deploy rather
than a half-migrated schema. Migrations complete in about a second, well inside the image's
20 s healthcheck start period.

A revision does not assume the database is exactly what its predecessor left: each change is
written through [`schema_migrations`](../packages/router/src/buncha_ai/schema_migrations.py)
helpers that apply only what is missing (#257). So `upgrade head` repairs a database whose newer
tables already exist instead of dying on the first one with `table sessionepoch already exists`, and
`downgrade` leaves an object it cannot find alone. Every object it declines to touch is printed as
`#257 skipped create_table on sessionepoch: already present`; an upgrade that did nothing is
therefore distinguishable from one that fixed the schema.

**Bootstrap trap.** A database built by the app's startup code — from running `buncha-ai`
directly against a production data dir, or from a container booted once with
`BUNCHA_AI_RUN_MIGRATIONS=0` — has every table but no `alembic_version`. That is now repaired at
boot: when the file holds every table and column this build needs and carries no revision row,
startup stamps it at the chain head and logs one `schema_unstamped` warning line, instead of the
next migration-enabled boot replaying the baseline `create_table` and dying with
`table modelpair already exists`. It is stamped, not migrated: nothing is added and no row is
touched.

Stamp by hand only when the file is *not* what this build expects — an older schema you want to
bring under migration management at its own revision rather than at head, which is the case the
gate cannot judge as complete:

```bash
docker compose run --rm buncha alembic -c packages/router/alembic.ini stamp head
```

(`stamp head` claims the schema matches the current code. For an older schema, stamp the revision
matching that release instead, then `upgrade head` to bring it forward.)

### A database behind the code refuses to boot

A router that serves a schema behind its build answers `/healthz` and then 500s on the first query
that names a newer column — and because the analytics routes that break are the ones whose non-admin
query names it (#106), operators read that as a permissions bug. Startup now fails first, with the
whole fix in the message: the revision in the database, the revision this build needs, the command to
run, and the database file to run it against.

```bash
# container: migrate the mounted volume, then start normally
docker compose run --rm buncha alembic -c packages/router/alembic.ini upgrade head
# bare metal: same command from the repo root, against ./data by default
uv run alembic -c packages/router/alembic.ini upgrade head
```

The three cases the message distinguishes, and what each one means:

- **Behind head** — the stamped revision is on this build's chain and older than its head. Run
  `upgrade head`; the tolerant revisions (#257) apply the columns it is missing and skip the tables
  that already exist. Startup does not migrate anything itself: a refusal changes no data.
- **A missing table or column** — the forward-filled state above, caught even when the stamped
  revision looks fine, and named table by table. `upgrade head` repairs it.
- **A revision this build has never heard of** — the database comes from a *newer* build, so the
  answer is to upgrade the build, not the database; `upgrade head` would send you the wrong way. A
  schema with extra columns the models do not describe is only warned about (`schema_ahead_of_code`)
  and served: the app never reads them, and §6's downgrade path is the way back.

Upgrades are forward-only: the entrypoint never runs `downgrade`, so rolling back an image against a volume
that already carries a newer schema is not supported out of the box — that is the case the refusal above
reports rather than repairing, and the supported path is to stamp the older release's revision by hand, which
is the whole of §6's rollback procedure below. Keep the service at one replica — SQLite is single-writer, and
because the entrypoint migrates before the app starts, a redeploy (old task stops, new task starts) never has
concurrent-migration exposure.

**One replica is also what makes every rate guard hold (#244).** Each of them counts in a
per-process dictionary, so N replicas multiply the attempt budget an attacker gets by N — every figure
in `docs/security.md` §4 and §7 is stated for one process. They are named here by their settings keys,
because a guard that is not on this list is a guard whose multi-worker budget nobody has counted:

* the failed-sign-in guard and its coarse per-address cap — `admin/login_guard.py`,
  `login_ip_limit_per_min`;
* the `/v1` buckets — `proxy/ratelimit.py`, `rate_limit_per_key_per_min`,
  `rate_limit_per_ip_per_min`, `rate_limit_per_ip_unauth_per_min`;
* the sign-up throttle and the whole-deployment sign-up budget — #290 `signup_ip_limit_per_min`,
  #452 `signup_global_limit_per_min`;
* the identify door's bound — #793 `key_identify_limit_per_min`;
* the password re-verification doors' bound — #954 `password_verify_limit_per_min`;
* the notification storm guard — `notify_rate_limit_per_min`, which N workers each get a budget for.

Scaling out correctly needs shared guard and limiter state (an external store, or sticky routing to a
single process); that is deliberately unbuilt, since this deployment shape is expected to stay
single-process for some time. Starting the router with more than one process — `uvicorn --workers 4`,
or a `gunicorn` pre-fork setup — is therefore not a way to raise the admin panel's throughput safely: it
divides the guard state as well as SQLite's single writer slot across those processes. Two caches are
process-local as well and bounded instead: client-key lookup at ≤60 s, which `docs/security.md` §2's
key-cache window states, and the parked-owner gate at the same TTL. `tests/test_docs_currency.py` fails
when a `*_per_min` setting is added and this paragraph does not name it.

### Multi-worker deployments are refused at startup (#985)

The router is **one worker process per database**. Starting a second process against the same
SQLite file — `uvicorn --workers N`, a gunicorn pre-fork setup, or a second replica pointed at the
same volume — fails at startup with a `worker_lease_refused` error naming the holder's pid, host,
worker id and last heartbeat, and the process exits before `/readyz` becomes ready or any background
loop starts. The guard is a singleton `workerlease` row (official migration
`d9b3e7a1c5f2_worker_lease`): the active worker claims it atomically, refreshes a heartbeat every 2 s,
and deletes it on a clean shutdown so the next start needs no wait. A crashed worker's heartbeat goes
stale after 30 s and the next start may take the lease over. There is no override — scaling safely
needs the shared state listed below, which is post-release work.

What breaks under N workers, in operator words:

* **Settings and cached clients are per process.** A saved setting or engine credential takes
  effect in the one worker that handled the write; the other workers keep their old cached value
  and cached upstream clients until they restart.
* **Background work runs N times.** Each worker runs its own health checks, metrics snapshots,
  request-log writer, retention, notification bus and pre-warm loop, so alerts are delivered N
  times, engines are probed N times per interval, pre-warm work is chosen N times, and the
  snapshot table gets whichever writer finishes last. Retention's `VACUUM`/checkpoint contends with
  the other workers' open writes and can report `database is locked`, so the database file stops
  shrinking. Boot one-shots (bootstrap admin, config seed, schema check) repeat too.
* **Rate and security budgets multiply by N.** Failed sign-in, `/v1` rate limits, sign-up budgets,
  key-identify, password re-verification, notification storm limits, realtime socket caps and the
  Argon2 semaphore are all per-process counters, so an attacker gets N times the attempts and N
  times the concurrent hashing. Key-cache and parked-owner staleness windows are per worker as well.
* **Admission and routing state cannot cross a process.** The fleet-wide queue's waiters are
  in-process futures, so a slot freed in one worker cannot wake a caller parked in another; slot
  counters admit up to N × `max_concurrent` on one engine; the single-model gate is per worker so two
  workers can start different models on one llama.cpp host; warmth, residency, conversation
  identity, last-used and route-gap memory are per-process; connection pins are durable but
  buffered per process; scores are read from the database only at boot; and a tunnel agent's
  WebSocket lives in one worker, so another worker cannot route to that server.
* **SQLite has one writer and N × 40 connections.** Every worker opens its own pool, so the pool
  ceiling multiplies while the writer slot stays one; an in-memory `:memory:` database is a
  different empty database in each process.

Keep one replica, and use a front proxy or a single process for throughput; Path B (making one
process faster) and Path C (proper multi-worker with shared state) are parked in #985.

**Admission's read-set is the one cache that no longer depends on that shape (#839).** #630's cached
fleet, grants, opt-outs and model rows are still per process, but until #839 a second worker kept answering
from its own copy with no bound at all: a machine disabled, shared away, blocked or tombstoned in one
process was still routable in another until that worker ran such a write itself or restarted. A write to
one of those tables now bumps a single-row `cacheepoch` inside the same transaction, and every admission
reads that row before it uses a cached entry, so staleness is bounded to one admission with no clock. Its
migration creates the table and seeds epoch 0; startup creates the row too, for a database built by
`create_all`. The guards above are unchanged by this and remain the reason one replica is the supported
shape.

**Upgrading onto the split secrets (#247)** changes no data: every stored upstream key written
before the split reports the session-secret-derived key id and keeps reading under it, and the new
`sessionepoch` table starts empty (epoch 0), so browsers are signed out once by the upgrade. Then
set `BUNCHA_AI_ENGINE_SECRET` if you have not, and the startup drain re-encrypts those rows onto it
— until that has run, a stored key is still coupled to the session secret, so rotating the session
secret first would orphan it.

**The renamed build (#580) and its database file.** A `buncha-ai` build opens `buncha_ai.db` in the
data directory. Until #584, the first boot of a renamed build renamed `llm_router.db` to
`buncha_ai.db`, carried its `-wal` / `-shm` / `-journal` sidecars with it, and logged one
`database_file_moved` warning line naming what moved — inside `get_settings()` rather than in app
startup, because the entrypoint's `alembic upgrade head` resolves the database URL through that same
call and a move the app performed later would have let alembic migrate the empty file it had just
created. #581 proved the swap on the live deployments and #584 deleted the move, which leaves you in one
of two states:

* *The instance has already booted a renamed build* — nothing to do. `buncha_ai.db` is the database,
  and any leftover `llm_router.db*` file is inert debris: nothing reads it, nothing moves it, and
  nothing deletes it. Remove it with your own `rm` once you are sure it is not a history you want.
* *The instance still has only `llm_router.db` and you are upgrading across the rename to a build that
  includes #584* — no code will move the file for you any more. Stop the router, rename the file and
  its sidecars yourself (`mv llm_router.db buncha_ai.db`, plus any `-wal` / `-shm` that exist), then
  start. Skipping that boots on a fresh empty schema while your history sits in a file nothing reads —
  the quietly-wrong-boot the move existed to prevent. Upgrading onto an intermediate build (after
  #580, before #584) still renames automatically on first boot.

Separately, a cookie's salt is part of what its signature covers, and #580 renamed all three
(`buncha-ai.session`, `.flash`, `.csrf`), so the first boot of the renamed build invalidates every
session, flash and CSRF cookie even with `BUNCHA_AI_SESSION_SECRET` unchanged: everyone is signed out
once. Client keys, tunnel tokens and stored engine keys are untouched — none of them is a signed
cookie, and none is re-hashed by the rename.

And the key a Gotify recipient filters on changed name. Every message the Gotify provider posts carries
`extras.buncha_ai_event`, holding the event name ahead of that event's own payload fields; until #580
that key was `llm_router_event`, and #586 ruled it a straight rename with no window in which both
spellings are sent. Nothing in the router reads the key back and no stored row holds it, so the only
thing to retype is a filter of your own that matched the old one.

### Rolling a running instance back to an older build (#525)

Rolling the **image** back is supported. Rolling the **schema** back by dropping things is available and is
almost never what you want, and the difference matters enough to be a procedure rather than a sentence: the
older build never reads the newer columns, so a rollback that keeps them loses nothing an operator can see,
while `alembic downgrade` deletes the measurements the tickets that added them exist to collect — and cannot
be undone by redeploying, because coming forward again recreates them empty.

Two rules in [`schema_gate.ensure_schema`](../packages/router/src/buncha_ai/schema_gate.py) decide the shape
of the operation:

| State of the database, as the older build sees it | What the older build does |
|---|---|
| Extra columns its models do not describe | warns once (`schema_ahead_of_code`, naming them) and **serves** — nothing it reads is absent |
| Stamped at a revision its own chain does not contain | **refuses to boot**, naming the revision, and suggests `alembic downgrade` |

So the rollback is one `UPDATE` to the revision row plus a tag change: stamp the revision the *older* chain
ends at, leave every column in place, and the older build's entrypoint `upgrade head` becomes a clean no-op
against a schema it treats as a superset. **The order is not interchangeable** — stamp first. The older image
cannot start against the newer revision at all, so changing the tag first gives you a crash-looping container
and a deploy that reads as a bad image rather than as a schema step you skipped.

**1. Back up, and take four things, not one.**

| What | How | Why this one |
|---|---|---|
| The database | the online backup in §8, run against the running container — or `python -m scripts.backup_sqlite` from a host that can read the volume, which verifies the copy instead of trusting it (#604) | it is the only way back from a stamp you did not mean, and it is safe to take while traffic flows |
| The configuration | `GET /admin/api/v1/config` saved to a file | the differential restore (§8) needs it, and it is the cheap diff that shows what the rollback changed |
| `BUNCHA_AI_SESSION_SECRET`, `BUNCHA_AI_ENGINE_SECRET` (and `_PREVIOUS` if set) | Coolify → the service's Environment Variables | they are **not in the volume**. A rollback that recreates the resource, or moves host, without them makes every stored upstream key unreadable (§8) |
| Which build is running now | `GET /admin/api/v1/build` with an admin token (#464) — `docker image inspect` for `org.opencontainers.image.revision` where you have a shell on the host | so that "back" has a starting point to be compared against afterwards. The HTTP read is the one that works when the platform gives you no shell, which is the case on this deployment path |

```bash
# the database, online, from inside the running container (§8)
docker compose exec buncha python -c \
  "import sqlite3; sqlite3.connect('/data/buncha_ai.db').backup(sqlite3.connect('/data/pre-rollback.db'))"
```

Coolify has no compose file on the host to run `docker compose exec` against; Coolify names the container on
the resource's own containers page, so `docker exec <that container> …` is the same command.

**2. Read the revision, before you change anything.** This is the one answer you cannot reconstruct
afterwards. `GET /admin/api/v1/build`'s `db_revision` is the same value (#464), and it needs no shell —
the query below is the version of the read for a host you can exec into, or for a container that will
not answer HTTP:

```bash
docker compose exec buncha python -c \
  "import sqlite3; print(sqlite3.connect('/data/buncha_ai.db').execute('select version_num from alembic_version').fetchall())"
```

**3. Stamp it back to the older build's head** — while the newer build is still the one running. Stamping
writes one row; SQLite's single writer absorbs it under the app's `busy_timeout` without stopping traffic:

```bash
docker compose exec buncha alembic -c packages/router/alembic.ini stamp <older-head>
```

Then finish the tag change before that container next restarts: a restart of the **newer** build runs
`upgrade head` (§6's upgrade semantics) and stamps the file forward again, silently, so the stamp you just
made would be undone and the older image would refuse to boot. There is no data risk in that window — the
running app checks the schema at startup only — but the stamp is not finished until the older build is the one
serving.

**4. Point the deployment at the older image and redeploy.** Name the **pinned** tag (`<family>-<sha>`), not
the family's moving tag: a rollback that points at a moving name can have its build changed by a push nobody
made while you were reading this. Pulling a tag the registry does not have answers `manifest unknown` after a
successful login, which is a refused pull, not a credential problem (§5).

**5. Read the outcome, in the logs and not only in the UI.** Expect one `schema_ahead_of_code` warning naming
the extra columns, and no `SchemaSkewError`. Then `/healthz`, the dashboard, a server detail page, and one
proxied request per engine. Then `GET /admin/api/v1/build` (#464): its `commit_display` is the commit that is
serving now, so the rollback is confirmed as a build and not only as a page that loads, and its `db_revision`
is the revision you stamped in step 3 rather than the one the newer build stamped forward. The Settings page
shows fewer fields than it did — that is the older build's own knob set, not a lost configuration.

**What the older build does with state the newer build wrote:**

| Newer-build artefact | Older build's behaviour |
|---|---|
| Extra columns on `requestlog`, `response_state`, `clientkey`, `servermetrics` | warns once and never reads them; they stay, and are read again when the newer build returns |
| Request rows written by the newer build | ordinary rows — history stays readable across the rollback |
| A `Setting` row naming a knob the older build does not have | skipped when loading: `_read_rows` takes only keys in its own `RUNTIME_SETTINGS`, and a save on the older build never deletes a key it has never seen. The row is inert, **and the older build runs its own default for that behaviour** — a cap you raised on the newer build is not in force after a rollback, which is the whole point of a rollback and worth reading once before you do it |
| A knob that was **renamed** between the two builds | the older build cannot see the new name at all, and answers to the old one. `model_swap_quiet_period_s` became `model_lease_idle_release_s` under #478: rolling forward folds the old row into the new field and logs the rename; rolling back leaves the new row unread and the old field on its default. Write down the value you want in force before a rollback that crosses a rename |
| The new columns as read by newer *tooling* (for example `python -m scripts.queue_guard` — always the module form, since running the file by path dies on an import shadow under Python 3.14, #527) | not a verdict: every row the older build writes has `NULL` there, which means "this build never asked", not "nothing happened" |

**Coming forward again is the ordinary upgrade.** Point at the newer tag, redeploy, and the entrypoint replays
the revisions between the two heads; every one of them is written through the #257 helpers, which skip the
columns that are already there and stamp the new head. A stamp is always recoverable; that asymmetry is why it
is the rollback path.

**`alembic downgrade <revision>` is a real command and it is not this procedure.** It drops the columns, which
means it drops the residency-bound, displacement, chain and error-window measurements those builds were writing
— the numbers the tickets that shipped them exist to collect — and the error message that suggests it is written
from the gate's point of view ("upgrade the build, or downgrade the database"), not from the operator's. Run it
against a copy of the §8 backup if you want to see what it does.

The current worked instance of this: rolling `main` back to its previous build stamps
`f2c8a4e6b7d1` (that tree's chain head) and pulls `prevstable-<sha>`. Nine revisions sit between the two
heads, and every one of them is additive. Eight add nullable measurement columns. #523's
`servermodel.source` is the one that is **not** nullable — `NOT NULL` with a database-level default of
`advertised` — and that default is what makes a stamp safe here too: the older build's models do not know the
column, its `INSERT` omits it, and SQLite fills the default, so a rolled-back build keeps writing model rows
instead of failing on a constraint. Measured end to end on a scratch database through the whole round trip:
the older build's gate reads `f2c8a4e6b7d1`, logs one `schema_ahead_of_code` naming five tables and their
surplus columns, boots, writes a `ServerModel` without naming `source`, and reads it back as `advertised`.
Skipping the stamp and changing the tag first is equally measurable: the older image's own entrypoint dies at
`FAILED: Can't locate revision identified by 'e5b7d3a9c4f2'` and Coolify shows it as a crash-looping deploy.
The tag's `<sha>` is the commit Actions built, which on that branch is
`4dd15d8` plus one commit touching only `.github/workflows/images.yml` — a path `Dockerfile.router` does not
copy into the image (it copies `packages`, the venv, the alembic scripts and the entrypoint), so
`org.opencontainers.image.revision` names the workflow commit while the code in the image is Nov-24's.

Which brings one caveat that would otherwise bite, because it is the exact judgement the stamp tag exists to
support. The stamp is the **built commit's** time, and the commit Actions built on `main` was made the
day the branch was cut — so `prevstable-2026-11-29-…Z` is Nov-24 code, and it sorts *newer* than a
`dev-2026-11-26-…Z` that really is newer code. The stamp orders builds, not what is in them. For a rollback,
name the `<sha>` tag, and settle "what is actually in this image" against the commit — `GET
/admin/api/v1/build` for the build that is serving, `docker image inspect --format '{{index .Config.Labels
"org.opencontainers.image.revision"}}'` for one that is not, which is the only read of the two that works on
an image nobody has started (#464). Either answers the commit whose tree the venv was built from.

**A rollback taken before that family exists has a better handle, and it is the tag of the build already
running.** The live instance's container reads `org.opencontainers.image.revision = 4dd15d8`, and the run that
built it published `dev` and `dev-4dd15d8` under the workflow that tree carried — `type=sha,prefix=dev-`, before
this ticket added the stamp tag. So the pinned name for the build serving traffic today is `dev-4dd15d8`,
available without waiting for `main`'s first successful run; confirm it with §5's registry read
before deploying against it. the previous `main` build is named `prevstable`, and its two commits past
`4dd15d8` touch only `.github/workflows/images.yml`, which `Dockerfile.router` does not copy into the image —
so both names point at the same code, and naming either one is a rollback to exactly what is running now.

Naming `432c20a` in the same breath as `dev-4dd15d8` is deliberate, because the gap between them is the bug
this section would otherwise hide. The first two runs after #525 **failed**, at the guard step: the step that
decides the family set `moving` and `prefix` outputs but carried no `id`, so the references resolved to empty
strings and the metadata step offered `eee8673` and `2026-11-30-0111Z` — tags with no family on them. The guard
refused the push, which is why a failed run left the registry unchanged rather than publishing a bare
timestamp beside the other family's tags. Until `432c20a`, no `prevstable-*` tag existed at all: a branch
created so that a rollback *could* be named had never published the name. That is the failure mode of an
Actions expression that "evaluates to an empty string" instead of erroring, and the reason the guard checks the
tags the metadata step actually produced rather than trusting the template.

### Build identity (#464)

Three surfaces answer "which build is this", and only one of them is allowed to be specific:

| Surface | What it says | Why |
|---|---|---|
| `GET /healthz`, `GET /readyz` | `{"status":"ok"}` / `{"status":"ready"}` — nothing else | an unauthenticated caller learns the router is up and nothing about what is running |
| `/openapi.json` → `info.version` | the **product** release number (`0.1.1`) | coarse on purpose: it is a schema version, not a revision, and it does not become one |
| `GET /admin/api/v1/build` | the commit, the image tag it was built from, the Actions run, the build time, and the database's Alembic revision | admin credential required |

The split is a ruling, not an accident: a public build string names the exact known-vulnerable build an
attacker is talking to before they hold any credential, while an operator auditing a deployment needs the
revision from outside the host. So the specific answer moved behind an admin credential rather than onto the
probe everyone can reach. `docs/admin-api.md` § *Build identity* documents the fields; this section is about
where the values come from, because that determines what they are worth.

The identity is written **at build time**, which is what makes it a fact rather than a claim:

- The publish job passes its own checkout SHA, the tag it is publishing, the run URL, and the build clock to
  the image build (`GIT_COMMIT`, `GIT_BRANCH`, `IMAGE_VERSION`, `IMAGE_REF`, `BUILD_URL`, `BUILD_TIME`,
  `GIT_DIRTY`).
- `Dockerfile.router` bakes them into `/app/build-info.json`, and `Dockerfile.tunnel` bakes the same values
  at the same path in its own image (#626 — each container has its own `/app`, so one name is not an
  ambiguity). A build that was given no `GIT_COMMIT` — a plain local `docker build .` — bakes **nothing**,
  so neither process reports an identity with an empty commit in it.
- `buncha_ai/buildinfo.py` reads that file, and `GET /admin/api/v1/build` serves it with `source: "baked"`.

Two other sources, each honest about being weaker:

- **`source: "runtime-git"`** — running the repository directly (`uv run buncha-ai`). There is no build step,
  so the commit is read out of the checkout's own `HEAD`, following a linked worktree's `gitdir:` pointer
  because an agent working in a worktree is asking about the same repository. What a checkout cannot know at
  runtime is whether the tree had uncommitted edits, so `dirty` is `null` there rather than `false`.
- **`source: "unknown"`** — nothing baked, no checkout. The endpoint answers with `null` in every typed field
  and the literal **`unknown git`** in `commit_display`, the string a panel or a Change Request line prints.
  An honest "we do not know" is the required answer; guessing a value from the product version, or reporting
  the previous build's digest, would be worse than saying nothing. #255 and #296 rule the same way about
  `single_model_inferred` and `nested_router`.

To stamp a package this project did not build, write the JSON where the router will find it and point
`BUNCHA_AI_BUILD_INFO` at it (default `/app/build-info.json`):

```bash
printf '{"git_commit":"%s","git_branch":"%s","built_at":"%s","dirty":false}\n' \
  "$(git rev-parse HEAD)" "$(git rev-parse --abbrev-ref HEAD)" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  > /var/lib/buncha-ai/build-info.json
```

Unknown keys in that file are ignored and a file that does not parse is discarded with a
`build_info_malformed` log line — a half-read stamp would be a fabricated one. Whatever arrives, `source`
says which of the three it was, so a reader can weigh it: `baked` is what the builder wrote, `runtime-git`
is what a tree says about itself, `unknown` is nobody knowing.

A Change Request's "version the box answers now" line quotes `commit_display`, or `image_version` when the
build was published: the tag the platform was told to pull is what was *asked* for, and the stamp is what is
serving. `image_digest` is `null` on a published image — a digest exists only after the push, and the stamp is
written during the build — so compare the digest in your platform against `image_ref` when the question is
"same tag, different bytes".

**The tunnel agent's build is a different kind of fact (#626).** `Dockerfile.tunnel` bakes the same stamp,
and the agent reads it at start and puts it in its `hello` frame, so the router's server card shows
**`agent <build>`** for a connected server — the read that tells an operator which of their hosts restarted
onto the new image and which has been running the same container for a week. That value is **telemetry, not
attestation**: it was written by the machine it describes, and anyone running the container controls it.
The distinction is what decides what may use it. The router's own stamp came from the builder, so it may
settle a question; an agent's report may settle nothing, and no routing decision, admission refusal, or
gate consults it — `tests/test_agent_build_report.py` fails the suite if a routing or admission module
starts importing it. An agent whose image carries no stamp reports `unknown` on purpose, and a connection
whose agent predates the field shows no tag at all rather than an empty one.

---

## 7. Health, readiness, and graceful shutdown

- `GET /healthz` — liveness: `200` whenever the process is up (stays `200` while draining).
  Used by the Docker `HEALTHCHECK` and Coolify health checks. It carries **no** build or version
  information, deliberately — § *Build identity* above is where that rule is stated.
- `GET /readyz` — readiness: `503` once shutdown has begun, so front proxies stop sending
  new traffic while the app drains.
- On `SIGTERM`/`SIGINT` the lifespan sets a draining flag, stops the background loops started at
  startup (the health-discovery loop — one loop, since probing a server's `GET /v1/models` is also
  model discovery (#232) — the metrics snapshot, the request-log writer, retention
  pruning, the notification bus, and the upstream-key drain, #247), flushes buffered request logs to
  SQLite, and disposes the engine pool. Give orchestrators a **≥ 30s** stop grace period so
  in-flight inference and SSE streams can complete.

**A restart of the router is not a fleet event (#703).** A tunnel server's liveness *is* its WebSocket
to this process (§5, §11 of the routing guide), so a restart drops every tunnel link: the machine's
agent reconnects a few seconds later and the new process sees it come up. Announced as written, that
is a notification per machine twice over on every deploy — the report called it obnoxious, and it was.
Neither half is announced, and neither rule is a timer:

- **The link this process ended.** A WebSocket server closing because it is restarting says so:
  uvicorn closes every tunnel with close code **1012 (service restarted)**. The tunnel handler reads
  that code and mutes the resulting `offline` event. Any other close — the agent's socket dropping,
  four lines of silence on the heartbeat — is a link that genuinely went away and is announced.
- **The link this process inherited.** At startup the router remembers the tunnel machines whose rows
  had connected at least once before it began, and mutes the first return of each. "Was here before
  the restart" is the rule, and it deliberately does not ask whether the row said `online`: a router
  that is stopped abruptly leaves those rows saying `offline`, and status is exactly the field a
  restart makes untrustworthy.

What neither rule touches is the status **write**. The row always records what the link is doing — the
window between two router processes really is a window in which nothing is connected — and every muted
event leaves its own log line, `notify_status_muted_after_restart` with its `cause`
(`websocket_1012` / `inherited_at_startup`), so the router's record of the fleet stays complete and
only the delivery is quiet. Two costs, both accepted in #703: a machine that was **already down** when
the router restarted gets no notice for its first return in the new process (the operator was told
when it went down, and the next flap notifies, since the startup pardon is spent once per machine);
and a router that is **force-killed** — its tasks cancelled before any close code arrives — does
announce its machines going offline, which is the honest reading of a kill.

**Every health flip writes its own named line (#739).** The muted events above are one case of a wider
rule: every real health-status transition — a machine going away or returning, the health cycle marking
a server degraded, a tunnel link falling or forming — writes exactly one `server_health_changed` line
carrying the machine (id and name), the old and new status, the `cause` of the write, and what that
cause knows. The cause vocabulary is small: `probe_failures` (with `consecutive_failures` and
`threshold` on the line, so the flip is readable without reconstructing the failures that led to it),
`discovery_recovery` (a cycle that answered), `nested_router_refused` (the nesting guard took the
machine out of rotation), `tunnel_link_up` / `tunnel_link_down` (the down edge carries the WebSocket
`close_code`), and `explicit_write` (a write with no richer story yet). The line is the **record** and
a notification is only the **delivery**: across a router restart a transition gets its line and, under
#703, possibly no notification — and the line's cause says why. Grepping `server_health_changed`
beside a machine id answers "when did this server's health change, and why" without the ledger,
because these are fleet-state events, not traffic: the request log stays a record of requests.

**Measuring an outage across a restart (#623).** Note what the two routes do and do not say about a
restart: `/healthz` keeps answering `200` right up until the process is told to stop — it stays `200`
*while draining* — so the last healthy probe an outside poller sees is the moment before `SIGTERM`, and
the first unhealthy one is whenever the orchestrator actually takes the container away. A deploy call
that returns quickly is therefore not evidence about the outage; the recreate can land twenty seconds
later. A poller that stops after N consecutive healthy probes will exit before the gap and report no
gap. Run it for a fixed wall clock and report first-non-`200` and first-`200`-back from the log.

---

## 8. Backup and restore

Everything durable lives in `BUNCHA_AI_DATA_DIR`, and one thing durable does not:

| What | Where | Does a copy of the data directory cover it? |
|---|---|---|
| The database | `$BUNCHA_AI_DATA_DIR/buncha_ai.db` (+ `-wal` / `-shm`) — SQLite in WAL mode | yes, and the only safe way to take that copy is SQLite's online backup (§"Taking the backup"), not `cp`: a WAL database copied under a running writer is neither the old state nor the new one |
| The first-boot seed | `$BUNCHA_AI_DATA_DIR/config.yaml` (§10.2) | yes, though it is a seed and not the running configuration — settings, servers and profiles live in the database and are exported separately below |
| The two signing secrets | `BUNCHA_AI_SESSION_SECRET`, `BUNCHA_AI_ENGINE_SECRET` (and `_PREVIOUS` if set) — the **environment**, not the volume | **no.** A backup of the directory plus the loss of these two variables is a copy nobody can restore: every stored upstream engine key in it is unreadable and every session cookie invalid (§6's rollback table names where each platform keeps them) |

### What counts as a backup (#604)

Four rules, each one the maintainer's ruling on that ticket. They are written as rules because a deployment
that satisfies the word *backup* and not the rules is what the ticket was opened for.

1. **A machine-level backup is the floor, not the requirement.** A VM or host snapshot (a Proxmox backup, a
   hypervisor image, a block copy of the disk) makes the *machine* recoverable. It is not this application's
   backup: it returns the database only as part of a whole machine, as of whatever instant the snapshot was
   taken, and nothing about it can be checked before you need it. Every deployment must **also** hold an
   application-level copy of `buncha_ai.db`.
2. **Every deployment holding a database is in scope — by data class, not by which machine is called
   production.** A single-machine install, a development router that writes `requestlog`, a box holding one
   server entry somebody spent an afternoon on: if the file holds rows you would miss, it needs a backup.
3. **The restore procedure in this section is required as written — and no deployment of this router has
   ever rehearsed it.** The procedure is written in full, and the part of it that can be checked mechanically
   is checked by `buncha-ai restore-preflight`; nobody has run the whole sequence end to end against a real
   backup. That is the state of this rule, said here rather than in a footnote (#604 decision 3).
4. **An off-host copy is optional, and this is what its absence costs.** A backup written on the same volume
   as the database survives a bad write, a mistaken delete, and a migration you wish you had not applied. It
   does not survive the volume: **host loss, disk loss, and a delete that took the directory** take the
   database and its backup together. Copying the verified dump to a second location closes those three, and
   nothing else.

### Taking the backup

Which recipe you can run depends on one thing: whether you have a shell that can read the data directory.

| How you reach the machine | The recipe | What that route cannot do |
|---|---|---|
| A host with this repo checked out and a path to `$BUNCHA_AI_DATA_DIR` — bare metal, plain `docker compose`, or the container host itself | `python -m scripts.backup_sqlite` below: the whole chain in one command | nothing; this is the full rule |
| Only a container exec, with no repo in the image — `docker compose exec`, a Coolify exec, any platform whose terminal lands inside the container | the two commands further below: the online dump, then `buncha-ai restore-preflight` on it | retention. Nothing prunes, and a schedule rewriting one fixed name beside the database eventually fills the volume that holds the database |
| No shell at all — the machine is reachable only through its tunnel agent | there is no recipe: nothing runs | **no backup exists on this route.** That is written on the record with what it costs (rule 5), not left assumed |

Where the repo is present (bare metal, or any host with a checkout and a path to the data directory), one
command runs the whole chain:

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

The exit code is the verdict — `0` verified, `1` a stage failed (the report names which), `2` bad arguments —
because that is all a schedule's log can carry. One command with one exit code is decision 5: the rule stops
being four steps an operator has to remember in order.

Inside a container there is no repo checkout: `Dockerfile.router` ships the virtualenv, the Alembic scripts
and the entrypoint, and `scripts/` is not in the image (#287's packaging rule). The same run is two commands
there:

```bash
docker compose exec buncha python -c \
  "import sqlite3; sqlite3.connect('/data/buncha_ai.db').backup(sqlite3.connect('/data/buncha_ai-backup.db'))"
docker compose exec buncha buncha-ai restore-preflight /data/buncha_ai-backup.db
```

The second is the packaged half, because its sharpest check — whether *this* environment can read the engine
keys the file holds (#247) — needs the container's own secret resolution. What that pair does not do is
retention: a schedule rewriting one fixed name beside the database eventually fills the volume that holds it,
which is how a backup policy damages the thing it protects. Use a stamped name, or run the script from the
host that mounts the volume.

§6's rollback procedure starts with the same dump, and names the three other things worth writing down before
a build change — the config export below, the two signing secrets, and the revision the file currently
carries.

Configuration (settings, servers, virtual models, model costs) can also be exported as
JSON/YAML via `GET /admin/api/v1/config` and re-imported with `POST /admin/api/v1/config`
(never secrets, users, keys, or logs — see `TechnicalPlan.md` §10.2). Re-importing a document with
`?restore=true` (#286) is the *differential* restore: it writes configuration back across the owner
boundary and leaves history, users and keys untouched.

A database backup is **not** restorable on its own: the stored upstream API keys are encrypted under
`BUNCHA_AI_ENGINE_SECRET`, so the environment that produced them must still be in force (or that
value must be back in `BUNCHA_AI_ENGINE_SECRET_PREVIOUS`). Restore an old database after rotating
the engine secret and those servers answer `server_misconfigured` until their keys are re-entered —
and raise the session epoch afterwards, so the restored cookies cannot be replayed (#247). The
deletion vault (#293) has the same dependency under a different secret: rows written under the
`BUNCHA_AI_PII_SECRET` that was in force at the backup's point become unreadable if that value has
since changed, and the router reports each one as `409` naming the key id it wants rather than
reading it as "no identity was kept".

### Before a deployment is called production (#604)

One line, filed with the deployment's own notes, that whoever takes it over can be asked for:

> **This deployment has a backup.** It runs **<what, and how often>**; the newest copy this build has
> verified is **<file, its timestamp, and the preflight verdict>**; a restore was last rehearsed
> **<date, or "never">**.

Three things that line makes impossible to hand-wave. "The VM is snapshotted" answers the first clause with
the floor rather than the requirement (rule 1). The second clause cannot be answered from a machine image at
all — nothing about it is verified until a copy of the database is checked, which is what
`python -m scripts.backup_sqlite --skip-dump <file>` exists for. The third is the gap decision 3 records: no
deployment of this router has rehearsed a restore, so writing "never" is the honest answer right now, and the
deployment gets to stop writing it the day somebody runs §8 end to end against one of its own copies.

### Which restore is the right tool (#286 vs #287)

| What went wrong | Use |
|---|---|
| A configuration change you regret — a cap, a node preference, a hidden model, a price, a capability declaration | `POST /admin/api/v1/config?restore=true` (#286). Configuration only: the request history, users, passwords, client keys and tunnel tokens stay as they are. |
| The database itself — the file is lost or damaged, or the instance is being rebuilt on another machine | Replace `buncha_ai.db`, the procedure below. It takes history, users and keys back with it. |

They are not interchangeable, and the config route's docstring says so: a bulk import is deliberately
*not* a backup. A file restore cannot fix a configuration the backup already contains wrong, and a
config restore cannot repair a damaged database.

### Restoring a database backup

The durable state is one directory, so the restore is one file swap — with four steps around the copy
that are easy to skip and each one is a different failure. Run them in this order:

1. **Stop the router.** SQLite here is single-writer (WAL, `busy_timeout=5000`, a bounded connection
   pool, §2.3), so replacing the file under a live process leaves it holding a database that changed
   underneath it.
2. **Write down what is live now** — `GET /admin/api/v1/config`, `GET /admin/api/v1/engine-keys`,
   `GET /admin/api/v1/session-epoch`. A restore is irreversible; these three answers are how you can
   tell afterwards what it took with it.
3. **Check the backup before you overwrite anything.** It ships as a subcommand of the router's own
   entry point, so it runs inside the container as well as from the repo:

   ```bash
   docker compose exec buncha buncha-ai restore-preflight /data/backup.db
   # bare metal: uv run buncha-ai restore-preflight data/backup.db
   ```

   It opens the file read-only (`mode=ro`), never opens the live database, and writes no database content,
   so it cannot damage a backup or a running deployment. A WAL reader does register its read marker in the
   `-shm` file — that is SQLite's own read path, it holds no database content, and step 5 deletes the pair
   anyway. The report covers the file's schema revision against this build, the engine-key ids its server
   rows name and whether *this* environment can read them, the row counts and the newest timestamp in the
   file (how far back you are about to go), and whether the `-wal`/`-shm` deletion is still pending. It
   exits non-zero when the file cannot be read, its schema is behind this build, or a stored engine key is
   unreadable here — fix what it names before step 4.
4. **Replace the file**, keeping the backup as the backup: `cp /data/backup.db /data/buncha_ai.db`.
5. **Delete the `-wal` and `-shm` pair beside it.** A WAL and shared-memory pair written against the
   *replaced* database reconciles against a main file it was never written against; that is the classic
   corruption source, and it is why the copy alone is not a restore. The preflight told you whether they
   were there.
6. **Align the engine secret (#247).** Rows name the key that encrypted them (`lrk1:<key-id>`), so if
   the backup's servers were written under a secret since rotated, put that value back in
   `BUNCHA_AI_ENGINE_SECRET` or list it in `BUNCHA_AI_ENGINE_SECRET_PREVIOUS` *before* starting. The
   preflight names the key ids; `GET /admin/api/v1/engine-keys` names the counts per id afterwards.
7. **Bring the schema forward before the app starts.** The container entrypoint runs `alembic upgrade
   head` before uvicorn (§6), so a container restart does this for you; a bare `buncha-ai` launch does
   not run migrations (§9) and #257's startup gate **refuses to boot** a schema behind the code — which
   is the migration step asking for itself, not a broken restore. Migrations read the same
   `BUNCHA_AI_DATA_DIR` and `.env` as the app, or you migrate the wrong database:

   ```bash
   uv run alembic -c packages/router/alembic.ini upgrade head
   ```
8. **Start the router**, then read `GET /admin/api/v1/engine-keys`. Any server still sitting on a key id
   this environment cannot read answers `server_misconfigured` until its engine key is re-entered — the
   router boots anyway, because a router that will not start cannot be fixed from its own UI (#247).
9. **Raise the session epoch** — `POST /admin/api/v1/session-epoch`. Browsers signed in before the
   backup's point hold cookies that the restored file still accepts; this makes them refuse to replay.
10. **Verify:** `/healthz`, the dashboard, a server's detail page, and one proxied request per engine.

**What a restore rolls back.** It returns users, accounts, passwords, client keys, admin tokens, tunnel
tokens, request history, pins and route-gap memory — and, in words, because none of these look like a
bug when they are read from the restored dashboard:

- an account created after the backup **disappears**, with its servers and keys;
- a password changed after the backup **reverts**, and with it the sessions that change invalidated
  (#276) and the admin tokens and client keys it retired (#288) come back valid: a restore can re-open
  credentials an operator deliberately killed;
- a rotated engine secret **reverts in effect** — the rows name the old key id, so the environment has
  to be back on that secret (step 6);
- **#243's audit rows roll back**, so an administrator's foreign edit made after the backup is gone from
  its owner's trail and the owner cannot see that the history itself was replaced. This is the sharpest
  consequence of a file restore;
- window analytics restart from the restored point, so a dashboard comparison across the restore reads as
  a collapse rather than a rewind;
- anything the retention job had pruned — request logs and server metrics older than
  `request_log_retention_days` — **comes back**. That is a consequence of restoring an older file rather
  than a defect in one, and it is why an instance restored from an old backup has to be pruned again;
- **the daily summaries come back with them** (#716). `requestdaystats` holds each pruned day's totals, so
  a restored file re-adds days the current instance had already folded and deleted as raw rows, and the
  next retention run folds the restored rows on top of them. Read `GET /admin/api/v1/analytics/history`
  before and after a restore and compare one day's `requests`: a day whose count grew has both readings,
  which is only correct if the restored raw rows really were the missing part. A day double-folded cannot
  be undone by deleting rows — the sums are all that is left of the duplicates — so restore the file and
  prune again rather than restoring into a long-running instance.
- **deleted accounts' vaulted identities come back too** (#293). A row the retention job had already
  purged is in the older file, so restoring it re-creates PII the router had promised to delete — and
  only the `BUNCHA_AI_PII_SECRET` in force at the backup's point can read it. Read
  `GET /admin/api/v1/users/{id}/pii-vault` after a restore to see what came back and when each row is
  due again, and hold or wait out the window rather than editing rows by hand. Which facts a restored
  row *means* is a second question, answered in `docs/security.md` §2: its `addresses` are only the ones
  the ledger had committed when the erasure ran, so an empty list there is not evidence the account
  carried no traffic (#389).

Back up before you restore, if the live database is still readable: the online backup in this section is
safe to take while the router runs, and it is the only way back from a restore you did not want.

### The database file is bigger than the rows in it (#716)

Retention prunes and the file stays. `DELETE` returns pages to SQLite's free list rather than to the
filesystem, so a router that has pruned 30 days of traffic for a month keeps a file the size of its
busiest week, and `ls` says more than `select count(*)` does. Two settings and one route address it:

- `db_vacuum_interval_s` is how often the retention job rewrites the file so freed pages come back. It
  runs only while **nothing is queued or in flight**, because `VACUUM` takes an exclusive lock and the
  job would otherwise be trading disk space for somebody's answer, and only when the free space is worth
  copying the file for. `0` leaves it to the operator.
- `POST /admin/api/v1/database/compact` runs the same housekeeping now, and says which of those two
  reasons it declined when it declines. `admin/api` calls it the only route that can hold the database
  file, which is why it is admin-only and why the answer to `traffic_in_flight` is to retry later.
- `PRAGMA optimize` and the write-ahead log fold run on every retention pass regardless: neither needs
  the exclusive lock, and the `-wal` file is the other thing an operator notices growing.

One WAL detail worth knowing before you time a manual run: in WAL mode `VACUUM` leaves the main file at
its old size and puts the rebuilt, shorter database in the log. The bytes return to the filesystem at the
next checkpoint that truncates the log — which the job does itself, immediately after the rewrite. If you
vacuum the file with your own `sqlite3` shell, checkpoint it afterwards or `ls` will disagree with you.

### Moving the database to a renamed volume (#582)

The data volume was called `llm-router-data` until the images were renamed with the product. Renaming it is a
**deploy-time** change and not a rename on disk: compose owns a volume by name, so changing the name in the
compose file makes the next deploy mount a **new, empty** volume while the old one — holding the database — is
left behind, unreferenced. The router does not treat that as damage. `ensure_schema` creates and stamps the
tables in the empty file (§6), the container reports healthy, and the panel opens with nobody in it. That makes
this the one deploy in this document that looks like success after losing the instance, so the copy goes first:

1. **Back up** with the online backup at the top of this section, and copy the file **off the volume** onto the
   host. A copy inside the volume survives a redeploy; it does not survive deleting the service.
2. **Stop the service.**
3. **Create the volume under the name the renamed compose declares** — on Coolify that is
   `<resource-uuid>_buncha-ai-data`, so create it before the deploy and Coolify uses the name it finds — and put
   the backup into it as `/data/buncha_ai.db`, following the steps above from step 4 (replace, delete the
   `-wal`/`-shm` pair, align the engine secret, migrate, start).
4. **Deploy.** The old volume is still there and still holds the original database, so the rollback is putting
   the volume's name back in the compose file. That is the reason to keep it until step 5.
5. **Delete the old volume** only after the new one has served real traffic.

The same steps apply to a deployment that is being moved between hosts, and the reason they are ordered this way
is the same in both: the file is what matters, and the volume is only the thing holding it.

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
redeploys can never boot schema-skewed. A **bare `buncha-ai` launch does not run migrations**, and
since #257 it cannot boot skewed either: startup compares the file with what the build needs and
refuses, naming the current revision, the revision it wants, and the command. Before that it was the
worst kind of failure — `create_all` added the missing *tables* and no *column*, so a restart onto a
build whose schema was ahead booted healthy-looking and then errored every health cycle
(`OperationalError: no such column: server.allow_nested_router` — seen live 2026-10-22 with the #139
column) while servers sat degraded. The safe restart order is unchanged:

```bash
lsof -ti:8000 -sTCP:LISTEN | xargs -r kill     # kill only the listener: bare -ti:8000 also matches
                                               # client sockets and can kill unrelated processes
uv run alembic -c packages/router/alembic.ini upgrade head   # BEFORE launching the new build
uv run buncha-ai
```

If the refusal names a revision this build's chain does not contain, the database is from a newer
build than the code you are starting (§6's refusal cases) — restore the newer image rather than
migrating the file backwards. `upgrade head` is safe to run against a file that is already at head
(a clean no-op) and repairs one that an older build's startup half-brought forward, so it is always
the right step before a restart (#257).

Then confirm the first health cycle (it probes one `health_check_interval_s` after boot) logs clean —
`health_recovered` / `discovery_ok` per online server, no schema errors.

## 10. Telemetry export (OpenTelemetry) (#685)

The router can ship **logs, metrics and traces** to an OpenTelemetry collector over OTLP. It does nothing
until you point it at one, and that is load-bearing rather than polite: the pipeline is built from inside
the app factory, so a batch processor with nowhere to send spawns a worker thread and starts reporting
export failures in every process that builds an app — this repo's test suite among them. **An endpoint is
the switch**: `OTEL_EXPORTER_OTLP_ENDPOINT`, or one of its signal-specific forms below.
`OTEL_TRACES_EXPORTER=console` on its own is not the switch; with no endpoint the default exporters have
nowhere to go, and a console-only run is a debugging session, not a deployment.

Nothing about the export is a `Settings` field, and there is no `BUNCHA_AI_OTEL_*` endpoint. That is the
ruling (#685, 2026-12-20) and it is deliberate: a collector's address is the same configuration for every
service in a fleet, and a router dialect of it would be one more thing per service to learn and to get
wrong. One name of this repo's own exists — `BUNCHA_AI_OTEL_LOG_LEVEL` — and it is the privacy floor, below.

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
compression, TLS certificate — is read by the exporters themselves and needs no mention here.

Two properties that do *not* follow from the standard surface, said here rather than left to be
discovered from a silent dashboard:

* **The transport is OTLP over HTTP with protobuf bodies.** `OTEL_EXPORTER_OTLP_PROTOCOL=grpc` changes
  nothing, because only the `otlp-proto-http` exporters are installed. The router logs
  `otel_otlp_protocol_unsupported` at boot naming the variable, so the hour spent with the collector is not
  spent with this router.
* **`OTEL_SERVICE_NAME` beats `service.name` written inside `OTEL_RESOURCE_ATTRIBUTES`.** The specification
  says that in that order; this build's `Resource.create` honours the reverse when handed both, so the
  precedence is applied by the router rather than assumed of the SDK. Neither set still gives a name —
  without this the alternative was `unknown_service:python` on every signal from every fleet.

### What each signal carries

**Traces** are one server span per request, from the standard FastAPI/ASGI instrumentation: method, route,
status, URL, peer. The router emits no spans of its own, so a routing decision does not appear as a span —
it is a log event (below) and a row in the request log. Each request also carries the ASGI send/receive
child spans the instrumentation makes by default. `/healthz` and `/readyz` produce nothing at all, because
probes arrive at a rate that would dominate a span index for no operational value (§7).

**Metrics** are the four HTTP instruments of the same instrumentation: `http.server.duration`,
`http.server.active_requests`, `http.server.request.size`, `http.server.response.size`. What the router
knows about *routing* — queue depth, refusals by code, per-model latency, pin hits — is **not** exported as
metrics: it is in the request log and on the Analytics page, and #685 deferred a Prometheus scrape endpoint
and CSV export of that ledger rather than rejecting either.

**Logs** are the events the router writes through its own logger, at or above
`BUNCHA_AI_OTEL_LOG_LEVEL`. Each one's fields travel as **attributes**, not as one flattened string, which
is what lets a backend filter on `server`, `model` or `key_id` instead of grepping a line — and the reason
the log half is this router's own bridge rather than a handler on the root logger: the router writes through
structlog's print logger, which never enters `logging`'s handler tree, so a handler would export none of
them. The floor defaults to WARNING because the router logs at INFO continuously — routing decisions,
warmth changes, health transitions — and shipping a fleet's worth of that to a third-party collector at
request rate is a decision to make on purpose. A log-level change from the Settings page (#781) rebuilds the
pipeline in place; the export does not silently stop.

### What never leaves the process

* **Request and response bodies, and any of the text inside them.** #704's rule — the router never writes
  the text it proxies into any durable surface, table or log (`docs/security.md` §5) — has to hold for
  telemetry as well, and a span attribute holding a prompt would break it in a place no
  `max_request_body_bytes` check reaches. The instrumentation is configured not to read bodies, and
  `tests/test_otel_export.py` sends a distinctive prompt through the real `/v1` path and fails if the word
  turns up anywhere in the captured spans.
* **Header values**, including client keys and the admin session cookie. Capturing them is a standard
  opt-in the operator sets — `OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST` and its response
  twin — and the instrumentation's own sanitize default is *nothing*, so `.*` would put a caller's
  `sk-lr-…` into a span attribute. The router therefore always passes its own redaction set (#274's, the
  one `redact_headers` uses) **merged with** whatever the operator named, and
  `tests/test_otel_export.py` turns capture on with `.*` and fails if a credential key shows up in a span.
* **uvicorn's access log.** It never enters the structlog chain, so it is not exported — which is also the
  privacy answer: that line carries the full request target with its query string, which
  `logging_config.redact_url` strips everywhere else (#274).
* **Probe traffic**, by the default exclusion above.

### Shutdown flushes

A batch span processor holds finished spans for up to its schedule delay and a metric reader holds a
window, so the graceful shutdown (§7) flushes and stops the exporters before the process exits. A deploy
that skipped this would lose precisely the last few seconds — the part most likely to hold the failure the
operator was chasing.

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

The router needs nothing from the collector and the collector needs nothing from the router beyond port
4318; there is no restart-ordering dependency, because an exporter that cannot reach its endpoint logs and
retries rather than failing the boot.

Anything that answers an HTTP response slower than `slow_response_log_ms` (default **300 ms**) logs one
`slow_response` line with method, path, status and time-to-first-byte (#221). That is where an admin page
or REST handler regression shows up — those surfaces have no per-request log otherwise — and
`PUT /admin/api/v1/settings {"slow_response_log_ms": 50}` tightens the guard while hunting one without a
restart. `0` turns it off. Two surfaces are deliberately out of scope: a long-lived streaming response
(the guard measures the first byte, not the stream) and the `/v1` proxy, whose durations the request log
already records and whose first byte is engine prefill rather than router overhead.
