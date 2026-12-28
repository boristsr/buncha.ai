"""`buncha launch <agent>` — start a coding agent pointed at this router (#977).

Three agents, the three the maintainer named in comment 29790: `opencode`, `pi`, `codex`. Each is
pointed at the router by a mechanism that harness already supports, so nothing needs installing
besides the CLI:

| Agent | How it is pointed | File written | Argument added |
|---|---|---|---|
| OpenCode | `OPENCODE_CONFIG` names a config file | `opencode.json` | `--model <provider>/<id>` |
| Codex CLI | `CODEX_HOME` names its config directory | `config.toml` | none — the model is in the file |
| Pi | `PI_CODING_AGENT_DIR` names its agent directory | `models.json` | `--provider buncha-ai --model <id>` |

The OpenCode and Codex files are **the router's own snippets**
(`GET /admin/api/v1/keys/{id}/snippets`, #123): the CLI asks for them and writes what came back, so
the shape a harness accepts is decided in one place (`admin/snippets.py`) rather than copied here
where it can go stale. Pi has no snippet card, so its `models.json` is built from the model catalog.

**The key is minted for the run and revoked when it ends.** `launch` needs a client key, and a key's
secret is shown once and cannot be read back (#431), so an existing key id cannot be launched with.
The command therefore mints a throwaway `sk-lr-…`, hands it to the child through
`BUNCHA_AI_API_KEY` only — never into a file, since each config above interpolates the variable —
and revokes it when the child exits. #338 is why revoking is the default rather than a courtesy: a
live key somebody forgot about is what let one runaway loop spend an hour of a fleet.
`--keep-key` leaves it alive and prints its secret once, for a config that must outlive the launch.
A child killed with `SIGKILL` skips the revocation, so `buncha key list` shows any launch key left
behind.

`--dry-run` writes nothing and runs nothing: it prints the file contents and the environment, which
is the way to see what this command would do before trusting it.

The work is split in three — `prepare` (the router calls), `execute` (the blocking child), `release`
(the revocation) — rather than one long coroutine, because the child has to own the terminal: an
async child would race the parent for stdin, and `ASYNC221`/`ASYNC230` exist to say that a
coroutine should not block an event loop nobody needs here.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from buncha_ai_mcp.client import RouterClient

AGENTS = ("opencode", "pi", "codex")
# The snippet card each harness wants, by the id the router's own listing uses (#580 renamed the
# provider label, not these ids). OpenCode's v2 card is the default because that is the block the
# current config schema treats as live; `--snippet opencode` asks for the older one.
_SNIPPETS = {"opencode": "opencode-v2", "codex": "codex"}
# Pi's provider id in the `models.json` this command writes. It is a literal because `--provider`
# has to name it, and because Pi shows it in its picker.
PI_PROVIDER = "buncha-ai"
KEY_ENV = "BUNCHA_AI_API_KEY"
# What `--dry-run` prints in place of a real path. A rehearsal creates no directory, so showing a
# plausible one would make the line read as an instruction to go and open a file that is not there.
REHEARSAL_DIR = Path("<temporary directory>")


class LaunchRefused(RuntimeError):
    """The launch cannot be prepared — a harness is not installed, or there is no model to point at."""


@dataclass(frozen=True)
class Plan:
    """What a launch runs, and what it needs in place to run it."""

    binary: str
    config_name: str
    config_text: str
    env_name: str
    argv_tail: tuple[str, ...] = ()

    def resolve(self, workdir: Path) -> tuple[str, dict[str, str]]:
        """The child's extra environment, and where its config file sits.

        OpenCode wants a file path (`OPENCODE_CONFIG`), Codex and Pi want a directory
        (`CODEX_HOME`, `PI_CODING_AGENT_DIR`), so both are derived from the same workdir the config
        was written into rather than guessed at by the caller.
        """
        config_path = workdir / self.config_name
        value = str(config_path) if self.env_name == "OPENCODE_CONFIG" else str(workdir)
        return str(config_path), {self.env_name: value}


@dataclass(frozen=True)
class Prepared:
    """A launch that is ready to run: the plan, the key it travels on, and what to do with it after.

    `minted` is False when `--key` borrowed an existing credential for a rehearsal. Only a key this
    command minted is ever revoked — cutting somebody's live key because a reader wanted to preview
    its config would disconnect their clients.
    """

    plan: Plan
    key_id: int
    key: str
    minted: bool
    dry_run: bool
    extra: tuple[str, ...] = ()


def chosen_model(models: list[dict[str, Any]], requested: str | None) -> str:
    """The model id to bake into the config, or the complaint about having nothing to bake.

    An explicit `--model` is used as typed: a key can address things the catalog does not list — a
    virtual profile id, or a model an engine added since its last probe — and #123's contract for
    snippets is that an unknown id is still written. Without one, the catalog's first row is used so
    `buncha launch` works with no flags on a configured router; the choice is printed rather than
    left implicit.
    """
    if requested:
        return requested
    for row in models:
        public_id = row.get("public_id")
        if public_id:
            return str(public_id)
    raise LaunchRefused(
        "this account has no routable model to launch against. Register a server and wait until it "
        "is routable, or pass --model <id> to name one anyway — a profile id, or an id the catalog "
        "has not discovered yet, is accepted, and the router refuses it at request time if it cannot "
        "route it."
    )


def _snippet(tools: list[dict[str, Any]], snippet_id: str) -> str:
    """One snippet's text by card id."""
    for tool in tools:
        if tool.get("id") == snippet_id:
            return str(tool.get("snippet") or "")
    raise LaunchRefused(
        f"the router returned no '{snippet_id}' snippet card. Its snippet list may predate this CLI; "
        "check GET /admin/api/v1/keys/{id}/snippets."
    )


