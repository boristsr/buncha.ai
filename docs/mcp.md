# MCP server — configure the router from an AI agent (#62)

The router ships a **Model Context Protocol (MCP) server** that exposes the admin API as
agent *tools*. An agent (Claude Desktop, an IDE agent, or any MCP client) can register an
inference server, connect its tunnel, confirm it is routable, and read the exact model ids —
using only MCP tools and **one admin API token**.

It is a thin client over the documented [admin REST API](admin-api.md): every tool maps to a
REST call, so ownership (owner-or-admin), SSRF guards, slug rules, and the shown-once secret
rules all apply unchanged. The agent never sees the router's internals — just the tools.

**The tools cover servers and models only** — 12 tools over 9 REST paths. Everything else the admin API
offers has no tool, and an agent should go to REST rather than discover that by trying: client keys, admin
tokens, users and pending sign-ups, invite codes, runtime settings, the engine-key and session-epoch levers,
whole-config import/export, analytics, model prices, generation defaults, capability declarations and
capability overlays. `admin-api.md` §5 lists every route in one place, so "is this reachable, and through
what" is one lookup.

## Run it

The MCP server needs two environment variables to reach the router, and — on the HTTP transports —
one more to guard itself:

| Variable | Meaning | Default |
|---|---|---|
| `LLM_ROUTER_BASE_URL` | Router instance to talk to | `http://localhost:8000` |
| `LLM_ROUTER_ADMIN_TOKEN` | An admin API token (see [admin-api.md](admin-api.md#2-authentication)) | — (required) |
| `LLM_ROUTER_MCP_AUTH_TOKEN` | **Inbound** credential: the bearer token every HTTP client must present (#272) | — (required for `streamable-http` / `sse`, unused for stdio) |
| `LLM_ROUTER_MCP_ALLOWED_HOSTS` | Host/Origin allow-list — comma-separated, e.g. `router.example:8081`. Required when `--host` is `0.0.0.0` or `::`, because a wildcard bind cannot be Host-checked without knowing which names serve the port | loopback names, or the bound address |

**The trust model in one sentence: stdio trusts the local harness that spawned the process (it can
already read the environment, so the admin token is in the same place); the HTTP transports
authenticate their caller and refuse to start without `LLM_ROUTER_MCP_AUTH_TOKEN` (#272).** This
matters because every tool is an admin-API call and two of them — `create_server` and
`regenerate_token` — return shown-once tunnel tokens: an unauthenticated MCP port used to hand any
local process, and anyone who could reach a `0.0.0.0` bind, the operator's powers.

```bash
export LLM_ROUTER_ADMIN_TOKEN=lr-admin-…      # mint one per admin-api.md
uv run llm-router-mcp                          # stdio (default) — no inbound credential
export LLM_ROUTER_MCP_AUTH_TOKEN=$(openssl rand -hex 24)   # what clients send back
uv run llm-router-mcp --transport streamable-http --port 8081      # HTTP; endpoint /mcp
LLM_ROUTER_MCP_ALLOWED_HOSTS=router.example:8081 \
  uv run llm-router-mcp --transport sse --host 0.0.0.0 --port 8081  # SSE, reachable from the network
```

`--transport` takes `stdio` (default), `streamable-http` or `sse`; the two HTTP transports also
accept `--host` (default `127.0.0.1`) and `--port` (default `8081`, deliberately not the router's
`8000`). The flags are parsed in `server.py:247-264`; the guarded app is built in
`server.py:272-280` on top of `http_guard.py`. Two things the SDK does **not** do for you: it has no
credential hook for these transports, and its DNS-rebinding protection is switched on only when the
bind string is literally `127.0.0.1`, `localhost` or `::1` — every other bind, `0.0.0.0` included,
used to answer any `Host` and any `Origin`. `http_guard.py` therefore passes `transport_security`
explicitly, so a foreign `Host` is 421 whatever was bound, and wraps the app in the bearer check.
A remote bind prints one line naming that the endpoint is reachable from the network and which hosts
are accepted. `:*` in `LLM_ROUTER_MCP_ALLOWED_HOSTS` accepts any `Host` and leaves the bearer token as
the only guard — a browser caller is still refused, because that pattern has no matchable origin form.

> **Least privilege.** Mint the token for a dedicated **operator** account
> (`POST /admin/api/v1/tokens` with `user_id` + `expires_in_days`, admin-only — see
> [admin-api.md](admin-api.md#2-authentication)). An operator token can manage
> servers/models but is blocked from users/settings/invite codes, and it expires.

### Claude Desktop (stdio)

```json
{
  "mcpServers": {
    "llm-router": {
      "command": "uv",
      "args": ["--directory", "/path/to/llm_router_next", "run", "llm-router-mcp"],
      "env": {
        "LLM_ROUTER_BASE_URL": "http://localhost:8000",
        "LLM_ROUTER_ADMIN_TOKEN": "lr-admin-…"
      }
    }
  }
}
```

### Streamable HTTP (remote agent harness)

```bash
LLM_ROUTER_ADMIN_TOKEN=lr-admin-… LLM_ROUTER_MCP_AUTH_TOKEN=…random… \
  uv run llm-router-mcp --transport streamable-http --port 8081
# MCP endpoint: http://127.0.0.1:8081/mcp
# Clients must send: Authorization: Bearer $LLM_ROUTER_MCP_AUTH_TOKEN
```

Mint the inbound token yourself (e.g. `openssl rand -hex 24`) and keep it separate from the admin
token: it guards the MCP port, not the router, so rotating it cuts off MCP clients and nothing else
(#272).

### OpenCode

OpenCode reads MCP servers from `opencode.json` under the `"mcp"` key (note the different
shape from Claude Desktop: `command` is an array, and env vars go in `"environment"`).

Local (stdio) — OpenCode spawns the MCP server itself:

```json
{
  "mcp": {
    "llm-router": {
      "type": "local",
      "command": ["uv", "run", "--directory", "/path/to/llm_router_next", "llm-router-mcp"],
      "environment": {
        "LLM_ROUTER_BASE_URL": "http://localhost:8000",
        "LLM_ROUTER_ADMIN_TOKEN": "lr-admin-…"
      }
    }
  }
}
```

Remote (streamable HTTP) — start the server once (e.g. next to the router) and connect. The
bearer token the server demands (#272) goes in `headers`:

```json
{
  "mcp": {
    "llm-router": {
      "type": "remote",
      "url": "http://127.0.0.1:8081/mcp",
      "headers": { "Authorization": "Bearer {env:LLM_ROUTER_MCP_AUTH_TOKEN}" }
    }
  }
}
```

The client needs the same value the server was started with, so export it in the shell that runs
the agent as well.

For the remote variant the environment variables are set on the `llm-router-mcp` process
itself, not in `opencode.json`. Either way the agent then has the tools below — a bundled
runbook for the full flow lives at
`.opencode/skills/llm-router-configure` (`@llm-router-configure` in this repo).

## Tools

| Tool | What it does |
|---|---|
| `list_servers(deleted="active")` | Servers this token can manage (`active` \| `all` \| `deleted`). The tool defaults to `active`; the REST endpoint it calls defaults to `all`, so `curl` on the same URL returns a superset — pass `?deleted=active` to compare like for like. |
| `get_server(server_id)` | One server, including `online`, `model_count` (#99: the **available** model count), `model_access_mode` + `model_selection`, the `single_model_mode` flag (#98) with its provenance — `single_model_inferred` says whether the value is still the router's inference rather than a human's, and `single_model_evidence` is the sentence naming what that verdict rested on (#255) — the detected `engine_type`/`engine_version` and the `allow_nested_router` override — together they say whether a nesting is being refused (#139) — the `protocols` a probe has reported (#192; `[]` means nobody has protocol-probed this engine yet, which is unknown rather than OpenAI-only, #239), the `disabled_by_guard` cause (#277: `private_engine_urls` says the private-engine URL switch turned it off, so the row returns by itself when that switch returns and no `enable_server` call can bring it back while the switch is off; `null` beside `enabled: false` means a person switched it off, or nobody knows who), and the `routable` signal, and `nested_router` — #139's outcome stated once instead of as two inputs: `refused` / `allowed` / `null` for "this endpoint has never been fingerprinted", which is unknown rather than fine (#296). It also carries the **route matrix** (#197): `route_matrix` is one verdict per routed surface the router offers beyond the two wires — `completions`, `responses`, `embeddings`, `images`, `audio_speech`, `audio_transcriptions`, `audio_translations`, `moderations`, `count_tokens` — each `supported`, `unsupported` or `unmeasured`, with `route_matrix_evidence` naming the signals behind each verdict, `route_matrix_probed_at` saying when the battery last ran (there is no TTL — an answer is replaced by the next re-probe, not by a clock), and `route_matrix_authenticated` saying whether that battery ran with the server's stored engine key, because an unkeyed probe reads a keyed engine's mounted routes as auth refusals and under-reports them. `{}` means the battery has never run here, which is unknown, not "mounts nothing". |
| `create_server(name=None, display_name=None, connect_mode="tunnel", engine_url, max_concurrent, node_type, share_scope, enabled, single_model_mode=None, allow_nested_router=false)` | Register a server. **Tunnel** mode returns a shown-once `tunnel_token` + `docker_command`. Omit `name` to register with a generated `<Verb>-<Creature>` slug like `Galloping-Goliath` (#207) — it is unique among live servers and usernames, and is the server's public-id prefix, so pass a deliberate name when client configs must stay stable. `display_name` is an optional free-text label shown in the UI and analytics (#207): not a slug, not unique, never used for addressing — clients keep sending `<name>/<model>`. `single_model_mode=true` restricts concurrent requests to one model at a time (#98); **omitting it lets the router infer the flag once**, at the server's first fingerprint (#255) — inference only ever turns the flag on, and naming either value makes it yours forever. `allow_nested_router=true` accepts an `engine_url` that is another LLM Router; by default a detected nesting is refused (#139). The response states the outcome as `nested_router` (#296): a **direct** server is fingerprinted by that same create, so a router-shaped URL answers `refused` (or `allowed`) here rather than three minutes later on the card, and `null` means nobody has probed the endpoint yet — a tunnel row is always `null` until its agent connects, which is unknown, not a pass. There is no `protocols` parameter (#239): what an engine speaks is what its probe answers, so a new server reports unknown until discovery's first fingerprint cycle runs. Nor is there a `route_matrix` parameter (#197): which routed surfaces the origin mounts is likewise a probe answer, so a new server reports `{}` and naming the field is 422. |
| `update_server(server_id, …)` | Edit settings; only the fields you pass change — including the `display_name` label (#207: a value replaces it, `""` clears it back to no label, omitting it leaves it alone — relabelling never changes a public id or existing log attribution) — the #99 availability control: `model_access_mode` (`blocklist` \| `allowlist` \| `disabled`) and `model_selection` (bare engine ids; a present list **replaces** the stored one, `[]` clears it) — the #98 `single_model_mode` flag (true: other-model requests queue until the served model drains; naming it makes the value yours forever, because discovery's inference — #255 — never touches a flag a human has changed) — the #139 `allow_nested_router` override (opening it lets a detected nested router route; closing it reinstates the refusal; a flip re-probes a **direct** server immediately). `protocols` is not an editable field (#239): the wire an engine speaks is a probe finding, so naming it answers 422 rather than silently doing nothing, and the only way to change the answer is to ask the engine again — `POST /admin/api/v1/servers/{id}/refresh`, which has no MCP tool and also re-fingerprints the engine and re-reads every model's context and capabilities. `route_matrix` is not editable either (#197), for the same reason, and the same refresh re-runs its battery. Non-owner admins may only **narrow** sharing (`share_scope`, #141): a widening edit returns 403. |
| `enable_server(server_id)` / `disable_server(server_id)` | Manual on/off switch (disabled servers leave rotation; in-flight streams finish). Disabling works on a server you do not own; enabling is the owner's action only — a non-owner gets `403` (#194). Enabling also answers `409` while `allow_private_engine_urls` is off and the server is **direct** with a private or loopback `engine_url` (#277): that row belongs to the switch, so it returns when the switch returns, and the fix is to lift the switch or re-point the URL — not to retry. |
| `revoke_server(server_id)` | Invalidate a tunnel server's current token and drop its agent connection. |
| `regenerate_token(server_id)` | Mint a fresh `tunnel_token` + `docker_command` (shown once); invalidates the old one. |
| `delete_server(server_id)` | Soft-delete (tombstone); metrics and request attribution are preserved. |
| `connect_instructions(server_id)` | Copy-pasteable agent command **without** rotating the token (non-destructive). |
| `list_models(capabilities=None, protocol=None, window=None)` | Concrete models routable from this token's servers, with exact `<server>/<model_id>` ids, plus a speed profile (#86): prefill/decode/output tokens-per-second and the sample counts behind them. Capabilities arrive in three layers so you can tell who said what — `capabilities` is the engine's own answer (#85), `declared_capabilities` the operator's word, `protocol_capabilities` what one wire was observed to do, and `effective_capabilities` the map routing acts on, precedence declared > door > floor (#64); an absent flag is unknown, not unsupported. `capabilities="tools,vision"` keeps only models that *say* they can do all of them, and `protocol` evaluates the search on one door and returns only servers speaking it — so a silent engine's models are findable only once their owner declared the tag, and embeddings on the `anthropic` door never match (the Messages API has no embeddings endpoint). `window` is the speed look-back: 1h / 24h / 7d / 30d. |
| `model_capacity(model=None)` | Concurrency a model can back: live servers offering it × their `max_concurrent`. Omit `model` for all models; pass a bare model id for one model + its contributing servers. |

## The configure-a-live-server flow

1. `create_server(name="gpu1", connect_mode="tunnel", max_concurrent=4)` → capture the
   shown-once `tunnel_token` and `docker_command`.
2. Run that `docker_command` on the inference host (it starts the tunnel agent).
3. Poll `get_server(id)` until **`routable: true`** (enabled + agent online + ≥1 model).
4. `list_models()` → the exact ids inference clients send to `/v1` (e.g. `gpu1/llama-3`).

If the token is lost, `connect_instructions(id)` returns the command with a
`<PASTE_TUNNEL_TOKEN_FROM_CREATE>` placeholder; call `regenerate_token(id)` to mint a fresh
one (that invalidates the previous token).

## Supporting REST endpoints

Four admin endpoints sit under the tools and are also usable directly by scripts:

- `GET /admin/api/v1/model-catalog` — the discovered-model catalog scoped to the caller
  (own servers, or all for an admin): `public_id`, `server`, `model_id`, `status`,
  `context_length`, the capability layers and `engine_type`, plus `?capabilities=` / `?protocol=`
  to search them (#64, #192). (Distinct from the admin-only `GET /admin/api/v1/models` cost table.)
- `GET /admin/api/v1/model-capacity` and `GET /admin/api/v1/model-capacity/{model_id}` — per-model
  concurrency capacity (#83): live, enabled servers offering the model × their `max_concurrent`,
  with the contributing servers listed. `404` when no live server offers the model.
- `GET /admin/api/v1/servers/{id}/connect-instructions` — the non-destructive connect info.

## Tests

`tests/test_mcp_tools.py` exercises the tool logic in-process against the real ASGI app
(create → routable → list models → enable/disable/revoke) and asserts the MCP server
registers the expected tool surface.
