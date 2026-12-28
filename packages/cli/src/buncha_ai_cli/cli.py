"""The `buncha` command line: sign in to a router and manage it from a terminal (#977).

Everything here speaks the **admin/user REST API** through the client the MCP server already uses
(`buncha_ai_mcp.client.RouterClient`), never the `/v1` proxy: #977's ruling 4 says one API client for
both front ends, so a permission rule is enforced once, by the router, and neither front end has its
own idea of who may do what.

    buncha login                     paste a token you minted on your Tokens page
    buncha status                    who the saved credential is
    buncha key  list | new | revoke  the sk-lr-… keys inference clients run on
    buncha token  list | new | revoke  the lr-admin-… tokens this CLI and agents use
    buncha model  list               what this account can route to
    buncha launch opencode|pi|codex  start a harness pointed at this router

Two things this CLI deliberately does not do:

* **It does not talk to `/v1`.** Inference is a client key's job, and a CLI that mixed the two
  credentials would make it impossible to tell a config mistake from a routing failure.
* **It does not read a secret back.** Both credentials are shown once (#431), so `list` prints
  prefixes and metadata only, and a lost credential is revoked and replaced. `key new` and
  `token new` are the only commands that print a secret, and each says so.

`main(argv)` is the console-script target, and `dispatch` is the same function without the process
around it, so the tests drive the CLI in-process the way `tests/test_cli_docs.py` and
`tests/test_cli_commands.py` do.
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
from collections.abc import Sequence
from typing import IO, Any

import httpx

from buncha_ai_mcp.client import RouterAPIError

from . import __version__, launch
from .store import (
    ADMIN_TOKEN_ENV,
    BASE_URL_ENV,
    Credential,
    NotSignedIn,
    clear_file,
    client_for,
    config_path,
    read_file,
    resolve,
    write_file,
)

DEFAULT_BASE_URL = "http://localhost:8000"
PRIORITIES = ("low", "medium", "high")
# Exit codes: 1 is "the router refused", 2 is "this command cannot be run as typed" — the same split
# argparse itself makes, so a script can tell a bad argument or a bad credential from a refusal.
EXIT_ROUTER_REFUSED = 1
EXIT_USAGE = 2


class CliUsage(Exception):
    """A command was typed in a way that cannot work. Reported as usage, not as a router refusal."""


# --------------------------------------------------------------------------- output helpers
def _value(raw: Any) -> str:
    """One cell: a missing value reads as `-`, a timestamp loses its fractional seconds.

    `last_used_at` is derived from the request log and is null for a key that has never
    authenticated anything; printing `None` would look like a bug rather than the fact it is.
    """
    if raw is None or raw == "":
        return "-"
    text = str(raw)
    if "T" in text and "." in text:
        text = text.split(".", 1)[0].rstrip("Z")
    return text


def _table(rows: list[dict[str, Any]], columns: Sequence[tuple[str, str]], out: IO[str]) -> None:
    """Aligned columns, no borders — copy-pasteable into a shell, which is what a terminal reader does."""
    if not rows:
        return
    cells = [[_value(row.get(key)) for key, _ in columns] for row in rows]
    widths = [max(len(header), *(len(cell[i]) for cell in cells))
              for i, (header, _) in enumerate(columns)]
    out.write("  ".join(header.ljust(widths[i]) for i, (header, _) in enumerate(columns)).rstrip() + "\n")
    for cell in cells:
        out.write("  ".join(cell[i].ljust(widths[i]) for i in range(len(columns))).rstrip() + "\n")


# --------------------------------------------------------------------------- verbs
async def _login(args: argparse.Namespace, out: IO[str]) -> int:
    """Save a credential after the router has accepted it — never before (#977's flow A).

    Saving an untested token would leave the user holding a config file that refuses every later
    command with a 401 whose cause is invisible. The check is `GET /admin/api/v1/me`, the cheapest
    authenticated route, and the account it names is echoed so a person with several accounts sees
    which one they just bound this CLI to.
    """
    base = args.base_url or _env(BASE_URL_ENV) or ""
    if not base:
        saved = read_file()
        base = saved.base_url if saved else DEFAULT_BASE_URL
        # Asked in a thread: these prompts block on a person, and doing that on the event loop would
        # hold the loop (and `asyncio.run`'s shutdown) open for as long as they take.
        base = (await asyncio.to_thread(input, f"Router URL [{base}]: ")).strip() or base
    token = args.token or _env(ADMIN_TOKEN_ENV) or ""
    if not token:
        if not sys.stdin.isatty():
            raise CliUsage(
                f"no token to save and no terminal to ask for one in. Pass --token, or set "
                f"{ADMIN_TOKEN_ENV} (mint one on the Tokens page, or with 'buncha token new')."
            )
        token = (await asyncio.to_thread(getpass.getpass,
                                         "Admin API token (shown once when minted): ")).strip()
    if not token:
        raise CliUsage("empty token. Mint one on the Tokens page of the router, or with "
                       "'buncha token new NAME --expires-in-days 30'.")

    credential = Credential(base_url=base.rstrip("/"), token=token, origin="")
    client = client_for(credential)
    try:
        me = await client.whoami()
    finally:
        await client.aclose()

    path = write_file(credential.base_url, credential.token)
    role = "administrator" if me.get("is_admin") else "ordinary account"
    out.write(f"signed in as {me.get('username')} ({role}) at {credential.base_url}\n")
    out.write(f"saved to {path} (mode 0600)\n")
    return 0


async def _logout(args: argparse.Namespace, out: IO[str]) -> int:
    """Delete the saved credential. An environment credential is reported, not erased."""
    if _env(ADMIN_TOKEN_ENV):
        out.write(f"{ADMIN_TOKEN_ENV} is set in this shell, so it is what every command signs with "
                  f"regardless of the file. Unset it here; 'buncha logout' only removes "
                  f"{config_path()}.\n")
    if clear_file():
        out.write(f"removed {config_path()}.\n")
        return 0
    out.write(f"nothing saved at {config_path()}; you were not signed in.\n")
    return 0


async def _status(args: argparse.Namespace, out: IO[str]) -> int:
    """Who the credential is, and where it came from."""
    credential = resolve()
    client = client_for(credential)
    try:
        me = await client.whoami()
    finally:
        await client.aclose()
    out.write(f"router:    {credential.base_url}\n")
    out.write(f"account:   {me.get('username')} (id {me.get('id')})\n")
    out.write(f"email:     {_value(me.get('email'))}\n")
    out.write(f"role:      {'administrator' if me.get('is_admin') else 'ordinary account'}\n")
    out.write(f"source:    {credential.origin}\n")
    return 0


async def _key_list(args: argparse.Namespace, out: IO[str]) -> int:
    client = client_for(resolve())
    try:
        rows = await client.list_client_keys(deleted=args.deleted)
    finally:
        await client.aclose()
    _table(rows, (("id", "ID"), ("name", "Name"), ("key_prefix", "Prefix"),
                  ("priority", "Priority"), ("privacy_mode", "Privacy"),
                  ("last_used_at", "Last used"), ("revoked_at", "Revoked")), out)
    if not rows:
        out.write("no client keys. Mint one: buncha key new NAME\n")
    return 0


async def _key_new(args: argparse.Namespace, out: IO[str]) -> int:
    client = client_for(resolve())
    try:
        row = await client.create_client_key(name=args.name, priority=args.priority,
                                             privacy_mode=args.privacy)
    finally:
        await client.aclose()
    out.write(f"{row.get('key')}\n")
    out.write(f"id {row.get('id')} · priority {row.get('priority')} · privacy "
              f"{_value(row.get('privacy_mode'))}\n")
    out.write("This secret is shown once and cannot be recovered. Lost it, revoke this id and mint "
              "another.\n")
    return 0


async def _key_revoke(args: argparse.Namespace, out: IO[str]) -> int:
    client = client_for(resolve())
    try:
        await client.revoke_client_key(args.id)
    finally:
        await client.aclose()
    out.write(f"key {args.id} revoked. Its request history keeps its attribution, so it still "
              "appears in 'buncha key list --deleted all'.\n")
    return 0


async def _token_list(args: argparse.Namespace, out: IO[str]) -> int:
    client = client_for(resolve())
    try:
        rows = await client.list_admin_tokens()
    finally:
        await client.aclose()
    _table(rows, (("id", "ID"), ("name", "Name"), ("token_prefix", "Prefix"),
                  ("created_at", "Created"), ("expires_at", "Expires"),
                  ("last_used_at", "Last used")), out)
    if not rows:
        out.write("no admin API tokens on this account. Mint one: buncha token new NAME\n")
    return 0


async def _token_new(args: argparse.Namespace, out: IO[str]) -> int:
    """Mint an API token for **this** account, time-boxed by the client's own 30-day floor (#431).

    The REST route lets a human mint a token that never expires; this command does not, because the
    credential it produces is the one an agent harness or a forgotten script will hold. Asking for
    longer is refused by the shared client, and the refusal is the router-shaped sentence saying why.
    """
    client = client_for(resolve())
    try:
        row = await client.create_admin_token(name=args.name, expires_in_days=args.expires_in_days)
    finally:
        await client.aclose()
    expiry = _value(row.get("expires_at"))
    out.write(f"{row.get('token')}\n")
    out.write(f"id {row.get('id')} · expires {expiry}\n")
    out.write("Shown once. Put it in your shell, your harness, or 'buncha login --token', then "
              "delete it here when you are done.\n")
    return 0


async def _token_revoke(args: argparse.Namespace, out: IO[str]) -> int:
    client = client_for(resolve())
    try:
        await client.revoke_admin_token(args.id)
    finally:
        await client.aclose()
    out.write(f"token {args.id} revoked.\n")
    return 0


async def _model_list(args: argparse.Namespace, out: IO[str]) -> int:
    client = client_for(resolve())
    try:
        rows = await client.list_models(capabilities=args.capabilities or None,
                                        protocol=args.protocol or None)
    finally:
        await client.aclose()
    _table(rows, (("public_id", "Model"), ("server", "Server"), ("status", "Status"),
                  ("context_length", "Context"), ("decode_tps", "tok/s")), out)
    if not rows:
        out.write("nothing this credential can route to. Register a server, or narrow less: "
                  "buncha model list\n")
    return 0


async def _launch(args: argparse.Namespace, out: IO[str]) -> int:
    client = client_for(resolve())
    try:
        prepared = await launch.prepare(args.agent, model=args.model, keep_key=args.keep_key,
                                        dry_run=args.dry_run, snippet=args.snippet,
                                        key_id=args.key, extra=list(args.rest), client=client)
        try:
            return launch.execute(prepared, out=out)
        finally:
            await launch.release(prepared, client, keep_key=args.keep_key, out=out)
    finally:
        await client.aclose()


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


# --------------------------------------------------------------------------- argument tree
def build_parser() -> argparse.ArgumentParser:
    """The command tree. Kept as a function so the tests can parse arguments without a process."""
    parser = argparse.ArgumentParser(
        prog="buncha",
        description="Manage a buncha.ai router from a terminal: sign in, manage its keys and API "
                    "tokens, list its models, and launch a coding agent pointed at it (#977).",
    )
    parser.add_argument("--version", action="version", version=f"buncha {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    login = sub.add_parser("login", help="save a router URL and an admin API token")
    login.add_argument("--base-url", help="the router to sign in to, e.g. https://router.example")
    login.add_argument("--token", help="an lr-admin-… token, minted on your Tokens page")
    login.set_defaults(handler=_login)

    logout = sub.add_parser("logout", help="delete the saved credential")
    logout.set_defaults(handler=_logout)

    status = sub.add_parser("status", help="show the account the saved credential belongs to")
    status.set_defaults(handler=_status)

    key = sub.add_parser("key", help="client keys (sk-lr-…) that authenticate /v1 inference")
    key_sub = key.add_subparsers(dest="verb", required=True)
    key_list = key_sub.add_parser("list", help="list your client keys")
    key_list.add_argument("--deleted", choices=("active", "deleted", "all"), default="active",
                          help="include revoked keys (the REST route defaults to all; this "
                               "defaults to active so a normal look is a list of live credentials)")
    key_list.set_defaults(handler=_key_list)
    key_new = key_sub.add_parser("new", help="mint a client key — its secret is shown once")
    key_new.add_argument("name")
    key_new.add_argument("--priority", choices=PRIORITIES, default="medium")
    key_new.add_argument("--privacy", action="store_true",
                         help="exclude this key's requests from prompt content in analytics")
    key_new.set_defaults(handler=_key_new)
    key_revoke = key_sub.add_parser("revoke", help="stop a client key authenticating")
    key_revoke.add_argument("id", type=int)
    key_revoke.set_defaults(handler=_key_revoke)

    token = sub.add_parser("token", help="admin API tokens (lr-admin-…) for this CLI, scripts, agents")
    token_sub = token.add_subparsers(dest="verb", required=True)
    token_list = token_sub.add_parser("list", help="list your API tokens")
    token_list.set_defaults(handler=_token_list)
    token_new = token_sub.add_parser("new", help="mint an API token — shown once, at most 30 days")
    token_new.add_argument("name")
    token_new.add_argument("--expires-in-days", type=int, default=30,
                           help="how long the token lives; the client refuses more than 30 (#431)")
    token_new.set_defaults(handler=_token_new)
    token_revoke = token_sub.add_parser("revoke", help="revoke an API token")
    token_revoke.add_argument("id", type=int)
    token_revoke.set_defaults(handler=_token_revoke)

    model = sub.add_parser("model", help="the models this credential can route to")
    model_sub = model.add_subparsers(dest="verb", required=True)
    model_list = model_sub.add_parser("list", help="list the model catalog")
    model_list.add_argument("--capabilities", help="comma-separated flags, e.g. embeddings,vision")
    model_list.add_argument("--protocol", help="narrow to one wire, e.g. openai or anthropic")
    model_list.set_defaults(handler=_model_list)

    agent = sub.add_parser("launch", help="start OpenCode, Pi, or Codex pointed at this router")
    agent.add_argument("agent", choices=launch.AGENTS)
    agent.add_argument("--model", help="model id to bake into the config (default: the first "
                                      "catalog row; a profile id is accepted too)")
    agent.add_argument("--snippet", choices=("opencode", "opencode-v2", "codex"),
                       help="which snippet card to use for the config, for an older harness build")
    agent.add_argument("--key", type=int,
                       help="read the snippets from an existing key id. --dry-run only: a launch "
                            "needs a secret, and a key's secret is shown once (#431)")
    agent.add_argument("--keep-key", action="store_true",
                       help="leave the run's key live and print its secret once, for a config that "
                            "outlives this launch")
    agent.add_argument("--dry-run", action="store_true",
                       help="print the config and the command instead of running it")
    agent.add_argument("rest", nargs=argparse.REMAINDER,
                       help="arguments after '--' are passed to the agent")
    agent.set_defaults(handler=_launch)

    return parser


def dispatch(argv: Sequence[str], *, out: IO[str] | None = None,
             err: IO[str] | None = None) -> int:
    """Run one command against a real router. Returns the process exit code."""
    stream = out or sys.stdout
    errors = err or sys.stderr
    args = build_parser().parse_args(list(argv))
    try:
        # `args.handler` is an attribute on a Namespace, so its return type is unknown to mypy;
        # every handler is declared `-> int`, and pinning it here is what keeps the CLI's own exit
        # codes checkable.
        code: int = asyncio.run(args.handler(args, stream))
        return code
    except CliUsage as problem:
        errors.write(f"buncha: {problem}\n")
        return EXIT_USAGE
    except launch.LaunchRefused as problem:
        # Nothing was launched and nothing was left behind: `prepare` revokes the key it minted
        # before raising, so this is a refusal to start rather than a router refusal.
        errors.write(f"buncha: {problem}\n")
        return EXIT_USAGE
    except ValueError as problem:
        # The shared client raises this for its own floors — `token new --expires-in-days 90` is
        # refused before anything is minted (#431). The message is the client's rule sentence, which
        # is the whole answer, so it is printed as-is rather than wrapped in a traceback.
        errors.write(f"buncha: {problem}\n")
        return EXIT_USAGE
    except NotSignedIn as problem:
        errors.write(f"buncha: {problem}\n")
        return EXIT_USAGE
    except RouterAPIError as problem:
        errors.write(f"buncha: {problem}\n")
        return EXIT_ROUTER_REFUSED
    except KeyboardInterrupt:  # pragma: no cover - the child's own Ctrl-C is the common case
        errors.write("buncha: interrupted.\n")
        return 130
    except (OSError, httpx.HTTPError) as problem:
        # A router that is down, a refused connection, a DNS failure. `httpx.ConnectError` descends
        # from `httpx.HTTPError`, not from `OSError`, so catching only `OSError` let it reach the
        # terminal as a traceback. The address is taken from the request the error carries, because
        # httpx's own sentence ("All connection attempts failed") does not name it.
        request = getattr(problem, "request", None)
        detail = f"{request.url}: {problem}" if request is not None else str(problem)
        errors.write(f"buncha: {detail}\n")
        return EXIT_ROUTER_REFUSED


def main(argv: Sequence[str] | None = None) -> int:
    """Console-script entry point: `buncha`."""
    return dispatch(sys.argv[1:] if argv is None else argv)
