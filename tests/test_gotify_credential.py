"""#325: `notify_gotify_token` is a runtime setting that holds a credential.

#111's rule was that a provider's secret never becomes a Setting row, because a Setting row is read
out through the admin API, the page, and a config export. #325 moves the Gotify pair onto the
settings surface anyway — the complaint was that pointing alerts at a server needed a restart — so
the rule is now enforced per value instead of per surface. Everything this file asserts is that
enforcement, from the write inward:

* the row and the live field hold #247's envelope, never the plaintext;
* every outward read reports a marker, in all three maps, and submitting that marker is a refusal
  that changes nothing else in the document;
* the URL half is validated for the shape #274 found in the log, at the write and again at the send;
* the credential joins #247's rotation census and its drain, and a retired key stops delivery rather
  than delivering unauthenticated;
* a config export drops the key and a config document naming it is turned back whole.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from sqlmodel import select
from structlog.testing import capture_logs

from buncha_ai import models
from buncha_ai.admin.config_io import CONFIG_VERSION
from buncha_ai.config import Settings, get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.engine_key_migration import key_usage, pending_count, reencrypt_stored_keys
from buncha_ai.engine_keys import reset_decrypt_failure_log
from buncha_ai.main import app
from buncha_ai.models import Setting, User
from buncha_ai.notify.providers import GotifyProvider, reset_gotify_skip_log
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import (
    MASK_SENTINEL,
    NOTIFY_URL_MAX_CHARS,
    SECRET_VALUE_MAX_CHARS,
    get_runtime_overrides,
    is_credential,
    read_credential,
    reset_runtime_settings,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
TOKEN = "gotify-app-token-ZQxk7"
KEY = "notify_gotify_token"
URL_KEY = "notify_gotify_url"


# --------------------------------------------------------------------------- scaffolding
@contextlib.contextmanager
def _settings(**values):
    """Temporarily set Settings fields, restoring them after the block."""
    settings = get_settings()
    old = {key: getattr(settings, key) for key in values}
    for key, value in values.items():
        setattr(settings, key, value)
    try:
        yield
    finally:
        for key, value in old.items():
            setattr(settings, key, value)


def _ensure_admin() -> None:
    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                session.add(User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                                 is_admin=True))
                await session.commit()

    asyncio.run(_go())


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    assert client.post(
        "/login", data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    ).status_code == 303


def _csrf(client: TestClient) -> str:
    client.get("/login")
    return client.cookies.get("lr_csrf") or ""


def _flash_error(html: str) -> str:
    marker = 'class="flash flash-error">'
    start = html.index(marker) + len(marker)
    return html[start:html.index("</div>", start)]


def _stored_row(key: str) -> object:
    """What the `Setting` row actually holds — the ground truth a masked read hides."""
    async def _go() -> object:
        factory = get_session_factory()
        async with factory() as session:
            row = await session.get(Setting, key)
            return None if row is None else json.loads(row.value_json)

    return asyncio.run(_go())


def _fake_gotify(status: int = 200) -> tuple[GotifyProvider, dict]:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = request.url
        seen["headers"] = request.headers
        return httpx.Response(status, json={"id": 1})

    return GotifyProvider(transport=httpx.MockTransport(handler)), seen


def _reset_all() -> None:
    asyncio.run(reset_runtime_settings())


def _log_lines(capfd) -> list[dict]:
    """Structured log lines written since the last read (a `capfd` read drains the buffer).

    Read from the captured file descriptor rather than `structlog.testing.capture_logs()`, for the
    reason #247's own test file spells out: `configure_logging()` sets `cache_logger_on_first_use`
    and the app's lifespan re-runs it on every start, so a logger can already be bound to the JSON
    writer before a capture window opens and `capture_logs()` cannot intercept it then. Whether that
    happened is decided by which test file ran first, which is exactly the order dependence #377
    found here — and the JSON lines are what an operator actually greps, so asserting them is the
    honest check either way.
    """
    entries = []
    for line in capfd.readouterr().out.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


# --------------------------------------------------------------------------- the stored shape
def test_a_written_token_is_stored_as_an_envelope_and_never_reads_back():
    """The write encrypts, the row and the live field hold ciphertext, and no surface prints it."""
    _ensure_admin()
    _reset_all()
    with TestClient(app) as c:
        _login(c)
        r = c.put("/admin/api/v1/settings", json={KEY: TOKEN, URL_KEY: "http://gotify.test"})
        assert r.status_code == 200

        row = _stored_row(KEY)
        assert isinstance(row, str) and is_credential(row), "the row must be #247's envelope"
        assert TOKEN not in row
        assert is_credential(get_settings().notify_gotify_token), "the live field too (#325 item 7)"
        assert read_credential(KEY, get_settings().notify_gotify_token) == TOKEN, "it still reads"

        assert TOKEN not in r.text
        body = r.json()
        assert body["effective"][KEY] == MASK_SENTINEL
        assert body["overrides"][KEY] == MASK_SENTINEL
        assert body["masked_keys"] == [KEY]
        assert TOKEN not in c.get("/admin/api/v1/settings").text
        assert TOKEN not in c.get("/settings").text
    _reset_all()


def test_the_mask_is_refused_and_nothing_else_in_the_document_moves():
    """Reading the settings document and PUTting it back must change nothing (#259's atomicity).

    `overrides` carries the marker, so a round-tripping client would send it as the value. The write
    is refused as a bad value naming the rule, and the sibling key in the same payload is not applied.
    """
    _ensure_admin()
    _reset_all()
    with TestClient(app) as c:
        _login(c)
        assert c.put("/admin/api/v1/settings", json={KEY: TOKEN}).status_code == 200
        before = _stored_row(KEY)

        refused = c.put("/admin/api/v1/settings", json={KEY: MASK_SENTINEL, "server_name": "renamed"})
        assert refused.status_code == 422
        detail = refused.json()["detail"]
        assert KEY in detail and "masked placeholder" in detail, detail
        assert TOKEN not in detail
        assert _stored_row(KEY) == before, "the credential is exactly as it was"
        assert _stored_row("server_name") is None, "and the sibling key in the payload never landed"
        assert get_settings().server_name != "renamed"
    _reset_all()


def test_reset_returns_the_credential_to_the_environment():
    """`null` is the explicit clear (#121): the row goes away and the field follows the environment."""
    _ensure_admin()
    _reset_all()
    with TestClient(app) as c:
        _login(c)
        assert c.put("/admin/api/v1/settings", json={KEY: TOKEN}).status_code == 200
        assert _stored_row(KEY) is not None

        r = c.put("/admin/api/v1/settings", json={KEY: None})
        assert r.status_code == 200
        assert _stored_row(KEY) is None
        assert r.json()["effective"][KEY] == ""
        assert get_settings().notify_gotify_token == Settings().notify_gotify_token
    _reset_all()


def test_the_length_bounds_apply_to_both_halves():
    """A paste of some other secret into this field must be refused, not encrypted and kept.

    `RUNTIME_SETTINGS`' bounds are arithmetic and only run for numbers, so a string key needs its own
    ceiling; the page shows it as a character bound rather than an em dash in a numeric Range column.
    """
    _ensure_admin()
    _reset_all()
    with TestClient(app) as c:
        _login(c)
        too_long_token = c.put("/admin/api/v1/settings", json={KEY: "x" * (SECRET_VALUE_MAX_CHARS + 1)})
        assert too_long_token.status_code == 422
        assert "512 characters" in too_long_token.json()["detail"]

        too_long_url = c.put("/admin/api/v1/settings", json={URL_KEY: "http://gotify.test/" + "p" * NOTIFY_URL_MAX_CHARS})
        assert too_long_url.status_code == 422
        assert "2048" in too_long_url.json()["detail"]

        assert c.put("/admin/api/v1/settings", json={KEY: "x" * SECRET_VALUE_MAX_CHARS}).status_code == 200
        assert _stored_row(KEY) is not None and len(_stored_row(KEY)) > SECRET_VALUE_MAX_CHARS
    _reset_all()


# --------------------------------------------------------------------------- the page
def test_the_page_saves_a_typed_token_and_leaves_the_stored_one_when_the_box_is_blank():
    """Every visible card is posted on every Save, so an empty secret box means "unchanged".

    Otherwise saving any unrelated field would wipe the Gotify token — the control renders empty by
    design, because the value is never shown. The Reset button is the way to clear it.
    """
    _ensure_admin()
    _reset_all()
    with TestClient(app) as c:
        _login(c)
        assert c.put("/admin/api/v1/settings", json={KEY: TOKEN}).status_code == 200
        stored = _stored_row(KEY)

        assert c.post("/settings", data={"csrf_token": _csrf(c), "server_name": "renamed"},
                      follow_redirects=False).status_code == 303
        assert _stored_row(KEY) == stored, "a blank box left the credential alone"

        assert c.post("/settings", data={"csrf_token": _csrf(c), KEY: "second-token"},
                      follow_redirects=False).status_code == 303
        assert read_credential(KEY, _stored_row(KEY)) == "second-token"
        assert "second-token" not in c.get("/settings").text

        refused = c.post("/settings", data={"csrf_token": _csrf(c), KEY: MASK_SENTINEL},
                         follow_redirects=False)
        assert refused.status_code == 303
        flash = _flash_error(c.get("/settings").text)
        assert KEY in flash and "masked placeholder" in flash, flash
        assert read_credential(KEY, _stored_row(KEY)) == "second-token", "the refusal saved nothing"
    _reset_all()


def test_a_url_carrying_a_query_string_or_userinfo_is_refused_on_both_surfaces():
    """#274's leak shape cannot be typed into the settings surface (#325 item 2).

    Blank stays writable — that is how Gotify is turned off without a restart — and a plain URL,
    including a private one, is accepted, because Gotify normally runs on a LAN.
    """
    _ensure_admin()
    _reset_all()
    with TestClient(app) as c:
        _login(c)
        for bad in ("http://gotify.test/message?token=abc", "http://user:pass@gotify.test",
                    "http://gotify.test?x=1"):
            r = c.put("/admin/api/v1/settings", json={URL_KEY: bad})
            assert r.status_code == 422, bad
            assert "X-Gotify-Key" not in r.json()["detail"], "the refusal may not restate the shape"
            assert "token in its own field" in r.json()["detail"], r.json()["detail"]

        assert c.put("/admin/api/v1/settings", json={URL_KEY: "http://192.168.1.9:8080"}).status_code == 200
        assert get_settings().notify_gotify_url == "http://192.168.1.9:8080"
        assert c.put("/admin/api/v1/settings", json={URL_KEY: ""}).status_code == 200

        refused = c.post("/settings", data={"csrf_token": _csrf(c),
                                            URL_KEY: "http://gotify.test?token=abc"},
                         follow_redirects=False)
        assert refused.status_code == 303
        flash = _flash_error(c.get("/settings").text)
        assert "query string" in flash and "request line" in flash, flash
        assert get_settings().notify_gotify_url == ""
    _reset_all()


# --------------------------------------------------------------------------- the send
def test_an_env_supplied_token_is_used_as_plaintext_and_writes_no_row():
    """The environment's value is never re-encrypted into the database (#325 item 7's last bullet).

    A deployment configured entirely from `.env` behaves exactly as #111 shipped it: there is no
    Setting row for either half, and the header still carries the token.
    """
    provider, seen = _fake_gotify()
    reset_gotify_skip_log()
    with _settings(notify_gotify_url="http://gotify.test", notify_gotify_token=TOKEN):
        asyncio.run(provider.send(models_event()))
    assert seen["headers"]["x-gotify-key"] == TOKEN
    assert _stored_row(KEY) is None, "reading an env value must not create an override row"
    assert asyncio.run(get_runtime_overrides()).get(KEY) is None


def test_an_env_url_carrying_a_query_is_stripped_before_the_send():
    """The write refuses that shape, but an environment value never passes through a write.

    Pre-#274 deployments configured `?token=…`, and httpx logs every request line at INFO with its
    query — so the send drops the query and any userinfo and says once why.
    """
    provider, seen = _fake_gotify()
    reset_gotify_skip_log()
    with _settings(notify_gotify_url="http://gotify.test?token=leaked-in-env",
                   notify_gotify_token=TOKEN):
        with capture_logs() as events:
            asyncio.run(provider.send(models_event()))
    assert seen["url"].path == "/message"
    assert not seen["url"].params, "the query never leaves the process"
    assert seen["headers"]["x-gotify-key"] == TOKEN
    warned = [e for e in events if e.get("event") == "gotify_url_credential_stripped"]
    assert [e["host"] for e in warned] == ["gotify.test"]
    assert "leaked-in-env" not in json.dumps(warned)


def test_a_credential_on_a_retired_key_stops_delivery_and_names_it(capfd):
    """Unreadable is a named stop, not a delivery without a credential.

    Sending unauthenticated would either be refused on every event or, on a Gotify with app-token
    auth off, deliver alerts with no credential at all — and #247's remedy has to be in the log,
    because the operator is the only one who can put the old secret back.

    Both lines are read off the log stream with `_log_lines` (#377): the skip line and the remedy
    line are the two things the operator greps for, and reading them where they are actually written
    is the only version of this assertion that holds whatever order the suite ran in.
    """
    _ensure_admin()
    _reset_all()
    with TestClient(app) as c:
        _login(c)
        assert c.put("/admin/api/v1/settings", json={KEY: TOKEN, URL_KEY: "http://gotify.test"}).status_code == 200

    provider, seen = _fake_gotify()
    reset_gotify_skip_log()
    # The decrypt-failure line is deduplicated per (subject, key id) for a minute, process-wide, so a
    # test that asserts the remedy is written has to start from a quiet window rather than hope an
    # earlier test file never spoke about this credential.
    reset_decrypt_failure_log()
    capfd.readouterr()  # start from this test's own lines, not the startup record above
    with _settings(engine_secret="a-secret-nobody-still-holds", engine_secret_previous=[]):
        asyncio.run(provider.send(models_event()))
    lines = _log_lines(capfd)

    assert seen == {}, "nothing was posted"
    skips = [e for e in lines if e.get("event") == "gotify_not_configured"]
    assert [e["reason"] for e in skips] == ["the stored token cannot be decrypted with any accepted key"]

    remedy = [e for e in lines if e.get("event") == "credential_decrypt_failed"]
    assert len(remedy) == 1, lines
    written = json.dumps(remedy[0])
    assert remedy[0]["subject"] == "the stored Gotify app token", written
    assert "ENGINE_SECRET_PREVIOUS" in remedy[0]["note"], "the remedy has to be readable"
    assert TOKEN not in written and "a-secret-nobody-still-holds" not in written, written
    _reset_all()


# --------------------------------------------------------------------------- #247's rotation
def test_the_settings_credential_joins_the_rotation_census_and_the_drain():
    """The row sits on the same key set as an engine key, so retiring a secret must move it too.

    Left out of the census, an operator would see "zero rows on that key id", drop the old secret,
    and stop their alerts with nothing saying why. The drain rewrites the row *and* the live field,
    because the provider reads the field.
    """
    _ensure_admin()
    _reset_all()
    original = get_settings().engine_secret
    with TestClient(app) as c:
        _login(c)
        assert c.put("/admin/api/v1/settings", json={KEY: TOKEN}).status_code == 200

    with _settings(engine_secret="the-new-engine-secret", engine_secret_previous=[original]):
        usage = asyncio.run(key_usage())
        on_old_key = [u for u in usage if not u["active"] and u["accepted"]]
        assert on_old_key and on_old_key[0]["rows"] == 2, \
            ("the retired key must still show this settings row and #1177's identity row, or 'zero "
             "rows' is a lie about a secret that is still signing peer handshakes")
        assert asyncio.run(pending_count()) == 2

        report = asyncio.run(reencrypt_stored_keys())
        assert report["rewritten"] == 2 and report["remaining"] == 0
        assert read_credential(KEY, _stored_row(KEY)) == TOKEN
        assert read_credential(KEY, get_settings().notify_gotify_token) == TOKEN, \
            "the live field moved onto the new key as well"
        assert asyncio.run(pending_count()) == 0
    _reset_all()


# --------------------------------------------------------------------------- config surface
def test_a_config_export_drops_the_credential_rather_than_masking_it():
    """A masked value inside a document reads as a value to the importer, so the key is omitted."""
    _ensure_admin()
    _reset_all()
    with TestClient(app) as c:
        _login(c)
        assert c.put("/admin/api/v1/settings", json={KEY: TOKEN, URL_KEY: "http://gotify.test"}).status_code == 200
        doc = c.get("/admin/api/v1/config").json()
        assert KEY not in doc["settings"], "neither plaintext nor ciphertext nor the marker"
        assert MASK_SENTINEL not in json.dumps(doc)
        assert doc["settings"].get(URL_KEY) == "http://gotify.test", "the URL half is configuration"
    _reset_all()


def test_a_config_document_naming_the_credential_is_turned_back_whole():
    """Not skipped: a document that asks to place a credential is refused before anything moves."""
    _ensure_admin()
    _reset_all()
    with TestClient(app) as c:
        _login(c)
        with capture_logs() as events:
            r = c.post("/admin/api/v1/config", json={
                "version": CONFIG_VERSION,
                "settings": {"server_name": "from-document", KEY: "a-pasted-token"},
            })
        assert r.status_code == 422
        assert KEY in r.json()["detail"] and "nothing in this document was applied" in r.json()["detail"]
        assert "a-pasted-token" not in r.text
        assert get_settings().server_name != "from-document", "no other row landed either"
        assert _stored_row("server_name") is None
        refused = [e for e in events if e.get("event") == "config_credential_refused"]
        assert refused and refused[0]["keys"] == [KEY]
    _reset_all()


def test_the_first_boot_seed_may_name_the_credential_and_encrypts_it():
    """The exempt writer is the seed document, because the environment is where the value starts.

    `apply_config` refuses a document that names the credential because such a file travels between
    machines; `data/config.yaml` was written on the box it seeds, by whoever owns that box. The seed
    applies it, and the router keeps only the envelope afterwards — so a deployment that declares its
    token in the seed file still has a row the rotation census can see.
    """
    from buncha_ai.admin.config_io import seed_config_from_yaml

    _ensure_admin()
    _reset_all()
    seed_dir = Path("/tmp/opencode/gotify-seed-" + os.environ.get("PYTEST_CURRENT_TEST", "x").replace(":", "_").replace("/", "_")[-24:])
    seed_dir.mkdir(parents=True, exist_ok=True)
    (seed_dir / "config.yaml").write_text(
        f"settings:\n  {URL_KEY}: http://gotify.test\n  {KEY}: {TOKEN}\n", encoding="utf-8"
    )

    with _settings(data_dir=seed_dir):
        result = asyncio.run(seed_config_from_yaml())

    assert result.get("settings_applied", 1) >= 1, result
    stored = _stored_row(KEY)
    assert is_credential(stored), "the seed file's plaintext became #247's envelope"
    assert read_credential(KEY, stored) == TOKEN
    assert get_settings().notify_gotify_url == "http://gotify.test"
    _reset_all()


def models_event():
    """Any catalog event: this file is about the credential, not about event shapes."""
    from buncha_ai.notify import ServerStatusChanged

    return ServerStatusChanged(server_id=1, server_name="alpha", old_status="online",
                               new_status="degraded")
