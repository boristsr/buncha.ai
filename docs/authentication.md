# Authentication — the four mechanisms

buncha.ai authenticates four surfaces, and no two of them share a credential, a verification
path, or a lifetime. This page states the **model**: what each credential is, how it is checked on
every request, how it expires, how it is revoked, and what you do when one is lost. What is
*stored* for each is in [`security.md`](security.md) §2; how you *drive* the admin API is in
[`admin-api.md`](admin-api.md).

| Surface | Credential | Presented as | Verified against | Lifetime | Revocation |
| --- | --- | --- | --- | --- | --- |
| Admin REST `/admin/api/v1/…` | `lr-admin-<43>` | `Authorization: Bearer` | SHA-256 hash → `admin_api_token` row → its `user_id` | only if `expires_in_days` was given | delete the row — owner or admin |
| Admin web UI (same routes) | `lr_session` cookie | signed payload `{"uid": …}` | signature + age ≤ 12 h, then the `User` row | 12 h absolute, no sliding | not revocable; account state is re-checked per request |
| Proxy `/v1/…` | `sk-lr-<43>` | `Authorization: Bearer`, or `x-api-key` (#163) | SHA-256 hash → a live `ClientKey` row → its owner | never expires | `revoked_at`, or the owner going inactive |
| Tunnel agent `/tunnel` | `tun-<43>` | `Authorization: Bearer` on the WS handshake | SHA-256 hash → a live (`deleted_at IS NULL`) `Server` row | until regenerated or tombstoned | `POST /servers/{id}/regenerate-token`, or the server tombstone — which closes the live socket (#168) |

Admin tokens, client keys and tunnel tokens are 32 random bytes encoded base64url
(`security.new_token`), shown **once** and stored only as SHA-256 hashes. Nothing in the router can
turn a stored value back into one of them, so "lost" and "leaked" are handled the same way: mint a
replacement and revoke the old row.

---

## 1. Web sessions

- The cookie is a signed, timestamped payload carrying the **user id** and the **session epoch** —
  `URLSafeTimedSerializer(session_secret, salt="buncha-ai.session")` (`auth/serializers.py`,
  `auth/sessions.py`). It is not a JWT: no claims, nothing a third party can verify, and no
  server-side session store.
- Flags: `HttpOnly`, `SameSite=Lax`, `Secure` when `cookie_secure` is set (TLS behind a proxy),
  `path=/`, `max_age` 12 h (`auth/sessions.py`).
- Verification is signature + age, then the **epoch must equal the stored one**, then a **fresh read
  of the user row** on every request (`auth/deps.py`). That row read is what makes the no-store
  design safe: it consults the account's live state each time, so a cookie whose signature and age
  still pass is not enough. What it consults since #292 is `deleted_at` rather than `is_active`:
  **deleting** an account ends its sessions at once — including a deletion the account performs on
  itself (#294), whose own response clears the cookie it just made inert — while **deactivating** one
  deliberately does
  not — a suspended account still signs in and keeps the pages about its own objects, and the
  consequences (routing, its client keys, its administrative authority, every create) are enforced at
  the gates instead of at the door (`docs/security.md` §4).
- Consequences of having no store, stated plainly:
  - A session **cannot be revoked individually before it expires**. Delete an account and its cookie
    dies with the row check; a suspension leaves it working, which is the point of #292 — and
    reactivating the account stamps the #276 cut-off so a session opened during the suspension ends
    there instead of carrying on unnoticed.
    What *is* revocable is everyone at once: the session epoch (#247).
  - Changing a password **does** sign every existing session out: the write stamps the #276 cut-off,
    and `auth/deps.py` refuses a cookie issued before it. The account you changed it on is signed out
    too — the page says so, and signing in again with the new password is the expected flow — so
    rotating a password is the recovery step for an account someone else has reached. An
    administrator resetting someone else's password cuts the same way (`admin/users.py`). To end
    sessions without changing any credential, raise the epoch instead
    (`POST /admin/api/v1/session-epoch`, or the Settings page): that is the everyone-at-once lever.
  - Lifetime is absolute: 12 h from login, no sliding renewal, no idle timeout. A panel left open
    past that returns you to `/login`.
  - Rotating `session_secret` invalidates every session at once, by signature; raising the epoch does
    it by payload, which is the half that survives a rotation done the safe way — see §6 and #247.
  - The **salt** is part of what a signature covers, so changing it has the same effect as rotating
    the secret. #580 renamed both salts with the product, which signs every browser out on that
    build's first boot even with an unchanged `BUNCHA_AI_SESSION_SECRET` (the old strings are
    recorded in `auth/serializers.py`). That cost is paid once, on an upgrade nobody is mid-way
    through; the salt strings are not expected to move again. There are **two** salts. The CSRF cookie
    is never signed — `auth/csrf.py` issues an opaque random token and compares the cookie with the
    submitted field, so a signature would cover a comparison that never consults one (#804), and there
    is no third salt to rename or rotate.
- Login always writes a **freshly generated** cookie value (`admin/web.py`), so a value an
  attacker supplied is never adopted: session fixation has nothing to fixate. A failed login writes
  no cookie at all and now counts against the failed-sign-in guard (#244), which slows further
  attempts against that username and caps attempts from that address — see `docs/security.md` §4.
  A username is matched **in any case** (#677): `Admin` reaches the `admin` account, because
  uniqueness already treats the two spellings as one name. The password is not folded — a wrong
  password refuses in either case.
- **There are two sign-out operations (#966, ruled on #1021 2026-12-23).** The top-bar **Sign out**
  clears this browser's `lr_session` cookie and writes nothing server-side; because there is no
  server-side session store, a copied cookie keeps working until it expires (12 h) or one of the
  account-wide revocations below reaches it. The **Sign out all browsers** button on the Profile page
  (beside the password form) stamps the account's `sessions_invalidated_at` cut-off — the same #276
  mechanism a password change uses — so every cookie issued before the click is refused from its next
  request. Admin API tokens and client keys are separate credentials and keep working either way.
  The other account-wide revocations are a **password change** (#276), a **deletion** (#292, refused
  by the row check), a raised **session epoch** (#247, every browser at once), or a rotated
  `session_secret` (invalidates every signature).
- With `BUNCHA_AI_SESSION_SECRET` unset the router generates an ephemeral key per process
  (`config.py`, logged as `ephemeral_session_secret`). Every restart is then a rotation: no session
  survives it. With no `BUNCHA_AI_ENGINE_SECRET` either, upstream keys are encrypted under a key
  derived from that ephemeral value, so they become unreadable at the next restart too
  (`engine_secret_unset`). Set both in production.

## 2. CSRF

- Double-submit: a random token lives in the `lr_csrf` cookie (`HttpOnly`, `SameSite=Lax`) and in a
  hidden field of every form; the server compares them (`auth/csrf.py:39-42`). An attacker can
  neither read the cookie nor know the token.
- Every state-changing web route enforces it — all 31 `POST` handlers in `admin/web.py` call
  `validate_csrf()` — so no form bypasses it by omitting the field, and a missing or mismatched
  token is a `403`, not a silent accept.
- The admin REST API is reachable with the session cookie too, and it has **no CSRF field to
  compare** — its bodies are documents an agent builds, not forms. `SameSite=Lax` is the default that
  keeps a browser from sending the cookie on a cross-site POST, and it was documented as the whole
  protection; that claim was too strong (#964). Lax is a browser's rule rather than the server's, its
  POST half has a grace window for a cookie set within the last two minutes in Chrome, and a client
  that is not a browser can attach any origin it likes. So the server answers it: a mutating request
  on `/admin/api/v1/...` that carries the session cookie is refused `403` when `Sec-Fetch-Site` says
  `cross-site`, or when `Origin` — failing that, `Referer` — names a place that is neither this
  request's `Host` nor `BUNCHA_AI_PUBLIC_URL` (`admin/origin_guard.py`). Absence is not evidence, so
  curl and SDK clients that send none of those headers are unaffected, and a request carrying a
  `Bearer` credential is left alone entirely: an admin API token cannot be attached by another site's
  page, because CORS grants no credentials (`docs/api.md` §9).
- A request that carries a Bearer header which fails is **not** retried with the session cookie
  (`auth/deps.py:57-58`): a mixed request cannot authenticate by accident.
- One operational wrinkle: the CSRF cookie ages with the session (12 h). A form left open longer
  than that submits a stale token and gets `403`; reloading the page fixes it.

## 3. Admin API tokens (`lr-admin-…`)

- Mint on the **Tokens** page (`/tokens`, #347), or with `POST /admin/api/v1/tokens`
  (`admin/api.py:50-83`). `expires_in_days` is optional — omit it and the token never expires; the page
  pre-fills 30 days so an agent credential is time-boxed unless the operator deliberately clears it.
  **Tokens are minted for the caller only** (#822): a `user_id` naming another account is refused `403`
  for any caller, administrators included — an admin never holds a credential that speaks as another
  account. The dedicated-operator pattern is that the operator account signs in and mints its **own**
  time-boxed token, then hands it over out of band; `created_by` still records the minting account.
  An administrator's `GET /tokens` and Tokens page list **every** account's rows with an Owner column
  (#822's containment view) and can revoke any of them — visibility, never proxy.
- Minting is a create, so a **deactivated account cannot mint** (#292, and #356 for this route):
  `POST /tokens` takes `require_active_account` and answers `403` with the standard suspension
  sentence. (#822 subsumes the old parked-target rule: a `user_id` naming another account is
  refused for any caller whatever that account's state, with the containment sentence.)
  Revoking is the other half of the posture and stays open — `DELETE /tokens/{id}` takes
  `require_user`, so an account that is suspended can still cut a credential it no longer wants.
  Tokens minted *before* the suspension keep resolving (#292's rule: a suspension retires nothing);
  it is the accumulation of new ones that stops.
- Expiry is enforced at auth: an expired token is rejected, and like any bad Bearer header it does
  not fall back to the cookie (`auth/deps.py:36-58`). `last_used_at` is updated on use.
- `GET /tokens` lists **your own** tokens; `DELETE /tokens/{id}` is owner-or-admin and deletes the
  row. Revoked tokens cannot be listed or recovered. The **Tokens** page renders the same list as two
  tables — live, and expired-with-their-expiry-shown (#347) — and marks a row **retired** when
  #288's stamp cuts it, so the page cannot call a token live while a call with that value answers 401.
- Scope: a token carries the full privilege set of the user it belongs to. There is no read-only
  token and no per-endpoint scope, so least privilege comes from the account, not the token —
  mint for a dedicated operator user and time-box it with `expires_in_days`.
- A normal user's token is already least-privilege by construction: users, settings, invites and
  bulk config are `require_admin`, and every server/profile/key object is owner-or-admin (#141,
  #194). What an admin may do to someone else's object is itself a live decision — #243.

## 4. Client keys (`sk-lr-…`)

- Accepted in `Authorization: Bearer` or in `x-api-key` so Anthropic clients need no
  reconfiguration (#163). Bearer wins when both are present. The caller's key is stripped before
  the engine hop; the engine's own key is injected there instead (`build_client` in
  `proxy/transport.py`, and since #529 it rides the server's reused client as a default header).
- Authentication is a SHA-256 lookup for a row with `revoked_at IS NULL`, then a live owner check
  — a key whose owner is deactivated stops working (`auth/keys.py`, `account_may_route`). This is
  the one place #292's suspension reaches an inference client, and it stays a generic
  `401 invalid_api_key`: telling whoever holds the key that an account was suspended would make the
  error a state oracle, the same reason #288 keeps a revoked key generic.
- Results are cached in a process-local LRU, TTL 60 s, 4 096 entries (`auth/keys.py:25-26`).
  Revoking a key and suspending an account flush the cache **in the acting process**
  (`admin/keys.py`, `admin/account_lifecycle.py`), so on a single worker revocation is immediate; on a
  multi-worker deployment the other workers age out within the 60 s TTL — the bound documented in
  [`security.md`](security.md) §2, "Credential invalidation and the ≤60 s key-cache window". A
  reactivation needs no flush: a refused key is never cached, so the next lookup is already honest.
- Keys never expire; `revoked_at` is the only kill switch. Minting is owner-scoped, free, and refused
  with `403` while the account is deactivated (#292) — minting one would hand out a credential that
  cannot authenticate. Revoking what the account holds stays allowed.
- Before any routing work the client address is checked against `ip_allowlist` — an empty list
  allows everything, a configured list **fails closed** on an unknown address — and
  `X-Forwarded-For` is read only when the connection came from a proxy listed in
  `trusted_proxy_cidrs`, empty by default, so an unlisted caller's header is ignored and its real peer
  is what the list is checked against (#443;
  `auth/keys.py:92-107`). The optional per-key token bucket `rate_limit_per_key_per_min` is off by
  default.

### No credential at all: the anonymous principal (`allow_anonymous_access`, #208)

- Default **off**, so a request with no credential keeps answering `401 missing_key` on every HTTP
  door and on the realtime socket. Turning it on is refused while
  `rate_limit_per_ip_unauth_per_min` is `0`, and that cap is refused at `0` while the switch is on —
  the pair rule and the reason for it are in [`security.md`](security.md) §7.
- An admitted keyless request resolves to a principal whose `key_id`, `user_id` and `priority` are
  all `None` and whose `is_anonymous` flag is set (`auth/keys.py`). There is deliberately no
  reserved id or "guest" account standing in for them: a sentinel would be a key and an account
  that some later query could match, and the point of this tier is that there is nothing to grant.
- Every rule that needs an account therefore **refuses** the caller instead of guessing:
  servers of scope `owner` and `specific` and privacy-mode confinement
  (`proxy/eligibility.py:130-162`), and every virtual profile — including one whose scope is
  `all`, because a profile is a pool, a strategy and per-member defaults its owner chose
  (`proxy/eligibility.py`). `GET /v1/models` narrows by the same read, so a keyless
  listing offers only the models of servers shared with everyone.
- It queues at rank **10**, below every credentialed `(key, request)` combination, and its
  `x-priority` header is ignored, so a keyless client cannot raise itself (`routing/priority.py`).
  That tier is now a `KeyPriority` member rather than a bare constant past the table, which keeps the
  rank map total over the model: a key row whose priority was set to `anonymous` by editing the
  database directly resolves to rank 10 at admission instead of raising `KeyError`. No write path can
  mint it — `POST /admin/api/v1/keys` answers `422`, the admin key form refuses it server-side rather
  than trusting the `<select>`, and a credentialed client sending `x-priority: anonymous` is treated
  like any unrecognised value and gets `medium`, because the tier comes from having no key and never
  from a header. It also never gets the owner rung, because that rung belongs to an account and this
  caller has none.
- It holds nothing across requests: no connection pin (`routing/pins.py`), no Responses-API
  chain — it records none, and continuing or reading one is refused exactly as another key's is —
  and no conversation identity, which is keyed on the key and would otherwise merge every
  stranger's turns into one conversation.
- Its address is still gated by `ip_allowlist`, and the **unauthenticated** address bucket is its
  only rate limit: such a request is charged and never refunded. The per-key bucket and the
  authenticated-address bucket describe a credential, so neither applies to it.
- Its request body is bounded by `anonymous_max_request_body_bytes` (default 1 MiB, minimum 1 MiB)
  rather than by the general `max_request_body_bytes` (#208). The rate bucket above answers how often
  a keyless client may ask; this answers how much one ask may cost, which nothing else on the public
  door does. It is refused with 413 before routing, and it can be raised to — never past — the
  ceiling a credentialed request gets.
- The realtime socket is the one door that stays credentialed (#208's decision): a keyless session
  would hold a server slot for minutes. A keyless upgrade is denied with `401 missing_key` exactly
  as before.
- Its ledger rows carry no `key_id` and no `user_id`, so per-account and per-key analytics report
  them as anonymous traffic rather than attributing them to somebody; `docs/security.md` §7
  carries the ledger treatment.

## 5. Tunnel tokens (`tun-…`)

- The agent presents its token in the WebSocket handshake; the router looks it up against a live
  server row and closes the connection with a policy violation on no/unknown token
  (`tunnel/endpoint.py:30-41, 106-118`). One connection per server — a second connect closes the
  first.
- Regenerating a token (`POST /admin/api/v1/servers/{id}/regenerate-token`) invalidates the old one
  immediately, and a server tombstone wipes `tunnel_token_hash` **and** closes the live socket
  (#168 gap 1). Minting is the **owner's** action, not the operator's (#243 A): a token mint is a
  take-over of someone else's inference host — it re-credentials their machine, drops their running
  agent, and hands the Docker command for it to the caller. An admin who wants to stop a server uses
  `revoke` (invalidates the current token, creates none) or delete.
- The handshake checks only that the server is not tombstoned — it does not check `enabled` or the
  owner's account state. **That is the decision, not a gap** (#245): disabling is a routing switch, not
  a connection cut. The switch does reach the queue — #406 releases the callers parked on the machine,
  it does not drain them — but not the socket. It does stop **asking** (#937, ruling A): the health loop
  probes only an enabled server (`monitor/health.py`), and that loop is the router's only periodic
  discovery caller, so a disabled machine receives nothing from the router at all — no request, no probe,
  no model refresh. That is what the switch is for: an operator may be keeping a room quiet, and a health
  check would spin the engine up. Its `status` therefore keeps whatever the last probe said, its
  `last_seen_at` stops moving, and its model rows are what discovery last wrote — at the agent's connect,
  or at the last *Refresh models*. Re-enabling needs no agent restart, and it re-asks the engine the
  questions *Refresh models* asks whenever the engine can answer (#328, #636, #1044): always for a direct
  row, and for a tunnel row while its agent is connected. With a tunnel agent away nobody can be asked, so
  that enable succeeds and the row answers from what its agent last reported until it reconnects or someone
  presses *Refresh models*. What says it is parked is a **second
  badge** beside that status, on every page that lists the server: `disabled` for the owner's switch,
  `guard off` for #277's revocation switch, `address off` for #289's address guard, with a tooltip
  naming which stop is in effect and who can end it (#194). It was the Servers card alone until
  #348, which carries the enable flag into the analytics rows so the Dashboard and Analytics stats
  tables badge it too and the live poll (#120) keeps the badge through its 5-second refresh.
  Routing refuses it (`proxy/eligibility.py`), and that
  is the whole effect. The controls that actually sever an inference host are `revoke`,
  `regenerate-token` and delete (a tombstone closes the live socket, #168 gap 1).
  #292 settled the question #142 left open — whether a *deactivated account* is the one case where the
  fleet kill-switch does disconnect its hosts — with **no**: a suspended account's agents keep
  connecting, while routing, its client keys, its engines' health probes and its discovery all stop
  through the gate. Severing the machines would make the state unfixable by the person who owns them,
  and suspending an account says nothing about the hardware. What the parked fleet no longer does is
  consume discovery work: the health cycle skips those servers (without advancing the offline backoff,
  #32) and `discover_server` refuses to dial them.

## 6. Losing a credential

| Lost | What to do |
| --- | --- |
| Admin password | Another admin sets a new one: `PATCH /admin/api/v1/users/{id}` with `password`. There is **no self-service reset** and no emailed link — if the only admin password is gone, recovery is a direct database edit (write a fresh argon2id hash) or a new bootstrap against a fresh data directory. |
| Admin API token | Not recoverable. Mint a new one on the **Tokens** page (`/tokens`, #347) or with a browser session against `POST /admin/api/v1/tokens`. Retire the old row with `DELETE /tokens/{id}` — it **deletes** the row, since a token has no `revoked_at` column — so it stops listing as live. |
| Client key | Mint a replacement and revoke the old key. |
| Tunnel token | `POST /admin/api/v1/servers/{id}/regenerate-token` — **its owner's only** (#243 A) — then restart the agent with the newly shown `docker_command`. An administrator cannot recover a lost tunnel token for someone else's server; the owner rotates it, or an admin revokes it so the agent stops connecting. |
| Engine API key | Never shown again after it is set. Re-enter it on the server's settings form — **its owner's only** (#243 A): an administrator sees `stored` or `none set`, and can neither read, replace nor clear it. |
| `session_secret` (#247) | Rotation procedure in `docs/security.md` §2. Changing it signs every browser out and kills CSRF tokens, and nothing else: stored engine keys are unaffected, because they are encrypted under `engine_secret`. To sign everyone out without changing the secret, raise the session epoch. |
| `engine_secret` (#247) | Rotation needs the old value kept in `BUNCHA_AI_ENGINE_SECRET_PREVIOUS` until the re-encrypt counts show zero rows on the old key id. A key whose id is no longer accepted cannot be recovered — re-enter that server's engine API key. |
| Session epoch | Not a secret, and not recoverable by design: `GET /admin/api/v1/session-epoch` reads it, `POST` raises it and signs every browser out. Client keys, admin tokens and tunnel agents are unaffected. |

Two guards keep this from becoming a lockout: first-boot bootstrap always creates an admin
(`bootstrap.py`, printing a generated password once to the console when none is configured — and
since #246 it **refuses** a seed that breaks the username or password rule, naming the key and the
minimum, so a typo in `data/config.yaml` cannot produce an admin nobody can sign in as), and the
**last active admin** cannot be demoted, disabled, or deleted (`admin/last_admin_guard.py`, `409` on
the REST half; the Users page's **Admin** toggle enforces the same rule and says "Cannot remove the last
admin." — #684 asked whether demotion was the loophole, and it is not). The count is decided **inside
the write** since #967. It used to read "how many active administrators are there" and then apply the
change, so two administrators demoting each other at the same moment both counted two and both writes
landed — measured on two admin rows and two sessions, that left nobody who can administer the
deployment, on a file-backed WAL database as well as an in-memory one, because SQLite re-evaluates each
write against the file after the other has committed. The guard now issues one `UPDATE` whose `WHERE`
clause carries that count as a subquery, so SQLite answers it while holding the write lock, and zero
rows affected is the refusal; the reservation writes the row's own current value, so the door still
performs its own change, and a SQLite lock timeout answers the same refusal rather than a `500`. The
Profile page's hint about the erasure control keeps the plain read-only count, because a page render
must not take the write lock.

## 7. What is not decided yet

These are open tickets, not shipped behaviour — read them before trusting the model above to hold
under attack:

- **Username enumeration through the sign-up form (#290 → decided on #452)** — both unauthenticated surfaces
  are bounded: sign-in by the failed-sign-in guard (#244: `admin/login_guard.py`, per-username delay,
  per-address attempt cap, Users-page visibility and reset, `login_storm` notification) and sign-up twice
  over, by a per-address submission cap with its own figure and a `signup_storm` event (#290) and by a
  submission budget for the whole router with a `signup_global_storm` event (#452), both in
  `docs/security.md` §4. The form **keeps** answering differently for a username that already exists: the
  maintainer ruled on 2026-12-13 that the message an applicant needs is worth more than the enumeration
  risk, since on a deployment that approves accounts by hand a stranger cannot reach an active account
  with it. What the ruling did change is the reach of that answer — the budget is the control, and it is
  keyed on the deployment precisely so that changing source address does not widen it.
- **#247 — shipped.** Two secrets that each do one job (`session_secret` signs cookies,
  `engine_secret` encrypts stored upstream keys), stored keys carry the key id that wrote them, an
  accepted-previous list plus a re-encrypt drain make rotation a procedure, and a session epoch signs
  every browser out without touching a credential. `docs/security.md` §2 and `docs/deployment.md`.
- Two findings recorded on #107 without tickets: admin tokens have **no capability scope** (only
  user scoping and optional expiry), and there is **no supported password-recovery path** for the
  last admin.
