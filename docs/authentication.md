# Authentication — the four mechanisms

buncha.ai authenticates four surfaces, each with its own credential, verification path, lifetime, and
revocation method. Storage details are in [`security.md`](security.md) §2; driving the admin API is in
[`admin-api.md`](admin-api.md).

| Surface | Credential | Presented as | Verified against | Lifetime | Revocation |
| --- | --- | --- | --- | --- | --- |
| Admin REST `/admin/api/v1/…` | `lr-admin-<43>` | `Authorization: Bearer` | SHA-256 hash → `admin_api_token` row → `user_id` | only if `expires_in_days` given | delete the row — owner or admin |
| Admin web UI | `lr_session` cookie | signed `{"uid": …}` payload | signature + age ≤ 12 h, then the `User` row | 12 h absolute, no sliding | not individually revocable; account state re-checked per request |
| Proxy `/v1/…` | `sk-lr-<43>` | `Authorization: Bearer` or `x-api-key` | SHA-256 hash → live `ClientKey` row → owner | never expires | `revoked_at`, or owner deactivated |
| Tunnel agent `/tunnel` | `tun-<43>` | `Authorization: Bearer` on WS handshake | SHA-256 hash → live (`deleted_at IS NULL`) `Server` row | until regenerated or tombstoned | `POST /servers/{id}/regenerate-token` or server tombstone |

Admin tokens, client keys, and tunnel tokens are 32 random bytes encoded base64url, shown **once**, and
stored only as SHA-256 hashes. Nothing can recover a stored value, so a lost or leaked credential is
replaced and the old row revoked.

## 1. Web sessions

- The cookie is a signed, timestamped payload carrying the user id and session epoch (not a JWT, no
  server-side session store). Flags: `HttpOnly`, `SameSite=Lax`, `Secure` when `cookie_secure` is set,
  `path=/`, 12 h lifetime.
