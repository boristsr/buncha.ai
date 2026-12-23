"""#954: the three doors that ask a signed-in account for its password again are bounded.

The review's finding (devnext security review, 2026-12-22, issue M4): the failed-sign-in backoff and
the per-address cap are applied in `/login` only. Three authenticated routes call
`verify_password_async` directly with no guard in front of it:

    POST /profile/password                  change the password
    POST /profile/delete                    erase the account, on the Profile page
    POST /admin/api/v1/users/me/delete      the same erase over REST

So a session cookie or admin token somebody else holds could loop guesses for the *current* password
at Argon2 speed — one verify is about 44 ms and at most three run at once (#398), roughly sixty a
second — and a match is not a sign-in: on the first door it installs a password the attacker chose and revokes every other session
(#276), on the other two it erases the account beyond any undo.

What is pinned here, in the order the risk sits:

* **All three doors are bounded, by one per-account budget.** The bucket is keyed on the account, as
  #793's identify cap is: these doors are authenticated, and a per-address figure would let one
  stolen session guess faster by arriving from somewhere else.
* **The refusal is the same words on both surfaces** (#60), and carries `Retry-After` over REST.
* **The charge lands before the comparison.** A refused attempt never runs Argon2, so the wait is the
  whole cost of it — asserted by posting the *correct* password into an exhausted budget and showing
  the account survives with its hash unchanged.
* **A match refunds its token**, so typing a password wrong once and then right costs nothing, and
  only failures spend — which is what a guessing run produces.
* **`0` turns it off**, and the bound is per account rather than shared across accounts.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from buncha_ai.admin import login_guard
from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import User
from buncha_ai.security import verify_password_async

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"


@pytest.fixture(autouse=True)
def _clean_guard():
    """The guard is process-local, so a bucket left by one test must not be spent by the next."""
    login_guard.reset_login_guard()
    yield
    login_guard.reset_login_guard()


def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": username, "password": password,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303, f"sign-in failed for {username}: {r.status_code}"


def _create_user(username: str) -> int:
    with TestClient(app) as admin:
        _login(admin, ADMIN_USER, ADMIN_PASS)
        r = admin.post("/admin/api/v1/users",
                       json={"username": username, "password": USER_PASS, "is_admin": False})
        assert r.status_code == 201, r.text
        return r.json()["id"]


def _as_user(username: str) -> TestClient:
    client = TestClient(app)
    _login(client, username, USER_PASS)
    return client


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


def _flash_text(html: str, category: str) -> str:
    """The rendered flash of one category — the page door's answer."""
    marker = f'class="flash flash-{category}">'
    start = html.index(marker) + len(marker)
    return html[start:html.index("</div>", start)]


def _landed_page(client: TestClient, response) -> str:
    """The page a `303` bounced to, where the flash actually renders (#229's rule)."""
    assert response.status_code == 303, (response.status_code, response.text)
    return client.get(response.headers["location"]).text


def _answer(client: TestClient, response) -> str:
    """The page door's answer however it arrived: the flash a `303` bounced to, or the form
    re-rendered at `422` with its error list — which is how this router answers a bad form (#755)."""
    if response.status_code == 422:
        return response.text
    return _landed_page(client, response)


def _page_post(client: TestClient, path: str, **fields):
    """One post to a Profile form, with the CSRF cookie the page just set."""
    client.get("/profile")
    return client.post(path, data={**fields, "csrf_token": client.cookies.get("lr_csrf") or ""},
                       follow_redirects=False)


def _password_hash(user_id: int) -> str:
    async def _go() -> str:
        factory = get_session_factory()
        async with factory() as session:
            return (await session.get(User, user_id)).password_hash

    return asyncio.run(_go())


# --------------------------------------------------------------------------- the bound
def test_all_three_re_verification_doors_share_one_per_account_budget():
    """The finding, closed on every door: miss the password `limit` times and the next attempt is a
    refusal naming a wait, on the page and over REST alike."""
    username = f"reverify-{uuid.uuid4().hex[:8]}"
    _create_user(username)
    client = _as_user(username)

    with _settings(password_verify_limit_per_min=3):
        # The REST erase door: three misses are answered the way they always were.
        for _ in range(3):
            r = client.post("/admin/api/v1/users/me/delete", json={"password": "nope"})
            assert r.status_code == 400, r.text
        # The fourth is the guard's answer, not the route's.
        refused = client.post("/admin/api/v1/users/me/delete", json={"password": "nope"})
        assert refused.status_code == 429, refused.text
        assert refused.headers.get("Retry-After"), "the refusal owes a Retry-After"
        sentence = refused.json()["detail"]

        # The same bucket, so the page doors are refused too — and in the same words.
        landed = _landed_page(client, _page_post(client, "/profile/password",
                                                 current_password="nope",
                                                 new_password="another-pass-1",
                                                 confirm_password="another-pass-1"))
        assert _flash_text(landed, "error") == sentence, \
            "the page tells a different story about the same budget than the API does"
        landed = _landed_page(client, _page_post(client, "/profile/delete",
                                                 password="nope", confirm="on"))
        assert _flash_text(landed, "error") == sentence


