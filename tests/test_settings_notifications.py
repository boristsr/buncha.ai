"""#144: a dedicated Notifications section on the Settings page.

The notify_* knobs leave the routing/system run-on and get their own card: plain-words
checkboxes (a master switch plus one per event type) for the basics, and a collapsed
Advanced block carrying the tuning knobs (cadence, storm guard, spike thresholds, provider
wiring). The toggles post through the *unchanged* settings_update loop via sentinel+checkbox
pairs: a hidden "false" precedes the box and starlette's form[key] yields the later value, so
a full-page Save stores an unchecked box as false, while partial SSR posts (as other feature
tests make) keep touching only the keys they name.
"""
from __future__ import annotations

import asyncio
import os
from urllib.parse import urlencode

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router import models
from llm_router.admin import web as web_module
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import User
from llm_router.security import hash_password
from llm_router.settings_runtime import reset_runtime_settings

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]

TOGGLES = ("notify_enabled", "notify_status_enabled", "notify_spike_enabled", "notify_signup_enabled")
ADVANCED = (
    "notify_check_interval_s", "notify_rate_limit_per_min", "notify_spike_window_s",
    "notify_spike_factor", "notify_spike_min_rpm", "notify_spike_cooldown_s",
    "notify_gotify_priority", "notify_disabled_providers", "notify_servers",
)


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
    return client.cookies.get("lr_csrf")


# --------------------------------------------------------------------------- section layout
def test_notifications_section_is_a_dedicated_card():
    """A sixth settings card: plain-words master + per-event checkboxes, every notify_* key
    surfaced exactly once, and none of them left in the routing/system table."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        html = c.get("/settings").text
    assert "<h2>Notifications</h2>" in html
    assert html.count('class="settings-section"') >= 6
    for words in ("All notifications", "Server status changes", "Traffic spikes",
                  "New signups awaiting approval"):
        assert words in html
    for key in TOGGLES + ADVANCED:
        assert f'name="{key}"' in html
    # Each toggle posts as a checkbox pair: hidden "false" sentinel, then the box itself.
    for key in TOGGLES:
        assert html.count(f'name="{key}" value="false"') == 1
        assert html.count(f'name="{key}" value="true"') == 1
    # The notify_* rows moved out of the routing/system run-on entirely (#205 split that run-on
    # into named group cards): from the first group heading onward no notify_* knob appears.
    # #251 moved two whole groups into the Advanced card, where their heading is an `<h3>`, so the
    # first heading is whichever kind each group renders — take the earliest that exists.
    groups_start = min(
        pos
        for _n, t, _b, _k in web_module._ROUTING_GROUPS
        for pos in (
            html.find(f"<h2>{t.replace('&', '&amp;')}</h2>"),
            html.find(f'<h3 class="settings-subhead">{t.replace("&", "&amp;")}</h3>'),
        )
        if pos != -1
    )
    assert groups_start != -1
    assert "notify_" not in html[groups_start:]


def test_advanced_block_is_collapsed_and_remembered():
    """The tuning knobs sit in a collapsed details block that remembers its open/closed state
    per browser (the localStorage contract the server-card subsections use)."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        html = c.get("/settings").text
        # #219: this page used to carry its own copy of the remember-state script. The contract now
        # arrives with the shared ui.js, which binds every `details[data-section]` on the page.
        script = c.get("/static/ui.js").text
    assert '<details class="settings-subsection" data-section="notifications-advanced">' in html
    assert 'src="/static/ui.js"' in html
    assert "lr-section:" in script
    anchor = html.find('data-section="notifications-advanced"')
    for key in ADVANCED:
        assert html.find(f'name="{key}"') > anchor


# --------------------------------------------------------------------------- post semantics
def test_unchecked_box_stores_false_checked_pair_clears_back_to_default():
    """Unchecked box: only the sentinel posts "false" -> a false override appears. Checked:
    sentinel then box -> starlette's last-value semantics yield "true", which equals the env
    default (spike events default on), so the override clears like every other field."""
    _ensure_admin()
    try:
        with TestClient(app) as c:
            _login(c)
            # A browser posts the whole form urlencoded with fields in DOM order: the hidden
            # sentinel is always present; the checkbox itself is present only when checked,
            # and lands after the sentinel.
            saved = c.post(
                "/settings",
                content=urlencode([("csrf_token", _csrf(c)), ("notify_spike_enabled", "false")]),
                headers={"content-type": "application/x-www-form-urlencoded"},
                follow_redirects=False,
            )
            assert saved.status_code == 303
            payload = c.get("/admin/api/v1/settings").json()
            assert payload["effective"]["notify_spike_enabled"] is False
            assert "notify_spike_enabled" in payload["overrides"]

            saved = c.post(
                "/settings",
                content=urlencode([("csrf_token", _csrf(c)),
                                    ("notify_spike_enabled", "false"),
                                    ("notify_spike_enabled", "true")]),
                headers={"content-type": "application/x-www-form-urlencoded"},
                follow_redirects=False,
            )
            assert saved.status_code == 303
            payload = c.get("/admin/api/v1/settings").json()
            assert payload["effective"]["notify_spike_enabled"] is True
            assert "notify_spike_enabled" not in payload["overrides"]
    finally:
        asyncio.run(reset_runtime_settings())


def test_checkbox_state_reflects_the_effective_value():
    """Each box renders checked exactly when its effective value is true — including after a
    REST override turns one off (that box then also carries the overridden tag + Reset)."""
    _ensure_admin()
    try:
        with TestClient(app) as c:
            _login(c)
            effective = c.get("/admin/api/v1/settings").json()["effective"]
            html = c.get("/settings").text
            for key in TOGGLES:
                marker = f'name="{key}" value="true"'
                row = html[html.find(marker): html.find(marker) + 120]
                assert ("checked" in row) == bool(effective[key])

            assert c.put(
                "/admin/api/v1/settings", json={"notify_spike_enabled": False}
            ).status_code == 200
            html = c.get("/settings").text
            marker = 'name="notify_spike_enabled" value="true"'
            row = html[html.find(marker): html.find(marker) + 120]
            assert "checked" not in row
            assert c.get("/settings").text.count('name="notify_spike_enabled" value="false"') == 1
    finally:
        asyncio.run(reset_runtime_settings())


def test_partial_post_leaves_notification_toggles_untouched():
    """The sentinel+box pair exists only in the full page form. A partial SSR post — the kind
    other feature tests make — must keep skipping keys it does not name, exactly as before."""
    _ensure_admin()
    try:
        with TestClient(app) as c:
            _login(c)
            r = c.put(
                "/admin/api/v1/settings",
                json={"notify_enabled": False, "notify_signup_enabled": False},
            )
            assert r.status_code == 200
            saved = c.post(
                "/settings", data={"csrf_token": _csrf(c), "log_level": "INFO"},
                follow_redirects=False,
            )
            assert saved.status_code == 303
            payload = c.get("/admin/api/v1/settings").json()
            assert payload["effective"]["notify_enabled"] is False
            assert payload["effective"]["notify_signup_enabled"] is False
    finally:
        asyncio.run(reset_runtime_settings())
