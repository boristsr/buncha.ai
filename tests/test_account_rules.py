"""#246: one credential rule for every account-creating path, and bootstrap fails closed.

`account_rules.validate_username_password()` is now the only place the slug rule and the #237
minimums live, and all four create paths call it: first-boot bootstrap, sign-up, the admin's
create-user form, and the REST `UserCreate` schema. Bootstrap refusing a bad seed is the gap this
ticket was written for, so it gets the most tests here — including that a refusal creates nothing
and never stops an instance that already has users.
"""
from __future__ import annotations

import asyncio
import contextlib
import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete
from sqlmodel import select
from structlog.testing import capture_logs

from buncha_ai import bootstrap as bootstrap_module
from buncha_ai.account_rules import (
    PASSWORD_TOO_SHORT,
    USERNAME_TOO_LONG,
    USERNAME_TOO_SHORT,
    username_error,
    validate_username_password,
)
from buncha_ai.bootstrap import BootstrapConfigError, bootstrap_admin
from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import User
from buncha_ai.names import MAX_NAME_LEN, MIN_USERNAME_LEN, SLUG_HINT
from buncha_ai.security import MIN_PASSWORD_LEN, hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


@contextlib.contextmanager
def _settings(**values):
    settings = get_settings()
    old = {key: getattr(settings, key) for key in values}
    for key, value in values.items():
        setattr(settings, key, value)
    try:
        yield
    finally:
        for key, value in old.items():
            setattr(settings, key, value)


@contextlib.contextmanager
def _seed_yaml(data: dict):
    """Stand in for `data/config.yaml`.

    Writing the real file would put a bad seed in the shared data directory, where every later
    module's bootstrap would read it — the per-module isolation fixture would fail on it.
    """
    original = bootstrap_module._load_config_yaml
    bootstrap_module._load_config_yaml = lambda settings: data  # type: ignore[assignment]
    try:
        yield
    finally:
        bootstrap_module._load_config_yaml = original  # type: ignore[assignment]


def _user_count() -> int:
    return len(_usernames())


def _usernames() -> list[str]:
    async def _go() -> list[str]:
        factory = get_session_factory()
        async with factory() as session:
            return [u.username for u in (await session.exec(select(User))).all()]

    return asyncio.run(_go())


def _wipe_users() -> None:
    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            await session.exec(delete(User))
            await session.commit()

    asyncio.run(_go())


def _bootstrap(username: str | None = None, password: str | None = None, *, seed: dict | None = None) -> None:
    """Run bootstrap on an empty user table, exactly as a first boot does."""
    _wipe_users()
    with _settings(
        bootstrap_admin_username=username,
        bootstrap_admin_password=password,
        bootstrap_print_password=False,  # a generated password must not land in pytest's output
    ), _seed_yaml(seed or {}):
        asyncio.run(bootstrap_admin())


def _ensure_admin() -> None:
    """Every page test needs a working admin; the tests above replace or empty the user table.

    Keyed on the *username*, not on "any user exists": `test_a_valid_seed_still_creates_the_admin`
    leaves a table holding only `operator.one`, which is fine for bootstrap but leaves nothing for
    the page tests to sign in as.
    """
    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            if (await session.exec(select(User).where(User.username == ADMIN_USER))).first() is None:
                session.add(User(
                    username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True
                ))
                await session.commit()

    asyncio.run(_go())


@pytest.fixture(autouse=True)
def _admin_available():
    """Independent of test order: an admin exists before each test and after it."""
    _ensure_admin()
    yield
    _ensure_admin()


def _csrf(client: TestClient) -> str:
    client.get("/login")
    return client.cookies.get("lr_csrf") or ""


def _login_admin(client: TestClient) -> None:
    assert client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": _csrf(client)},
        follow_redirects=False,
    ).status_code == 303


# --------------------------------------------------------------------------- the shared rule
def test_the_shared_rule_accepts_a_normal_account():
    assert validate_username_password("operator", "passw0rd123") == {}
    assert username_error("operator") is None


def test_the_shared_rule_rejects_each_broken_half_with_its_own_message():
    assert validate_username_password("abc", "passw0rd123") == {"username": USERNAME_TOO_SHORT}
    assert validate_username_password("ops/beta", "passw0rd123") == {"username": SLUG_HINT}
    assert validate_username_password("", "passw0rd123") == {"username": USERNAME_TOO_SHORT}
    assert validate_username_password("operator", "shortpw") == {"password": PASSWORD_TOO_SHORT}
    assert validate_username_password("o" * MAX_NAME_LEN, "passw0rd123") == {}
    assert validate_username_password("o" * (MAX_NAME_LEN + 1), "passw0rd123") == {
        "username": USERNAME_TOO_LONG,
    }
    assert validate_username_password("ops/beta", "shortpw") == {
        "username": SLUG_HINT,
        "password": PASSWORD_TOO_SHORT,
    }


def test_the_messages_are_the_ones_the_forms_already_show():
    """#237's wording is preserved: closing a gap elsewhere is no reason to rephrase users' hints."""
    username_hint = f"Username must be at least {MIN_USERNAME_LEN} characters."
    password_hint = f"Password must be at least {MIN_PASSWORD_LEN} characters."
    assert username_hint == USERNAME_TOO_SHORT
    assert password_hint == PASSWORD_TOO_SHORT
    assert USERNAME_TOO_LONG == f"Username must be at most {MAX_NAME_LEN} characters."


