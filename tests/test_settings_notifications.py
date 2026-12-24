"""#144: a dedicated Notifications section on the Settings page.

The notify_* knobs leave the routing/system run-on and get their own card: plain-words
checkboxes (the bus's own on/off plus one per event type) for the basics, and the two provider
fields — who is turned off by name, and which servers receive server-scoped events — on the card
itself. #251 moved the tuning knobs (cadence, storm guard, spike thresholds) out of a nested
collapse inside this card and into the page-level Advanced card; #1124 reshaped the tier per card and
gave the numbers back a collapse of their own on this card, so the notification group follows
the same rule as every other group: switches stay, constants go into the card's own Advanced. The toggles post through the
*unchanged* settings_update loop via sentinel+checkbox pairs: a hidden "false" precedes the box and
starlette's form[key] yields the later value, so a full-page Save stores an unchecked box as false,
while partial SSR posts (as other feature tests make) keep touching only the keys they name.

#343 renamed the first checkbox and rewrote its help: "All notifications" read as a select-all of the
event rows below it, and "(master switch)" / "here or in the environment" were implementation talk and
a stale instruction — the switch is the bus's on/off, and Gotify is configured on this card (#325).
The `notify_enabled` key, its env fallback and the bus check in notify/manager.py are untouched.

#390 added the card's one missing affordance: *Send a test*, which probes every provider directly and
answers per provider, and a warning line naming a saved Gotify URL that will never deliver. The URL
half is the point of the section. Gotify's own application screen shows the address of its **web page**
(`https://host/#/applications`), that shape passes every rule #325's write enforces — those rules are
about the app token reaching the log, not about the request arriving — so it saves cleanly and then
fails every notification as a 404 in a log the operator never opens. A mis-pointed channel and a
working one looked identical from this page, which is what the card now refuses to let happen.
"""
from __future__ import annotations

import asyncio
import os
from urllib.parse import urlencode

import httpx
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models, notify, settings_catalog
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import User
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import reset_runtime_settings

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

TOGGLES = ("notify_enabled", "notify_status_enabled", "notify_spike_enabled", "notify_signup_enabled")
# #251 split the card's old nested collapse in two and #1124 gave the tuning numbers back a collapse
# of their own on the card: the numbers sit in `settings-advanced-notifications`, the two provider
# fields stay in the card's own table above it.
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
    # into named group cards): no notify_* knob appears inside a routing card. #251 moved the
    # tuning numbers off the card into a page-level tier; #1124 gave them back to the card's own
    # collapse, still above every routing card, so the region to measure is the cards themselves.
    cards_start, cards_end = _routing_cards(html)
    assert "notify_" not in html[cards_start:cards_end]


