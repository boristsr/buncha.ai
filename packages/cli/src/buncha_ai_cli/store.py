"""Where `buncha` keeps its credential, and how it builds an API client from it (#977).

Two sources, in this order: `BUNCHA_AI_ADMIN_TOKEN` / `BUNCHA_AI_BASE_URL` in the environment, then
the file `buncha login` wrote. The environment is checked first because it is what a script or a CI
step already has, and because #977's ruling 4 shares the MCP client's variable names on purpose:
one exported pair configures both the CLI and `buncha-ai-mcp`, and an operator who has set it for
the MCP server does not sign in again.

The file is the interactive path (login flow A, #977 comment 29791): a token the user minted
themselves on their Tokens page, pasted once into the terminal. It is written mode 0600 inside a
0700 directory because it is a credential that can configure the fleet, and it is the only thing
stored — no username, no key material, nothing a reader can mistake for data about the router.
`buncha logout` deletes it.

A lost file is recoverable by signing in again, and a lost *token* is not: minting is shown once
(#431), so `login` takes a fresh token rather than reading one back.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

import httpx

from buncha_ai_mcp.client import DEFAULT_BASE_URL, RouterClient

CONFIG_ENV = "BUNCHA_CONFIG_FILE"
BASE_URL_ENV = "BUNCHA_AI_BASE_URL"
ADMIN_TOKEN_ENV = "BUNCHA_AI_ADMIN_TOKEN"
# The CLI's own requests are short admin calls; the same 30 s the MCP client uses, so a router that
# is not answering fails in half a minute rather than hanging a terminal.
REQUEST_TIMEOUT_S = 30.0


class NotSignedIn(RuntimeError):
    """No credential to act with — the message is the instruction, because it is the first thing
    a new user of this CLI hits and the fix is one command."""


@dataclass(frozen=True)
class Credential:
    base_url: str
    token: str
    origin: str


def config_path() -> Path:
    """`$XDG_CONFIG_HOME/buncha/config.json`, or `BUNCHA_CONFIG_FILE` when that names a file.

    The override exists for tests and for a person keeping the credential somewhere other than
    their home (a mounted secrets directory, a per-project file); it is read verbatim, so a
    relative value is relative to the caller's working directory like every other path here.
    """
    override = os.environ.get(CONFIG_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    root = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(root) if root else Path.home() / ".config"
    return base / "buncha" / "config.json"


def read_file() -> Credential | None:
    """The saved credential, or None when there is none or the file cannot be read as one.

    A file that is not valid JSON, or that names no token, is treated as absent rather than raised:
    a half-written config should send the user back to `buncha login`, not stop `buncha key list`
    with a traceback about their own dotfile.
    """
    path = config_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    token = str(raw.get("token") or "").strip()
    if not token:
        return None
    base = str(raw.get("base_url") or "").strip() or DEFAULT_BASE_URL
    return Credential(base_url=base.rstrip("/"), token=token, origin=str(path))


def write_file(base_url: str, token: str) -> Path:
    """Save the credential and make the file readable only by its owner.

    The directory is created 0700 before the file is written. The mode is asked for at `os.open`
    so a new file is never world-readable between create and chmod, and it is re-applied with
    `os.fchmod` because that argument only takes effect on creation: a config that already existed
    at 0644 is tightened by this write rather than merely reported as 0600.
    """
    path = config_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = json.dumps({"base_url": base_url.rstrip("/"), "token": token})
    # `os.open` rather than the builtin, because only it takes the mode at creation time: a
    # credential that is world-readable for the microseconds between create and chmod is the window
    # this function exists to close, and the builtin cannot be asked to avoid it.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        # `os.open`'s mode argument applies only when the file is *created*, so re-writing a config
        # that already existed at 0644 would leave it world-readable while `login` says 0600. The
        # fchmod runs on the open descriptor, before the token bytes are written.
        os.fchmod(fd, 0o600)
        handle.write(payload)
    return path


def clear_file() -> bool:
    """Delete the saved credential; True when there was one to delete."""
    path = config_path()
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def resolve() -> Credential:
    """The credential to act with: the environment's if it has one, else the saved file's."""
    token = os.environ.get(ADMIN_TOKEN_ENV, "").strip()
    if token:
        base = os.environ.get(BASE_URL_ENV, "").strip() or DEFAULT_BASE_URL
        return Credential(base_url=base.rstrip("/"), token=token, origin="environment")
    saved = read_file()
    if saved is not None:
        base = os.environ.get(BASE_URL_ENV, "").strip() or saved.base_url
        return Credential(base_url=base.rstrip("/"), token=saved.token, origin=saved.origin)
    raise NotSignedIn(
        f"no credential. Run 'buncha login' and paste a token you minted on the Tokens page "
        f"({config_path()} holds it afterwards), or set {ADMIN_TOKEN_ENV} "
        f"and {BASE_URL_ENV} for a script."
    )


def client_for(credential: Credential) -> RouterClient:
    """The shared admin-REST client (#977's ruling 4), pointed at this credential's router."""
    return RouterClient(
        httpx.AsyncClient(
            base_url=credential.base_url,
            headers={"Authorization": f"Bearer {credential.token}"},
            timeout=REQUEST_TIMEOUT_S,
        )
    )
