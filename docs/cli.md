# The `buncha` command line (#977)

A standalone client for a router you sign in to. It installs on your machine and talks to a router
over the same admin REST API the web panel uses — it is not part of the server, and installing it
does not install the router.

```bash
pip install buncha-ai-cli        # or: uv tool install buncha-ai-cli
```

It needs Python 3.14 and nothing else of the router's. It shares its API client with the MCP server
(`buncha_ai_mcp.client`), so a permission rule is enforced once, by the router, rather than twice
with two chances to disagree (#977's ruling 4).

## Sign in

```bash
buncha login --base-url https://router.example
# Admin API token (shown once when minted): lr-admin-…
```

`login` asks for a token and a router address, checks the pair against `GET /admin/api/v1/me`, and
saves it only if the router accepted it. The account it names is echoed back, so an operator with
several accounts sees which one the CLI is now acting as.

The token is one you mint yourself — the Tokens page of the panel, or `buncha token new` once you
are signed in. Minting is shown once and cannot be read back (#431), which is why `login` takes a
fresh token instead of offering to reuse one.

Where it is saved: `$XDG_CONFIG_HOME/buncha/config.json`, or `~/.config/buncha/config.json`. The
file is mode `0600` inside a `0700` directory, and it holds only the URL and the token. Every write
leaves it at `0600`, so signing in again over a file someone left looser tightens it rather than
just reporting it.

```bash
buncha status     # router, account, role, and where the credential came from
buncha logout     # delete the file
```

### For scripts and CI: the environment instead

```bash
export BUNCHA_AI_BASE_URL=https://router.example
export BUNCHA_AI_ADMIN_TOKEN=lr-admin-…
```

The same two variables `buncha-ai-mcp` reads, so one exported pair configures both front ends and no
file is written. The environment outranks the saved file. `BUNCHA_CONFIG_FILE` points the file at a
different path when you want that.

## What it manages

| Command | What it does |
|---|---|
| `buncha key list [--deleted active\|deleted\|all]` | Your client keys: id, name, prefix, priority, last use. Never the secret. |
| `buncha key new NAME [--priority low\|medium\|high] [--privacy]` | Mints an `sk-lr-…` key for `/v1`. **The secret is printed once.** |
| `buncha key revoke ID` | Stops a key authenticating. The row stays visible with `--deleted all`, so history keeps its attribution. |
| `buncha token list` | Your admin API tokens: id, name, prefix, created, expiry, last use. Never a usable secret. |
| `buncha token new NAME [--expires-in-days 30]` | Mints an `lr-admin-…` token for this CLI, scripts and agents. **Printed once, and refused above 30 days.** |
| `buncha token revoke ID` | Revokes a token, including the one you are calling with — so revoke what you minted for a job. |
| `buncha model list [--capabilities …] [--protocol …]` | The models this credential can route to, with context window and measured speed. |

Both `new` verbs are the only commands that print a secret, and both say so. A lost credential is
revoked and replaced, never recovered: tokens and keys are stored as SHA-256.

`token new` refuses a token outliving 30 days before it mints anything. That floor is #431's rule for
agent-facing and script-facing credentials, and it lives in the shared client, so the CLI cannot
argue past it. REST still mints a non-expiring token for a human who asks for one deliberately on
`POST /admin/api/v1/tokens` — that door is somebody's existing script, and this CLI is not it.

## Launch a coding agent at the router

```bash
buncha launch opencode
buncha launch pi --model gpu1/qwen
buncha launch codex --dry-run
buncha launch opencode -- --model buncha-ai/gpu1/qwen
```

`launch` starts one of three harnesses with the router as its provider. Nothing to paste and nothing
to configure first:

| Agent | How it is pointed | What is written |
|---|---|---|
| `opencode` | `OPENCODE_CONFIG` names a config file | `opencode.json`, from the router's OpenCode snippet card |
| `codex` | `CODEX_HOME` names its config directory | `config.toml`, from the router's Codex snippet card |
| `pi` | `PI_CODING_AGENT_DIR` names its agent directory | `models.json`, built from this account's model catalog |

The OpenCode and Codex files are the router's own snippets
(`GET /admin/api/v1/keys/{id}/snippets`, #123), fetched and written as returned. That is why this
command does not carry its own copy of what a harness accepts: the shape lives in `admin/snippets.py`
in one place, and an instance behind a TLS-terminating proxy gets the public address its operator
published (#450) rather than the address the CLI happened to sign in on. Pi has no snippet card, so
its `models.json` is assembled here from the catalog — one provider, every id this account can route,
each with the context window the router reports.

**The key is minted for the run and revoked when the agent exits.** A key's secret is shown once and
cannot be read back (#431), so an existing key id cannot be launched with; `launch` mints a throwaway
`sk-lr-…`, passes it to the child through `BUNCHA_AI_API_KEY`, and revokes it afterwards. The secret
is never written to a file — each config above interpolates the variable instead. #338 is why the
revocation is the default and not a courtesy: a live key nobody remembered is what let one runaway
loop spend an hour of somebody's fleet.

| Flag | Effect |
|---|---|
| `--model <id>` | Which model the config names. Defaults to the first row of your catalog. A profile id, or an id the catalog has not discovered, is accepted and the router decides at request time. |
| `--dry-run` | Print the config and the command. Nothing is written and nothing runs. |
| `--keep-key` | Leave the run's key alive and print its secret once at the end, for a config that must outlive this launch. Revoke it yourself afterwards. |
| `--key <id>` | Read the snippet cards from an existing key. `--dry-run` only: a launch needs a secret, and `--key` never revokes somebody's live credential. |
| `--snippet <card>` | Use a different snippet card (`opencode`, `opencode-v2`, `codex`), for an older harness build. |
| `-- <args>` | Everything after `--` goes to the agent, e.g. `-- --print "review this"`. |

An agent that is not on `PATH` is refused before anything is written, and the key prepared for that
run is revoked — a missing harness costs you nothing.

## What this CLI does not do

* **It does not call `/v1`.** Inference runs on a client key; mixing that credential with a config
  credential would make a routing failure indistinguishable from a config mistake. Use
  `buncha key new` to get a key, then any OpenAI-compatible client.
* **It does not decide permissions.** Every command goes to the router's own routes, so
  owner-or-admin (#141, #206, #243) is what you get: a normal account sees and edits its own rows,
  an administrator's token sees the fleet.
* **It does not touch settings, servers or virtual models.** Those are the panel's and the REST API's
  and the MCP tools' surface; `docs/admin-api.md` and `docs/mcp.md` cover them.

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Done. |
| `1` | The router refused, or it could not be reached. A refusal prints the router's own sentence; an unreachable router prints the address it tried. |
| `2` | The command cannot be run as typed: not signed in, an unknown agent, a token past the 30-day floor, a harness not installed. |
| `130` | Interrupted. |

A refusal prints the router's rule sentence rather than a status code, because the actionable part of
a refusal is the rule it named (#431's ruling).
