"""#977: the `buncha` CLI — sign in, manage keys and tokens, launch a harness at the router.

Three layers are locked here, in the order a user meets them:

1. **The credential store.** The environment beats the saved file, the file is written 0600 inside a
   0700 directory, `login` saves only after the router accepted the token, and `logout` deletes it.
2. **The verbs against the real admin REST API**, in-process on the ASGI app with one minted token —
   so what the CLI prints is what the router actually answered, including the shown-once secret and
   the prefix-only list (#431).
3. **`launch`.** The config it writes comes from the router's own snippet cards, the key is minted
   for the run and revoked after it (#338), and the secret is never written into a file: each config
   interpolates `BUNCHA_AI_API_KEY` instead.

The verb tests are async and call the handlers directly, because `dispatch` runs `asyncio.run` and
that cannot nest inside the lifespan context they need. The exit-code tests are sync and drive
`dispatch` along the paths that refuse before any request goes out.
"""
from __future__ import annotations

import os
import stat
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlmodel import select

from buncha_ai.auth.tokens import hash_token
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import AdminApiToken, User
from buncha_ai_cli import cli, launch, store
from buncha_ai_mcp.client import RouterAPIError, RouterClient

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
BASE = "http://testserver"


async def _mint_admin_token(name: str = "cli-test") -> str:
    """A real admin API token in the router's own database, returned as its raw secret."""
    raw = f"lr-admin-cli-{uuid.uuid4().hex}"
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None, "bootstrap admin missing (lifespan did not run)"
        session.add(AdminApiToken(user_id=admin.id, created_by=admin.id, name=name,
                                  token_hash=hash_token(raw)))
        await session.commit()
    return raw


class _Harness:
    """The CLI's view of a running router: its URL, a working token, and the client that reaches it."""

    def __init__(self, token: str, make_client: Any) -> None:
        self.token = token
        self._make_client = make_client

    def client(self) -> RouterClient:
        """A real `RouterClient` over the ASGI app, as `client_for` would have built one."""
        return self._make_client(store.Credential(base_url=BASE, token=self.token, origin="test"))


@asynccontextmanager
async def cli_router(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """The CLI pointed at the in-process app, with its config file inside `tmp_path`.

    `client_for` is the one seam: it is where a credential becomes an HTTP client, and replacing it
    with an ASGI transport is what lets these tests drive the real routes rather than a stand-in that
    could disagree with them about ownership or the shown-once rule.
    """
    async with app.router.lifespan_context(app):
        token = await _mint_admin_token()
        monkeypatch.setenv(store.CONFIG_ENV, str(tmp_path / "config.json"))
        monkeypatch.delenv(store.ADMIN_TOKEN_ENV, raising=False)
        monkeypatch.delenv(store.BASE_URL_ENV, raising=False)
        # Signed in, the way a user who has run `buncha login` is: most verbs resolve the credential
        # from the file, and a test that started unsigned would be testing the wrong path.
        store.write_file(BASE, token)

        def transport_client(credential: store.Credential) -> RouterClient:
            return RouterClient(httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=credential.base_url,
                headers={"Authorization": f"Bearer {credential.token}"},
            ))

        monkeypatch.setattr(cli, "client_for", transport_client)
        yield _Harness(token, transport_client)


def _args(*argv: str) -> Any:
    return cli.build_parser().parse_args(list(argv))


class _Out:
    """A sink for what a verb prints, so assertions read the text instead of a captured stream."""

    def __init__(self) -> None:
        self.text = ""

    def write(self, value: str) -> int:
        self.text += value
        return len(value)


# --------------------------------------------------------------------------- the credential store
def test_the_saved_file_is_owner_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """0600 on the file, 0700 on its directory, set as it is created.

    A token in this file configures the router, so a world-readable copy is a leaked credential. The
    mode is measured rather than trusted: `write_file` could regress to `write_text` then chmod, which
    leaves the file readable between the two calls.
    """
    monkeypatch.setenv(store.CONFIG_ENV, str(tmp_path / "buncha" / "config.json"))
    path = store.write_file("https://router.example", "lr-admin-secret")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert store.read_file() == store.Credential(base_url="https://router.example",
                                                 token="lr-admin-secret", origin=str(path))


