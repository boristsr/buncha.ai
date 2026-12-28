# MCP server — configure the router from an AI agent (#62)

The router ships a **Model Context Protocol (MCP) server** that exposes the admin API as agent
*tools*. An agent (Claude Desktop, an IDE agent, or any MCP client) can register an inference server,
connect its tunnel, confirm it is routable, and list exact model ids using only MCP tools and **one
admin API token**.

It is a thin client over the [admin REST API](admin-api.md): each tool maps to a documented REST call,
so ownership, SSRF guards, slug rules, and shown-once secret rules apply unchanged.

The tool set ships in **two shapes**: a process beside the router (`buncha-ai-mcp`, #62), and
**`/mcp` on the router itself** (#1160), which needs no second process, no second port, and no second
secret. Both advertise the same tools.

Every tool is advertised regardless of the caller's role (#431). A refused call comes back as an error
result whose text is the route's own sentence — or this surface's own, when it refuses an argument
before calling any route (#1167) — named after the tool (#1163): the agent reads which permission it
lacked or what to send instead, rather than a bare code, while a genuine crash (a router that cannot be
reached) stays a generic message with its traceback on the server. The tools cover servers, models, model
prices, generation defaults, client keys,
admin API tokens, virtual pools, peer federation (#1201), and the whole-config document — **45 tools**.
The client also makes one non-tool call, `GET /me`, to pick the config route for the credential's role
(#336). That answer is remembered for the standalone package, whose credential cannot change
mid-process; the router-hosted `/mcp` re-reads it on every config call, because one client there answers
every caller (#1218). Users,
pending sign-ups, invite codes, analytics, and the engine-key and session-epoch levers have no tool; use
REST. Runtime settings and capability declarations/overlays round-trip through `export_config` /
`import_config` (#297).

## On the router itself: `/mcp` (#1160)

The router serves these same **45 tools at `/mcp` on its own port**, so a harness points at the instance
it already knows. One credential: the caller presents the router's own **admin API token**, and every
tool is answered by this router's own routes **as that account** — the REST call is handed to the same
ASGI app in process, with the caller's bearer and Host re-attached.

```bash
curl -X POST http://localhost:8000/mcp \
  -H "Authorization: Bearer lr-admin-…" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -H "MCP-Protocol-Version: 2025-06-18" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

What that shape decides:

* **What an agent may do is what its token may do.** Owner-or-admin (#141), the 30-day floor and
  self-only mint (#822), shown-once secrets (#431), the private-engine guard (#277): enforced by the
  routes, once, with no second policy here that could drift or be looser. Mint the token for a dedicated
  **operator** account and the endpoint grants exactly what that token grants, no more.
* **The config route is chosen per call, not per process.** `RouterClient` remembers whether a credential
  is an administrator's, to pick between `/config` and `/config/account` (#336) — right for the standalone
  package, where one process holds one token for its whole life. Here one client answers every caller, so a
  remembered role was whichever caller asked first: an admin's export came back `scoped` with no
  `settings`, and an ordinary account's came back the admin route's `403` (#1218). The endpoint therefore
  builds its client with `cache_role=False`, and the role comes from `GET /me` for the bearer on that
  request — one in-process call per config tool, cheaper than holding a role cache keyed by somebody's
  credential for the process's lifetime.
* **The door is `get_current_user`** (`auth/deps.py`), the dependency the REST routes run, so token
  expiry (#60), the password-change retirement (#347), and the deleted-account rule (#292) apply. A
  session **cookie does not open `/mcp`** — only `Authorization: Bearer …` is read, so a page the
  operator is browsing cannot become the credential an agent's tools act on. A **client key (`sk-lr-…`)
  does not either**: it authenticates inference on `/v1` and has no `AdminApiToken` row behind it, so
  inference does not buy configuration (#1214). A request with no bearer, or with one this router does not
  accept, gets `401` naming how to mint a token; a token **retired by a password change** gets #347's own
  sentence instead, because the caller holds a credential that exists and the actionable answer is
  re-mint. An **expired** token is refused before `last_used_at` is written, so a credential that never
  authenticated gains no use in its history. A **suspended** account keeps its reads here (#292): only
  `deleted_at` means credential-inert, and checking `is_active` at this door would lock a suspended
  operator out of the panel they need to read.
* **Identity is in the header, never in an argument.** No published schema takes `token`,
  `authorization`, `bearer`, `api_key`, `password`, `user_id`, `username`, `owner_id` or a cousin of
  those (#1214): the bearer on the request is the only thing that names an account, so a tool call cannot
  ask to be somebody else. That is the rule FastAPI 0.169's built-in `app.mcp()` gets wrong by default —
  its own docs say a parameter declared with `Depends()` is published as an argument the client can
  supply, and global dependencies do not apply to MCP tools — so the suite checks every published schema
  for those names, and that a call putting another account's id in `arguments` still answers `404`.
* **Two callers in flight do not cross.** `CURRENT_CALLER` is set for one request and reset when that
  request ends, which is what stateless mode is for: four calls gathered at once with two tokens each are
  answered as their own accounts, a fact no sequential test can prove.
* **`POST` is the only verb.** Stateless mode gives a server-to-client request nowhere to land, so a GET
  would hold open a stream this router can never fill, and DELETE ends a session id the endpoint never
  issues; both are refused by the route, before any credential check or task is spent.
* **One JSON answer per `POST`, not an SSE stream.** The spec allows either for a response that is a
  single message and clients read both; these tools answer with one result each, so streaming carries
  nothing. It also keeps `/mcp` off `sse_starlette`'s process-global drain flag, which uvicorn's signal
  handler sets: answered as a stream, a later POST gave `200` with an empty body whenever another server
  in the same process had begun to exit, because the response's exit-signal listener cancelled the task
  group writing it.
* **The SDK's Host/Origin guard is off.** The bearer is the gate, and the router already owns the
  public-address question (`public_url` #450, the origin floor for cookie writes #964,
  `log_public_posture`). Checking Host against the bind address would break a deployment behind a TLS
  proxy, where the Host an agent sends is the published name rather than the socket's — and a snippet
  card read back through a tool is composed from that Host, so it still names the address the caller
  would dial.
* **The admin body floor applies** (#600): a `/mcp` request body is bounded at 2 MB like every other
  admin surface.

OpenCode's `mcp` block for a remote server is the whole configuration:

```json
{
  "mcp": {
    "buncha-ai": {
      "type": "remote",
      "url": "http://localhost:8000/mcp",
      "headers": { "Authorization": "Bearer {env:BUNCHA_AI_ADMIN_TOKEN}" }
    }
  }
}
```

Any MCP client that speaks streamable HTTP takes the same URL and the same bearer. The router imports the
tool set and the REST client from `buncha-ai-mcp`; nothing else from that package runs here.

**Why the standalone server still ships.** `buncha-ai-mcp` keeps stdio and its own HTTP transports for
what this endpoint cannot do: hand MCP clients a credential of their own, rotatable on its own port and
never equal to the router's token (#272), and run as a process a harness starts per project. Everything
below describes those.

## Run it

| Variable | Meaning | Default |
|---|---|---|
| `BUNCHA_AI_BASE_URL` | Router instance | `http://localhost:8000` |
| `BUNCHA_AI_ADMIN_TOKEN` | Admin API token ([admin-api.md](admin-api.md#2-authentication)) | required |
| `BUNCHA_AI_MCP_AUTH_TOKEN` | Inbound bearer token every HTTP client must present (#272) | required for `streamable-http` / `sse`; unused for stdio |
| `BUNCHA_AI_MCP_ALLOWED_HOSTS` | Host/Origin allow-list, comma-separated (e.g. `router.example:8081`) | loopback names, or the bound address |

**stdio** trusts the local harness that spawned the process, which can already read the environment.
The **HTTP transports** authenticate callers and refuse to start without `BUNCHA_AI_MCP_AUTH_TOKEN`
(#272), because tools include admin calls and two tools (`create_server`, `regenerate_token`) return
shown-once tunnel tokens. `BUNCHA_AI_MCP_ALLOWED_HOSTS` is required for a wildcard bind (`0.0.0.0`,
`::`, or empty `--host`); an empty `--host` binds `0.0.0.0`, not loopback (#383). Write actual host
names — `:*` is matched by prefix by the SDK and rejects every real Host header.

```bash
export BUNCHA_AI_ADMIN_TOKEN=lr-admin-…      # mint one per admin-api.md
uv run buncha-ai-mcp                          # stdio (default) — no inbound credential
export BUNCHA_AI_MCP_AUTH_TOKEN=$(openssl rand -hex 24)
uv run buncha-ai-mcp --transport streamable-http --port 8081      # endpoint /mcp
BUNCHA_AI_MCP_AUTH_TOKEN=$(openssl rand -hex 24) \
BUNCHA_AI_MCP_ALLOWED_HOSTS=router.example:8081 \
  uv run buncha-ai-mcp --transport sse --host 0.0.0.0 --port 8081  # SSE, network-reachable
```

`--transport` accepts `stdio` (default), `streamable-http`, or `sse`. HTTP transports accept `--host`
(default `127.0.0.1`) and `--port` (default `8081`). The server enforces the bearer check and an
explicit Host/Origin guard (`http_guard.py`): a foreign Host or Origin gets `421`, and a remote bind
prints a notice naming the accepted hosts.

> **Least privilege.** Mint the token for a dedicated **operator** account (`POST /admin/api/v1/tokens`
> with `expires_in_days`; see [admin-api.md](admin-api.md#2-authentication)). An operator token manages
> servers and models but is blocked from users, settings, and invite codes, and expires.

### Claude Desktop (stdio)

```json
{
  "mcpServers": {
    "buncha-ai": {
      "command": "uv",
      "args": ["--directory", "/path/to/buncha.ai", "run", "buncha-ai-mcp"],
      "env": {
        "BUNCHA_AI_BASE_URL": "http://localhost:8000",
        "BUNCHA_AI_ADMIN_TOKEN": "lr-admin-…"
      }
    }
  }
}
```

### Streamable HTTP

```bash
BUNCHA_AI_ADMIN_TOKEN=lr-admin-… BUNCHA_AI_MCP_AUTH_TOKEN=…random… \
  uv run buncha-ai-mcp --transport streamable-http --port 8081
# Endpoint: http://127.0.0.1:8081/mcp
# Clients send: Authorization: Bearer $BUNCHA_AI_MCP_AUTH_TOKEN
```

Keep the inbound token separate from the admin token: it guards the MCP port, not the router, so
rotating it cuts off MCP clients and nothing else (#272).

### OpenCode

OpenCode reads MCP servers from `opencode.json` under `"mcp"` (`command` is an array; env vars go in
`"environment"`).

Local (stdio):

```json
{
  "mcp": {
    "buncha-ai": {
      "type": "local",
      "command": ["uv", "run", "--directory", "/path/to/buncha.ai", "buncha-ai-mcp"],
      "environment": {
        "BUNCHA_AI_BASE_URL": "http://localhost:8000",
        "BUNCHA_AI_ADMIN_TOKEN": "lr-admin-…"
      }
    }
  }
}
```

Remote (start the server once and connect; the inbound bearer goes in `headers`):

```json
{
  "mcp": {
    "buncha-ai": {
      "type": "remote",
      "url": "http://127.0.0.1:8081/mcp",
      "headers": { "Authorization": "Bearer {env:BUNCHA_AI_MCP_AUTH_TOKEN}" }
    }
  }
}
```

Export the same `BUNCHA_AI_MCP_AUTH_TOKEN` in the shell running the agent. Set the server's environment
variables on the `buncha-ai-mcp` process, not in `opencode.json`. A bundled runbook for the full flow is
at `.opencode/skills/buncha-ai-configure` (`@buncha-ai-configure` in this repo).

## Tools

| Tool | What it does |
|---|---|
| `list_servers(deleted="active")` | Servers this token can manage: `active`, `all`, or `deleted`. The tool defaults to `active`; the REST endpoint defaults to `all`. |
| `get_server(server_id)` | One server's state and routing inputs: `online`, `model_count` (available models, #99), `model_access_mode` + `model_selection`, `single_model_mode` with provenance (`single_model_inferred`, `single_model_evidence`), `residency_enabled`, `engine_type`/`engine_version`, `allow_nested_router`, `protocols` (`[]` = unprobed), `disabled_by_guard` + `guard_reason`, `routable` + `routable_reason`, `nested_router` (`refused` / `allowed` / `null` = unprobed, #296), `share_windows` + `share_windows_now` (#693), and the route matrix (`route_matrix`, `route_matrix_evidence`, `route_matrix_probed_at`, `route_matrix_authenticated`, `route_matrix_sources`). Route verdicts are `supported`, `unsupported`, or `unmeasured`; sources are `origin-answer` (engine reply) or `known-by-version` (shipped family support matrix), and both exclude the host from candidacy for that surface (#330); `native-read` excludes nothing (#317). `{}` means the battery never ran. |
| `create_server(name=None, display_name=None, connect_mode="tunnel", engine_url, max_concurrent, node_type, share_scope, share_windows=None, enabled, single_model_mode=None, residency_enabled=false, stream_to_upstream="default", allow_nested_router=false)` | Register a server. Tunnel mode returns a shown-once `tunnel_token` + `docker_command`. `max_concurrent` is 0–4096 and `0` means no router-side limit (#697). Omit `name` for a generated slug like `Galloping-Goliath`; `display_name` is a free-text UI/analytics label, never used in addressing. Omitting `single_model_mode` lets the router infer it once (#255); naming either value makes it permanent. `allow_nested_router=true` permits another buncha.ai as upstream. `residency_enabled` acts only while fleet-wide `conv_residency_enabled` is on and is never inferred. `share_windows` is a weekly UTC schedule of `{days, start, end}` windows (Monday = 0; `start == end` is 24 h); empty means shared whenever the scope allows. `stream_to_upstream` is `"off"`, `"on"` (router reassembles a stream into one body), or `"default"` (family default, off today). The response includes `nested_router` (`refused`, `allowed`, or `null` for unprobed). `protocols` and `route_matrix` are probe findings, not create parameters. |
| `update_server(server_id, …)` | Edit only the fields passed. Includes `display_name` (`""` clears), `model_access_mode` (`blocklist`/`allowlist`/`disabled`) + `model_selection` (list replaces; `[]` clears), `single_model_mode`, `allow_nested_router`, `residency_enabled`, `stream_to_upstream`, and `share_windows` (list replaces; `[]` removes schedule). `protocols` and `route_matrix` are probe-only and answer `422`. Any edit the engine could answer differently re-probes a direct server inside the call (#328). A non-owner admin may narrow sharing but never widen it; widening returns `403`, including adding minutes to a foreign `share_windows` schedule. |
| `enable_server(server_id)` / `disable_server(server_id)` | Manual switch. Disabling removes the server from rotation and cuts parked callers with `503 server_offline` where no other server can take them; only the running request finishes (#406). Disabling works for any owner; enabling is owner-only (`403` otherwise). Enabling a direct server with a private/loopback URL under `allow_private_engine_urls=false` also returns `409` (#277). A real off→on enable re-probes a direct server. |
| `revoke_server(server_id)` | Invalidate a tunnel server's token and drop its agent connection. |
| `regenerate_token(server_id)` | Mint a fresh shown-once `tunnel_token` + `docker_command`; the old token stops immediately. |
| `delete_server(server_id)` | Soft-delete (tombstone); metrics and request attribution are preserved. |
| `connect_instructions(server_id)` | Return the agent command without rotating the token. |
| `list_models(capabilities=None, protocol=None, window=None)` | Concrete routable models with `<server>/<model_id>` ids and a speed profile (prefill/decode/output tokens/sec and sample counts). Capability layers: `capabilities` (engine answer), `declared_capabilities` (operator), `protocol_capabilities` (per-wire observation), and `effective_capabilities` (what routing uses; declared > door > floor, #64). Absent means unknown. `capabilities="tools,vision"` filters to models claiming all listed capabilities on the chosen `protocol`. `window` is `1h`, `24h`, `7d`, or `30d`. |
| `model_capacity(model=None)` | Per-model concurrency: live servers offering it × their `max_concurrent`. Omit `model` for all models; pass a bare model id for one model and its servers. `capacity` is `null` if a contributor has no limit (`max_concurrent: 0`). |
| `list_model_costs(include_tombstoned=false)` | Price rows per `(server, model)` in USD per million tokens: `cost_in_per_mtok`, `cost_cached_in_per_mtok`, `cost_out_per_mtok`, plus row `id`. Unpriced is `null` (routing treats it as zero cost); stored `0` means free. Admins see the whole fleet; normal accounts see only their own servers' rows; shared-only servers contribute none (#206). `include_tombstoned=true` includes rows whose model or server was deleted (`deleted_at` / `server_deleted_at`). |
| `set_model_cost(server_id, model, cost_in_per_mtok=None, cost_out_per_mtok=None, cost_cached_in_per_mtok=None)` | Set a price — **server owner only** (#243). `model` is the bare engine id, not `<server>/<model>`. Partial update; `0.0` stores free; this route cannot clear a price (`clear_model_cost` does). `403` when an admin prices a foreign server; `404` when the row is not yours or not found; `410` for a non-routable row (#229). A call naming no price is refused locally. |
| `clear_model_cost(server_id, model)` | Remove all three prices from a row (`null`), idempotently. Same rights and refusals as `set_model_cost`. Unpricing is a routing change: a null contributes zero to the cost tie-break. |
| `list_param_fields()` | Generation-default fields `set_model_params` accepts, with `kind` (`int`/`float`/`text`) and `min`/`max` guards. Nine fields: `max_tokens`, `temperature`, `top_p`, `top_k`, `min_p`, `repetition_penalty`, `presence_penalty`, `frequency_penalty`, `reasoning_effort`. Ranges are typo guards; engines may still reject values. |
| `list_model_params()` | Model rows this token may edit, with stored generation defaults (`id`, `server_id`, `model`, `params`). Scope follows ownership (#141, #206). Disabled/unreachable servers are listed; only deletion hides a row. Empty and cleared defaults both read `{}`. |
| `get_model_params(server_id, model)` | One row's defaults (read before replacing them). `model` is the bare engine id; this selects from the listing. A row you cannot see fails with the reason (deleted model, deleted server, shared-only, #206). |
| `set_model_params(server_id, model, params)` | Set a model's generation defaults — owner-or-admin — injected only where a request leaves a field unset. `model` is a concrete model id; a virtual model's defaults come from its profile and merge request > profile > model row (#992). The blob **replaces**, so read first; `{}` clears it. Request fields (`model`, `messages`, `input`, `prompt`, `stream`, `previous_response_id`) and blobs over 8192 serialized chars are refused `400`. A row you may not touch is `404`. Rows carry `owned_by_caller`; writing a foreign row is recorded on that server's edit history and announced to its owner (#243 D). |
| `copy_model_params(server_id, model, source_server_id, source_model)` | Copy defaults verbatim from one model to another, including across servers you can edit. The stored text is not re-validated; copying from an empty row clears the target. Self-copy is `400`; an invisible source is `404`. |
| `apply_model_params_to_server(server_id, model)` | Write one row's defaults into every other model row on that server. Tombstoned rows are skipped; blocked models are overwritten; copying from an empty row clears the whole server. Returns `{model, server_id, updated}`. A foreign server write is recorded and announced (#243 D). |
| `list_client_keys(deleted="active")` | Client keys (`sk-lr-…`) this account owns — all for an admin — with metadata only (`id`, `name`, `key_prefix`, `priority`, `privacy_mode`, `created_at`, `revoked_at`, `last_used_at`); never the secret. `last_used_at: null` means the key never authenticated a `/v1` request. Revoked keys stay listed. `deleted`: `active`, `deleted`, or `all`; tool default `active`, REST default `all`. |
| `create_client_key(name, priority="medium", privacy_mode=false)` | Mint a key — **`key` is shown once**. Stored as SHA-256; audit with a prefix, revoke and replace if lost. Belongs to the credential's account. `priority` is the queue tier (`low`/`medium`/`high`); `x-priority` only orders within that tier and never preempts running work (#402). `anonymous` is refused `422` (#208). `privacy_mode=true` confines the key to its owner's servers. Priority is not editable; privacy mode is (admin via `PATCH /admin/api/v1/keys/{id}`). Deactivated accounts get `403` (#292). Revoke keys you mint (#338). |
| `client_key_snippets(key_id, base_url=None, model=None, include_params=false, include_models=false)` | Ready-to-paste client configs (OpenCode v1/v2, Codex CLI, Claude Code, Open WebUI, generic OpenAI-compatible) as `{key_id, key_name, key_prefix, revoked, base_url, tools}`. Snippets reference the key as `BUNCHA_AI_API_KEY`. Revoked keys still render with `revoked: true`. `base_url` must stay on this router's host (only scheme/path may change, #450) and contain no shell-hostile characters (#952). `model` accepts a plain concrete id or profile id; `include_params` embeds defaults; `include_models` writes every addressable id into OpenCode's model block (#350). Catalog and pins resolve from the key's row. Another account's key is `404` to a normal account. |
| `revoke_client_key(key_id)` | Stop a key on its **next call** by dropping it from the key cache (#449). A revocation, not deletion: the row keeps `revoked_at` and history; re-running is a `204` no-op. Owner-or-admin; another account's key is `404`. |
| `list_admin_tokens()` | Admin API tokens this credential can see — metadata only (no secret): `id`, `name`, owner, `created_at`, `last_used_at`, creator, `expires_at`, `expired`. `last_used_at: null` means never used; expired rows remain listed with `expired: true`. Normal accounts see their own; admins see every account's with owner names (#822). |
| `create_admin_token(name, expires_in_days)` | Mint an admin API token for the credential's own account — **shown once**. `expires_in_days` is required and **30 is the maximum** (#431); omitting it or asking for more refuses before calling the route. There is no `user_id` parameter (#822). Deactivated accounts get `403`; empty or over-80-character names get `422`. Revoke with `revoke_admin_token` and the returned id. |
| `revoke_admin_token(token_id)` | Delete an admin token (`204`, idempotent); the next call with it fails. Can revoke the caller's own token. Owner-or-admin; others get `404` for normal accounts, while admins can cut any listed row. |
| `list_virtual_profiles()` | Pools this account may use: own first, then shared. Rows: `{id, name, public_id, strategy, entries, params, owner, share_scope}`. Clients address `<owner>/<name>` (`public_id`), writes take `id`. Reads are accessibility-scoped with no admin branch; an admin sees only its own and shared pools here yet may edit/delete another pool by id. Tombstoned pools are hidden. |
| `get_virtual_profile(profile_id)` | One pool for a caller who may use it (owner, grantee, or `share_scope: all`). Unknown, inaccessible, or tombstoned pools return `404` (meaning "you may not use this", not necessarily absent). |
| `create_virtual_profile(name, entries, strategy="any", share_scope="owner", share_user_ids=None, params=None)` | Create a pool owned by this account; clients use `<your-username>/<name>`. `name` is a slug unique among your active pools and cannot be renamed here; duplicates return `409`. Strategies: `any` (least-loaded, warm first), `preferred_order` (list order), `fastest` (throughput, warm first), `custom` (list order); order matters for the last two, and prices break ties on `any`/`fastest` (#243). Entries are bare ids or `<server>/<model>` and are not validated; typos simply never route. Sharing: `owner`, `specific` + valid active `share_user_ids`, or `all`; invalid/unknown grantees are `422` before writing (#168, #292). `params` sets profile generation defaults merged request > profile > model row (#992). |
| `update_virtual_profile(profile_id, strategy=None, entries=None, share_scope=None, share_user_ids=None, params=None)` | Edit strategy, members, sharing, or defaults — owner or admin, partial update. No rename exists. `entries` replaces the list; `share_user_ids` replaces grants; `params` replaces the blob (`{}` clears; omitted leaves it). Unknown id `404`; another's pool for a non-admin `403`; tombstone `410`. Grants validate before writing. Unlike foreign servers, an admin may widen a pool's sharing — say so when doing it. |
| `delete_virtual_profile(profile_id)` | Tombstone a pool (`204`, idempotent). Takes effect immediately for everyone using `<owner>/<name>`. Keeps entries in history, wipes grants, and releases the name. Re-deleting is `204`; editing a tombstone is `410`. Use `update_virtual_profile` with `entries: []` to stop using a pool reversibly. |
| `list_peers()` | The routers this account federated with: `{id, handle, display_name, base_url, state, created_at, updated_at, peering_code_present, peering_code_expires_at, remote_code_present, remote_instance_id, remote_public_key, remote_key_fingerprint, verified_at, challenge_pending, last_error}`. **Never a peering code** — ours is a hash and theirs is encrypted-but-unechoed, so this answers whether a code is live and until when (#1201). Admins see every account's peers; tombstoned peers are listed to nobody. |
| `get_peer(peer_id)` | One peer. Read `verified_at` before trusting `remote_instance_id`: an instance id without a verified signature is an assertion, and the handshake is what turns it into a proof (#129 §2.1). `remote_key_fingerprint` is derived from the stored key on every read, so it cannot drift from it. `challenge_pending` answers "did their router call our door yet?" without a log. Owner-or-admin; a foreign peer and a missing one both answer `404` (#141). |
| `create_peer(handle, base_url, display_name=None)` | Invite another router — **`peering_code` shown once, ever** (SHA-256 at rest, 7-day window; `rotate_peer_code` replaces it, nothing re-reads it). `handle` is the namespace root of every federated id (`<handle>/<their-id>`) and is refused with `409` when a live server name, username or peer holds that spelling, folded so `GPU1` and `gpu1` are one name (#207, #677); a non-slug is `400`. `base_url` must be `https` and passes the engine-URL guard — no credentials in the URL (#284, #275), anything else `400`. The row is `state: invited` and routes nothing until the handshake. The code is an **invite secret only**: this router's `/v1` answers `401 invalid_api_key` for it, because a peer has no client key here (#1198). |
| `update_peer(peer_id, display_name=None, base_url=None, state=None)` | Partial edit. **Pausing is narrowing, so an administrator may pause a foreign peer; resuming and re-pointing are the owner's alone** and a foreign call is `403` (#141, #822). `state` takes `paused` or `active` only (`400` otherwise), and `active` cannot be written onto an unverified peer — that state is the handshake's. A pause switches the peer's catalog row out of rotation and cuts parked callers with `503 server_offline` where nothing else can take them (#406); a resume restores it and repairs a verified peer with no row. `base_url` is re-checked on the write and its trailing slash dropped, so a spelling of the stored address is an echo and not a re-point (#243) — an administrator renaming a foreign peer is not refused for sending its URL back with a slash on the end. Naming no field is refused locally. |
| `rotate_peer_code(peer_id)` | Replace the peering code and re-open the 7-day window — **shown once, owner only**. The old hash is overwritten, so a paste of a superseded code cannot finish a handshake later; say which code is now live, because the old one is usually still in somebody's chat window. `404` for a foreign peer, `403` for an administrator rotating a peer it does not own (#822). |
| `store_peer_code(peer_id, code)` | Store the peering code **their** router minted for us, encrypted (#247) because our dial puts it on the wire; never echoed back — the answer is the ordinary peer row with `remote_code_present: true`. An empty value is refused before the call. Owner-or-admin (`404` foreign, `403` an admin writing a foreign peer); a `paused` peer accepts the paste with `200` — storing their code resumes nothing, and the pause is why the next `handshake_peer` answers `409`. |
| `handshake_peer(peer_id)` | Dial their door, prove this instance, record what they prove back — **owner only**. One call runs both legs (`challenge` then `handshake`). On success the peer is `active` and the server row its catalog lives in is created switched on in the same commit, so a verified peer is never left with nothing to route; their models arrive namespaced as `<handle>/…`, and #1186 rules that full id as the only spelling reaching another organisation's machines. A failed dial changes no state: `502` with their sentence in `last_error`, `400` when the address is what the guard refused (#284) or no code from them is stored, `409` when the peer is paused, `403` when it is not yours. |
| `delete_peer(peer_id)` | Tombstone the federation (`204`): destroys our code, their code and any outstanding nonce so a dead relationship is dialable in neither direction, releases the handle for reuse, and tombstones the catalog row through the ordinary server path so request history keeps its attribution. Owner-or-admin (`404` hides a foreign peer, #141); deleting is narrowing, so an administrator may do it (#141). **Not idempotent:** a second delete answers `404` — the tombstone is hidden the way another account's row is. `update_peer(state="paused")` is the reversible half. |
| `get_peering_identity()` | This router's own `instance_id`, `public_key` and `fingerprint` (#1193) — the values a peer reads from `POST /peering/v1/challenge`, so the half of `docs/peering.md` §8 only this side can answer. A peer row carries what *their* router proved; this is what ours is. **The private half is not a field on any surface**, and one identity per box is not rotatable yet (#1195). Any signed-in account may read it (it grants nothing new); no account behind the token is `401`, no identity row is `404` telling you to restart the box. |
| `export_config(format="json")` | Export declarative config: runtime settings, `servers`, `virtual_profiles`, `model_costs`, and `model_capabilities`. `format="yaml"` returns YAML text. Not a backup (#287): no secrets, tokens, passwords, request history, discovered-model rows, or tombstoned objects. The credential `notify_gotify_token` is omitted entirely (#325). Admin tokens get the whole fleet plus settings; other accounts get `GET /config/account` rows with `scoped: true` and no `settings` (#336). |
| `import_config(document, format="json", acknowledge_posture=false, restore=false)` | Apply an exported document additively and idempotently: creates missing rows, updates named fields, never deletes. Read the per-section counters: `servers_skipped`, `costs_skipped`, `capabilities_skipped`, `settings_rows_skipped` + `settings_rows_skipped_reasons` (#782), and `settings_unchanged`. A document naming `notify_gotify_token` is refused whole with `422` (#325). Tunnel tokens mint only on server creation; import-created servers default `max_concurrent` to 8. `acknowledge_posture` is required to apply a loosening of `cookie_secure`, `allow_private_engine_urls`, or `trusted_proxy_cidrs`; without it the row is counted `posture_skipped` and the rest applies. `restore` lifts owner-boundary checks to restore a backup's foreign rows, reporting `restore_applied` and `restore_rows`; it never loosens posture or lifts engine-URL/sharing/tunnel-token rules (#285, #286). An admin token uses `/admin/api/v1/config`; other accounts use `/config/account` and report `scoped: true`, `settings_skipped`/`settings_keys`, `foreign_rows_skipped`/`foreign_rows`, and `restore_skipped` (#336). |
| `get_build()` | Build identity of the answering router: commit fields, `image_version`, `image_ref`, `build_url`, `built_at`, `dirty`, `db_revision`, and `source` (`baked`, `runtime-git`, or `unknown`, #464). **Admin credential only** (`403` otherwise): build strings are absent from `/healthz` and `/openapi.json`. Quote `commit_display` or `image_version`; `image_digest` is null on published images. |

## Configure a live server

1. `get_build()` when shipped behaviour matters — confirm which build is serving without a shell (#464).
2. `create_server(name="gpu1", connect_mode="tunnel", max_concurrent=4)` → capture the shown-once
   `tunnel_token` and `docker_command`.
3. Run that `docker_command` on the inference host.
4. Poll `get_server(id)` until **`routable: true`** (enabled + agent online + at least one model).
5. `list_models()` → the exact ids clients send to `/v1` (e.g. `gpu1/llama-3`).
6. `create_client_key(name="…")` → capture the shown-once `key`.
7. `client_key_snippets(id, base_url=…, model="gpu1/llama-3", include_models=true)` → ready-to-paste
   client config with addressable ids and defaults where supported. Leave `base_url` out if unsure;
   fix `public_url` instead (#450).
8. `revoke_client_key(id)` when done (#338).

If the tunnel token is lost, `connect_instructions(id)` returns the command with a
`<PASTE_TUNNEL_TOKEN_FROM_CREATE>` placeholder; `regenerate_token(id)` mints a fresh one and
invalidates the previous token.

## Federate with another router (#1177 stage 1, through MCP by #1201)

1. `create_peer(handle="lab-b", base_url="https://router-b.example")` → capture the shown-once
   `peering_code` and send it to the peer's operator **with your own fingerprint**
   (`get_peering_identity()`, #1193): §8's check is two people reading one string on two screens, and
   the handle becomes the prefix of every model this peer contributes, so check `list_servers()` and the
   usernames first — a name a live server or account holds is `409` (#207).
2. `store_peer_code(id, "<the code their router showed you>")` — the credential our dial presents.
3. `handshake_peer(id)` → `state: active`, `verified_at`, and the peer's `remote_key_fingerprint`.
4. Compare that fingerprint with what **their** router recorded for us. Our handshake lands on their
   peer row as `remote_instance_id`, `remote_public_key` and `remote_key_fingerprint`, so two operators
   reading the same string are looking at the same box; trust on first use means both screens, or
   nothing was checked (`docs/peering.md` §8). Their operator needs the same nine tools — if their
   router has no MCP surface, that half is two `curl`s: `GET /admin/api/v1/peers/{id}` for what they
   proved about us, and `GET /admin/api/v1/peering/identity` for their own. Our side of the string is
   the `get_peering_identity()` of step 1, because a peer row holds what *their* router proved and
   never what this box is.
5. `list_models()` → the peer's ids appear as `<handle>/<their-id>`, and #1186 makes that full spelling
   the only one that reaches their machines: a bare `llama-3` never lands on another organisation's
   hardware.
6. `update_peer(id, state="paused")` takes the federation out of rotation reversibly; `delete_peer(id)`
   revokes it, destroying both codes.

**One direction only today.** These tools pull a peer's catalog onto this router; they do not hand the
peer a credential that this router's `/v1` accepts, so the peer cannot route *our* models (#1198). The
peering code invites and expires in a week; the credential that would change this is ruled on #1199.

## Supporting REST endpoints

The tools wrap these admin endpoint groups, which scripts can also call directly:

- `GET /admin/api/v1/virtual`, `POST /admin/api/v1/virtual`, `GET /admin/api/v1/virtual/{profile_id}`,
  `PATCH /admin/api/v1/virtual/{profile_id}`, `DELETE /admin/api/v1/virtual/{profile_id}` — virtual
  pools (§6.5, #363). `profile_id` is the integer `id`; reads follow accessibility, writes ownership.
  `PATCH` has no `name` field.
- `POST /admin/api/v1/keys`, `GET /admin/api/v1/keys`, `DELETE /admin/api/v1/keys/{key_id}`,
  `GET /admin/api/v1/keys/{key_id}/snippets` — client keys (#123, #151, #350). No single-key `GET`;
  listing rows carry everything except `key`.
- `GET /admin/api/v1/model-params`, `GET /admin/api/v1/model-params/fields`,
  `PATCH /admin/api/v1/model-params/{row_id}`, `POST .../{row_id}/copy`,
  `POST .../{row_id}/apply-to-server` — generation defaults (#150, #152).
- `GET /admin/api/v1/models`, `PATCH /admin/api/v1/models/{row_id}`,
  `DELETE /admin/api/v1/models/{row_id}/cost` — prices (#243, #229, #162). `?include_tombstoned=true`
  is the audit query.
- `GET /admin/api/v1/model-catalog` — discovered-model catalog scoped to the caller, with
  `?capabilities=` / `?protocol=` filters (#64, #192). Distinct from the price table above.
- `GET /admin/api/v1/model-capacity` and `GET /admin/api/v1/model-capacity/{model_id}` — concurrency
  capacity (#83); `404` when no live server offers the model.
- `GET /admin/api/v1/servers/{id}/connect-instructions` — non-destructive connect info.
- `GET /admin/api/v1/build` — build identity (#464), admin-only.
- `GET` and `POST /admin/api/v1/peers`, `GET`/`PATCH`/`DELETE /admin/api/v1/peers/{peer_id}`,
  `POST /admin/api/v1/peers/{peer_id}/rotate-code`, `.../remote-code`, `.../handshake` — peer
  federation (#1177 stage 1). The peering code appears only in the create and rotate answers; reads
  carry presence flags. See [`docs/peering.md`](peering.md) for the model and `docs/admin-api.md` §5
  for the refusals.
- `GET` and `POST /admin/api/v1/config` — whole-config document with `?format=yaml`,
  `?acknowledge_posture=true`, `?restore=true`; admin-only on the route.
- `GET` and `POST /admin/api/v1/config/account` — one account's rows (#336), no `settings`, no
  `restore`. The MCP tools pick the route from `GET /me` and report `scoped` — once per credential in the
  standalone package, and on every config call at `/mcp`, where one client answers every caller (#1218).

## Tests

`tests/test_mcp_tools.py` exercises the tool logic in-process against the real ASGI app (server
lifecycle, config export/import counters, restore, scoped routes, price tools, generation defaults,
client keys, admin tokens, and virtual pools). See `tests/test_config_scoped.py` for scoped config
tests.

`tests/test_mcp_endpoint.py` exercises the router-hosted `/mcp` (#1160): the door's refusals — no bearer,
a token with no account behind it, a session cookie, a client key, an expired token that also gains no
`last_used_at`, a token retired by a password change answered with #347's sentence, and a deleted account,
while a suspended one keeps its reads (#1214). It also pins `initialize` and `tools/list` over the
streamed answer, a tool call carrying the caller's own credential so an ordinary account sees its rows and
not another account's, that no published schema carries an identity argument and a call sending one is
still answered `404`, that a refused write leaves the foreign row live, four concurrent callers scoped to
their own accounts (#1214), the config route re-read per caller so admin-first, ordinary-second and
admin-third cannot poison each other (#1218), `POST` as the only verb, and the session manager across a
nested startup and a restart of the same process.