def _strip_export(text: str) -> str:
    """Drop the `export BUNCHA_AI_API_KEY=…` line a shell-oriented card starts with.

    The Codex card is written to be pasted into a shell, so its first line is the export the reader
    runs before saving the file. Here the key goes into the child's environment directly, and that
    line is not TOML — leaving it would make `config.toml` fail to parse.
    """
    lines = text.splitlines()
    while lines and (not lines[0].strip() or lines[0].lstrip().startswith("export ")):
        lines.pop(0)
    return "\n".join(lines).rstrip() + "\n"


def _provider_of(opencode_config: str) -> str:
    """The provider key the rendered OpenCode config declared, read back from the JSON.

    Read rather than assumed because the label is the router's to decide (#580): it is `buncha-ai`,
    or `buncha-ai-<instance name>`, and OpenCode's `--model provider/id` has to name it exactly or
    the harness offers nothing. Falls back to the bare label when the config will not parse, since
    the file is still written as returned and the reader can see what it says.
    """
    try:
        document = json.loads(opencode_config)
    except ValueError:
        return "buncha-ai"
    for block in ("providers", "provider"):
        keys = document.get(block)
        if isinstance(keys, dict) and keys:
            return str(next(iter(keys)))
    return "buncha-ai"


def pi_models_json(base_url: str, models: list[dict[str, Any]]) -> str:
    """Pi's `models.json` for this router: one provider, every catalog id under it.

    The key is written as `$BUNCHA_AI_API_KEY`, which Pi interpolates from the environment at
    request time — its documented form — so the file on disk carries no credential. `authHeader` is
    set because this is a custom provider with no built-in authentication: without it Pi does not
    present the resolved key as `Authorization: Bearer`, and this router authenticates `/v1` on that
    header alone.
    """
    entries: list[dict[str, Any]] = []
    for row in models:
        public_id = row.get("public_id")
        if not public_id:
            continue
        entry: dict[str, Any] = {"id": str(public_id)}
        context = row.get("context_length")
        if isinstance(context, int) and context > 0:
            entry["contextWindow"] = context
        entries.append(entry)
    document = {
        "$schema": "https://pi.dev/schemas/models.schema.json",
        "providers": {
            PI_PROVIDER: {
                "name": "buncha.ai",
                "baseUrl": f"{base_url}/v1",
                "api": "openai-completions",
                "apiKey": f"${KEY_ENV}",
                "authHeader": True,
                "models": entries,
            }
        },
    }
    return json.dumps(document, indent=2) + "\n"


def build_plan(agent: str, base_url: str, tools: list[dict[str, Any]],
               models: list[dict[str, Any]], model: str, snippet: str | None) -> Plan:
    """The plan for one agent against one base URL.

    `base_url` is the router's own answer from the snippets response, not the URL the CLI signed in
    on: #450 puts a host pin on it and it resolves from `public_url`, so an instance addressed
    through a TLS-terminating proxy points its harness at the address the operator published.
    """
    if agent == "opencode":
        text = _snippet(tools, snippet or _SNIPPETS["opencode"])
        return Plan("opencode", "opencode.json", text, "OPENCODE_CONFIG",
                    ("--model", f"{_provider_of(text)}/{model}"))
    if agent == "codex":
        return Plan("codex", "config.toml", _strip_export(_snippet(tools, snippet or "codex")),
                    "CODEX_HOME")
    return Plan("pi", "models.json", pi_models_json(base_url, models), "PI_CODING_AGENT_DIR",
                # `--provider` names this provider rather than letting Pi fuzzy-match a public id
                # that itself contains a slash (`<server>/<model>`), which a bare `--model` pattern
                # would read as `provider/id`.
                ("--provider", PI_PROVIDER, "--model", model))