def test_a_refused_attempt_never_compares_the_password():
    """The charge precedes the work, so an exhausted budget cannot erase the account even with the
    right password in the form — the wait is the whole answer, and nothing is verified."""
    username = f"reverify-still-here-{uuid.uuid4().hex[:8]}"
    uid = _create_user(username)
    before = _password_hash(uid)
    client = _as_user(username)

    with _settings(password_verify_limit_per_min=1):
        assert client.post("/admin/api/v1/users/me/delete",
                           json={"password": "nope"}).status_code == 400
        # The budget is empty. The correct password now buys a refusal, not an erasure.
        refused = client.post("/admin/api/v1/users/me/delete", json={"password": USER_PASS})
        assert refused.status_code == 429, refused.text

        landed = _landed_page(client, _page_post(client, "/profile/delete",
                                                 password=USER_PASS, confirm="on"))
        assert "Try again in" in _flash_text(landed, "error")
        landed = _landed_page(client, _page_post(client, "/profile/password",
                                                 current_password=USER_PASS,
                                                 new_password="attacker-chosen-1",
                                                 confirm_password="attacker-chosen-1"))
        assert "Try again in" in _flash_text(landed, "error")

    assert _password_hash(uid) == before, "a capped attempt changed the password"
    with TestClient(app) as admin:
        _login(admin, ADMIN_USER, ADMIN_PASS)
        assert admin.get("/admin/api/v1/users").json(), "the account list disappeared"


def test_a_correct_password_costs_nothing_and_only_misses_spend():
    """#793's refund rule, on this door: with a cap of 2, three successful changes are free — without
    the refund the third would already be a refusal — and the attempt that is refused is the one after
    the bucket has been emptied by misses, match or not."""
    username = f"reverify-free-{uuid.uuid4().hex[:8]}"
    uid = _create_user(username)
    client = _as_user(username)
    current = USER_PASS

    with _settings(password_verify_limit_per_min=2):
        for i in range(3):
            new = f"rotated-{i}-{uuid.uuid4().hex[:6]}"
            landed = _answer(client, _page_post(client, "/profile/password",
                                                current_password=current,
                                                new_password=new,
                                                confirm_password=new))
            if 'class="flash flash-error">' in landed:
                raise AssertionError(
                    f"a correct password was refused: {_flash_text(landed, 'error')!r}")
            assert "Password updated" in _flash_text(landed, "success")
            current = new
            # #276: the change revokes the caller's own browser too, so the next attempt has to sign
            # in with the password it just set — five of those on a cap of 2 is the refund rule.
            _login(client, username, current)

        # Two misses empty the bucket, and the charge lands before the comparison — so the next
        # attempt is refused even though it carries the right password.
        for _ in range(2):
            page = _answer(client, _page_post(client, "/profile/password",
                                              current_password="nope",
                                              new_password="whatever-123",
                                              confirm_password="whatever-123"))
            assert "Current password is incorrect." in page
        landed = _landed_page(client, _page_post(client, "/profile/password",
                                                 current_password=current,
                                                 new_password="final-pass-1",
                                                 confirm_password="final-pass-1"))
        assert "Try again in" in _flash_text(landed, "error")

    # The refused change stored nothing: the account still answers the password it had before it.
    assert not asyncio.run(verify_password_async(_password_hash(uid), "final-pass-1")), \
        "a capped change wrote a new password"


def test_the_budget_is_one_account_not_the_whole_panel():
    """Per account: a run against one account cannot throttle everybody else's password forms."""
    first = f"reverify-a-{uuid.uuid4().hex[:8]}"
    second = f"reverify-b-{uuid.uuid4().hex[:8]}"
    _create_user(first)
    _create_user(second)

    with _settings(password_verify_limit_per_min=2):
        client_a = _as_user(first)
        for _ in range(2):
            assert client_a.post("/admin/api/v1/users/me/delete",
                                 json={"password": "nope"}).status_code == 400
        assert client_a.post("/admin/api/v1/users/me/delete",
                             json={"password": "nope"}).status_code == 429

        client_b = _as_user(second)
        assert client_b.post("/admin/api/v1/users/me/delete",
                             json={"password": "nope"}).status_code == 400, \
            "one account's guessing run throttled another account"


def test_zero_turns_the_bound_off():
    """The off value the rest of the guard family has, and it has to actually be off."""
    username = f"reverify-off-{uuid.uuid4().hex[:8]}"
    _create_user(username)
    client = _as_user(username)

    with _settings(password_verify_limit_per_min=0):
        for _ in range(12):
            assert client.post("/admin/api/v1/users/me/delete",
                               json={"password": "nope"}).status_code == 400


def test_the_bound_is_a_setting_on_the_guards_card():
    """An operator has to be able to tighten it during an incident and put it back without a restart
    — the reason the sign-in and identify figures are runtime settings rather than constants."""
    from buncha_ai import settings_catalog
    from buncha_ai.settings_runtime import RUNTIME_SETTINGS

    assert "password_verify_limit_per_min" in RUNTIME_SETTINGS
    assert settings_catalog.SETTING_LABELS["password_verify_limit_per_min"]
    assert settings_catalog.SETTING_MEANINGS["password_verify_limit_per_min"]

    guards = [group for group in settings_catalog.ROUTING_GROUPS if group[0] == "security"]
    assert len(guards) == 1
    assert "password_verify_limit_per_min" in guards[0][3]

    # The refusal sentence is shared, so both doors say it in the same words; it names the wait and
    # never the password.
    assert "Try again in 7 seconds" in login_guard.password_verify_refusal(7)
    assert "password" in login_guard.password_verify_refusal(7)


def test_the_documented_rules_match_the_code():
    """`docs/security.md` names this guard, or an operator reading the guard section has no way to
    find out that the password-form doors are bounded at all."""
    security = (Path(__file__).resolve().parents[1] / "docs" / "security.md").read_text(encoding="utf-8")
    assert "password_verify_limit_per_min" in security
    assert "/admin/api/v1/users/me/delete" in security
