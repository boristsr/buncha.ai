"""Keyless inference access (#208): one admin switch, and the address cap it cannot lose.

The switch ships **off**, so a deployment's default answer to a request with no credential is
today's `401 missing_key`. What the tests here pin is the ticket's safety property rather than the
traffic itself: keyless requests bounded by nothing from their source address are exactly what this
must never create, so every save path refuses an un-paired value (the Settings page,
`PUT /settings`, a config import), the *clear* path refuses it too, and the read path at boot
refuses to run the pair even when the stored rows say it is on.
"""
from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select
from structlog.testing import capture_logs

from llm_router import models
from llm_router.admin.config_io import _apply_settings
from llm_router.config import Settings, get_settings
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import Setting, User
from llm_router.security import hash_password
from llm_router.settings_runtime import (
    ANON_GUARD_KEY,
    ANON_KEY,
    RUNTIME_SETTINGS,
    anonymous_access_allowed,
    load_runtime_settings,
    reset_runtime_settings,
    set_runtime_setting,
)

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]


# --------------------------------------------------------------------------- helpers
def _ensure_admin() -> None:
    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                session.add(User(
                    username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True
                ))
                await session.commit()

    asyncio.run(_go())


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient) -> str:
    client.get("/login")
    return client.cookies.get("lr_csrf") or ""


def _flash_error(html: str) -> str:
    """The rendered error paragraph — the only place a refusal can reach an operator."""
    marker = 'class="flash flash-error">'
    start = html.index(marker) + len(marker)
    return html[start:html.index("</div>", start)]


def _override_rows() -> dict[str, object]:
    async def _go() -> dict[str, object]:
        factory = get_session_factory()
        async with factory() as session:
            return {r.key: r.value_json for r in (await session.exec(select(Setting))).all()}

    return asyncio.run(_go())


@pytest.fixture(autouse=True)
def _pair_at_env_defaults():
    """Both keys start and end at their env/default values with no override rows.

    The cached ``Settings`` instance is process-global and routing reads it live, so an override
    left behind by one test would decide the next one's answer. ``reset_runtime_settings`` drops
    every row and restores every field from ``Settings()``, which here means the cap is ``0`` —
    the suite's env value — so a test that wants the pair satisfied has to raise the cap itself.
    """
    asyncio.run(reset_runtime_settings())
    yield
    asyncio.run(reset_runtime_settings())


# --------------------------------------------------------------------------- the default
def test_keyless_access_ships_off_and_is_runtime_editable():
    """Asserted from the field default, not this process's settings, the same way #212's defaults
    are pinned: conftest zeroes the cap, so only the source-level default proves the pair is off
    out of the box. Being in ``RUNTIME_SETTINGS`` is what makes it flip-able without a restart."""
    assert Settings.model_fields[ANON_KEY].default is False
    assert ANON_KEY in RUNTIME_SETTINGS
    assert anonymous_access_allowed(Settings()) is False


def test_the_read_path_needs_both_keys_not_just_the_switch():
    """One predicate serves both the save-time refusal and the request path, and it is the pair:
    a switch that is on beside a cap of 0 must read as *off*, because that is the configuration
    the ticket forbids. The request path in the next commit asks exactly this question."""
    both_on = SimpleNamespace(**{ANON_KEY: True, ANON_GUARD_KEY: 60})
    uncapped = SimpleNamespace(**{ANON_KEY: True, ANON_GUARD_KEY: 0})
    credentialed_only = SimpleNamespace(**{ANON_KEY: False, ANON_GUARD_KEY: 60})
    assert anonymous_access_allowed(both_on) is True
    assert anonymous_access_allowed(uncapped) is False
    assert anonymous_access_allowed(credentialed_only) is False


def test_a_keyless_request_still_answers_401_while_the_switch_is_off():
    """The unchanged half of the ticket: off means byte-for-byte today's answer, on every door."""
    _ensure_admin()
    assert anonymous_access_allowed(get_settings()) is False
    with TestClient(app) as c:
        r = c.post("/v1/chat/completions", json={"model": "anything", "messages": []})
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "missing_key"
        assert c.get("/v1/models").status_code == 401


