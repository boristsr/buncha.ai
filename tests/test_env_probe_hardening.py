"""#195: no HTTP path ever serves `.env` or another config file — a scraper-probe regression suite.

The router reads a `.env` from its working directory (`config.py`, pydantic-settings `env_file`), and
the maintainer has watched scrapers hunt for exactly that file on another self-hosted site. Today the
app has one static surface (`/static`, confined to `STATIC_DIR` in `main.py`) and no route that opens
the working tree, so the answer is already "never". That is a property of the current routing table
rather than a guarantee, which is why it belongs in tests: adding a second mount, a debug file viewer,
or a `StaticFiles(directory=".")` would re-expose bootstrap credentials and the SQLite file.

Four things are pinned:

- a scraper's path battery — `.env` and its variants, `.git/`, credential homes, config files, the
  database file — answers 404 with the generic envelope and no path or value reflection;
- `/static` cannot be walked out of its root, in the percent-encoded forms a scraper actually puts on
  the wire (a literal `../` is collapsed by the HTTP client before it is sent), while a real asset
  inside the root still serves — so the guard, not a broken mount, is what is under test;
- the surfaces that *are* public (`/openapi.json`, `/docs`, `/redoc`) and every rejected-credential or
  validation envelope carry no config value: an error names a parameter, never its secret;
- the repo hygiene behind the claim — `.env` is gitignored and only `.env.example` ships.

A sentinel `.env` is written into the working directory the app runs in and its value is searched for
in every response body, so a regression that starts serving the file fails on **content**, not on a
status code that happens to have changed.
"""
from __future__ import annotations

import os
from pathlib import Path

from fastapi.testclient import TestClient

from llm_router.config import get_settings
from llm_router.main import app as router_app

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
REPO = Path(__file__).resolve().parents[1]

# Written into the app's working directory below. Anything that ends up in a response body means the
# working tree is being served.
DOTENV_SENTINEL = "SCRAPED-DOTFILE-SECRET-4f9c1e"
DB_SENTINEL = "SCRAPED-DB-CONTENT-7b2d"

# The values a scraper is after: the planted sentinel plus the live secrets the process holds (#247
# keeps two of them, and neither is ever a settings-page or API-visible value).
SECRETS = (
    DOTENV_SENTINEL, DB_SENTINEL,
    get_settings().session_secret, get_settings().engine_secret, ADMIN_PASS,
)

# What a scraper hunting a misconfigured self-hosted app asks for, plus the paths that would matter
# if this app ever started serving its own working tree.
SCRAPER_PATHS = (
    "/.env", "/.env.local", "/.env.production", "/.env.staging", "/.env.dev", "/.env.example",
    "/.env.bak", "/.env~", "/.env.swp", "/.dotenv", "/env", "/~/.env",
    "/.git/config", "/.git/HEAD", "/.git/index", "/.git/",
    "/config.json", "/config.yaml", "/settings.json", "/application.properties",
    "/pyproject.toml", "/requirements.txt", "/poetry.lock", "/uv.lock",
    "/data/llm_router.db", "/llm_router.db", "/backup.sql", "/dump.sql",
    "/app.log", "/router.log", "/node_modules", "/.aws/credentials", "/.ssh/id_rsa", "/.ssh/",
    "/wp-config.php", "/.DS_Store", "/.well-known/security.txt",
    "/v1/.env", "/admin/.env", "/admin/api/.env",
)

# Percent-encoded traversals: httpx (like curl and browsers) removes a literal `../` from the path
# before sending, so the encoded forms are the ones that actually reach the server. `/static/%2e%2e/`
# is not an escape — it normalises back to `/`, which the SSR surface answers with its own HTML page.
STATIC_TRAVERSALS = (
    "/static/%2e%2e/.env", "/static/%2e%2e/%2e%2e/.env", "/static/..%2f.env", "/static/..%5c.env",
    "/static/%2e%2e%2f.env", "/static/%2e%2e%5c.env", "/static/%2e%2e/data/llm_router.db",
    "/static/%2e%2e%2fdata/llm_router.db", "/static/....//.env", "/static/.env", "/static/%2e",
    "/static/%2e%2e/", "/static/style.css/../../.env",
)

PUBLIC_SURFACES = ("/openapi.json", "/docs", "/redoc")


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _plant_working_tree(tmp_path: Path) -> None:
    """Put the files a scraper wants in the directory the app runs from.

    Nothing resolves the working directory at request time, so this is a trip-wire rather than a
    reachable target: if a future mount exposes the working tree, these values appear in a response.
    """
    (tmp_path / ".env").write_text(
        f"LLM_ROUTER_SECRET_KEY={DOTENV_SENTINEL}\n"
        f"LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD={DOTENV_SENTINEL}\n",
        encoding="utf-8",
    )
    (tmp_path / "config.json").write_text(f'{{"secret": "{DOTENV_SENTINEL}"}}', encoding="utf-8")
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    (data / "llm_router.db").write_text(DB_SENTINEL, encoding="utf-8")


