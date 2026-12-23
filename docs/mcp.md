# MCP server — configure the router from an AI agent (#62)

The router ships a **Model Context Protocol (MCP) server** that exposes the admin API as
agent *tools*. An agent (Claude Desktop, an IDE agent, or any MCP client) can register an
inference server, connect its tunnel, confirm it is routable, and read the exact model ids —
using only MCP tools and **one admin API token**.

It is a thin client over the documented [admin REST API](admin-api.md): every tool maps to a
REST call, so ownership (owner-or-admin), SSRF guards, slug rules, and the shown-once secret
rules all apply unchanged. The agent never sees the router's internals — just the tools.

<!-- copy ok a5e40 #431 -->
Every tool is advertised regardless of the caller's role (#431). A hidden tool is the worse of the two
failures: an agent that cannot see `revoke_admin_token` does not conclude it lacks the rights — it
concludes the router cannot revoke a token, and goes looking for a `curl`, a database, or a human. The
surface is fixed. A tool whose route would refuse returns that refusal verbatim, rule sentence included.
No ownership check is re-implemented inside `packages/mcp` (#243 and #206 keep that decision in one place,
and duplicating it here would let the two disagree). The rule is also written into the tool description so
the constraint is visible before the call. An agent should be able to conclude *"I need X permission to
perform this action on this server"*, which a bare `403` forecloses.