def test_the_rule_rejects_and_never_rewrites():
    """Option 2 (normalise and warn) was refused: a create path may not silently rename an account."""
    assert username_error(" ops ") is not None
    assert username_error("ops/beta") == SLUG_HINT


# --------------------------------------------------------------------------- bootstrap fails closed
def test_a_slashed_bootstrap_username_is_refused_and_names_the_env_key():
    """`ops/beta` would make that account's profiles address as `ops/beta/fast` — unresolvable."""
    with pytest.raises(BootstrapConfigError) as exc:
        _bootstrap(username="ops/beta", password="passw0rd123")
    assert "BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME" in str(exc.value)
    assert SLUG_HINT in str(exc.value)
    assert _user_count() == 0  # nothing created, no partial state


def test_a_short_bootstrap_username_names_the_env_key_and_the_minimum():
    with pytest.raises(BootstrapConfigError) as exc:
        _bootstrap(username="abc", password="passw0rd123")
    assert "BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME" in str(exc.value)
    assert str(MIN_USERNAME_LEN) in str(exc.value)
    assert _user_count() == 0


def test_a_short_bootstrap_password_names_the_password_key_and_not_the_username():
    with pytest.raises(BootstrapConfigError) as exc:
        _bootstrap(username="operator", password="shortpw")
    assert "BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD" in str(exc.value)
    assert str(MIN_PASSWORD_LEN) in str(exc.value)
    assert "BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME" not in str(exc.value)
    assert _user_count() == 0


def test_a_config_yaml_seed_is_named_as_the_source():
    with pytest.raises(BootstrapConfigError) as exc:
        _bootstrap(seed={"admin": {"username": "ops/beta", "password": "passw0rd123"}})
    assert "data/config.yaml (admin.username)" in str(exc.value)
    assert _user_count() == 0


def test_a_non_string_yaml_seed_reports_instead_of_raising_a_type_error():
    with pytest.raises(BootstrapConfigError) as exc:
        _bootstrap(seed={"admin": {"username": 1234, "password": "passw0rd123"}})
    assert "data/config.yaml (admin.username)" in str(exc.value)
    assert _user_count() == 0


def test_the_refusal_is_logged_without_the_password():
    _wipe_users()
    with capture_logs() as logs:
        with pytest.raises(BootstrapConfigError):
            _bootstrap(username="operator", password="shortpw")
    rejected = [entry for entry in logs if entry["event"] == "bootstrap_admin_rejected"]
    assert rejected
    assert rejected[0]["username"] == "operator"
    assert "shortpw" not in str(rejected[0])  # §11: structured logs never carry a secret


def test_generated_defaults_still_bootstrap_and_are_still_reported_once():
    """The fallback password is `token_urlsafe(12)`, which clears the minimum — untouched (#246)."""
    with capture_logs() as logs:
        _bootstrap()
    assert [e for e in logs if e["event"] == "bootstrap_admin_generated"]
    assert _user_count() == 1


def test_a_valid_seed_still_creates_the_admin():
    _bootstrap(username="operator.one", password="passw0rd123")
    assert _usernames() == ["operator.one"]


def test_bootstrap_still_skips_work_when_users_already_exist():
    """Fail-closed applies to the create path only: a running instance is never stopped by it."""
    assert _user_count() >= 1
    with _settings(bootstrap_admin_username="ops/beta"):
        asyncio.run(bootstrap_admin())  # must not raise: there is nothing to create
    assert _user_count() >= 1


# --------------------------------------------------------------------------- all four paths agree
BAD_SAMPLES = [
    pytest.param({"username": "ops/beta", "password": "passw0rd123"}, id="slash-in-username"),
    pytest.param({"username": "abc", "password": "passw0rd123"}, id="username-too-short"),
    pytest.param({"username": "operator", "password": "shortpw"}, id="password-too-short"),
]


@pytest.mark.parametrize("sample", BAD_SAMPLES)
def test_signup_rejects_the_samples_the_shared_rule_rejects(sample):
    expected = validate_username_password(sample["username"], sample["password"])
    assert expected
    with TestClient(app) as c:
        r = c.post(
            "/signup",
            data={**sample, "email": "someone@example.com", "csrf_token": _csrf(c)},
        )
        assert r.status_code == 422
        for message in expected.values():
            assert message in r.text
        assert sample["username"] not in _usernames()


@pytest.mark.parametrize("sample", BAD_SAMPLES)
def test_the_admin_create_user_form_rejects_them(sample):
    expected = validate_username_password(sample["username"], sample["password"])
    with TestClient(app) as c:
        _login_admin(c)
        r = c.post("/users", data={**sample, "csrf_token": _csrf(c)}, follow_redirects=True)
        assert r.status_code == 200  # bounced back to the Users page with the reason in a flash
        for message in expected.values():
            assert message in r.text
        assert sample["username"] not in _usernames()


@pytest.mark.parametrize("sample", BAD_SAMPLES)
def test_the_rest_create_path_rejects_them(sample):
    expected = validate_username_password(sample["username"], sample["password"])
    with TestClient(app) as c:
        _login_admin(c)
        r = c.post("/admin/api/v1/users", json=sample)
        assert r.status_code == 422
        for message in expected.values():
            assert message in str(r.json())
        assert sample["username"] not in _usernames()


@pytest.mark.parametrize("sample", BAD_SAMPLES)
def test_bootstrap_rejects_them(sample):
    with pytest.raises(BootstrapConfigError):
        _bootstrap(username=sample["username"], password=sample["password"])
    assert _user_count() == 0
