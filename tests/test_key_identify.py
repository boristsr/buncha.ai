"""#793: paste a key you hold, get its name back — the deliberate lookup #675's ruling asked for.

From the #675 ruling (maintainer, 2026-12-12, comment 21471): *"we should have a function to
identify keys. So someone who has a valid key can paste it in, and it would return the name of the
key."* The shape was ruled on 2026-12-14 (comment 24473, option A plus an ownership clause), the
ownership half verbatim:

> "even if the key DOES exist, but doesn't belong to the current user, it should flag as no such
> key. This is an auth'd endpoint, not a public endpoint. Its for a valid user to trace their own
> keys."

What is pinned here, in the order the risk sits:

* **The answer is a name, never a fragment.** #675's narrow rule — "no partial display where there
  is no reason for one" — is satisfied, not bent: the hit answers the key's name and nothing of its
  value, not the value and not the prefix the keys list lost.
* **Uniform failure.** A value that was never a key, a key that belongs to another account, an empty
  box: one answer, one path, one query. Nothing in the response separates them, so the door is not
  an oracle over the key table.
* **No state-aware answer.** A revoked key of the caller's answers like a live one — the ruling
  rejected responses that distinguish revoked/deactivated states; a revoked key's story stays
  available wherever the key is still visible, and the list shows revoked keys.
* **Both doors, the same words.** The page form and the REST route answer and refuse with one
  sentence each (#60), and both bound the same per-account bucket.
* **The bound.** Per account, charged before the lookup, refunded when the value matches: only
  misses cost, which is also what a fishing run produces.
* **The pasted value lands nowhere.** #704's method applied to this door: after a hit and a miss,
  the raw value and a canary string appear in no table, no column, no log line, no database file
  byte.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import uuid
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import text

from buncha_ai import models
from buncha_ai.admin import login_guard
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"

NO_SUCH_KEY = "No such key."


def _uid() -> str:
    return uuid.uuid4().hex[:8]


def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": username, "password": password,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303, f"sign-in failed for {username}: {r.status_code}"


def _create_user(username: str) -> None:
    with TestClient(app) as admin:
        _login(admin, ADMIN_USER, ADMIN_PASS)
        r = admin.post("/admin/api/v1/users",
                       json={"username": username, "password": USER_PASS, "is_admin": False})
        assert r.status_code == 201, r.text


def _mint_key(username: str, name: str, **body) -> dict:
    """Mint a key as the account itself; the create response is the only place the secret appears."""
    with TestClient(app) as c:
        _login(c, username, USER_PASS)
        r = c.post("/admin/api/v1/keys", json={"name": name, **body})
        assert r.status_code == 201, r.text
        return r.json()


def _as_user(username: str) -> TestClient:
    client = TestClient(app)
    _login(client, username, USER_PASS)
    return client


def _landed_page(client: TestClient, response) -> str:
    """The page a `303` bounced to — where the flash actually renders (#229's rule)."""
    assert response.status_code == 303, (response.status_code, response.text)
    return client.get(response.headers["location"]).text


def _flash_text(html: str, category: str) -> str:
    """The rendered flash of one category — the page door's answer."""
    marker = f'class="flash flash-{category}">'
    start = html.index(marker) + len(marker)
    return html[start:html.index("</div>", start)]


def _page_post(client: TestClient, key: str):
    """One post to the page door, with the CSRF cookie the /keys page just set."""
    client.get("/keys")
    return client.post(
        "/keys/identify",
        data={"key": key, "csrf_token": client.cookies.get("lr_csrf") or ""},
        follow_redirects=False,
    )


@contextlib.contextmanager
def _settings(**values):
    """Temporarily set Settings fields, restoring them afterwards (the guard reads per call)."""
    settings = get_settings()
    old = {key: getattr(settings, key) for key in values}
    for key, value in values.items():
        setattr(settings, key, value)
    try:
        yield
    finally:
        for key, value in old.items():
            setattr(settings, key, value)


def _db_hits(needle: str) -> list[str]:
    """Every `table.column` of the whole database whose value contains the needle (#704's method)."""
    async def _go() -> list[str]:
        hits: list[str] = []
        factory = get_session_factory()
        async with factory() as session:
            for table in models.SQLModel.metadata.sorted_tables:
                result = await session.execute(text(f'SELECT * FROM "{table.name}"'))
                columns = list(result.keys())
                for row in result.all():
                    for col, value in zip(columns, row, strict=True):
                        if value is not None and needle in str(value):
                            hits.append(f"{table.name}.{col}")
        return hits

    return asyncio.run(_go())


def _file_hits(needle: str) -> bool:
    """Whether the raw SQLite file contains the needle — the belt to `_db_hits`' braces."""
    path = Path(str(get_engine().url.database or ""))
    return path.exists() and needle.encode() in path.read_bytes()


# --------------------------------------------------------------------------- the page door
def test_the_page_offers_the_lookup_and_returns_the_name():
    """The form exists, takes the secret in a password box, and the answer is the name only."""
    username = f"id-{_uid()}"
    _create_user(username)
    minted = _mint_key(username, "lighthouse")
    client = _as_user(username)

    page = client.get("/keys").text
    assert 'action="/keys/identify"' in page, "the page offers no identify form"
    assert 'name="key"' in page and 'type="password"' in page, \
        "the lookup box must not render the secret it is handed"

    landed = _landed_page(client, _page_post(client, minted["key"]))
    flash = _flash_text(landed, "success")
    assert "That key is named" in flash and minted["name"] in flash, \
        f"the page did not name the key: {flash!r}"
    assert minted["key"] not in landed, "the page echoed the pasted value back"


def test_both_doors_refuse_with_the_same_words():
    """#60: a browser post and a JSON body refuse the same value with the same words."""
    username = f"id-{_uid()}"
    _create_user(username)
    client = _as_user(username)

    rest = client.post("/admin/api/v1/keys/identify", json={"key": "sk-lr-not-a-key"})
    assert rest.status_code == 404, rest.text
    assert rest.json()["detail"] == NO_SUCH_KEY

    landed = _landed_page(client, _page_post(client, "sk-lr-not-a-key"))
    assert _flash_text(landed, "error") == NO_SUCH_KEY


# --------------------------------------------------------------------------- the uniform miss
def test_every_miss_answers_the_same_words():
    """One answer for every miss: never-a-key, another account's key, an empty box — byte-identical.

    This is the anti-oracle half of the ruling: if any of the three answered differently or faster
    than the others, the door would tell a prober which of them the key table recognises.
    """
    owner = f"id-{_uid()}"
    stranger = f"id-{_uid()}"
    _create_user(owner)
    _create_user(stranger)
    theirs = _mint_key(stranger, "theirs")
    client = _as_user(owner)

    never = client.post("/admin/api/v1/keys/identify", json={"key": "sk-lr-" + "z" * 43})
    foreign = client.post("/admin/api/v1/keys/identify", json={"key": theirs["key"]})
    empty = client.post("/admin/api/v1/keys/identify", json={"key": ""})

    for r in (never, foreign, empty):
        assert r.status_code == 404, r.text
    bodies = {never.text, foreign.text, empty.text}
    assert bodies == {f'{{"detail":"{NO_SUCH_KEY}"}}'}, \
        f"the misses answer in more than one shape: {bodies}"


def test_a_revoked_own_key_still_answers_its_name():
    """No state-aware answer: the ruling rejected distinguishing revoked from live.

    A revoked key is still the caller's, and its story stays available wherever the key is still
    visible — the keys list shows revoked keys — so the lookup answers the name like any match.
    """
    username = f"id-{_uid()}"
    _create_user(username)
    minted = _mint_key(username, "doubtful")
    with TestClient(app) as c:
        _login(c, username, USER_PASS)
        assert c.delete(f"/admin/api/v1/keys/{minted['id']}").status_code == 204

    client = _as_user(username)
    hit = client.post("/admin/api/v1/keys/identify", json={"key": minted["key"]})
    assert hit.status_code == 200, hit.text
    assert hit.json() == {"name": "doubtful"}


# --------------------------------------------------------------------------- the ownership clause
def test_an_admin_is_not_an_exception():
    """The clause, verbatim: a key that exists but is not the caller's is "no such key" — admins included."""
    owner = f"id-{_uid()}"
    _create_user(owner)
    theirs = _mint_key(owner, "theirs")

    with TestClient(app) as admin:
        _login(admin, ADMIN_USER, ADMIN_PASS)
        r = admin.post("/admin/api/v1/keys/identify", json={"key": theirs["key"]})

    assert r.status_code == 404, r.text
    assert r.json()["detail"] == NO_SUCH_KEY


def test_a_deactivated_account_is_refused_by_both_doors_with_the_same_words():
    """"A valid user" — the ruling's own word — and #292's sentence on both doors."""
    username = f"id-{_uid()}"
    _create_user(username)
    minted = _mint_key(username, "doomed")
    with TestClient(app) as admin:
        _login(admin, ADMIN_USER, ADMIN_PASS)
        rows = admin.get("/admin/api/v1/users").json()
        target = next(r for r in rows if r["username"] == username)
        assert admin.patch(f"/admin/api/v1/users/{target['id']}",
                           json={"is_active": False}).status_code == 200

    client = _as_user(username)
    rest = client.post("/admin/api/v1/keys/identify", json={"key": minted["key"]})
    assert rest.status_code == 403, rest.text
    landed = _landed_page(client, _page_post(client, minted["key"]))
    assert _flash_text(landed, "error") == rest.json()["detail"], \
        "the two doors tell two different stories about the same suspension"


# --------------------------------------------------------------------------- the bound
def test_the_lookup_is_bounded_per_account_and_a_match_pays_nothing():
    """The guard's pattern: charged before the lookup, refunded on a match, only misses cost."""
    username = f"id-{_uid()}"
    _create_user(username)
    minted = _mint_key(username, "bounded")
    client = _as_user(username)
    wait_sentence = None

    with _settings(key_identify_limit_per_min=2):
        # Two misses empty the account's bucket...
        for _ in range(2):
            assert client.post("/admin/api/v1/keys/identify",
                               json={"key": "sk-lr-nope"}).status_code == 404
        # ...so a third is refused with a wait — on the REST door...
        refused = client.post("/admin/api/v1/keys/identify", json={"key": minted["key"]})
        assert refused.status_code == 429, refused.text
        assert refused.headers.get("Retry-After"), "the refusal owes a Retry-After"
        wait_sentence = refused.json()["detail"]
        # ...and with the same sentence on the page door, which shares the bucket.
        landed = _landed_page(client, _page_post(client, minted["key"]))
        assert _flash_text(landed, "error") == wait_sentence

    # A match refunds its token, so working through one's own keys costs nothing: with the same
    # cap of 2, one miss empties the bucket to one, the hit spends and returns it, the second miss
    # spends the last one — and the next lookup is the one that is refused, match or not.
    login_guard.reset_login_guard()
    with _settings(key_identify_limit_per_min=2):
        assert client.post("/admin/api/v1/keys/identify",
                           json={"key": "sk-lr-nope"}).status_code == 404
        assert client.post("/admin/api/v1/keys/identify",
                           json={"key": minted["key"]}).status_code == 200
        assert client.post("/admin/api/v1/keys/identify",
                           json={"key": "sk-lr-nope2"}).status_code == 404
        # The bucket is empty and the charge lands before the lookup, so even a match waits.
        assert client.post("/admin/api/v1/keys/identify",
                           json={"key": minted["key"]}).status_code == 429


# --------------------------------------------------------------------------- #704's method
def test_the_pasted_value_reaches_no_durable_surface(caplog):
    """The ruling's fourth clause: not the request log, not an error message, not a table."""
    username = f"id-{_uid()}"
    _create_user(username)
    minted = _mint_key(username, "canary-target")
    raw = minted["key"]
    canary = f"CANARY-{uuid.uuid4().hex}"  # a string that was never a key
    client = _as_user(username)

    hit = client.post("/admin/api/v1/keys/identify", json={"key": raw})
    assert hit.status_code == 200
    assert raw not in hit.text and minted["key_prefix"] not in hit.text, \
        "the hit answered with more than the name"
    miss = client.post("/admin/api/v1/keys/identify", json={"key": canary})
    assert miss.status_code == 404 and canary not in miss.text

    landed = _landed_page(client, _page_post(client, raw))
    assert raw not in landed and canary not in landed

    assert raw not in caplog.text and canary not in caplog.text, "a log line carries the value"
    assert _db_hits(raw) == [] and _db_hits(canary) == []
    assert not _file_hits(raw) and not _file_hits(canary)