**The tools cover servers, models, model prices, generation defaults, client keys, admin API tokens,
virtual pools and the whole-config document** — 36 tools, each one a documented REST call. The client
makes one call that is not a tool: `GET /me`, the role probe that picks which config pair to use (#336).
Everything else the admin API offers has no tool, and an agent should go to REST rather than
discover that by trying: users and pending sign-ups, invite codes,
analytics, the engine-key and session-epoch levers. Runtime settings and capability
declarations or overlays have no tool of their own but **do** round-trip through
`export_config` / `import_config` (#297) — the config document is the only surface that
carries them, and the import answer counts what it refused rather than reporting a silent success.
Prices used to belong to that group. Since #430 they have three tools of their own, because the only
MCP route to one price had been to read the whole document, edit one number, and re-apply every section
that document carried — a strictly larger blast radius than the tool that replaced it. Generation
defaults (#150) had no route at all through the config document, so before #430 they were simply not
reachable from an agent. Client keys (#430) had the same gap and a sharper edge: an agent could mint a
credential against a live fleet but could not audit or retire it from the same surface, which is how
keys rot (#338 measured what one live throwaway key costs an hour). Admin API tokens (#431) arrived on
that same mint-audit-retire shape, with one condition the maintainer ruled rather than inherited: **the
mint refuses a token that would outlive 30 days**, and it cannot be asked to mint for another account.
The floor lives in the tool and not in `POST /tokens`, so a human's script keeps the optional expiry it
always had and an agent's credential cannot be permanent. Virtual pools (§6.5, #363) were the
document case in its worst form — adding one model to a pool meant exporting the fleet, editing one
`entries` array, and re-applying everything the export carried, on rows the caller was never meant to
touch.
Runtime settings ride only an admin credential: a normal account's token is answered the
account-scoped pair, which carries its own rows and no settings at all (#336).
`admin-api.md` §5 lists every route in one place, so "is this reachable, and through
what" is one lookup.

## Run it

The MCP server needs two environment variables to reach the router, and — on the HTTP transports —
one more to guard itself:

| Variable | Meaning | Default |
|---|---|---|
| `BUNCHA_AI_BASE_URL` | Router instance to talk to | `http://localhost:8000` |
| `BUNCHA_AI_ADMIN_TOKEN` | An admin API token (see [admin-api.md](admin-api.md#2-authentication)) | — (required) |
| `BUNCHA_AI_MCP_AUTH_TOKEN` | **Inbound** credential: the bearer token every HTTP client must present (#272) | — (required for `streamable-http` / `sse`, unused for stdio) |
| `BUNCHA_AI_MCP_ALLOWED_HOSTS` | Host/Origin allow-list — comma-separated, e.g. `router.example:8081`. Required when `--host` is `0.0.0.0`, `::` **or empty**, because a wildcard bind cannot be Host-checked without knowing which names serve the port. An empty `--host` is a wildcard, not a shortcut for the loopback default: uvicorn binds it to `0.0.0.0` (#383) | loopback names, or the bound address |

**The trust model in one sentence: stdio trusts the local harness that spawned the process (it can
already read the environment, so the admin token is in the same place); the HTTP transports
authenticate their caller and refuse to start without `BUNCHA_AI_MCP_AUTH_TOKEN` (#272).** This
matters because every tool is an admin-API call and two of them — `create_server` and
`regenerate_token` — return shown-once tunnel tokens: an unauthenticated MCP port used to hand any
local process, and anyone who could reach a `0.0.0.0` bind, the operator's powers.

```bash
export BUNCHA_AI_ADMIN_TOKEN=lr-admin-…      # mint one per admin-api.md
uv run buncha-ai-mcp                          # stdio (default) — no inbound credential
export BUNCHA_AI_MCP_AUTH_TOKEN=$(openssl rand -hex 24)   # what clients send back
uv run buncha-ai-mcp --transport streamable-http --port 8081      # HTTP; endpoint /mcp
BUNCHA_AI_MCP_ALLOWED_HOSTS=router.example:8081 \
  uv run buncha-ai-mcp --transport sse --host 0.0.0.0 --port 8081  # SSE, reachable from the network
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
are accepted. `:*` in `BUNCHA_AI_MCP_ALLOWED_HOSTS` is not the way to operate one: the SDK matches a
wildcard-port pattern by *prefix* (`transport_security.py:60-67`), so `:*` accepts only a `Host` whose
value starts with a colon and answers 421 to every real name a client sends — useless, rather than the
permissive opt-out this page used to call it (#383 measured it against the installed SDK). Write the
names.

> **Least privilege.** Mint the token for a dedicated **operator** account
> (`POST /admin/api/v1/tokens` with `user_id` + `expires_in_days`, admin-only — see
> [admin-api.md](admin-api.md#2-authentication)). An operator token can manage
> servers/models but is blocked from users/settings/invite codes, and it expires.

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

### Streamable HTTP (remote agent harness)

```bash
BUNCHA_AI_ADMIN_TOKEN=lr-admin-… BUNCHA_AI_MCP_AUTH_TOKEN=…random… \
  uv run buncha-ai-mcp --transport streamable-http --port 8081
# MCP endpoint: http://127.0.0.1:8081/mcp
# Clients must send: Authorization: Bearer $BUNCHA_AI_MCP_AUTH_TOKEN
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

Remote (streamable HTTP) — start the server once (e.g. next to the router) and connect. The
bearer token the server demands (#272) goes in `headers`:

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

The client needs the same value the server was started with, so export it in the shell that runs
the agent as well.

For the remote variant the environment variables are set on the `buncha-ai-mcp` process
itself, not in `opencode.json`. Either way the agent then has the tools below — a bundled
runbook for the full flow lives at
`.opencode/skills/buncha-ai-configure` (`@buncha-ai-configure` in this repo).

## Tools

| Tool | What it does |
|---|---|
| `list_servers(deleted="active")` | Servers this token can manage (`active` \| `all` \| `deleted`). The tool defaults to `active`; the REST endpoint it calls defaults to `all`, so `curl` on the same URL returns a superset — pass `?deleted=active` to compare like for like. |
| `get_server(server_id)` | One server, including `online`, `model_count` (#99: the **available** model count), `model_access_mode` + `model_selection`, the `single_model_mode` flag (#98) with its provenance — `single_model_inferred` says whether the value is still the router's inference rather than a human's, and `single_model_evidence` is the sentence naming what that verdict rested on (#255) — the `residency_enabled` switch (#439, bounded by #441: on means this machine defends a conversation's model pair while its turn runs, across `conv_residency_grace_s` of thinking time, and until that conversation has owned the pair for `conv_residency_window_s` in one run, and it is a plain human setting with no provenance fields, because nothing is ever inferred here — though it only acts while the fleet-wide `conv_residency_enabled` is on), the detected `engine_type`/`engine_version` and the `allow_nested_router` override — together they say whether a nesting is being refused (#139) — the `protocols` a probe has reported (#192; `[]` means nobody has protocol-probed this engine yet, which is unknown rather than OpenAI-only, #239), the `disabled_by_guard` cause (#277: `private_engine_urls` says the private-engine URL switch turned it off, so the row returns by itself when that switch returns and no `enable_server` call can bring it back while the switch is off; #289's `engine_address` says the health cycle resolved its engine host somewhere the policy forbids, so **nothing** brings it back by itself — re-point `engine_url`, then `enable_server`, which clears the marker, and while the address is still forbidden `enable_server` answers 409 whatever the switch says; `null` beside `enabled: false` means a person switched it off, or nobody knows who), and `guard_reason` (#289: the sentence the guard produced, naming the address it saw, recorded when the row moved rather than re-resolved for the read), and the `routable` signal, and `routable_reason` (#934: while `routable` is false, the first rule routing would decline this machine on — `owner_parked` / `disabled` / `degraded` / `link_down` / `no_available_model` / `deleted`, `null` once it routes — because the five fields it summarises are each true on their own while their conjunction is false, which is how a machine whose switch was off got reported as a dead tunnel), and `nested_router` — #139's outcome stated once instead of as two inputs: `refused` / `allowed` / `null` for "this endpoint has never been fingerprinted", which is unknown rather than fine (#296). It also carries the **route matrix** (#197): `route_matrix` is one verdict per routed surface the router offers beyond the two wires — `completions`, `responses`, `embeddings`, `images`, `audio_speech`, `audio_transcriptions`, `audio_translations`, `moderations`, `count_tokens` — each `supported`, `unsupported` or `unmeasured`, with `route_matrix_evidence` naming the signals behind each verdict, `route_matrix_probed_at` saying when the battery last ran (there is no TTL — an answer is replaced by the next re-probe, not by a clock), and `route_matrix_authenticated` saying whether that battery ran with the server's stored engine key, because an unkeyed probe reads a keyed engine's mounted routes as auth refusals and under-reports them. `route_matrix_sources` says who decided each verdict (#329) — `origin-answer` from the engine's own reply, `known-by-version` from the support matrix shipped with this router for the engine's family and version, without dialling it — and that is also what says what each verdict is worth to routing (#330): both of those sources take their host out of candidacy for a surface the client asks for, a `native-read` inference rules out nothing (#317's tier rule, kept by #330), and a source this build does not name proves nothing. `{}` means the battery has never run here, which is unknown, not "mounts nothing". `share_windows` (#693) is the weekly schedule that decides WHEN `share_scope` is in force — `[{days, start, end}, …]` in UTC, Monday = 0 — and `share_windows_now` is the same question already answered for this instant, so an agent can read whether the machine is shareable right now without reimplementing the window arithmetic; an empty schedule means shared whenever the scope allows. |
| `create_server(name=None, display_name=None, connect_mode="tunnel", engine_url, max_concurrent, node_type, share_scope, share_windows=None, enabled, single_model_mode=None, residency_enabled=false, stream_to_upstream="default", allow_nested_router=false)` | Register a server. **Tunnel** mode returns a shown-once `tunnel_token` + `docker_command`. `max_concurrent` is the machine's admission cap, 0–4096 (#995 raised it from 64 so a cloud provider can be capped at the concurrency it publishes); **`0` means no router-side limit** (#697), leaving the engine's own ceiling to decide. Omit `name` to register with a generated `<Verb>-<Creature>` slug like `Galloping-Goliath` (#207) — it is unique among live servers and usernames, and is the server's public-id prefix, so pass a deliberate name when client configs must stay stable. `display_name` is an optional free-text label shown in the UI and analytics (#207): not a slug, not unique, never used for addressing — clients keep sending `<name>/<model>`. `single_model_mode=true` restricts concurrent requests to one model at a time (#98); **omitting it lets the router infer the flag once**, at the server's first fingerprint (#255) — inference only ever turns the flag on, and naming either value makes it yours forever. `allow_nested_router=true` accepts an `engine_url` that is another buncha.ai; by default a detected nesting is refused (#139). `residency_enabled=true` lets a long conversation keep this machine's model pair for its protection horizon, so a request from another conversation waits for it (#439) — and it acts **only** while the fleet-wide `conv_residency_enabled` is on too, so a create with this flag set changes nothing until an operator turns that switch on. Unlike `single_model_mode` **nothing is ever inferred here**: omitting it is not "let the router decide", it is "hold nothing here", because #438 measured that the worth of a hold differs by machine rather than by engine family. `share_windows` (#693) is the weekly schedule that decides WHEN `share_scope` is in force: a list of `{days, start, end}` windows in UTC (Monday = 0, start inclusive, end exclusive, `end <= start` wraps past midnight, `start == end` is twenty-four hours — how "all day" is written). Omitting it, or passing `[]`, stores no schedule: the server is shared whenever the scope allows, which is what every server written before the field existed answers. The response states the outcome as `nested_router` (#296): a **direct** server is fingerprinted by that same create, so a router-shaped URL answers `refused` (or `allowed`) here rather than three minutes later on the card, and `null` means nobody has probed the endpoint yet — a tunnel row is always `null` until its agent connects, which is unknown, not a pass. `stream_to_upstream` (#434) decides what this engine is asked when a caller wants one complete answer: `"off"` (the behaviour today) asks for one body, `"on"` asks for a stream and the router puts it back together into that body, and `"default"` — the default — leaves it to the engine family's statement, which is **off for every family today** because no family has been measured for reassembled usage yet. A caller cannot tell which happened (#159's rule); what changes is its wait, which stops depending on whether the engine sends its response headers before the answer exists. `get_server` reports the verdict in effect and the sentence naming whose it was (`stream_to_upstream_effective`, `stream_to_upstream_reason`), and turning a machine you do not own **on** answers 403 (#243's reduce-only rule). There is no `protocols` parameter (#239): what an engine speaks is what its probe answers, so a new server reports unknown until discovery's first fingerprint cycle runs. Nor is there a `route_matrix` parameter (#197): which routed surfaces the origin mounts is likewise a probe answer, so a new server reports `{}` and naming the field is 422. |
| `update_server(server_id, …)` | Edit settings; only the fields you pass change — including the `display_name` label (#207: a value replaces it, `""` clears it back to no label, omitting it leaves it alone — relabelling never changes a public id or existing log attribution) — the #99 availability control: `model_access_mode` (`blocklist` \| `allowlist` \| `disabled`) and `model_selection` (bare engine ids; a present list **replaces** the stored one, `[]` clears it) — the #98 `single_model_mode` flag (true: other-model requests queue until the served model drains; naming it makes the value yours forever, because discovery's inference — #255 — never touches a flag a human has changed) — the #139 `allow_nested_router` override (opening it lets a detected nested router route; closing it reinstates the refusal; a flip re-probes a **direct** server immediately) — the #439 `residency_enabled` switch (on: a conversation at or above `conv_residency_floor_chars` keeps this machine's model pair for its horizon, and an arrival from another conversation waits out the rest of that horizon **before** taking a slot, capped by `conv_residency_hold_cap_s`; off: fair interleaving again, immediately, on the next dispatch). Nothing about residency is inferred or stamped, and it acts only while the fleet-wide `conv_residency_enabled` is on, so setting it is a statement about intent rather than an immediate change of behaviour. — the #434 `stream_to_upstream` lever, spelled `"on"`, `"off"` or `"default"`: `"on"` asks this engine to stream an answer the caller did not ask to stream and the router reassembles it into the one body the caller expects, `"off"` asks for the body directly, and `"default"` hands the decision back to the engine family's statement — which is off for every family today, so `"default"` is not a way to turn the mechanism on. The caller cannot tell which happened (#159), and the row answers with `stream_to_upstream_effective` and `stream_to_upstream_reason` so the verdict and its source are both readable. On a server you do not own, `"off"` is accepted and anything that would turn the lever on — including a `"default"` whose family default is on — answers 403, because #243's reduce-only gate judges the verdict the save leaves rather than the word sent. — the #693 `share_windows` schedule, the weekly statement of WHEN `share_scope` is in force: a present list **replaces** the stored schedule whole (same `{days, start, end}` UTC shape as `create_server`), `[]` writes "no schedule", and omitting the field leaves it alone. `protocols` is not an editable field (#239): the wire an engine speaks is a probe finding, so naming it answers 422 rather than silently doing nothing, and the only way to change the answer is to ask the engine again — `POST /admin/api/v1/servers/{id}/refresh`, which has no MCP tool and also re-fingerprints the engine and re-reads every model's context and capabilities. `route_matrix` is not editable either (#197), for the same reason, and the same refresh re-runs its battery. **Any edit the engine could answer differently re-probes a direct server inside the call** (#328) — `engine_url`, `upstream_api_key` set/replaced/cleared, `max_concurrent`, `single_model_mode`, `model_access_mode`/`model_selection`, `allow_nested_router`, and `enable_server`'s off→on — so the returned row carries freshly asked answers rather than answers to an older question; a label or a sharing edit does not dial the engine, and neither does a save that changes nothing. Non-owner admins may only **narrow** sharing (`share_scope`, #141, and the #693 `share_windows` schedule at minute level: an admin may cut minutes out of a foreign schedule and may not add any, so clearing one — which shares every minute the deleted windows held shut — is a widening): a widening edit returns 403. |
| `enable_server(server_id)` / `disable_server(server_id)` | Manual on/off switch. A disabled server leaves rotation and **cuts** (#406): its parked callers are released to another server that can serve them and ended with `503 server_offline` where none is, its conversation residency ends, and only the request already running finishes. Disabling works on a server you do not own; enabling is the owner's action only — a non-owner gets `403` (#194). Enabling also answers `409` while `allow_private_engine_urls` is off and the server is **direct** with a private or loopback `engine_url` (#277): that row belongs to the switch, so it returns when the switch returns, and the fix is to lift the switch or re-point the URL — not to retry. A real off→on enable of a direct server re-probes it (#328), so the answer carries current models and route verdicts instead of the ones gathered before it was switched off; disabling asks the engine nothing. |
| `revoke_server(server_id)` | Invalidate a tunnel server's current token and drop its agent connection. |
| `regenerate_token(server_id)` | Mint a fresh `tunnel_token` + `docker_command` (shown once); invalidates the old one. |
| `delete_server(server_id)` | Soft-delete (tombstone); metrics and request attribution are preserved. |
| `connect_instructions(server_id)` | Copy-pasteable agent command **without** rotating the token (non-destructive). |
| `list_models(capabilities=None, protocol=None, window=None)` | Concrete models routable from this token's servers, with exact `<server>/<model_id>` ids, plus a speed profile (#86): prefill/decode/output tokens-per-second and the sample counts behind them. Capabilities arrive in three layers so you can tell who said what — `capabilities` is the engine's own answer (#85), `declared_capabilities` the operator's word, `protocol_capabilities` what one wire was observed to do, and `effective_capabilities` the map routing acts on, precedence declared > door > floor (#64); an absent flag is unknown, not unsupported. `capabilities="tools,vision"` keeps only models that *say* they can do all of them, and `protocol` evaluates the search on one door and returns only servers speaking it — so a silent engine's models are findable only once their owner declared the tag, and embeddings on the `anthropic` door never match (the Messages API has no embeddings endpoint). `window` is the speed look-back: 1h / 24h / 7d / 30d. |
| `model_capacity(model=None)` | Concurrency a model can back: live servers offering it × their `max_concurrent`. Omit `model` for all models; pass a bare model id for one model + its contributing servers. `capacity` is `null` when a contributor runs with no limit (`max_concurrent: 0`, #697). |
| `list_model_costs(include_tombstoned=false)` | Every priceable **(server, model)** row and its price in USD per million tokens (#243): `cost_in_per_mtok` / `cost_cached_in_per_mtok` (#162) / `cost_out_per_mtok`, plus the `id` the REST write routes address. One row per pair — the same engine-reported id on two machines is two rows, priced separately. Unpriced rows report `null`, which is not `0`: routing treats a null as zero cost so the row never loses on the cost tie-break, while a stored `0` means free. **Read scope is wider than write scope**: an admin sees the whole fleet (which models are unpriced is fleet reporting), a normal account only its own servers' rows, and a server merely *shared* with you contributes no rows at all (#206) — so a model you were told to price can be legitimately absent, and that is the answer rather than a search failure. `include_tombstoned=true` is the audit query: rows whose model stopped being advertised (#88) or whose server was deleted, saying which half in `deleted_at` / `server_deleted_at`. Those rows cannot be priced (#229). |
| `set_model_cost(server_id, model, cost_in_per_mtok=None, cost_out_per_mtok=None, cost_cached_in_per_mtok=None)` | Price one row — **the server's owner only** (#243). `model` is the **bare engine id** (`list_models`'s `model_id`), not `<server>/<model>`; the pair is resolved to the row id for you, so the call names the model you were asked to price rather than an integer you had to go and find. Partial: only the fields you name change. Two shapes an agent gets wrong silently, so both are in the description — `0.0` **is** a price (free) and is stored, and this route can never clear one, which is what `clear_model_cost` is for. Refusals: `403` carrying the rule when an admin prices a row on a machine they do not own (they *can* read it, so 404 would be a lie), `404` "not yours, not here" for anyone else, `410` for a row that can no longer route (#229). A call naming no price at all is refused locally rather than answered with a 200 that changed nothing. |
| `clear_model_cost(server_id, model)` | Remove every price from one row — in, cached-in and out back to `null` (#229). The only way to unprice anything, because a null on the partial PATCH route means "leave it alone" and could not mean both. Idempotent: a row with nothing on it answers with three nulls instead of erroring, so "take the prices off the embeddings" needs no pre-check. Same rights and refusals as pricing; remember that unpricing is a routing change, not bookkeeping — an unpriced row contributes zero to the cost tie-break and so never loses on cost. |
| `list_param_fields()` | The knobs `set_model_params` may carry, with `kind` (`int` \| `float` \| `text`) and guard `min` / `max` (#152) — nine today: `max_tokens`, `temperature`, `top_p`, `top_k`, `min_p`, `repetition_penalty`, `presence_penalty`, `frequency_penalty`, `reasoning_effort`. Read it before building a blob: the route answers a rejected **value** and a nonsense **key** both as `400`, and only this contract tells you which one you sent. Unknown keys are not rejected (they pass through as engine extras), and the ranges are typo guards rather than engine limits — `temperature` accepts 0–10 here because most engines cap near 2, and an engine will still refuse what this contract accepted. |
| `list_model_params()` | Every model row this token may **edit**, with its stored generation defaults (#150): `id`, `server_id`, `model`, `params`, ordered by server then model. Scope is ownership (#141, #206): a normal account sees its own servers' rows, an admin every server's, a server merely shared with you contributes none. Unlike `model_capacity`, rows on a disabled or unreachable server are listed — this is the editing surface, so only deletion hides a row. A row with no defaults and a row you just cleared both read `params: {}`. |
| `get_model_params(server_id, model)` | One row's defaults, and the read that makes "add one knob" safe — because `set_model_params` **replaces** the blob. `model` is the bare engine id. No REST route addresses a single params row, so this reads the documented listing and selects your row from it; a row you cannot see fails with the sentence naming why (deleted model, deleted server, or shared-only, #206). |
| `set_model_params(server_id, model, params)` | Set a model's generation defaults — **owner-or-admin** (#150). These are the values the proxy injects into a chat / completions / responses body **only where the request left that field unset**: a caller who names `temperature` always keeps their own, and discovery never touches the column, so a default survives health checks and re-probes. `model` is a **concrete model id**; a virtual model's own defaults are set with `create_virtual_profile` / `update_virtual_profile`'s `params`, and a request through a virtual model merges **request > profile > answering model row** field by field (#992). The blob **replaces**; it does not merge, so read first and send the whole set you want. `params: {}` clears everything (the same empty object the route's null clears to), which is why this parameter is required with no default — an omitted argument must be a schema error, never a silent clear. A blob naming a request field (`model`, `messages`, `input`, `prompt`, `stream`, `previous_response_id`) is refused, as is one over 8192 serialized characters; a rejection is `400` with the reason, not `422`, and writes nothing. A row you may not touch is `404`. Every params row carries `owned_by_caller` (#435): false means the server hosting that model belongs to another account and you are reaching it as an administrator, which is exactly the case an accepted write is recorded on that server's edit history for and announced to its owner (#243 D) — so a row flagged false is one to name to your operator **before** writing it, not to apologise for afterwards. |
| `copy_model_params(server_id, model, source_server_id, source_model)` | Copy one model's defaults onto another — the "same defaults as the model that works" tool, and cross-server copies are fine as long as both rows are yours to edit. The stored text crosses **verbatim, without re-validation**, so a legacy blob arrives as its source held it, and copying from a row that stores nothing **clears** the target: the source is a state, not a set of fields. Both addresses resolve to row ids for you; copying a row onto itself is `400`, a source you cannot see is `404` rather than `403`. |
| `apply_model_params_to_server(server_id, model)` | Write one row's defaults into **every other model row on that server** — one call, whole machine, and the widest thing this group does. Only tombstoned rows are skipped, so a model the server's availability mode currently blocks is overwritten too, and because the text is written as it stands, applying from a row that stores nothing **clears the defaults of the entire machine**. Check the source first, then read the answer rather than trusting the call: `{model, server_id, updated}`, where `updated: 0` means this was the server's only row. On a server you do not own this overwrites somebody else's whole fleet of models at once, which is recorded as one line naming the models that moved, and announced (#243 D). |
| `list_client_keys(deleted="active")` | The client keys (`sk-lr-…`) this account owns — **all** of them for an admin — and **no secret**: `key_prefix` is the only fragment the API ever exposes, enough to recognise a key a client holds, never enough to use one. Rows carry `id`, `name`, `key_prefix`, `priority`, `privacy_mode`, `created_at`, `revoked_at` and `last_used_at`, where `last_used_at: null` means the key has *never* authenticated a `/v1` request (derived from the newest request-log row, no column on the hot path) — the orphaned credential's own tell. Revoked keys stay listed with `revoked_at` rather than vanishing, because the point of the list is auditing what is live. `deleted` is `active` \| `deleted` \| `all`; the tool defaults to `active` while the REST route defaults to `all`, so `curl` on the same URL answers a superset. |
| `create_client_key(name, priority="medium", privacy_mode=false)` | Mint a client key for the OpenAI-compatible `/v1` proxy — **`key` is shown once, ever**. Stored as SHA-256, so it cannot be re-read: `list_client_keys` gives a prefix, `client_key_snippets` references the key without printing it, and a lost key is revoked and replaced. The key belongs to the account holding this credential (an admin's mint lands on the admin, not on somebody else) and reaches what that account owns or has been shared, per request (#206). `priority` (`low` \| `medium` \| `high`) is a **queue tier**: a request's `x-priority` orders it *inside* its credential's tier and can never lift it above that tier (#402) — nine dispatch levels from the two halves — and a higher tier never preempts a running request. `anonymous`, the fourth enum member, is refused `422`: it is the tier a *credentialless* request queues on (#208), so minting it buys the keyless queue position the credential exists to avoid. `privacy_mode=true` confines the key to servers its own owner runs. The queue tier is not updatable later, so a wrong tier is a new key; the confinement is — #748's ruling made it editable, and an administrator changes it with `PATCH /admin/api/v1/keys/{id}`. A deactivated account gets `403` (#292) — its keys already refuse inference, so minting would only produce a credential that cannot work. **Revoke what you mint:** #338's 140,742 ledger rows in one hour were minted by a throwaway key and left alive. |
| `client_key_snippets(key_id, base_url=None, model=None, include_params=false, include_models=false)` | Ready-to-paste client configs for one key (#123): OpenCode v1 and v2, Codex CLI, Claude Code, Open WebUI and a generic OpenAI-compatible block — `{key_id, key_name, key_prefix, revoked, base_url, tools}`, `tools` being `[{id, label, note, snippet}]`. Read-only and safe long after the reveal, because every snippet names the key only through `BUNCHA_AI_API_KEY`; a **revoked** key still renders them, flagged `revoked: true`, and they will not authenticate. `base_url` replaces the base clients call `/v1` on, **within the host pin #450 puts on it**: the host it names has to be the one this router would print anyway (its `public_url` setting, else this request's host, else localhost), so a scheme or path change is accepted and a different machine is `422` — the snippets carry a key, and this route does not vouch for a host it does not serve. Pointing clients at another machine is a `public_url` setting, not a query string. A non-absolute or non-http(s) value is `422` too, never used as typed, and its path carries no whitespace, quote or shell character (#952) — Claude Code prints this base as `export ANTHROPIC_BASE_URL=<base>` with no quotes, so a path holding `$(…)` is an argument the reader executes, not a URL. `model` bakes a concrete `<server>/<model>` id in instead of the `MODEL_ID` placeholder, held to a plain-id grammar (letters, digits and `. _ : / @ + -`, spaces allowed, ≤256 characters) for the same reason: the cards put the model inside a double-quoted line, so a quote there ends the quoting context and the paste runs whatever follows (#952). `include_params` embeds that model's pinned generation defaults (#150) in the three renderings with per-model options. `include_models` writes **every id this key can address** into OpenCode's `models` block (#350) — the one that saves an agent hand-writing a provider block, since OpenCode discovers nothing for a custom OpenAI-compatible provider and that block is all its picker can offer, with the router's own capability verdict (#64) as its flags, and the thinking levels its row carries
(#502) as OpenCode's `capabilities.reasoning.effort` on the v2 card, so the picker offers `#low` /
`#medium` instead of nothing (#503). Catalog and pins resolve from the **key's** row, not the caller's, so an admin browsing another account's key sees what *that key* routes to. A bare model id or a profile id renders plain snippets **with no note that nothing was injected** — check the output. Another account's key is `404` to a normal account. |
| `revoke_client_key(key_id)` | Stop a client key authenticating against `/v1` — the only way to retire one, and the reason `create_client_key` is safe to offer. Takes effect on the **next call**: the route drops that key's entry from the router's key cache, so this is not "ages out of the lookup cache shortly" — and only that entry, because revoking your own key is not a reason to make every other caller re-read its keys (#449). A revocation rather than a deletion — the row survives with `revoked_at`, request history keeps its attribution, the key stays visible in `list_client_keys`, and re-running it is a `204` no-op. Owner-**or**-admin, which is deliberately wider than pricing (#243): cutting off a runaway client spends nobody's money (#338). Someone else's key answers `404` to a normal account, exactly as an unknown id does, because this API hides objects that are not theirs rather than confirming they exist. |
| `list_admin_tokens()` | The admin API tokens (`Authorization: Bearer …`) this credential can see — **metadata, never a secret** (#431). Rows carry `id`, `name`, `owner_id` / `owner_username`, `created_at`, `last_used_at`, `created_by` / `created_by_username`, `expires_at` and `expired`; nothing in a row can be replayed, because the route stores only a SHA-256 hash. `last_used_at: null` means the token has never authenticated a call — the orphaned credential's tell — and expired rows stay listed with `expired: true` rather than vanishing, because a stale secret somebody is still trying to use is the finding, not the noise. Scope is #822's containment shape: an ordinary account is answered its **own** rows, an administrator **every account's** with each row naming its owner, so a leaked credential under somebody else's account is visible *and* stoppable — visibility without a credential that speaks as another account. |
| `create_admin_token(name, expires_in_days)` | Mint an admin API token for **the account holding this credential** — the surface's fourth shown-once secret, and the widest credential it can produce: this one authenticates the admin API itself, where `create_client_key` authenticates one account's slice of `/v1`. **`expires_in_days` is required and 30 is the maximum** (#431's floor). The floor is ruled into the **tool**, not the route: REST still lets a human mint a token with no expiry, because that behaviour is somebody's script's contract and does not tighten just because an agent found the surface, while an agent-facing credential is scoped and time-boxed by this project's own operator rule. Omitting the figure or asking for 31 days refuses **before** the route is dialled and mints nothing. **There is no `user_id` parameter and none is sent** — #822 refuses a `user_id` naming another account on every surface, administrators included, and here the question cannot even be phrased; the operator pattern is the operator account minting its own time-boxed token and handing it over out of band. A deactivated account is `403` (#292), an empty or over-80-character `name` is `422`. Revoke what you mint: `revoke_admin_token`, with the id from this response. |
| `revoke_admin_token(token_id)` | Delete an admin API token — `204`, no body, idempotent — and the cut lands on the token's **very next call**, because the hash is looked up per request and there is no credential cache on this path. **This includes the token you are calling with**: revoking your own credential locks you out mid-task, which is why the description says to revoke what you minted for a job and to read `list_admin_tokens` first when you are not sure which id that was. Owner-or-admin; somebody else's token answers `404` to a normal account exactly as an unknown id does, while an administrator may cut any row the list shows them. A revocation is not an undo — request history keeps its attribution to the retired token. |
| `list_virtual_profiles()` | The pools this account may use — its own first, then those shared to it — each row `{id, name, public_id, strategy, entries, params, owner, share_scope}`. A pool is an **ordered list of concrete model ids plus a strategy**, and clients address it as `<owner>/<name>`: `public_id` is what someone's client config sends to `/v1`, `id` is what the three write tools take, and the two are not interchangeable, so read the row with both. Routing reads these rows on every request, so an edit is live on the next call — which also means a bad edit is. **This read has no admin branch**: an administrator is answered its own pools and those shared to it, exactly like any other account, so another account's unshared pool is absent here and `404`s on `get_virtual_profile` — yet `update_virtual_profile` / `delete_virtual_profile` on that same id are legitimate administrator acts. Tombstoned pools are listed to nobody. |
| `get_virtual_profile(profile_id)` | One pool, for a caller who may **use** it: owner, named grantee, or anyone when `share_scope: all`. The check is the same accessibility test routing applies, so this read covers precisely the accounts that could send `<owner>/<name>` to `/v1`. Unknown id, no claim, or a tombstone all answer `404` — and that 404 means *"you may not use this"*, not "this does not exist": an administrator who cannot read a pool may still edit or delete it by id, where the write routes answer `403` rather than `404`. |
| `create_virtual_profile(name, entries, strategy="any", share_scope="owner", share_user_ids=None, params=None)` | Create a pool owned by the account holding this credential — there is no "create one for someone else" path. Clients will send `<your-username>/<name>`, so `name` (a slug `[A-Za-z0-9_.-]`) is chosen once: it is unique only inside your own **active** pools, and **this surface cannot rename a pool later**. A name you already hold is `409`. `strategy` is a routing decision, not a label: `any` least-loaded with warm first, `preferred_order` pool order *is* the ranking, `fastest` highest observed tokens-per-second with warm first, `custom` pool order — order matters under `preferred_order`/`custom`, prices break ties on `any`/`fastest` (#243), and no strategy puts a machine the router is currently avoiding first, so an order chooses who is tried first among the machines that can answer (#556, #557), and when a server has a fresh last-used-model signal for the pool that model is offered **ahead of** the first entry because it is known resident (#82). **`entries` are never checked against anything**: bare ids or `<server>/<model>`, and an id nothing hosts or this account cannot route is accepted and simply never wins a request — so a typo is a live pool that quietly serves nothing, and the entries are worth reading back. `share_scope` mirrors servers (`owner` \| `specific` + `share_user_ids` \| `all`); a grant naming an unknown, deactivated or deleted account is `422` **before the row is written** (#168), and a deactivated account is refused `403` (#292) because routing reads pools on every request. `params` is an optional generation-defaults object validated like `set_model_params`; requests through the profile merge **request > profile > answering model row** field by field (#992). |
| `update_virtual_profile(profile_id, strategy=None, entries=None, share_scope=None, share_user_ids=None, params=None)` | Edit a pool's strategy, members or sharing — **owner or administrator**, partial like a server PATCH, with two hard edges. **There is no rename:** `name` is not on this route, so renaming is create-new-then-delete and every client still sending the old `<owner>/<name>` breaks the moment you do it. And **`entries` replaces the whole pool**, keeping your order — the pool *is* the candidate list — so "add one model" is `get_virtual_profile` first, then the full list; `share_user_ids` likewise replaces the grant set, and `params` replaces the whole defaults blob (`params={}` clears it; omitted leaves it alone). A call naming nothing is refused locally rather than answered with a 200 that changed nothing. The refusals invert the reads: unknown id `404`, somebody else's pool for a non-admin **`403`** (not `404`), a tombstoned pool `410` — immutable, unlike `delete_virtual_profile`, which is idempotent against one. Unlike a foreign *server*, a profile carries no reduce-only rule for an admin (#141, #243 govern servers): whoever may edit may set any scope, including widening sharing to every account, so say so when you do it on somebody else's pool — you are changing whose prompts land on whose hardware. Grants are validated before anything is written, so a `422` leaves the fields *and* the previous grants untouched. |
| `delete_virtual_profile(profile_id)` | Tombstone a pool: `204`, no body, idempotent — and **the effect is immediate for other people**. `<owner>/<name>` stops resolving on the next request for its grantees and for everyone it was shared to under `share_scope: all`, not only for you, so deleting a shared pool is somebody else's client config breaking. Owner or administrator; a stranger's pool is `403`. A tombstone rather than a deletion (#168): `deleted_at` is stamped, the grant rows are wiped, the entries are kept so the pool reads recognisably in history, and the `(owner, name)` slot is released so the name can be created again. Re-deleting is `204` again where editing that id is `410`. If the intent was "stop using this pool" rather than "destroy it", `update_virtual_profile` with `entries: []` does that reversibly. |
| `export_config(format="json")` | The whole declarative config in one call: runtime settings this router runs with, `servers`, `virtual_profiles`, `model_costs` (per server+model, #253) and `model_capabilities` — the sections a capability overlay can be written through, since nothing else in the tool surface carries them (prices and virtual pools gained tools of their own in #430, so neither needs a document apply any more). `format="yaml"` returns the same document as text. It is configuration, not a backup (#287): no tunnel tokens, engine keys, client keys, admin tokens, passwords, request history or discovered-model rows, and tombstoned servers and profiles are excluded so a round trip cannot resurrect something deleted (#229). The one runtime setting that is a **credential** (#325) is dropped rather than masked — `notify_gotify_token` never appears in a document, so a backup cannot leak it and re-importing cannot set it. **The credential sets the scope** (#336): an admin token is answered with the whole fleet and the runtime settings, any other account is routed to `GET /config/account` and receives only its own rows, flagged `scoped: true`, with no `settings` key — so read `scoped` before treating the document as a whole-fleet export. |
| `import_config(document, format="json", acknowledge_posture=false, restore=false)` | Applies that document — additive, idempotent, never destructive: a missing entry is created, an existing one is updated on the fields the document names, everything else is left alone, and re-importing the same text is a no-op. `document` is the exported object, or YAML text with `format="yaml"`. The answer is per-section counters, and they are the thing to read: `servers_skipped` / `costs_skipped` / `capabilities_skipped` say what was refused, and `settings_rows_skipped` with `settings_rows_skipped_reasons` says which settings lines did not land and why (#782) — `settings` alone used to read the same whether nine lines were refused or the document held nine lines that already matched, which is reported separately as `settings_unchanged`. One refusal is whole-document rather than per-row: a document whose `settings` name `notify_gotify_token` (#325) answers `422` and applies nothing, because a credential is not something an import may place by skipping a line. Three behaviours to know (see `admin-api.md` §6): a tunnel token is minted **only when a server row is created**, never on an update; a profile created here belongs to the importing account and may narrow an existing pool's sharing but never widen it (#141); an import-created server defaults `max_concurrent` to 8, where `create_server` defaults it to 1. `acknowledge_posture` (#279) is the only way a **loosening** of `cookie_secure`, `allow_private_engine_urls` or `trusted_proxy_cidrs` gains an entry gets through: without it the row is skipped, counted as `posture_skipped`, logged, and the rest of the document still applies — so re-importing the same document does not force it, and the permission never travels inside the artifact it loosens. With it the answer reports `posture_applied` and `posture_changed` (old and new value per key). Tightening is never refused. `restore` (#286, exposed over MCP by #320) is the second permission that rides on the call rather than in the document, and it lifts #243's two owner-boundary rules and nothing else — the reduce-only gate, which otherwise stops an import raising `max_concurrent`, revealing a hidden model, opening the nested-router gate or setting a preferred node type on a server the importing account does not own, and the price reservation that keeps a foreign model's **price** its owner's alone — the fields that broke a fleet are the fields an ordinary import refuses, which is why a backup needs it. It is sent only when true, and the answer reports `restore_applied` and `restore_rows`, one entry per foreign row that moved; those are the numbers to relay to the human rather than summarising the call as "config applied", because each such row also writes itself into that server's edit history as `source=config_restore` (#285) and notifies its owner (#243). A restore lifts nothing else — an engine URL, a widened share scope (#141) and a minted or cleared tunnel token stay refused — and it is **not** a licence to loosen a protection: `acknowledge_posture` is a separate flag, so one call cannot both widen somebody else's server and turn off `cookie_secure`. **The credential picks the route** (#336): an admin token posts to `/admin/api/v1/config`, any other account to `/config/account`, which applies only that account's rows and reports `scoped: true` beside its refusals — `settings_skipped`/`settings_keys` for the settings section it will not touch, `foreign_rows_skipped`/`foreign_rows` naming another account's entries, and `restore_skipped` where a restore would otherwise cross the owner boundary. |
| `get_build()` | Which build of the router is answering: `git_commit` / `git_commit_short` / `commit_display`, the `image_version` and `image_ref` it was published under, the Actions `build_url`, `built_at`, `dirty`, `db_revision`, and `source` saying which of the three sources answered (#464). **Administrator's credential only**, and that is the ruling rather than an oversight: the identity is deliberately absent from `/healthz` and from `/openapi.json`, because a public build string names the exact known-vulnerable build an unauthenticated caller is talking to. So a `403` here is not something to work around — it says this token is not an administrator's. Weigh the answer by `source`: `baked` is build-time truth the builder wrote, `runtime-git` is a checkout reading its own `HEAD`, `unknown` means nothing knew and every typed field is `null` while `commit_display` says the literal `unknown git`. `image_digest` is `null` on a published image (a digest exists only after the push). Quote `commit_display` or `image_version` to the human, not the tag the platform was told to pull: the tag is what was asked for, the stamp is what is serving. |

## The configure-a-live-server flow

1. `get_build()` when the task depends on shipped behaviour — it is the shortest answer to "is the
   fix I deployed the one serving?", and the only one that does not need a shell on the host (#464).
2. `create_server(name="gpu1", connect_mode="tunnel", max_concurrent=4)` → capture the
   shown-once `tunnel_token` and `docker_command`.
3. Run that `docker_command` on the inference host (it starts the tunnel agent).
4. Poll `get_server(id)` until **`routable: true`** (enabled + agent online + ≥1 model).
5. `list_models()` → the exact ids inference clients send to `/v1` (e.g. `gpu1/llama-3`).
6. `create_client_key(name="…")` → capture the shown-once `key`. This is the only call that ever
   returns it; `list_client_keys` gives you a prefix from here on.
7. `client_key_snippets(id, base_url=…, model="gpu1/llama-3", include_models=true)` → the
   ready-to-paste client config, with the ids this key can actually address (#350) and its
   generation defaults where the shape carries them (#150). `base_url` is optional and pinned: it may
   only change the scheme or path of the host this router already prints, so leave it out and fix
   `public_url` if the base is wrong (#450).
8. `revoke_client_key(id)` when the work is done — a key you minted for a test outlives the test
   unless you retire it (#338).

If the token is lost, `connect_instructions(id)` returns the command with a
`<PASTE_TUNNEL_TOKEN_FROM_CREATE>` placeholder; call `regenerate_token(id)` to mint a fresh
one (that invalidates the previous token).

## Supporting REST endpoints

Ten admin endpoint groups sit under the tools and are also usable directly by scripts:

- `GET /admin/api/v1/virtual`, `POST /admin/api/v1/virtual`, `GET /admin/api/v1/virtual/{profile_id}`,
  `PATCH /admin/api/v1/virtual/{profile_id}` and `DELETE /admin/api/v1/virtual/{profile_id}` (§6.5, #363)
  — the virtual-model pools, exposed by #430 as the five profile tools. `profile_id` here is the integer
  `id`, not the `<owner>/<name>` a client sends: the listing row carries both, and the public id is
  deliberately *not* a route parameter, so no tool has to guess which account a bare name means. The
  group's one oddity is its rights model — reads are scoped by *accessibility* (an admin sees only its
  own plus what is shared to it), writes by *ownership* (an admin reaches any pool, and a stranger is
  refused `403` where a read answered `404`). `PATCH` has no `name` field, so a rename is a new pool
  plus a tombstone.
- `POST /admin/api/v1/keys`, `GET /admin/api/v1/keys`, `DELETE /admin/api/v1/keys/{key_id}` and
  `GET /admin/api/v1/keys/{key_id}/snippets` (§10.1–10.2, #123, #151, #350) — the client keys inference
  clients run on, exposed by #430 as the four key tools: mint, audit, render configs, revoke. There is
  no `GET` for one key, and none is missed: the listing row carries everything the single-read would, and
  `key` is on none of them. The snippets route is the only one with query parameters, and the client
  sends each only when the caller names it, so a default call renders exactly #123's output.
- `GET /admin/api/v1/model-params`, `GET /admin/api/v1/model-params/fields`,
  `PATCH /admin/api/v1/model-params/{row_id}`, `POST .../{row_id}/copy` and
  `POST .../{row_id}/apply-to-server` — per-model generation defaults (#150) and the structured
  field contract behind them (#152), exposed by #430 as the six params tools. There is no
  `GET` for one row, so `get_model_params` is the listing read plus a selection; the rest are one
  route per tool, addressed by `(server_id, model)` and resolved to `row_id` by the client.
- `GET /admin/api/v1/models`, `PATCH /admin/api/v1/models/{row_id}` and
  `DELETE /admin/api/v1/models/{row_id}/cost` — the per-(server, model) price table and its two
  writes (#243, #229, #162), exposed over MCP as `list_model_costs` / `set_model_cost` /
  `clear_model_cost` (#430). The routes address rows by that integer `id`; the tools take
  `(server_id, model)` and resolve it against the listing, so an agent never has to carry an id it
  cannot see. `?include_tombstoned=true` is the audit query, and the clearing route is a DELETE because
  a null on the PATCH means "leave this alone".
- `GET /admin/api/v1/model-catalog` — the discovered-model catalog scoped to the caller
  (own servers, or all for an admin): `public_id`, `server`, `model_id`, `status`,
  `context_length`, the capability layers and `engine_type`, plus `?capabilities=` / `?protocol=`
  to search them (#64, #192). (Distinct from the `GET /admin/api/v1/models` price table above: the
  catalog is what a model *is*, the price table is what it costs, and the two scope differently — a
  server shared with you appears in the catalog and contributes no price rows, #206.)
- `GET /admin/api/v1/model-capacity` and `GET /admin/api/v1/model-capacity/{model_id}` — per-model
  concurrency capacity (#83): live, enabled servers offering the model × their `max_concurrent`,
  with the contributing servers listed. `404` when no live server offers the model.
- `GET /admin/api/v1/servers/{id}/connect-instructions` — the non-destructive connect info.
- `GET /admin/api/v1/build` — the build identity (#464), one route behind `get_build()`: no parameters,
  no scope to get wrong, and **admin-only** because a version string is a target rather than a detail.
  The anonymous surfaces stay silent by the same ruling, which is why this route is the only HTTP answer
  to "which revision is serving". `db_revision` is the one field read per request rather than baked: an
  image is one build and the database you pointed it at is another.
- `GET` and `POST /admin/api/v1/config` — the whole-config document the last two tools wrap.
  The REST surface takes the same `?format=yaml`, plus `?acknowledge_posture=true` (#279) and
  `?restore=true` (#286); both are exposed as tool parameters since #320, sent only when the call
  asks for them, so the defaults cannot loosen a protection or cross the owner boundary. That pair is
  **admin-only on the route**: an operator token gets 403 on it, over MCP as over REST.
- `GET` and `POST /admin/api/v1/config/account` — the same two verbs for one account's rows (#336):
  no `settings` section at all, other accounts' servers, profiles, prices and overlays skipped and
  counted, no `restore` (`restore_skipped`). The two MCP tools route themselves by the credential they
  were configured with — `GET /me` once, then whichever pair that role is answered with — so an agent
  keeps one tool signature and reads `scoped` in the document to know which scope it got.

## Tests

`tests/test_mcp_tools.py` exercises the tool logic in-process against the real ASGI app
(create → routable → list models → enable/disable/revoke, and export → import → the counters a
refused posture row produces, #297) and asserts the MCP server
registers the expected tool surface. #320's `restore` is checked on both layers too: the recording
transport shows the query parameter is absent unless the call asks for it and never travels inside
the posted document, and a restore driven through the tool returns `restore_rows` for a server its
caller does not own. #336 is asserted on the same two layers: the recording transport shows the client
reading the credential once (`GET /me`) and then posting both config verbs to `/config/account` for a
normal account and to `/config` for an admin, and the real route shows that account's import refusing
another's rows in `foreign_rows_skipped` and its own `restore` in `restore_skipped` — beside the case
that the whole-fleet route still answers that token `403`, which is what keeps #320's flag safe. The
scoped routes themselves (the export's exclusions, the settings refusal, an owner's own row moving)
are `tests/test_config_scoped.py`. #430's price tools are checked on the same two layers: end-to-end
against the real routes (address `(server_id, model)` resolves to the row that actually changed, a
second partial write leaves the field it did not name alone, `0.0` stores as free rather than unset,
`clear` is the only unprice and re-clearing is a no-op), and on the refusals that make those rules real —
an administrator pricing a foreign row gets `403` carrying `PRICE_RULE` while still being able to read
it, a normal account does not see another account's row at all and its write fails as `ModelRowNotFound`
before any route is called, and a row its engine stopped advertising is not addressable. The recording
transport then pins the acceptance rule itself: one documented route per tool, `include_tombstoned` sent
only when asked, and a partial PATCH naming only what changed. The generation-defaults tools (#430) are
checked the same two ways — round trip, replace-does-not-merge, `{}` clears, a blob naming a request
field or a `max_tokens` of `-5` refused as `400` with the row intact, the nine-field contract pinned to
what the page renders, `copy` across two servers and its self-copy `400`, `apply-to-server` reporting
`updated` for both the machine-wide write and the machine-wide clear — plus the one pair that only shows
up side by side: the same admin, the same foreign row, the same address, where a **default** is written
(#150) and a **price** is refused `403` (#243). The key tools (#430) are checked end to end on the
credential's whole life: the mint returns a secret that **no later call repeats** (the listing has no
`key`, the snippets reference it only as `BUNCHA_AI_API_KEY`), and the same secret authenticates
`GET /v1/models` before `revoke_client_key` and is answered `401` after it — which is the cache flush,
not a claim. Also pinned: the queue tiers, `anonymous` refused `422` with **nothing minted**,
`privacy_mode` and `last_used_at` as reported, a normal account answering only its own keys and met with
`404` for another account's, an administrator cutting a key its owner then sees revoked, a deactivated
account refused the mint `403` (#292), and a recording transport showing that a default snippets call
reaches the route **with no query at all**. The pool tools (#430) are checked on both sides of their one
unusual split: a normal account cannot list or read another account's pool yet meets `403` on writing it,
while an administrator cannot list or read a foreign pool and still edits and tombstones it by id. Also
pinned: pool order survives the round trip and `entries` **replaces** rather than adds, an unroutable
entry creates a listed pool anyway, a tombstone leaves the lists, answers `404` to a read and `410` to an
edit while re-deleting stays `204` and releases the name for reuse, a ghost grantee is refused `422` with
nothing written on create and the previous fields and grants intact on edit, and the recording transport
showing a create that names every defaulted field against an edit that names only what the caller named.