def _assert_no_secret(body: str, *, where: str) -> None:
    for secret in SECRETS:
        assert secret not in body, f"{where} leaked a config value"


def test_scraper_probe_paths_never_serve_a_config_file(tmp_path, monkeypatch):
    """Every dotfile / config / database path a scraper asks for stays unreachable."""
    _plant_working_tree(tmp_path)
    monkeypatch.chdir(tmp_path)  # the directory a real deployment reads its `.env` from
    with TestClient(router_app) as client:
        for path in SCRAPER_PATHS:
            r = client.get(path)
            assert r.status_code == 404, f"{path} -> {r.status_code}: {r.text[:120]}"
            _assert_no_secret(r.text, where=path)
            # A generic answer only: no filename, no working-directory path, no engine address.
            assert str(tmp_path) not in r.text, f"{path} echoed the working directory"
        # HEAD and an unauthenticated POST must behave the same way (scrapers use both).
        assert client.head("/.env").status_code == 404
        assert client.post("/.env", json={"x": 1}).status_code == 404
        # The app's own API surface still answers: the battery is not 404-ing everything.
        assert client.get("/healthz").status_code == 200
        assert client.get("/static/style.css").status_code == 200


def test_static_mount_cannot_be_walked_out_of_its_root(tmp_path, monkeypatch):
    """`/static` serves its own directory and nothing above it (#195 item 2)."""
    _plant_working_tree(tmp_path)
    monkeypatch.chdir(tmp_path)
    with TestClient(router_app) as client:
        served = client.get("/static/style.css")
        assert served.status_code == 200 and "text/css" in served.headers["content-type"]
        for path in STATIC_TRAVERSALS:
            r = client.get(path)
            _assert_no_secret(r.text, where=path)
            if r.status_code == 200:
                # `%2e%2e/` collapses back onto a real route; the only file a 200 may carry is the
                # one the mount legitimately serves, never something from outside its root.
                assert path.endswith("style.css") or r.headers["content-type"].startswith("text/html"), (
                    f"{path} served {r.headers.get('content-type')} from outside /static"
                )
        # Files outside the root are not merely absent from the listing — no response carries them.
        assert client.get("/static/../.env").status_code != 200 or DOTENV_SENTINEL not in (
            client.get("/static/../.env").text
        )


def test_public_docs_and_rejected_credentials_carry_no_config_value(tmp_path, monkeypatch):
    """The documented public surfaces, and every refusal, name parameters — never values."""
    _plant_working_tree(tmp_path)
    monkeypatch.chdir(tmp_path)
    settings_secret = get_settings().session_secret
    with TestClient(router_app) as client:
        for path in PUBLIC_SURFACES:
            r = client.get(path)
            assert r.status_code == 200, f"{path} -> {r.status_code}"
            _assert_no_secret(r.text, where=path)
            assert settings_secret not in r.text

        # Unauthenticated / wrong-credential refusals on the admin API.
        assert client.get("/admin/api/v1/settings").status_code == 401
        _assert_no_secret(client.get("/admin/api/v1/settings").text, where="settings unauthenticated")
        bad = client.get("/admin/api/v1/me", headers={"Authorization": f"Bearer {DOTENV_SENTINEL}"})
        assert bad.status_code == 401
        _assert_no_secret(bad.text, where="admin bearer rejected")

        # A rejected client key on the proxy door must not echo the key or a config value.
        proxy = client.post("/v1/chat/completions",
                            headers={"Authorization": f"Bearer sk-lr-{DOTENV_SENTINEL}"},
                            json={"model": "x", "messages": [{"role": "user", "content": "hi"}]})
        assert proxy.status_code in (401, 403)
        _assert_no_secret(proxy.text, where="client key rejected")

        # Validation errors: the parameter is named, its current value is not disclosed.
        with TestClient(router_app) as admin:
            _login(admin)
            # Neither secret is runtime-editable (#247 keeps them env-only, like the Gotify token),
            # and the retired name is refused too rather than quietly accepted.
            for refused in ("session_secret", "engine_secret", "secret_key"):
                unknown = admin.put("/admin/api/v1/settings", json={refused: DOTENV_SENTINEL})
                assert unknown.status_code == 422, refused
                assert refused in unknown.text  # names what was rejected
                assert DOTENV_SENTINEL not in unknown.text  # never echoes the submitted value
                assert settings_secret not in unknown.text  # nor the live one

            bad_value = admin.put("/admin/api/v1/settings", json={"queue_per_server_factor": "abc"})
            assert bad_value.status_code == 422
            assert "queue_per_server_factor" in bad_value.text
            _assert_no_secret(bad_value.text, where="settings validation error")


def test_dotenv_is_gitignored_and_only_the_example_ships():
    """Repo hygiene behind the promise: the real `.env` is never committed, `.env.example` is."""
    gitignore = (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
    entries = {line.strip() for line in gitignore if line.strip() and not line.startswith("#")}
    assert ".env" in entries
    assert (REPO / ".env.example").exists()