def test_re_login_tightens_a_config_someone_left_looser(tmp_path: Path,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    """A file that already exists at 0644 is tightened by the next write, not merely reported.

    `os.open`'s mode argument applies only when the file is created, so without the `fchmod` a
    manually edited or copied config stayed world-readable while `buncha login` said it was 0600.
    """
    path = tmp_path / "buncha" / "config.json"
    monkeypatch.setenv(store.CONFIG_ENV, str(path))
    path.parent.mkdir(parents=True)
    path.write_text('{"base_url": "https://router.example", "token": "lr-admin-old"}',
                    encoding="utf-8")
    os.chmod(path, 0o644)
    assert stat.S_IMODE(path.stat().st_mode) == 0o644

    store.write_file("https://router.example", "lr-admin-new")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_the_environment_credential_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An exported pair configures the CLI without a file, and outranks one that exists (#977 ruling 4).

    This is what lets one `BUNCHA_AI_ADMIN_TOKEN` configure both this CLI and `buncha-ai-mcp`, and
    what makes a scripted run work without an interactive login.
    """
    monkeypatch.setenv(store.CONFIG_ENV, str(tmp_path / "config.json"))
    store.write_file("https://file.example", "lr-admin-file")
    monkeypatch.setenv(store.ADMIN_TOKEN_ENV, "lr-admin-env")
    monkeypatch.setenv(store.BASE_URL_ENV, "https://env.example")
    credential = store.resolve()
    assert credential.token == "lr-admin-env"
    assert credential.base_url == "https://env.example"
    assert credential.origin == "environment"


def test_a_half_written_config_reads_as_absent(tmp_path: Path,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """Broken JSON, or JSON with no token, sends the user back to `login` rather than raising."""
    path = tmp_path / "config.json"
    monkeypatch.setenv(store.CONFIG_ENV, str(path))
    path.write_text("{ not json", encoding="utf-8")
    assert store.read_file() is None
    path.write_text('{"base_url": "https://x.example"}', encoding="utf-8")
    assert store.read_file() is None
    with pytest.raises(store.NotSignedIn) as caught:
        store.resolve()
    assert "buncha login" in str(caught.value)


# --------------------------------------------------------------------------- login, status, logout
async def test_login_saves_only_a_token_the_router_accepted(monkeypatch: pytest.MonkeyPatch,
                                                            tmp_path: Path) -> None:
    """Flow A: paste a token, `GET /admin/api/v1/me` decides, and only then is it saved (#977)."""
    async with cli_router(monkeypatch, tmp_path) as router:
        out = _Out()
        assert await cli._login(_args("login", "--base-url", BASE, "--token", router.token),
                                out) == 0
        assert "signed in as" in out.text
        assert ADMIN_USER in out.text
        saved = store.read_file()
        assert saved is not None and saved.token == router.token


async def test_login_refuses_a_bad_token_and_leaves_the_saved_credential_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A 401 from `/me` must not overwrite what is saved, or one typo destroys a working sign-in."""
    async with cli_router(monkeypatch, tmp_path) as router:
        with pytest.raises(RouterAPIError) as caught:
            await cli._login(_args("login", "--base-url", BASE, "--token", "lr-admin-nope"), _Out())
        assert caught.value.status_code == 401
        saved = store.read_file()
        assert saved is not None and saved.token == router.token


async def test_status_names_the_account_and_where_the_credential_came_from(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async with cli_router(monkeypatch, tmp_path) as router:
        store.write_file(BASE, router.token)
        out = _Out()
        assert await cli._status(_args("status"), out) == 0
        assert ADMIN_USER in out.text
        assert "administrator" in out.text
        assert str(tmp_path / "config.json") in out.text


async def test_logout_deletes_the_file_and_says_so(monkeypatch: pytest.MonkeyPatch,
                                                   tmp_path: Path) -> None:
    async with cli_router(monkeypatch, tmp_path) as router:
        store.write_file(BASE, router.token)
        out = _Out()
        assert await cli._logout(_args("logout"), out) == 0
        assert "removed" in out.text
        assert store.read_file() is None
        again = _Out()
        assert await cli._logout(_args("logout"), again) == 0
        assert "not signed in" in again.text


# --------------------------------------------------------------------------- keys and tokens
async def test_key_new_prints_the_secret_once_and_list_never_does(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#431 in the CLI's own words: minting reveals the secret, listing reveals only its prefix."""
    async with cli_router(monkeypatch, tmp_path):
        out = _Out()
        assert await cli._key_new(_args("key", "new", "ci-runner"), out) == 0
        secret = out.text.splitlines()[0]
        assert secret.startswith("sk-lr-")
        assert "shown once" in out.text

        listed = _Out()
        assert await cli._key_list(_args("key", "list"), listed) == 0
        assert "ci-runner" in listed.text
        assert secret not in listed.text


async def test_key_revoke_leaves_the_row_visible_as_revoked(monkeypatch: pytest.MonkeyPatch,
                                                            tmp_path: Path) -> None:
    """A revocation is not a deletion: the audit view still shows it, and the live view hides it."""
    async with cli_router(monkeypatch, tmp_path) as router:
        client = router.client()
        minted = await client.create_client_key(name="torevoke")
        await client.aclose()
        assert await cli._key_revoke(_args("key", "revoke", str(minted["id"])), _Out()) == 0

        active = _Out()
        await cli._key_list(_args("key", "list"), active)
        assert "torevoke" not in active.text
        everything = _Out()
        await cli._key_list(_args("key", "list", "--deleted", "all"), everything)
        assert "torevoke" in everything.text


def test_token_new_refuses_a_credential_outliving_the_floor(monkeypatch: pytest.MonkeyPatch,
                                                            tmp_path: Path) -> None:
    """`--expires-in-days 90` mints nothing and exits 2: #431's floor lives in the shared client.

    Driven through `dispatch` rather than the verb, because the refusal is raised before any request
    goes out — the exit code a script sees is the thing worth pinning here.
    """
    monkeypatch.setenv(store.ADMIN_TOKEN_ENV, "lr-admin-any")
    monkeypatch.setenv(store.CONFIG_ENV, str(tmp_path / "unused.json"))
    errors = _Out()
    assert cli.dispatch(["token", "new", "longlived", "--expires-in-days", "90"],
                        out=_Out(), err=errors) == cli.EXIT_USAGE
    assert "30 days" in errors.text


# --------------------------------------------------------------------------- launch
async def _dry_run(router: _Harness, agent: str) -> tuple[launch.Prepared, _Out]:
    """Prepare, rehearse, and release, the way `buncha launch --dry-run` does.

    The release is part of every rehearsal here, not just the ones that assert on it: `prepare` mints
    a key to read the snippets with, and a test that left it live would be asserting against a fleet
    of half-finished launches from earlier tests.
    """
    client = router.client()
    try:
        prepared = await launch.prepare(agent, model="gpu1/llama", keep_key=False, dry_run=True,
                                        snippet=None, key_id=None, extra=[], client=client)
        out = _Out()
        launch.execute(prepared, out=out)
        await launch.release(prepared, client, keep_key=False, out=out)
        return prepared, out
    finally:
        await client.aclose()


async def test_launch_pi_writes_the_catalog_and_interpolates_the_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Pi's file carries no credential, and the run names this provider explicitly.

    `$BUNCHA_AI_API_KEY` is Pi's documented environment interpolation; `--provider` is passed so a
    public id that contains a slash (`<server>/<model>`) is not read by Pi as `provider/id`.
    """
    async with cli_router(monkeypatch, tmp_path) as router:
        prepared, out = await _dry_run(router, "pi")
        assert "would run: pi --provider buncha-ai --model gpu1/llama" in out.text
        assert '"apiKey": "$BUNCHA_AI_API_KEY"' in out.text
        assert '"authHeader": true' in out.text
        assert "sk-lr-" not in out.text
        assert prepared.dry_run


async def test_launch_opencode_uses_the_routers_own_snippet(monkeypatch: pytest.MonkeyPatch,
                                                            tmp_path: Path) -> None:
    """The config is the router's card, so the provider label a harness accepts is decided once."""
    async with cli_router(monkeypatch, tmp_path) as router:
        prepared, _ = await _dry_run(router, "opencode")
        assert prepared.plan.config_name == "opencode.json"
        assert "@ai-sdk/openai-compatible" in prepared.plan.config_text
        assert prepared.plan.argv_tail[0] == "--model"
        assert prepared.plan.argv_tail[1].startswith("buncha-ai/gpu1/llama")


async def test_launch_codex_drops_the_export_line_it_cannot_keep(monkeypatch: pytest.MonkeyPatch,
                                                                 tmp_path: Path) -> None:
    """The Codex card starts with a shell `export`; inside a `config.toml` that line is a parse error."""
    async with cli_router(monkeypatch, tmp_path) as router:
        prepared, _ = await _dry_run(router, "codex")
        assert prepared.plan.config_name == "config.toml"
        assert not prepared.plan.config_text.lstrip().startswith("export ")
        assert "[model_providers." in prepared.plan.config_text


async def test_launch_revokes_the_key_it_minted(monkeypatch: pytest.MonkeyPatch,
                                                tmp_path: Path) -> None:
    """#338's discipline, enforced by the command itself: the run's key is dead when the child is.

    The harness is replaced with `/bin/echo` so a real process runs and exits; the assertion is on
    the ledger rather than on the line the command printed.
    """
    async with cli_router(monkeypatch, tmp_path) as router:
        monkeypatch.setattr(launch.shutil, "which", lambda name: "/bin/echo")
        client = router.client()
        prepared = await launch.prepare("pi", model="gpu1/llama", keep_key=False, dry_run=False,
                                        snippet=None, key_id=None, extra=[], client=client)
        assert launch.execute(prepared, out=_Out()) == 0
        released = _Out()
        await launch.release(prepared, client, keep_key=False, out=released)
        assert f"key {prepared.key_id} revoked" in released.text
        rows = await client.list_client_keys(deleted="all")
        row = next(r for r in rows if r["id"] == prepared.key_id)
        assert row["revoked_at"], "the launch key outlived the launch"
        await client.aclose()


async def test_keep_key_prints_the_secret_once_and_leaves_the_key_live(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The opt-out exists for a config that must outlive the launch, and says so at the end."""
    async with cli_router(monkeypatch, tmp_path) as router:
        client = router.client()
        prepared = await launch.prepare("pi", model="gpu1/llama", keep_key=True, dry_run=True,
                                        snippet=None, key_id=None, extra=[], client=client)
        out = _Out()
        launch.execute(prepared, out=out)
        await launch.release(prepared, client, keep_key=True, out=out)
        assert prepared.key in out.text
        assert "only time its secret is printed" in out.text
        rows = await client.list_client_keys(deleted="active")
        assert prepared.key_id in {r["id"] for r in rows}
        await client.aclose()


async def test_launch_refuses_to_use_somebodys_existing_key(monkeypatch: pytest.MonkeyPatch,
                                                            tmp_path: Path) -> None:
    """`--key` without `--dry-run` cannot work (the secret is gone) and must not revoke that key."""
    async with cli_router(monkeypatch, tmp_path) as router:
        client = router.client()
        minted = await client.create_client_key(name="a-live-key")
        with pytest.raises(launch.LaunchRefused) as caught:
            await launch.prepare("pi", model="gpu1/llama", keep_key=False, dry_run=False,
                                 snippet=None, key_id=int(minted["id"]), extra=[], client=client)
        assert "--dry-run" in str(caught.value)
        rows = await client.list_client_keys(deleted="active")
        assert minted["id"] in {r["id"] for r in rows}, "the borrowed key was cut off"
        await client.aclose()


async def test_launch_refuses_a_harness_that_is_not_installed(monkeypatch: pytest.MonkeyPatch,
                                                              tmp_path: Path) -> None:
    """No binary on PATH: nothing is launched, and the key prepared for the run is revoked."""
    async with cli_router(monkeypatch, tmp_path) as router:
        monkeypatch.setattr(launch.shutil, "which", lambda name: None)
        client = router.client()
        with pytest.raises(launch.LaunchRefused) as caught:
            await launch.prepare("codex", model="gpu1/llama", keep_key=False, dry_run=False,
                                 snippet=None, key_id=None, extra=[], client=client)
        assert "not on PATH" in str(caught.value)
        rows = await client.list_client_keys(deleted="all")
        prepared_rows = [r for r in rows if str(r["name"]).startswith("launch-codex-")]
        assert prepared_rows, "no key was minted, so nothing here proves the cleanup ran"
        assert all(r["revoked_at"] for r in prepared_rows), \
            "the refused launch left its key live: #338's forgotten-credential shape"
        await client.aclose()


def test_an_unsigned_in_command_explains_how_to_sign_in(tmp_path: Path,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    """The first thing a new user hits, so the message is the instruction and the code is usage."""
    monkeypatch.setenv(store.CONFIG_ENV, str(tmp_path / "nothing.json"))
    monkeypatch.delenv(store.ADMIN_TOKEN_ENV, raising=False)
    errors = _Out()
    assert cli.dispatch(["key", "list"], out=_Out(), err=errors) == cli.EXIT_USAGE
    assert "buncha login" in errors.text


def test_a_router_that_cannot_be_reached_is_a_sentence_not_a_traceback(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`httpx.ConnectError` is an `httpx.HTTPError`, not an `OSError` (#977 review).

    Catching only `OSError` let a refused connection print a traceback, while docs/cli.md promises
    exit 1 with the address it tried. Port 9 (discard) refuses on this machine without waiting.
    """
    monkeypatch.setenv(store.ADMIN_TOKEN_ENV, "lr-admin-any")
    monkeypatch.setenv(store.BASE_URL_ENV, "http://127.0.0.1:9")
    monkeypatch.setenv(store.CONFIG_ENV, str(tmp_path / "unused.json"))
    errors = _Out()
    assert cli.dispatch(["status"], out=_Out(), err=errors) == cli.EXIT_ROUTER_REFUSED
    assert errors.text.startswith("buncha: ")
    assert "127.0.0.1:9" in errors.text
    assert "Traceback" not in errors.text


def test_an_unknown_agent_is_argparse_refused(tmp_path: Path,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    """`launch` names its three agents as choices, so a typo fails before anything is minted."""
    monkeypatch.setenv(store.ADMIN_TOKEN_ENV, "lr-admin-any")
    monkeypatch.setenv(store.CONFIG_ENV, str(tmp_path / "unused.json"))
    with pytest.raises(SystemExit) as caught:
        cli.dispatch(["launch", "not-an-agent"], out=_Out(), err=_Out())
    assert caught.value.code == 2