async def prepare(agent: str, *, model: str | None, keep_key: bool, dry_run: bool,
                  snippet: str | None, key_id: int | None, extra: list[str],
                  client: RouterClient) -> Prepared:
    """Ask the router for everything the launch needs, and decide what to run.

    `key_id` is for `--dry-run` only: snippets are addressed by key, so a rehearsal can read an
    existing key's cards without minting anything. A real launch cannot use one because its secret is
    gone (#431), and saying so is better than launching a harness that cannot authenticate.

    The harness is looked for here, before any file is written: an agent that is not installed should
    cost the caller nothing, including the key this command would otherwise have minted and then had
    to revoke.
    """
    if key_id is not None and not dry_run:
        raise LaunchRefused(
            f"--key {key_id} can only be used with --dry-run. A launch needs the key's secret, and a "
            "key's secret is shown once and cannot be read back (#431), so 'buncha launch' mints its "
            "own. Omit --key, or use 'buncha key new' and point the harness at the router yourself."
        )

    minted: dict[str, Any] | None = None
    if key_id is None:
        minted = await client.create_client_key(name=f"launch-{agent}-{secrets.token_hex(4)}")
        key_id = int(minted["id"])

    try:
        catalog = await client.list_models()
        snippets = await client.client_key_snippets(key_id, model=model or None,
                                                    include_models=True, include_params=True)
        base_url = str(snippets.get("base_url") or "").rstrip("/")
        plan = build_plan(agent, base_url, snippets.get("tools") or [], catalog,
                          chosen_model(catalog, model), snippet)
    except Exception:
        if minted is not None:
            await client.revoke_client_key(key_id)
        raise

    if not dry_run and shutil.which(plan.binary) is None:
        if minted is not None:
            await client.revoke_client_key(key_id)
        raise LaunchRefused(
            f"'{plan.binary}' is not on PATH, so there is nothing to launch. Install it, or run "
            f"'buncha launch {agent} --dry-run' to see the config this command writes and point "
            "the harness at the router yourself."
        )

    return Prepared(plan=plan, key_id=key_id, key=str((minted or {}).get("key") or ""),
                    minted=minted is not None, dry_run=dry_run, extra=tuple(extra))


def execute(prepared: Prepared, *, out: IO[str]) -> int:
    """Write the config, run the harness, and clean the directory up. Blocks, on purpose.

    The child inherits this process's stdin and stdout: an interactive TUI needs the real terminal,
    and running it through the event loop would leave it competing with the parent for the same
    descriptors. Nothing else is in flight while it runs — the router calls are done and the
    revocation is the caller's to await afterwards.
    """
    if prepared.dry_run:
        config_path, env_extra = prepared.plan.resolve(REHEARSAL_DIR)
        report(dry_run=True, argv=(prepared.plan.binary, *prepared.plan.argv_tail,
                                   *prepared.extra),
               config_path=config_path, config_text=prepared.plan.config_text,
               env_extra=env_extra, out=out)
        return 0

    workdir = Path(tempfile.mkdtemp(prefix=f"buncha-launch-{prepared.plan.binary}-"))
    config_path, env_extra = prepared.plan.resolve(workdir)
    resolved = shutil.which(prepared.plan.binary)
    if resolved is None:  # pragma: no cover - prepare() checked it; a PATH change mid-call is the only way
        raise LaunchRefused(f"'{prepared.plan.binary}' is not on PATH.")
    try:
        with open(config_path, "w", 0o600, encoding="utf-8") as handle:
            handle.write(prepared.plan.config_text)
        argv = [resolved, *prepared.plan.argv_tail, *prepared.extra]
        report(dry_run=False, argv=tuple(argv), config_path=config_path,
               config_text=prepared.plan.config_text, env_extra=env_extra, out=out)
        return subprocess.run(argv, env={**os.environ, KEY_ENV: prepared.key,
                                         **env_extra}).returncode
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


async def release(prepared: Prepared, client: RouterClient, *, keep_key: bool,
                  out: IO[str]) -> None:
    """Revoke the run's key, or say plainly that it is still live and what its secret was."""
    if not prepared.minted:
        return
    if not keep_key:
        await client.revoke_client_key(prepared.key_id)
        out.write(f"key {prepared.key_id} revoked.\n")
        return
    out.write(f"key {prepared.key_id} left live, and this is the only time its secret is printed:\n"
              f"  {prepared.key}\n"
              f"Revoke it when you are done: buncha key revoke {prepared.key_id}\n")


def report(*, dry_run: bool, argv: tuple[str, ...], config_path: str, config_text: str,
           env_extra: dict[str, str], out: IO[str]) -> None:
    """What the launch does, in the order a reader can act on it.

    The config's contents are printed only for `--dry-run`: a real launch writes the file, so the
    path is the useful part and repeating the file buries it. The key's secret never appears here —
    `release` prints it once, and only when `--keep-key` asked for it, because terminal output gets
    recorded.
    """
    out.write(f"{'would run' if dry_run else 'running'}: {' '.join(argv)}\n")
    out.write(f"{KEY_ENV}=<minted for this run, revoked when it exits>\n")
    for name, value in env_extra.items():
        out.write(f"{name}={value}\n")
    if dry_run:
        out.write(f"{config_path} it would write:\n{config_text}")
        return
    out.write(f"{config_path}\n")