def test_tuning_numbers_are_collapsed_and_remembered_and_the_fields_stay_on_the_card():
    """#144 put these nine keys in a collapsed block inside the card; #251 moved the seven numbers
    into a page-level Advanced card; #1124 gave them back to a collapsed block inside this card
    (`settings-advanced-notifications`), collapsed by default and remembering its state per browser
    on the same localStorage contract the server-card subsections use.

    What the card keeps above the collapse is the two provider fields: "who gets told" is setup an
    operator reads while they are on this card (#251's answer), and the numbers are tuning below it.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        html = c.get("/settings").text
        # #219: this page used to carry its own copy of the remember-state script. The contract now
        # arrives with the shared ui.js, which binds every `details[data-section]` on the page.
        script = c.get("/static/ui.js").text
    assert 'src="/static/ui.js"' in html
    assert "lr-section:" in script

    notify_at = html.find("<h2>Notifications</h2>")
    assert notify_at != -1
    # The two fields an operator reads beside the switches, in the card's own table.
    collapsed_at = html.find('data-section="settings-advanced-notifications"')
    assert collapsed_at != -1 and notify_at < collapsed_at, \
        "the card's collapse is missing or misplaced"
    for key in SETUP:
        pos = html.find(f'name="{key}"')
        assert notify_at < pos < collapsed_at, key
    # The numbers, inside the collapsed block that remembers its state.
    end = html.find("</details>", collapsed_at)
    assert end != -1
    for key in TUNING:
        pos = html.find(f'name="{key}"')
        assert collapsed_at < pos < end, key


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


# --------------------------------------------------------------------------- #390: the channel can be asked
# The address Gotify's own application screen displays — the *web page* for the application, not the
# API the router dials. It is the value that started the ticket, pasted off that screen by an operator
# with nothing wrong in their intent.
WEB_PAGE_URL = "https://gotify.test/#/applications"
API_URL = "https://gotify.test"


def _save(client: TestClient, **values) -> None:
    """The page's own write: a partial post naming just these keys, following the redirect back to
    the page so the flash that the save produced is in the returned HTML."""
    r = client.post("/settings", data={"csrf_token": _csrf(client), **values})
    assert r.status_code == 200  # 303 to /settings, then the page carrying the flash


def test_the_card_asks_whether_the_channel_delivers():
    """A card that configures a channel has to be able to ask whether it works (#390).

    The button is the whole ticket: without it, "did my alert get through" has one answer available
    — a log line nobody opens. The answer text is asserted too, because the four outcomes are four
    different diagnoses and an operator who is told only "no" cannot act on it.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        html = c.get("/settings").text
        start = html.index("<h2>Notifications</h2>")
        card = html[start:html.index("</section>", start)]
        assert "Send a test notification" in card
        assert 'action="/settings/notify/test"' in html  # the form itself, outside the settings form
        for outcome in ("sent", "skipped", "disabled", "failed"):
            assert outcome in card
        # The honest caveat: this is not a rehearsal of a real alert, and the card must not imply it is.
        assert "it is not a rehearsal of a real alert" in card
        # A clean deployment gets no warning line — the absence is the state that proves it is clean.
        assert "Alerts are not reaching this address" not in card


def test_a_gotify_url_aimed_at_the_web_page_is_named_on_the_card_and_on_the_save():
    """The shape #325's write does not refuse, because that guard asks about the token in the log,
    not about the request arriving (#390).

    `https://host/#/applications` saves cleanly on both surfaces: `validate_notify_url` refuses a
    query string, userinfo, a missing scheme and a missing host, and says nothing about a fragment.
    A fragment is not a path, so `{url}/message` is still the web root — every notification dies as
    `Gotify answered 404 Not Found for https://host/`, or worse, quietly "succeeds" at a root that
    answers 2xx. Nothing is rewritten: this is the operator's address to fix, so the page says where
    it goes wrong and what to save instead.
    """
    _ensure_admin()
    try:
        with TestClient(app) as c:
            _login(c)
            # It really does save cleanly — that is what makes this a bug report and not a typo.
            assert c.put("/admin/api/v1/settings", json={"notify_gotify_url": WEB_PAGE_URL}).status_code == 200
            html = c.get("/settings").text
            start = html.index("<h2>Notifications</h2>")
            card = html[start:html.index("</section>", start)]
            assert "Alerts are not reaching this address" in card
            assert "#/applications" in card  # the shape, quoted back so it is recognisable
            assert "https://gotify.test" in card  # and the address that would deliver
            # The warning is the warn flash style, so it is the colour that means "act on this".
            assert 'class="flash flash-warn"' in card

            # Saving it through the page also says so, in the same words, on the way back.
            _save(c, notify_gotify_url=WEB_PAGE_URL)
            flash = c.get("/settings").text
            assert "ends in the fragment" in flash
            assert "nothing is delivered" in flash

            # …and a later Save of something unrelated does not repeat it, because the page posts
            # every visible field on every Save: warning on the posted value would nag on an edit
            # that did not touch this field, while the card above carries the fact persistently. The
            # card's own line is the one remaining mention.
            _save(c, log_level="INFO")
            again = c.get("/settings").text
            assert again.count("ends in the fragment") == 1
            assert "log_level" in again  # the unrelated save did go through, with its own flash
    finally:
        asyncio.run(reset_runtime_settings())


def test_the_send_test_button_answers_for_each_provider_separately(monkeypatch):
    """A channel that would refuse to send has to answer *skipped*, not *sent* (#390).

    The provider's `send` reports "no URL", "no app token" and "an undecryptable token" by logging
    one line and returning without raising — correct for a bus that must not raise per event, and
    indistinguishable from success to anything watching from outside. The route therefore asks each
    provider whether it *would* send before asking it to, and this test is the difference: with the
    URL saved and the token left empty, a `dispatch`-based button would have reported `gotify: sent`
    over a channel that never dialled.
    """
    _ensure_admin()
    try:
        with TestClient(app) as c:
            _login(c)
            _save(c, notify_gotify_url=API_URL)
            page = c.post("/settings/notify/test", data={"csrf_token": _csrf(c)}).text
            assert "gotify: skipped: no app token is set" in page
            assert "log: sent" in page  # the other provider is still reached, and does answer
            assert 'class="flash flash-error"' in page
            assert "Nothing was delivered" in page

            # The master switch is a different answer from a skip, and the operator has to be able
            # to tell "I turned it all off" from "this channel is misconfigured".
            _save(c, notify_enabled="false")
            page = c.post("/settings/notify/test", data={"csrf_token": _csrf(c)}).text
            assert "log: disabled: notifications are off" in page
            assert "gotify: disabled: notifications are off" in page

            # A channel that really is wired says so, over the same seam production uses: the
            # provider's transport is what tests substitute, and nothing else about the send moves.
            _save(c, notify_enabled="true", notify_gotify_token="app-token-123")
            seen: list[str] = []

            def record(request: httpx.Request) -> httpx.Response:
                seen.append(str(request.url))
                return httpx.Response(200, json={"id": 1})

            provider = next(p for p in notify.get_manager().providers() if p.name == "gotify")
            monkeypatch.setattr(provider, "_transport", httpx.MockTransport(record))
            page = c.post("/settings/notify/test", data={"csrf_token": _csrf(c)}).text
            assert "gotify: sent" in page, page
            assert seen == ["https://gotify.test/message"]  # the real endpoint, not the web page
            assert "channels are wired" in page
            assert 'class="flash flash-success"' in page
    finally:
        asyncio.run(reset_runtime_settings())