- Every request verifies the signature and age, checks the epoch, then reads the user row. A deleted
  account ends its sessions immediately (#292), including self-deletion (#294). A deactivated account
  still signs in and can see its own pages; routing, keys, admin authority, and creation are blocked at
  their gates ([`security.md`](security.md) §4). Reactivating stamps the #276 cut-off.
- Consequences of having no server-side store:
  - A session cannot be revoked individually before it expires. The session epoch revokes all sessions
    at once (#247).
  - Changing a password signs every existing session out: the write stamps the #276 cut-off, and
    `auth/deps.py` refuses older cookies. The changed account is signed out too; sign in again with
    the new password. An admin reset does the same. To end sessions without changing a password, raise
    the session epoch.
  - Lifetime is absolute: 12 h from login, no sliding renewal or idle timeout.
  - Rotating `session_secret` invalidates every session by signature; raising the epoch does it by
    payload and survives a safe rotation.
  - The signing salt is part of the signature, so changing it signs everyone out once. There are two
    salts, for the session cookie and flash messages; the CSRF cookie is not signed (#804).
- Login always writes a fresh cookie value, so a supplied value is never adopted. Failed logins write
  no cookie and count against the failed-sign-in guard (#244). Usernames match case-insensitively
  (#677); passwords do not.
- **There are two sign-out operations (#966, ruled on #1021 2026-12-23).** The top-bar **Sign out**
  clears this browser's `lr_session` cookie and writes nothing server-side; a copied cookie keeps
  working until it expires (12 h) or an account-wide revocation reaches it. The
  **Sign out all browsers** button on the Profile page stamps `sessions_invalidated_at`, so every
  cookie issued before the click is refused on its next request. Admin tokens and client keys are unaffected. Other
  account-wide revocations are a password change (#276), a deletion (#292), a raised session epoch
  (#247), or a rotated `session_secret`.
- Without `BUNCHA_AI_SESSION_SECRET`, the router generates an ephemeral per-process key
  (`ephemeral_session_secret`); every restart signs everyone out. Without `BUNCHA_AI_ENGINE_SECRET`
  too, stored upstream keys become unreadable on restart (`engine_secret_unset`). Set both in
  production.

## 2. CSRF

- Double-submit: a random token lives in the `lr_csrf` cookie (`HttpOnly`, `SameSite=Lax`) and a
  hidden field in every form; the server compares them.
- Every state-changing web route enforces it (all 31 `POST` handlers in `admin/web.py` call
  `validate_csrf()`). A missing or mismatched token gets `403`.
- The admin REST API can also authenticate with the session cookie. Relying on `SameSite=Lax` alone was
  too strong (#964): Lax is a browser rule with a grace window for recent cookies, and non-browser
  clients can send any origin. A mutating request on `/admin/api/v1/...` carrying the session cookie
  is therefore refused `403` when `Sec-Fetch-Site` is `cross-site` or when `Origin` (or `Referer` if
  absent) names a host other than the request's `Host` or `BUNCHA_AI_PUBLIC_URL`
  (`admin/origin_guard.py`). Requests with no such headers are unaffected, and Bearer requests are
  exempt because another site cannot attach that credential.
- A request with a failing Bearer header is never retried with the session cookie. A form left open
  past the 12 h cookie lifetime submits a stale token and gets `403`; reload the page.

## 3. Admin API tokens (`lr-admin-…`)

- Mint on the **Tokens** page (`/tokens`, #347) or with `POST /admin/api/v1/tokens`. `expires_in_days`
  is optional; the page pre-fills 30 days so an agent credential is time-boxed by default.
- **Tokens are minted for the caller only** (#822): a `user_id` naming another account is refused
  `403` for any caller, administrators included. For least privilege, the operator account signs in,
  mints its own time-boxed token, and hands it over out of band. `created_by` records the minter. An
  administrator's `GET /tokens` and Tokens page show every account's rows with an Owner column and can
  revoke any of them — visibility, never proxy.
- A **deactivated account cannot mint** (#292, #356): `POST /tokens` takes `require_active_account`
  and returns `403`. Revoking stays allowed — `DELETE /tokens/{id}` takes `require_user`, so a
  suspended account can still retract a credential. Tokens minted before suspension keep resolving.
- Expiry is enforced at auth; an expired token is rejected and does not fall back to the cookie.
  `last_used_at` updates on use.
- `GET /tokens` lists your own tokens; `DELETE /tokens/{id}` is owner-or-admin and deletes the row.
  The Tokens page shows live and expired tables and marks rows retired when their stamp cuts them.
- Tokens carry the full privileges of their account; there are no scopes. Least privilege comes from
  the account: normal users are blocked from users, settings, invites, and bulk config, and objects are
  owner-or-admin (#141, #194).

## 4. Client keys (`sk-lr-…`)

- Accepted as `Authorization: Bearer` or `x-api-key`; Bearer wins. The client key is stripped before
  the engine hop, and the engine's own key is injected instead.
- Authentication is a SHA-256 lookup for a row with `revoked_at IS NULL`, then a live-owner check. A
  key whose owner is deactivated stops working (`account_may_route`), always returning a generic
  `401 invalid_api_key` so the error leaks no account state.
- Results are cached per process in an LRU of 4 096 entries with a 60 s TTL. Revoking a key or
  suspending an account flushes the cache in the acting process; other workers expire within 60 s
  ([`security.md`](security.md) §2).
- Keys never expire; `revoked_at` is the only kill switch. Minting is owner-scoped, free, and refused
  `403` while the account is deactivated; revoking remains allowed.
- Before routing, the client address is checked against `ip_allowlist` (empty allows everything; a set
  list fails closed). `X-Forwarded-For` is read only from proxies in `trusted_proxy_cidrs` (empty by
  default, #443). Optional `rate_limit_per_key_per_min` is off by default.

### No credential: the anonymous principal (`allow_anonymous_access`, #208)

- Off by default; requests without a credential get `401 missing_key` on HTTP doors and the realtime
  socket. Enabling it requires `rate_limit_per_ip_unauth_per_min` to be non-zero, and that cap cannot
  be zero while the switch is on ([`security.md`](security.md) §7).
- An admitted keyless request has no `key_id`, `user_id`, or priority, and `is_anonymous` set. There is
  no guest account or sentinel id.
- Anything requiring an account is refused: `owner`/`specific` servers, privacy-mode confinement, and
  all virtual models (`proxy/eligibility.py`). `GET /v1/models` shows only models on servers shared
  with everyone.
- It queues at rank **10**, below every credentialed combination, ignores `x-priority`, and can never
  use the owner rung. `anonymous` cannot be minted (`POST /admin/api/v1/keys` returns `422`; the admin
  form refuses it; `x-priority: anonymous` is treated as unknown and becomes `medium`).
- It keeps no state: no connection pin, Responses chain, or conversation identity.
- Its address is gated by `ip_allowlist`, and the unauthenticated address bucket is its only rate
  limit. Request bodies are capped by `anonymous_max_request_body_bytes` (default and minimum 1 MiB,
  never above the credentialed ceiling), rejected with `413` before routing.
- The realtime socket stays credentialed (#208). Ledger rows carry no `key_id` or `user_id` and appear
  as anonymous traffic ([`security.md`](security.md) §7).

## 5. Tunnel tokens (`tun-…`)

- The agent presents its token in the WebSocket handshake; the router matches it to a live server row
  and closes no/unknown tokens with a policy violation. One connection per server; a second connect
  replaces the first.
- `POST /admin/api/v1/servers/{id}/regenerate-token` invalidates the old token immediately; a server
  tombstone wipes the hash and closes the live socket (#168). Rotation is the **owner's** action
  (#243 A), since minting re-credentials their machine and drops its agent. An admin can instead
  `revoke` (invalidate without minting) or delete.
- The handshake checks only that the server is not tombstoned — not `enabled` or owner account state
  (#245). Disabling is a routing switch: parked callers are released (#406), the socket stays, and
  the health loop stops probing a disabled server so it is asked nothing (#937). Its status and
  `last_seen_at` stop moving; re-enabling needs no agent restart and re-asks the engine whenever it
  can answer (#1044).
- Parked servers carry a second badge on every listing: `disabled` for the owner switch, `guard off`
  for `private_engine_urls` (#277), `address off` for the address guard (#289), with a tooltip naming
  the stop (#194).
- A suspended account's agents keep connecting, while routing, its client keys, health probes, and
  discovery stop through the gate (#292). The health cycle skips those servers without advancing the
  offline backoff, and `discover_server` refuses to dial them.

## 6. Losing a credential

| Lost | What to do |
| --- | --- |
| Admin password | Another admin sets a new one: `PATCH /admin/api/v1/users/{id}` with `password`. No self-service reset exists; if the only admin password is gone, edit the database with a fresh argon2id hash or bootstrap against a fresh data directory. |
| Admin API token | Not recoverable. Mint a new one on `/tokens` or with a session against `POST /admin/api/v1/tokens`, and `DELETE /tokens/{id}` to delete the old row. |
| Client key | Mint a replacement and revoke the old key. |
| Tunnel token | `POST /admin/api/v1/servers/{id}/regenerate-token` — owner only (#243 A) — then restart the agent with the newly shown `docker_command`. An admin can revoke it but cannot recover it for someone else. |
| Engine API key | Never shown again. The server owner re-enters it on the server form; an admin sees only `stored` or `none set`. |
| `session_secret` (#247) | See [`security.md`](security.md) §2. Rotating it signs every browser out and kills CSRF tokens; engine keys are unaffected. |
| `engine_secret` (#247) | Keep the old value in `BUNCHA_AI_ENGINE_SECRET_PREVIOUS` until re-encryption shows zero rows on the old key id. A rejected key id is unrecoverable — re-enter that server's engine key. |
| Session epoch | Not a secret: `GET /admin/api/v1/session-epoch` reads it; `POST` raises it and signs every browser out. Other credentials are unaffected. |

Two guards prevent lockout: first-boot bootstrap always creates an admin (and refuses a seed that
breaks username or password rules, naming the key and minimum), and the **last active admin** cannot
be demoted, disabled, or deleted (`admin/last_admin_guard.py`, `409` on REST, and the Users page's
Admin toggle shows "Cannot remove the last admin."). The count is decided **inside the write** since
#967: one `UPDATE` with a subquery answers while SQLite holds the write lock, so two admins demoting
each other simultaneously cannot leave zero administrators.

## 7. What is not decided yet

Open items and recorded findings, not shipped behaviour:

- **Username enumeration through the sign-up form (#290 → decided on #452)** — both unauthenticated
  surfaces are bounded: sign-in by the failed-sign-in guard (#244, `admin/login_guard.py`, with
  per-username delay, per-address cap, Users-page visibility and reset, and `login_storm`), and signup
  by a per-address submission cap and a deployment-wide submission budget (`signup_storm` and
  `signup_global_storm`, [`security.md`](security.md) §4). The form still answers differently for an
  existing username: the maintainer ruled on 2026-12-13 that the applicant's message is worth more
  than hiding that on a hand-approved deployment, and the budget is the control.
- **#247 — shipped.** Separate `session_secret` and `engine_secret` jobs, key ids on stored keys,
  accepted-previous rotation with a re-encrypt drain, and a session epoch.
- Two findings recorded on #107 without tickets: admin tokens have **no capability scope** (only user
  scoping and optional expiry), and there is **no supported password-recovery path** for the last
  admin.