# --------------------------------------------------------------------------- the pair rule
def test_the_switch_refuses_to_turn_on_without_an_address_cap():
    """The refusal has to name both keys and say what to do, and it has to write nothing: an
    operator who is refused must not find a half-applied configuration waiting on the page."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        refused = c.put("/admin/api/v1/settings", json={ANON_KEY: True})
        assert refused.status_code == 422
        detail = refused.json()["detail"]
        assert ANON_KEY in detail and ANON_GUARD_KEY in detail
        assert "unlimited per source address" in detail

        body = c.get("/admin/api/v1/settings").json()
        assert ANON_KEY not in body["overrides"]
        assert body["effective"][ANON_KEY] is False
        assert anonymous_access_allowed(get_settings()) is False
        assert _override_rows().get(ANON_KEY) is None


def test_the_cap_refuses_to_go_to_zero_while_keyless_access_is_on():
    """Un-pairing the two keys works in the other direction too, and the rule is a pair rather
    than a lock: turning keyless access off first is the documented way through."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        assert c.put("/admin/api/v1/settings", json={ANON_GUARD_KEY: 30}).status_code == 200
        on = c.put("/admin/api/v1/settings", json={ANON_KEY: True})
        assert on.status_code == 200
        assert on.json()["effective"][ANON_KEY] is True
        assert anonymous_access_allowed(get_settings()) is True

        refused = c.put("/admin/api/v1/settings", json={ANON_GUARD_KEY: 0})
        assert refused.status_code == 422
        assert ANON_KEY in refused.json()["detail"]
        after = c.get("/admin/api/v1/settings").json()
        assert after["effective"][ANON_GUARD_KEY] == 30  # nothing was applied
        assert anonymous_access_allowed(get_settings()) is True

        # Off first, then the cap: both writes succeed, so an operator can close the door.
        assert c.put("/admin/api/v1/settings", json={ANON_KEY: None}).status_code == 200
        assert c.put("/admin/api/v1/settings", json={ANON_GUARD_KEY: 0}).status_code == 200
        assert anonymous_access_allowed(get_settings()) is False


def test_resetting_the_cap_to_its_env_default_is_refused_too():
    """``null`` drops an override rather than writing a value (#121), so the Reset path is a second
    way to leave keyless traffic uncapped: this suite's env cap is ``0``, which is precisely the
    default a deployment can carry. A refused reset must leave the override in place."""
    assert Settings().rate_limit_per_ip_unauth_per_min == 0
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        c.put("/admin/api/v1/settings", json={ANON_GUARD_KEY: 30})
        c.put("/admin/api/v1/settings", json={ANON_KEY: True})

        refused = c.put("/admin/api/v1/settings", json={ANON_GUARD_KEY: None})
        assert refused.status_code == 422
        assert "cannot become 0" in refused.json()["detail"]
        body = c.get("/admin/api/v1/settings").json()
        assert body["overrides"][ANON_GUARD_KEY] == 30
        assert get_settings().rate_limit_per_ip_unauth_per_min == 30


def test_the_settings_page_flashes_the_pair_rule_not_a_generic_invalid_value():
    """A refusal about two settings cannot be reported as "Invalid value for
    ``allow_anonymous_access``" — that points an operator at the knob they were told not to touch.
    The flash carries the rule, including the other key's name."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        r = c.post(
            "/settings",
            data={"csrf_token": _csrf(c), ANON_KEY: "on"},
            follow_redirects=False,
        )
        assert r.status_code == 303
        page = c.get("/settings").text
        flash = _flash_error(page)
        assert "Keyless access needs an address cap beside it" in flash
        assert ANON_GUARD_KEY in flash
        assert ANON_KEY not in c.get("/admin/api/v1/settings").json()["overrides"]


# --------------------------------------------------------------------------- stored pairs
def test_a_stored_pair_that_cannot_be_served_is_forced_off_and_said_aloud():
    """Rows written by an older release, a direct database edit, or a partial config import can
    hold "on" beside a cap of 0. The read path is where that is caught: the row is left alone — an
    operator's intent is not silently rewritten — this process serves the old ``401``, and every
    boot logs why."""
    _ensure_admin()
    settings = get_settings()
    settings.rate_limit_per_ip_unauth_per_min = 30
    asyncio.run(set_runtime_setting(ANON_KEY, True))  # legal while the cap is up
    settings.rate_limit_per_ip_unauth_per_min = 0  # the cap goes away underneath it

    with capture_logs() as logs:
        applied = asyncio.run(load_runtime_settings())

    assert applied[ANON_KEY] is False
    assert settings.allow_anonymous_access is False
    assert anonymous_access_allowed(settings) is False
    events = [e for e in logs if e["event"] == "anonymous_access_left_off"]
    assert len(events) == 1, events
    assert ANON_GUARD_KEY in events[0]["reason"]
    # The row survives, so raising the cap restores the access the operator asked for.
    assert _override_rows()[ANON_KEY] == "true"


def test_a_config_import_skips_the_key_and_keeps_the_reason():
    """One refused key must not fail a whole import (§10.2), but skipping keyless access is not
    the same kind of skip as a typo'd key: the log line has to carry the reason, or an operator
    reading an imported document cannot tell the two apart."""
    result = {"settings": 0}
    with capture_logs() as logs:
        asyncio.run(_apply_settings({ANON_KEY: True, "server_name": "imported"}, result))

    assert result["settings"] == 1  # the harmless key applied
    assert get_settings().server_name == "imported"
    assert get_settings().allow_anonymous_access is False
    skips = [e for e in logs if e["event"] == "config_setting_skipped"]
    assert [e["key"] for e in skips] == [ANON_KEY]
    assert ANON_GUARD_KEY in skips[0]["reason"]
