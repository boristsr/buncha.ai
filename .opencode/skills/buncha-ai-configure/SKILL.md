---
name: Configure a remote buncha.ai server
description: Configure a remote buncha.ai instance from a base URL and one admin token — register a tunnel or direct inference server, connect its agent, confirm it is routable, mint a client key, and run a test inference, via the admin REST API or the MCP tools
---

## Overview

This skill walks an agent from **"I have a router base URL and one admin token"** to
**"a live, routable inference server on a remote host serving OpenAI-compatible traffic."**
The inference engine is almost always on a *different* machine than the router, so the flow
assumes a remote host throughout. A last section federates with **another buncha.ai** (#1177, #1201):
invite a peer by handle and its models become routable as `<handle>/<model>`.

Two equivalent surfaces exist. Pick one:

- **Admin REST API** (`/admin/api/v1/...`, bearer token) — raw `curl`, works anywhere. This is
  what the numbered flow below uses.
- **MCP tools** — the router ships an MCP server that wraps the same API as agent tools; see
  [MCP alternative](#mcp-alternative-agent-native) if your harness has those tools registered.

Both enforce the same ownership, slug, SSRF, and shown-once-secret rules. The authoritative
references are `docs/admin-api.md` and `docs/mcp.md` in the `buncha.ai` repo; this skill is
the opinionated runbook, not a replacement for reading `GET /openapi.json` when a field is unclear.

### Inputs you must already have

| Input | Example | Where it comes from |
|---|---|---|
| `BASE` | `https://router.example.com` | the running router's public URL |
| `ADMIN_TOKEN` | `lr-admin-…` | minted once by a signed-in admin on the **Tokens** page (`/tokens`, #347) or via `POST /admin/api/v1/tokens` (see note below) |

> **This skill does not mint the first token.** Bootstrapping the very first admin token is a human
> step: sign in at `/login` as the bootstrap admin and mint on **Tokens** (`/tokens`), where the value
> is shown once (#247) — or drive `POST /admin/api/v1/tokens` with the session cookie, the recipe in
> `docs/admin-api.md §2`. Assume you were *given* a token. Prefer a **dedicated operator
> account's** token (minted with `user_id` + `expires_in_days`), not a full admin token: an
> operator token manages servers/keys/profiles but is blocked from users/settings/invite-codes
> and it expires.

Set them once:

```bash
BASE=https://router.example.com
ADMIN_TOKEN=lr-adm…n   # acts as the operator, not admin
AUTH=(-H "Authorization: Bearer $ADMIN_TOKEN")
```

## Golden rules (read before acting)

1. **Secrets are shown ONCE.** `tunnel_token`, `docker_command`, client `key`, and admin `token`
   are returned only in the create response and cannot be re-read. Capture them immediately; if
   lost, rotate (`regenerate-token`) rather than expect to re-fetch.
2. **Ownership is owner-or-admin.** Every object is scoped to its owner unless you are an admin.
   A normal-user token can only see/manage its own servers/keys/profiles.
3. **Names are slugs** `[A-Za-z0-9_.-]`, unique among **active** entries. A bad charset is `422`;
   a taken name is `409`. Deleting tombstones the row so the name frees up.
4. **Admin errors are `{"detail": "..."}`** (FastAPI), *not* the OpenAI error envelope. The OpenAI
   envelope belongs to the `/v1` proxy surface only. **Do not confuse the two APIs:**
   `/admin/api/v1/...` configures the router (admin token); `/v1/...` runs inference (client key).
5. **Bulk setup is additive/idempotent, and admin-only.** `POST /admin/api/v1/config` creates
   missing entries and updates mutable fields but **never deletes**; `GET /admin/api/v1/config`
   exports the same document. Both routes require an **admin** token, so an operator token gets
   `403` there — with an operator token, do bulk setup as the ordinary per-object calls. When
   config *creates* a tunnel server it generates a tunnel token but returns only per-section
   counters: the plaintext token is never in the response, so that server's agent cannot be
   started from the import — call `POST /servers/{id}/regenerate-token` for a usable
   `tunnel_token` + `docker_command`. An entry matching an existing server leaves that server's
   token alone, so applying a config export never breaks a running agent. Rotate deliberately
   with the same route.

## The core flow (tunnel mode — the common case)

### 1. Confirm the token and your role

```bash
curl -s "${AUTH[@]}" "$BASE/admin/api/v1/me"
# {"id":2,"username":"gpu-operator","email":null,"is_admin":false}
```

A `401` means the token is missing/invalid/expired — stop and get a fresh one. `is_admin` tells
you whether you can reach admin-only routes; you generally do **not** want to.

### 2. Create a tunnel server and capture the shown-once secrets

```bash
curl -s -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$BASE/admin/api/v1/servers" \
  -d '{"name":"gpu1","connect_mode":"tunnel","engine_url":"http://127.0.0.1:8000","max_concurrent":4}'
```

The response is the server **plus two shown-once secrets**:

```json
{
  "id": 7, "name": "gpu1", "connect_mode": "tunnel",
  "engine_url": "http://127.0.0.1:8000", "status": "offline",
  "online": false, "enabled": true, "model_count": 0, "routable": false,
  "tunnel_token": "tun-…",
  "docker_command": "docker run -d --name buncha-ai-tunnel-gpu1-7 --restart unless-stopped \\\n  --network host \\\n  -e ROUTER_URL=\"wss://router.example.com/tunnel\" \\\n  -e TUNNEL_TOKEN=\"tun-…\" \\\n  -e ENGINE_URL=\"http://127.0.0.1:8000\" \\\n  <registry>/buncha-ai-tunnel:latest"
}
```

**Capture `id`, `tunnel_token`, and `docker_command` now.** `engine_url` is the engine's OpenAI
base URL *as seen from the inference host* (usually `http://127.0.0.1:<engine-port>` because the
agent runs on that host). `max_concurrent` caps in-flight requests on that engine.

### 3. Run the agent on the remote inference host

Copy the returned `docker_command` **verbatim** and run it on the machine hosting the engine. The
agent makes a single **outbound** WSS connection to `ROUTER_URL` — no inbound ports, no firewall
punching. It authenticates with `TUNNEL_TOKEN` and reaches the local engine via `ENGINE_URL`.

If you did not keep `docker_command`, `GET /servers/{id}/connect-instructions` returns it with a
`<PASTE_TUNNEL_TOKEN_FROM_CREATE>` placeholder (non-destructive). If the *token* is gone, mint a
fresh pair with `POST /servers/{id}/regenerate-token` (invalidates the old token).

### 4. Poll until routable

The server is not usable until the agent connects **and** models are discovered. Poll the single
field that folds both modes together:

```bash
curl -s "${AUTH[@]}" "$BASE/admin/api/v1/servers/7"
# {"id":7,"status":"online","online":true,"enabled":true,"model_count":3,"routable":true}
```

`routable` = enabled **and** live **and** `model_count > 0` **and** not deleted. Loop with a short
sleep until `routable: true` before sending any traffic. `online` is tunnel-specific (an agent
connection is present); a direct server is live unless `status` is `degraded`.

While it is false, read **`routable_reason`** rather than working the conjunction out for yourself
(#934): it is the first rule routing would decline this machine on — `owner_parked`, `disabled`,
`degraded`, `link_down`, `no_available_model`, `deleted` — and `null` once the row routes. It exists
because the five fields it summarises are each true on their own while their conjunction is false: a
row reading `status: online`, `online: true`, `model_count: 1`, `routable: false` was reported as a
dead tunnel, and its switch had been off for a month.

### 5. Mint a client key and run a test inference

Client keys authenticate the `/v1` proxy (a *different* credential from the admin token):

```bash
curl -s -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$BASE/admin/api/v1/keys" \
  -d '{"name":"gpu1-test","priority":"medium"}'
# {"id":4,"name":"gpu1-test","key":"sk-lr-…","key_prefix":"sk-lr-…",...}   # `key` shown ONCE
```

Discover the exact model ids this key may call, then make a real call. Model ids are namespaced
`<server>/<model>` (e.g. `gpu1/llama-3.1-8b`):

```bash
CLIENT_KEY=sk-lr-…         # from the create response above
curl -s "$BASE/v1/models" -H "Authorization: Bearer $CLIENT_KEY"   # routable models for this key

curl -s -X POST "$BASE/v1/chat/completions" \
  -H "Authorization: Bearer $CLIENT_KEY" -H "Content-Type: application/json" \
  -d '{"model":"gpu1/llama-3.1-8b","messages":[{"role":"user","content":"ping"}]}'
```

A successful completion proves the whole path (router → tunnel → engine) is live. The two failures
mean different things and neither is worth guessing about: a `503 model_unavailable` carrying
`Retry-After` means the router has the model but its server is not routable yet (#32 — tunnel agent
not connected, server disabled or degraded), so re-check step 4 and retry. A `404 model_not_found`
means no server this key may use hosts that name — a wrong id, or a key that cannot see the server.

## Direct-mode variant (no agent process)

When the router can dial the engine directly (same host, or a reachable URL), skip the tunnel:

```bash
curl -s -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$BASE/admin/api/v1/servers" \
  -d '{"name":"gpu-direct","connect_mode":"direct","engine_url":"http://10.0.0.5:8000","max_concurrent":4}'
```

On create, direct mode runs an immediate health check that **also discovers models**, so the
response often already shows `routable: true` with `model_count > 0` — no docker step, no polling
loop. `engine_url` is SSRF-guarded, but **private and loopback addresses are allowed by default**
(`allow_private_engine_urls=True`) — this router exists to dial your own engines, so
`http://127.0.0.1:8000` and `http://10.0.0.5:8000` are valid targets — and so is
`http://[::1]:8000` (#302: Python reports `::1` as *reserved*, and that band is refused, so the guard
carves loopback out of it rather than refusing an engine on the IPv6 loopback). Only link-local
(including the `169.254.169.254` metadata address), multicast, unspecified, and reserved ranges other
than loopback are always refused; set the flag `False` to also refuse private/loopback on a
multi-tenant deployment. A refused URL
answers `422` on the create or PATCH. That flag is also a **revocation switch** (#277): writing it
`false` takes every stored direct server whose URL is already private out of routing at that moment —
no restart, no re-save, and the row is badged `guard off` (`disabled_by_guard: "private_engine_urls"`)
and cannot be enabled by hand meanwhile — and writing it `true` again puts back exactly those rows and
nothing a person had switched off. So a server you did not touch can leave rotation because an
operator moved a setting: read `disabled_by_guard` before you debug the engine. Steps 5 (client key +
test call) are identical.

## MCP alternative (agent-native)

If your harness has the router's MCP tools registered (`uv run buncha-ai-mcp`, configured with
`BUNCHA_AI_BASE_URL` + `BUNCHA_AI_ADMIN_TOKEN`), the same flow is a few tool calls — no curl:

1. `create_server(name="gpu1", connect_mode="tunnel", max_concurrent=4)` → capture the shown-once
   `tunnel_token` + `docker_command`.
2. Run that `docker_command` on the inference host.
3. Poll `get_server(server_id)` until **`routable: true`** (`server_id` is the tool's parameter name).
4. `list_models()` → the exact `<server>/<model_id>` ids clients send to `/v1`.

Beyond those four, the tools cover `list_servers`, `update_server`, `enable_server`/`disable_server`,
`revoke_server`, `regenerate_token`, `delete_server`, `connect_instructions` (command without
rotating the token) and `model_capacity(model)` — how much of a model is serveable right now,
excluding offline and tombstoned contributors — plus, since #430, everything the `curl` steps above do
by hand: `list_model_costs` / `set_model_cost` / `clear_model_cost`, the generation-default tools
(`list_param_fields`, `list_model_params`, `get_model_params`, `set_model_params`,
`copy_model_params`, `apply_model_params_to_server`), and all four key tools — step 5's mint as
`create_client_key` (its `key` shown once), `list_client_keys` (prefixes and `last_used_at`, never the
secret), `client_key_snippets` (ready-to-paste client configs for OpenCode/Codex/Claude Code/Open
WebUI/curl, with the ids this key can address, #123/#350) and `revoke_client_key` — which an agent
should call when its own test is finished, not leave to a human. `export_config` / `import_config`
round-trip whole documents; the narrow tools exist so a narrow change stays reviewable. Two defaults
bite: `list_servers` and `list_client_keys` default to `deleted="active"` while the REST endpoints
behind them default to `all`, so a tool call and a `curl` of the same URL disagree unless you pass
`?deleted=all` (`docs/mcp.md`).

## Federate with another router (#1177 stage 1, #1201)

A peer is another buncha.ai, invited by a **handle** that becomes the prefix of every federated model
id it contributes (`lab-b/<their-id>`). Two operators each complete their own half — an agent holds one
credential and can only ever write **this** router's side. `docs/peering.md` is the model; this is the
order, with the REST door and its MCP tool named together.

1. `GET /admin/api/v1/peering/identity` / `get_peering_identity()` — this box's `instance_id`,
   `public_key` and **`fingerprint`**. Send the fingerprint to the other operator beside the code in
   step 2: `docs/peering.md` §8's trust step is both of them reading one string on two screens, and a
   peer row carries only what *their* side proved.
2. `POST /admin/api/v1/peers` `{"handle":"lab-b","base_url":"https://router-b.example"}` /
   `create_peer(handle, base_url)` → capture the shown-once **`peering_code`** and send it to them. The
   handle is a claim on the shared id namespace, so check `GET /servers` and the usernames first: a
   spelling a live server name, username or peer already holds is `409` (#207, folded so `GPU1` and
   `gpu1` are one name). `base_url` must be plain HTTPS and passes the engine-URL guard — no credentials
   in the URL (#284, #275).
3. They paste your code into their router, which dials `POST /peering/v1/challenge` on yours. Read it
   back with `GET /peers/{id}` / `get_peer(id)`: `challenge_pending: true`, `state: pending`.
4. `POST /peers/{id}/remote-code` `{"code":"…"}` / `store_peer_code(id, code)` — the code **their**
   router minted for you, which our own dial carries. Never echoed back; the answer says
   `remote_code_present`. A lost code on either side is rotated (`POST /peers/{id}/rotate-code` /
   `rotate_peer_code(id)`, shown once), never recovered.
5. `POST /peers/{id}/handshake` / `handshake_peer(id)` — one call runs both legs. On success the peer is
   `active`, the server row its catalog lives in is created switched on in the same commit, and their
   models arrive namespaced as `<handle>/…`.
6. `GET /admin/api/v1/model-catalog` / `list_models()` — the federated ids appear beside your own. #1186
   rules that full spelling as the only one reaching their machines: a bare `llama-3` never lands on
   another organisation's hardware.

**Read `last_error` before retrying.** A failed dial changes no state and leaves their router's own
sentence on the row. The refusals worth recognising: `400` when no code from them is stored yet ("paste
one first" — step 4 was skipped), `409` while the peer is `paused`, `400` when the address is what the
guard refused, `502` when their door answered badly.

**Rights, and they are asymmetric.** Minting a code, pasting theirs, dialing, resuming and re-pointing
are the **owner's** — an administrator who is not the owner gets `403`, because each decides who this
router trusts or where its traffic goes (#141, #822). Pausing and deleting are narrowing, so an
administrator may do them. `update_peer(id, state="paused")` takes a federation out of rotation
reversibly; `DELETE /peers/{id}` / `delete_peer(id)` ends it, destroys both codes and releases the
handle — which breaks every client already sending `<handle>/…`, and a peer recreated under that name is
a *different* router to them.

**One direction only today.** These calls pull a peer's catalog onto this router; the peering code is an
invite secret and this router's `/v1` refuses it, so a peer cannot route *your* models yet (#1198). The
credential that would change that is ruled on #1199.

## Common server operations

| Action | Endpoint |
|---|---|
| List servers | `GET /admin/api/v1/servers?deleted=active\|deleted\|all` |
| Edit fields (partial) | `PATCH /admin/api/v1/servers/{id}` — `name`, `engine_url`, `max_concurrent`, `node_type`, `share_scope`, `enabled`, `share_user_ids`, `model_access_mode` / `model_selection` (#99), `single_model_mode` (#98), `allow_nested_router` (#139), `upstream_api_key`, `display_name` (#207). Omitted means unchanged; `upstream_api_key: ""` clears the key. `protocols` is not editable (#239) — sending it answers 422, since what an engine speaks is reported by its probe and nobody pins it; re-probe with `POST /servers/{id}/refresh`. On a server you do not own, sharing fields may only **narrow** (#141) |
| Gate routing off/on | `POST /admin/api/v1/servers/{id}/disable` · `/enable` (operator switch, independent of health). `/enable` is the owner's own act — a non-owner gets `403` (#194) — and it is also refused `409` on a **direct** server whose engine URL is private while `allow_private_engine_urls` is off (#277): that row returns when the switch returns |
| Rotate tunnel token | `POST /admin/api/v1/servers/{id}/regenerate-token` → new `tunnel_token` + `docker_command` |
| Drop the live tunnel now | `POST /admin/api/v1/servers/{id}/revoke` |
| Soft-delete (tombstone) | `DELETE /admin/api/v1/servers/{id}` (204) — keeps analytics, frees the name |

Sharing: `share_scope` is `owner` (default) / `all` / `specific`; `specific` grants named users via
`share_user_ids` on `PATCH`.

## Declarative bulk setup

For reproducible configuration, apply one document instead of many calls:

```bash
curl -s -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$BASE/admin/api/v1/config" \
  -d '{"version":1,"servers":[{"name":"gpu1","connect_mode":"tunnel","engine_url":"http://127.0.0.1:8000","max_concurrent":4,"share_scope":"owner"}]}'
```

Additive and idempotent — creates missing entries, updates mutable fields, **never deletes**.
Export the current config with `GET /admin/api/v1/config?format=yaml`. Both routes are
**admin-only**: with the operator token this runbook normally uses, they answer `403 Admin
privileges required`, and a tunnel server applied here never yields its token in the response —
see golden rule 5.

## Troubleshooting

- **`401`** on any admin call — token missing/invalid/expired. Re-mint; expired tokens are rejected at auth.
- **`403`** — the route needs an admin: users, settings, invite-codes, `/tokens` and config
  import/export are admin-only; or you widened sharing on someone else's server (#141), or you are
  editing a virtual model you do not own.
- **`404` on an admin object read/write** — the object is not yours, or it does not exist: the
  servers, keys and profile-read routes answer `404` rather than `403` to a stranger on purpose, so
  a wrong token and a foreign object look identical. A **deleted** server answers `410`.
- **`409` / `422`** on create — name already taken among active rows, or not a valid slug.
- **`routable` stays false** — read **`routable_reason`** (#934) and go at that half, rather than working
  the conjunction out from five fields: `link_down` the agent never connected (check the docker container
  is running and `ROUTER_URL`/`TUNNEL_TOKEN` are correct); `no_available_model` the engine has no models
  or `engine_url` is wrong; `disabled` somebody switched it off — read `disabled_by_guard` next, since
  `private_engine_urls` means the private-engine URL switch put the row out of rotation (#277) and it
  comes back when that switch returns, not from an `enable` call; `degraded` the health loop marked the
  engine unreachable behind a live link (#556); `owner_parked` its owner's account is deactivated (#292);
  `deleted` it is a tombstone.
- **`404 model_not_found` on `/v1`** — no server this key may use hosts that name. A bare engine id
  is fine and becomes a candidate on *every* authorized server hosting it, with scoring choosing
  among them; `server/model` pins to one server, and note that a bare HF-style `org/model` is read
  as that server's copy whenever a server named `org` exists. A bare profile name resolves only when
  it is your own profile or unique among the profiles you may use; `user/profile` is unambiguous.
  A server that hosts the model but is not routable answers `503 model_unavailable` with `Retry-After`
  instead (#32) — that includes one switched off, including by the private-engine URL guard (#277).
  A model hosted *only* on servers whose owning account is deactivated answers `403 owner_disabled`
  with no `Retry-After` (#292): retrying cannot reactivate an account. A host that denies a required
  capability answers `400 capability_not_supported` (#64).
- **Server `status: degraded`** — the health loop failed to reach it `health_failure_threshold` times
  in a row (wrong host/port, engine down, a wrong engine key answering 401), or discovery refused it
  as a nested buncha.ai (#139), which also tombstones its cached models. The SSRF guard is not a
  cause of `degraded`: it moves `enabled`, not `status`, so a row it stopped reads online-or-degraded
  with `enabled: false` and `disabled_by_guard` naming the switch (#277). A URL it refuses at write
  time answers `422`, and the same switch taking already-stored rows out of rotation answers `409`
  to any attempt to enable them back (#277).

## Agent checklist

1. `GET /me` — confirm the token and role before anything else.
2. Create the server; for tunnel mode, **capture `tunnel_token` + `docker_command` immediately**.
3. Run `docker_command` on the inference host (or use direct mode to skip it).
4. Poll `GET /servers/{id}` until **`routable: true`** before sending traffic.
5. Mint a client key (`POST /keys`, capture `sk-lr-…` once) and make a test `/v1/chat/completions` call.
6. Gate with `enable`/`disable`, rotate with `regenerate-token`, remove with `DELETE`.
7. Prefer `POST /config` (additive) for bulk/declarative setup — admin token only; with an
   operator token use the per-object calls.
8. Treat every `*_token` / `key` / `docker_command` / `peering_code` as shown-once — store it at creation.
9. To federate: read `GET /peering/identity` first and send its fingerprint beside the invite code, then
   paste their code and `POST /peers/{id}/handshake`. On a failure, read `last_error` and say it to the
   other operator instead of retrying it.
