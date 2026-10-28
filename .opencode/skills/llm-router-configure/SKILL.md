---
name: Configure a remote LLM Router server
description: Configure a remote LLM Router instance from a base URL and one admin token — register a tunnel or direct inference server, connect its agent, confirm it is routable, mint a client key, and run a test inference, via the admin REST API or the MCP tools
---

## Overview

This skill walks an agent from **"I have a router base URL and one admin token"** to
**"a live, routable inference server on a remote host serving OpenAI-compatible traffic."**
The inference engine is almost always on a *different* machine than the router, so the flow
assumes a remote host throughout.

Two equivalent surfaces exist. Pick one:

- **Admin REST API** (`/admin/api/v1/...`, bearer token) — raw `curl`, works anywhere. This is
  what the numbered flow below uses.
- **MCP tools** — the router ships an MCP server that wraps the same API as agent tools; see
  [MCP alternative](#mcp-alternative-agent-native) if your harness has those tools registered.

Both enforce the same ownership, slug, SSRF, and shown-once-secret rules. The authoritative
references are `docs/admin-api.md` and `docs/mcp.md` in the `llm_router_next` repo; this skill is
the opinionated runbook, not a replacement for reading `GET /openapi.json` when a field is unclear.

### Inputs you must already have

| Input | Example | Where it comes from |
|---|---|---|
| `BASE` | `https://router.example.com` | the running router's public URL |
| `ADMIN_TOKEN` | `lr-admin-…` | minted once by a signed-in admin via `POST /admin/api/v1/tokens` (see note below) |

> **This skill does not mint the first token.** Bootstrapping the very first admin token needs a
> browser session-cookie login (`/login` + CSRF) — a human step documented in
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
5. **Bulk setup is additive/idempotent.** `POST /admin/api/v1/config` creates missing entries and
   updates mutable fields but **never deletes**. Prefer it over many single calls for declarative
   setup. It mints a tunnel token only when it *creates* a tunnel server: an entry matching an
   existing server leaves that server's token alone, so applying a config export never breaks a
   running agent. Rotate deliberately with `POST /servers/{id}/regenerate-token`.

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
  "docker_command": "docker run -d --name llm-router-agent-gpu1-7 --restart unless-stopped \\\n  --network host \\\n  -e ROUTER_URL=\"wss://router.example.com/tunnel\" \\\n  -e TUNNEL_TOKEN=\"tun-…\" \\\n  -e ENGINE_URL=\"http://127.0.0.1:8000\" \\\n  <registry>/llm-router-agent:latest"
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

A successful completion proves the whole path (router → tunnel → engine) is live. A `404
model_not_found` here means the model id is wrong or the server isn't routable yet — re-check step 4.

## Direct-mode variant (no agent process)

When the router can dial the engine directly (same host, or a reachable URL), skip the tunnel:

```bash
curl -s -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$BASE/admin/api/v1/servers" \
  -d '{"name":"gpu-direct","connect_mode":"direct","engine_url":"http://10.0.0.5:8000","max_concurrent":4}'
```

On create, direct mode runs an immediate health check that **also discovers models**, so the
response often already shows `routable: true` with `model_count > 0` — no docker step, no polling
loop. `engine_url` is SSRF-guarded (private/link-local targets are rejected unless explicitly
allowed). Steps 5 (client key + test call) are identical.

## MCP alternative (agent-native)

If your harness has the router's MCP tools registered (`uv run llm-router-mcp`, configured with
`LLM_ROUTER_BASE_URL` + `LLM_ROUTER_ADMIN_TOKEN`), the same flow is a few tool calls — no curl:

1. `create_server(name="gpu1", connect_mode="tunnel", max_concurrent=4)` → capture the shown-once
   `tunnel_token` + `docker_command`.
2. Run that `docker_command` on the inference host.
3. Poll `get_server(id)` until **`routable: true`**.
4. `list_models()` → the exact `<server>/<model_id>` ids clients send to `/v1`.

The remaining nine: `list_servers`, `update_server`, `enable_server`/`disable_server`,
`revoke_server`, `regenerate_token`, `delete_server`, `connect_instructions` (command without
rotating the token) and `model_capacity(model)` — how much of a model is serveable right now,
excluding offline and tombstoned contributors. Client keys are not an MCP tool — mint them via
`POST /admin/api/v1/keys`. One default bites: `list_servers` defaults to `deleted="active"` while
the REST endpoint behind it defaults to `all`, so a tool call and a `curl` of the same URL disagree
unless you pass `?deleted=all` (`docs/mcp.md`).

## Common server operations

| Action | Endpoint |
|---|---|
| List servers | `GET /admin/api/v1/servers?deleted=active\|deleted\|all` |
| Edit fields (partial) | `PATCH /admin/api/v1/servers/{id}` — `name`, `engine_url`, `max_concurrent`, `node_type`, `share_scope`, `enabled`, `share_user_ids`, `model_access_mode` / `model_selection` (#99), `single_model_mode` (#98), `allow_nested_router` (#139), `protocols` (#192), `upstream_api_key`, `display_name` (#207). Omitted means unchanged; `protocols: []` clears a pin back to OpenAI-only; `upstream_api_key: ""` clears the key. On a server you do not own, sharing fields may only **narrow** (#141) |
| Gate routing off/on | `POST /admin/api/v1/servers/{id}/disable` · `/enable` (operator switch, independent of health) |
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
Export the current config with `GET /admin/api/v1/config?format=yaml`.

## Troubleshooting

- **`401`** on any admin call — token missing/invalid/expired. Re-mint; expired tokens are rejected at auth.
- **`403`** — you are not admin (users/settings/invite-codes are admin-only) or not the object's owner.
- **`409` / `422`** on create — name already taken among active rows, or not a valid slug.
- **`routable` stays false** — the agent never connected (check the docker container is running and
  `ROUTER_URL`/`TUNNEL_TOKEN` are correct), or the engine has no models / `engine_url` is wrong.
- **`404 model_not_found` on `/v1`** — wrong model id (must be `<server>/<model>`), the key lacks
  access, or the server isn't routable yet.
- **Direct server `status: degraded`** — the router cannot reach `engine_url` (SSRF guard, wrong
  host/port, or engine down).

## Agent checklist

1. `GET /me` — confirm the token and role before anything else.
2. Create the server; for tunnel mode, **capture `tunnel_token` + `docker_command` immediately**.
3. Run `docker_command` on the inference host (or use direct mode to skip it).
4. Poll `GET /servers/{id}` until **`routable: true`** before sending traffic.
5. Mint a client key (`POST /keys`, capture `sk-lr-…` once) and make a test `/v1/chat/completions` call.
6. Gate with `enable`/`disable`, rotate with `regenerate-token`, remove with `DELETE`.
7. Prefer `POST /config` (additive) for bulk/declarative setup.
8. Treat every `*_token` / `key` / `docker_command` as shown-once — store it at creation.
