"""#144: a dedicated Notifications section on the Settings page.

The notify_* knobs leave the routing/system run-on and get their own card: plain-words
checkboxes (the bus's own on/off plus one per event type) for the basics, and the two provider
fields — who is turned off by name, and which servers receive server-scoped events — on the card
itself. #251 moved the tuning knobs (cadence, storm guard, spike thresholds) out of a nested
collapse inside this card and into the page-level Advanced card, so the notification group follows
the same rule as every other group: switches stay, constants go. The toggles post through the
*unchanged* settings_update loop via sentinel+checkbox pairs: a hidden "false" precedes the box and
starlette's form[key] yields the later value, so a full-page Save stores an unchecked box as false,
while partial SSR posts (as other feature tests make) keep touching only the keys they name.

#343 renamed the first checkbox and rewrote its help: "All notifications" read as a select-all of the
event rows below it, and "(master switch)" / "here or in the environment" were implementation talk and
a stale instruction — the switch is the bus's on/off, and Gotify is configured on this card (#325).
The `notify_enabled` key, its env fallback and the bus check in notify/manager.py are untouched.
"""
from __future__ import annotations

import asyncio
import os
from urllib.parse import urlencode

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router import models, settings_catalog
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import User
from llm_router.security import hash_password
from llm_router.settings_runtime import reset_runtime_settings

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]

TOGGLES = ("notify_enabled", "notify_status_enabled", "notify_spike_enabled", "notify_signup_enabled")
# #251 split the card's old nested collapse in two: the tuning numbers joined the page-level Advanced
# card, and the two provider fields stayed on the card itself.
TUNING = (
    "notify_check_interval_s", "notify_rate_limit_per_min", "notify_spike_window_s",
    "notify_spike_factor", "notify_spike_min_rpm", "notify_spike_cooldown_s",
    "notify_gotify_priority",
)
SETUP = ("notify_disabled_providers", "notify_servers")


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


def _routing_cards(html: str) -> tuple[int, int]:
    """The span of the routing group cards, excluding the Advanced card that follows them.

    #205 gave each routing group its own `<h2>` card; #251 moved whole groups into one collapsed
    Advanced card at the bottom, where their heading becomes an `<h3>`. So the cards are everything
    from the first routing `<h2>` up to the Advanced card's `<h2>` — the region a notification knob
    must never appear inside (#144).
    """
    start = min(
        pos
        for _n, t, _b, _k in settings_catalog.ROUTING_GROUPS
        for pos in (html.find(f"<h2>{t.replace('&', '&amp;')}</h2>"),)
        if pos != -1
    )
    advanced = html.find("<h2>Advanced</h2>")
    return start, advanced if advanced != -1 else len(html)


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
    for words in ("Enable Notifications", "Server status changes", "Traffic spikes",
                  "New signups awaiting approval"):
        assert words in html
    # #343: the switch is the bus's on/off, not a select-all of the event rows underneath it.
    assert "All notifications" not in html
    for key in TOGGLES + SETUP + TUNING:
        assert f'name="{key}"' in html
    # Each toggle posts as a checkbox pair: hidden "false" sentinel, then the box itself.
    for key in TOGGLES:
        assert html.count(f'name="{key}" value="false"') == 1
        assert html.count(f'name="{key}" value="true"') == 1
    # The notify_* rows moved out of the routing/system run-on entirely (#205 split that run-on
    # into named group cards): no notify_* knob appears inside a routing card. #251 then moved the
    # tuning numbers into the page-level Advanced card, which sits after every routing card, so the
    # region to measure is the cards themselves and not the tail of the page.
    cards_start, cards_end = _routing_cards(html)
    assert "notify_" not in html[cards_start:cards_end]


def test_tuning_numbers_are_collapsed_and_remembered_and_the_fields_stay_on_the_card():
    """#144 put these nine keys in a collapsed block inside the card; #251 moved the seven numbers
    into the page-level Advanced card, which is collapsed by default and remembers its state per
    browser on the same localStorage contract the server-card subsections use.

    What the card keeps is the two provider fields, rendered on the card itself rather than behind a
    nested collapse: with the numbers gone there is nothing left in that block to collapse, and
    "who gets told" is setup an operator reads while they are on this card (#251's answer).
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        html = c.get("/settings").text
        # #219: this page used to carry its own copy of the remember-state script. The contract now
        # arrives with the shared ui.js, which binds every `details[data-section]` on the page.
        script = c.get("/static/ui.js").text
    assert 'data-section="notifications-advanced"' not in html, "the card no longer nests its own collapse"
    assert 'src="/static/ui.js"' in html
    assert "lr-section:" in script

    advanced_at = html.find("<h2>Advanced</h2>")
    assert advanced_at != -1
    # The two fields an operator reads beside the switches, above every routing card.
    for key in SETUP:
        assert html.find(f'name="{key}"') < advanced_at
    # The numbers, inside the collapsed tier that remembers its state.
    collapsed_at = html.find('data-section="settings-advanced"')
    assert advanced_at < collapsed_at, "the tier is not a collapsed details block"
    for key in TUNING:
        assert html.find(f'name="{key}"') > collapsed_at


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


# --------------------------------------------------------------------------- #343: the card's wording
def test_the_switch_is_worded_as_the_bus_on_off_and_gotify_is_configured_here():
    """Two sentences of Settings copy that misled an operator (#343).

    "All notifications (master switch)" read as a select-all of the per-event rows underneath it, and
    the card's intro sent operators to shell variables for Gotify's URL and token — which #325 made
    fields on this very card. The `notify_enabled` key, its env fallback and the bus check in
    notify/manager.py are untouched; only the words moved.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        html = c.get("/settings").text
    start = html.index("<h2>Notifications</h2>")
    intro = html[start:html.index("</section>", start)]
    assert "Enable Notifications" in intro
    assert "the bus's own on/off" in intro  # what the box actually gates, in page words
    assert "filled in on this card" in intro  # Gotify is configured here (#325)
    assert "here or in the environment" not in intro  # the old instruction is gone
    assert "Reset falls back to the environment default" in intro  # the fallback stays true
    help_text = settings_catalog.NOTIFICATION_HELP["notify_enabled"]
    assert "master switch" not in help_text.lower()  # implementation talk belongs in code comments
    assert "no provider is called at all" in help_text
