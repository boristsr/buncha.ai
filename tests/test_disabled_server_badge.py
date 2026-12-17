"""#348: an engine the owner stopped says so on the Dashboard and Analytics, not only on Servers.

#245 settled that disabling does not touch the health status — a parked engine's tunnel agent stays
connected and keeps refreshing its model list, so disabling is not a connection cut. The Servers page
renders that correctly with a second badge beside the status (#124, #277, #289); the analytics rows
carried no enable flag at all, so the shared per-server table (#204) — Dashboard, Analytics and the
Servers stats table — rendered only `online`, and the 5-second poll (#120) repainted the same cell from
a payload that also carried no flag. Result, from the maintainer's report: a machine taken out of
rotation reads routable on two pages, and the operator has to open a third to find out.

These tests pin the four halves of the fix: the flag and the badge's two words travel in
`analytics.server_status` (and so through `server_rollup`), the shared component renders the badge with
its own poll hook, the payload keeps it through the refresh, and the legend says what it means. What
they do *not* change is the disable semantics themselves — #406 reversed what the switch does to
queued work, while the agent stays connected (#245), an admin may stop a server but never enable one
(#194), and a guard-stopped row cannot be enabled by hand (#277, #289).
"""
from __future__ import annotations

import asyncio
import html as html_lib
import os
import re
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.admin.engine_policy import disable_label, disable_note
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    GUARD_ENGINE_ADDRESS,
    GUARD_PRIVATE_ENGINE_URLS,
    ConnectMode,
    RequestLog,
    Server,
    ServerStatus,
    ServerUser,
    ShareScope,
    User,
    utcnow,
)
from buncha_ai.monitor import analytics
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

# #206's lists: the enable flag and the badge's words must stay out of both, or a grantee loses the
# one fact they need about a server they are routing to.
NOT_WITHHELD = ("enabled", "disabled_by_guard", "guard_reason", "disable_label", "disable_note")


def _pw(username: str) -> str:
    return f"{username}-pw-1234"


def _ensure_admin() -> int:
    async def _go() -> int:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                             is_admin=True)
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            return admin.id

    return asyncio.run(_go())


def _mk_user(username: str) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            user = User(username=username, password_hash=hash_password(_pw(username)))
            session.add(user)
            await session.commit()
            await session.refresh(user)
            return user.id

    return asyncio.run(_go())


def _login_as(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _login_admin(client: TestClient) -> None:
    _login_as(client, ADMIN_USER, ADMIN_PASS)


def _seed_server(owner_id: int, name: str, *, enabled: bool = True,
                 guard: str | None = None, reason: str | None = None) -> int:
    """A row out of rotation, exactly as a disable or a guard would have left it.

    The markers are written rather than reached through the switch: #277's marker would be released by
    the app's startup reconcile while the switch is on (which is `test_engine_guard_revocation.py`'s
    reason for driving the switch itself), whereas #289's has no release at all. Both are the state a
    badge has to describe, and neither needs the switch to be true first.
    """

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            srv = Server(
                owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                engine_url="http://127.0.0.1:1", status=ServerStatus.online, enabled=enabled,
                disabled_by_guard=guard, guard_reason=reason,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            assert srv.id is not None
            return srv.id

    return asyncio.run(_go())


def _seed_shared_server(owner_id: int, grantee_id: int, name: str) -> int:
    """A disabled server shared with somebody else, plus traffic on it (so withheld cells have a
    real number behind them rather than an empty window)."""

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            srv = Server(
                owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                engine_url="http://127.0.0.1:1", status=ServerStatus.online, enabled=False,
                max_concurrent=8, share_scope=ShareScope.specific,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            assert srv.id is not None
            session.add(ServerUser(server_id=srv.id, user_id=grantee_id))
            session.add(RequestLog(
                ts=utcnow() - timedelta(minutes=2), model_requested=name, model_resolved=name,
                user_id=owner_id, server_id=srv.id, status=200, latency_ms=900.0, ttft_ms=120.0,
                prompt_tokens=1000, completion_tokens=100,
            ))
            await session.commit()
            return srv.id

    return asyncio.run(_go())


def _status_row(user_id: int | None, is_admin: bool, sid: int) -> dict:
    async def _go() -> list[dict]:
        factory = get_session_factory()
        async with factory() as session:
            return await analytics.server_status(session, user_id=user_id, is_admin=is_admin)

    return next(s for s in asyncio.run(_go()) if s["id"] == sid)


def _rollup_row(user_id: int | None, is_admin: bool, sid: int) -> dict:
    async def _go() -> list[dict]:
        factory = get_session_factory()
        async with factory() as session:
            return await analytics.server_rollup(
                session, since=utcnow() - timedelta(hours=24), user_id=user_id, is_admin=is_admin,
                min_samples=3,
            )

    return next(s for s in asyncio.run(_go()) if s["id"] == sid)


def _badge(html: str, sid: int) -> dict:
    """The stats row's second badge: its label, its tooltip, and whether it is hidden.

    Read from the element the poll refreshes (`live-enabled-<id>`), because that is the whole point of
    #348 — the badge has to survive a repaint, and a markup assertion that reads a span with no id
    would not notice if the hook went missing.
    """
    i = html.index(f'id="live-enabled-{sid}"')
    start = html.rindex("<span", 0, i)
    attrs = html[start:html.index("</span>", i)]
    open_tag, label = attrs.split(">", 1)
    title = re.search(r'title="([^"]*)"', open_tag)
    return {
        "label": label,
        "title": html_lib.unescape(title.group(1)) if title else None,
        "hidden": open_tag.endswith(" hidden"),
    }


def _card_badge(html: str, sid: int) -> str | None:
    """The Servers card's badge tooltip, or None when the card renders no badge.

    Bounded to one card on purpose: a slice that ran to the end of the page would let a neighbouring
    card's badge answer for this one, which is exactly the confusion #204 exists to prevent.
    """
    head = html.index(f'</strong> <span class="muted">#{sid}</span>')
    start = html.rindex('class="card server-card server-row"', 0, head)
    nxt = html.find('class="card server-card server-row"', head)
    card = html[start:nxt if nxt != -1 else len(html)]
    m = re.search(r'class="status status-offline" title="([^"]+)">([a-z ]+)</span>', card)
    return html_lib.unescape(m.group(1)) if m else None


def _status_cell(html: str, sid: int) -> str:
    """The Status `<td>` as a reader reads it: the health label and the badge, in order."""
    i = html.index(f'id="live-status-{sid}"')
    row_start = html.rindex("<td", 0, i)
    cell = html[row_start:html.index("</td>", i)]
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", cell)).strip()


# --------------------------------------------------------------------------- the pages
def test_a_disabled_engine_carries_both_badges_on_the_dashboard():
    """The maintainer's report, closed: `online` and `disabled` on the same row, and the row says
    which of the two it is talking about."""
    admin_id = _ensure_admin()
    parked = _seed_server(admin_id, "badge-parked", enabled=False)
    running = _seed_server(admin_id, "badge-running")

    with TestClient(app) as c:
        _login_admin(c)
        body = c.get("/").text

    assert _status_cell(body, parked) == "online disabled"
    badge = _badge(body, parked)
    assert badge["label"] == "disabled"
    assert badge["hidden"] is False
    # The tooltip is the Servers page's sentence, not a new one: what out-of-rotation does (#406 cuts
    # the queue rather than draining it) and who can end it (#194).
    assert "disabled by its owner" in badge["title"]
    assert "only the request already running finishes on its own" in badge["title"]
    assert "drains" not in badge["title"], (
        "#124's word survived in a tooltip whose sentence the change was supposed to replace"
    )
    # An enabled server says nothing: the hook exists so the poll can speak, and the reader sees no
    # badge. An empty label is not a second badge reading as a state.
    assert _status_cell(body, running) == "online"
    assert _badge(body, running) == {"label": "", "title": None, "hidden": True}


def test_all_three_stat_pages_and_the_card_say_the_same_thing():
    """#204's rule, applied to the flag: one sentence per server, wherever it is rendered."""
    admin_id = _ensure_admin()
    sid = _seed_server(admin_id, "badge-agree", enabled=False)

    with TestClient(app) as c:
        _login_admin(c)
        dashboard = c.get("/").text
        servers = c.get("/servers").text
        analytics_page = c.get("/analytics?window=24").text

    sentences = [
        _badge(dashboard, sid)["title"],
        _badge(servers, sid)["title"],
        _badge(analytics_page, sid)["title"],
        _card_badge(servers, sid),
    ]
    assert len(set(sentences)) == 1, sentences
    # The admin owns this server, so none of the four says "only its owner can put it back" (#194's
    # clause belongs to a viewer who is not the owner, and nothing here is).
    assert "Only its owner can put it back in rotation" not in sentences[0]


def test_the_badge_names_which_stop_left_the_row_off():
    """Three stops, three labels, three fixes (#124, #277, #289).

    A switch-stopped row returns by itself when the switch returns; an address-stopped row waits for
    its owner to re-point the URL and enable it; a hand-stopped row waits for the hand. Reading
    `enabled: false` alone cannot tell them apart, which is why the marker column is a cause.
    """
    admin_id = _ensure_admin()
    hand = _seed_server(admin_id, "badge-hand", enabled=False)
    moved = _seed_server(admin_id, "badge-moved", enabled=False, guard=GUARD_ENGINE_ADDRESS,
                         reason="resolves to a blocked address (169.254.169.254)")

    # #277's marker is seeded after the app has booted: the startup reconcile releases every
    # `private_engine_urls` row while the switch is on — which is correct behaviour, and means a row
    # seeded with that marker beforehand would be rendered as enabled (the same trap
    # `test_engine_guard_revocation.py` documents for its cards).
    with TestClient(app) as c:
        guard = _seed_server(admin_id, "badge-guard", enabled=False,
                             guard=GUARD_PRIVATE_ENGINE_URLS)
        _login_admin(c)
        body = c.get("/").text

    labels = {sid: _badge(body, sid) for sid in (hand, guard, moved)}
    assert [labels[s]["label"] for s in (hand, guard, moved)] == ["disabled", "guard off",
                                                                  "address off"]
    assert "private-engine URL guard" in labels[guard]["title"]
    assert "cannot be enabled by hand" in labels[guard]["title"]
    assert "engine-address guard" in labels[moved]["title"]
    assert "Nothing puts this server back by itself" in labels[moved]["title"]
    # #289's reason is the address the guard saw, read off the row rather than re-resolved (#284).
    assert "resolves to a blocked address (169.254.169.254)" in labels[moved]["title"]
    # No badge reads like another one: each row says only its own cause.
    assert "disabled by its owner" not in labels[guard]["title"]
    assert "private-engine URL guard" not in labels[hand]["title"]


def test_the_legend_says_what_the_badge_means():
    """A badge nobody can read is a second thing to guess at, so the page names all three.

    #895 retired the shared paragraph under the table and moved these definitions into the `Status` column
    header — the figure the badges sit in — where they now quote each mark (`&#8220;disabled&#8221;`) rather
    than bold it. So the assertions read the causes, which is what the sentence promises and what survives
    either punctuation: a badge always names who stopped the server, and each one names a different one.
    """
    admin_id = _ensure_admin()
    _seed_server(admin_id, "badge-legend", enabled=False)

    with TestClient(app) as c:
        _login_admin(c)
        for path in ("/", "/servers", "/analytics?window=24"):
            body = c.get(path).text
            assert "names who stopped the server and why" in body, path
            assert "is its owner's switch" in body, path
            assert "the private-engine URL switch" in body, path
            assert "the engine-address guard" in body, path
            # The sentence that keeps the two statements apart: a disabled engine still reads online,
            # because disabling is not a connection cut (#245).
            assert "disabling leaves the health status alone" in body, path


# --------------------------------------------------------------------------- the poll
def test_the_dashboard_payload_carries_the_flag_and_the_badge_words():
    """Item 3: the 5-second refresh has to know, or it repaints the badge away every time."""
    admin_id = _ensure_admin()
    parked = _seed_server(admin_id, "poll-parked", enabled=False)
    running = _seed_server(admin_id, "poll-running")

    with TestClient(app) as c:
        _login_admin(c)
        row = next(s for s in c.get("/admin/api/v1/analytics/dashboard").json()["servers"]
                   if s["id"] == parked)
        live = next(s for s in c.get("/admin/api/v1/analytics/dashboard").json()["servers"]
                    if s["id"] == running)
        script = c.get("/static/dashboard.js").text

    assert row["enabled"] is False and row["disabled_by_guard"] is None
    assert row["disable_label"] == "disabled"
    # The payload's sentence is the same object the templates render, so the poll cannot drift from
    # the Servers page — #204's rule, in whichever page the operator happens to be reading.
    assert row["disable_note"] == disable_note(None, None, viewer_is_owner=True)
    assert disable_label(None) == "disabled"
    # Nothing to say about an enabled server: None, so the JS hides the badge rather than showing a
    # label of its own invention.
    assert live["enabled"] is True and live["disable_label"] is None
    assert live["disable_note"] is None
    # The apply() path, asserted as text because no browser runs here: the badge is refreshed beside
    # the status cell, off the payload's own two fields (#120's poll is tested the same way).
    assert 'getElementById("live-enabled-" + s.id)' in script
    assert "badge.hidden = true" in script and "badge.hidden = false" in script
    # A machine that comes back is emptied as well as hidden, so the row keeps no words about a
    # stop that has ended.
    assert 'badge.textContent = "";' in script and 'badge.removeAttribute("title");' in script


def test_the_enabled_row_renders_the_hook_the_poll_needs():
    """The badge is rendered and hidden rather than absent, so a machine that leaves rotation while
    the page is open can be spoken about without a reload — and the wording stays out of the script."""
    admin_id = _ensure_admin()
    sid = _seed_server(admin_id, "badge-hook")

    with TestClient(app) as c:
        _login_admin(c)
        body = c.get("/").text

    assert f'id="live-enabled-{sid}" hidden></span>' in body
    assert f'id="live-status-{sid}"' in body  # the status hook, unchanged (#115, #120)
    assert 'src="/static/dashboard.js"' in body
    # The script carries no copy of a disable sentence.
    assert "finishes on its own" not in c.get("/static/dashboard.js").text


# --------------------------------------------------------------------------- #206
def test_a_grantee_sees_the_badge_and_still_not_the_owners_figures():
    """The flag is not a leak: a grantee already sees this badge on the Servers page (#194 renders it
    for a server they do not own), and it is the one fact they need before routing to that machine."""
    peer_name = f"peer-{uuid.uuid4().hex[:8]}"
    grant_name = f"grant-{uuid.uuid4().hex[:8]}"
    peer, grant = _mk_user(peer_name), _mk_user(grant_name)
    sid = _seed_shared_server(peer, grant, f"peer-parked-{uuid.uuid4().hex[:8]}")

    row = _status_row(grant, False, sid)
    assert row["owned"] is False
    for key in analytics.OWNER_ONLY_SERVER_FIELDS:
        assert row[key] is None, key
    # Present rather than nulled (#206). `disabled_by_guard`/`guard_reason` are None here because this
    # row was stopped by a hand and has no guard — the row's own value, not a withheld figure.
    for key in NOT_WITHHELD:
        assert key in row, key
    assert row["enabled"] is False and row["disable_label"] == "disabled"
    assert row["disable_note"] is not None
    # The #194 clause is the grantee's own view, not the owner's: they cannot put it back, and an
    # admin cannot either.
    assert "Only its owner can put it back in rotation" in row["disable_note"]

    rollup = _rollup_row(grant, False, sid)
    for key in analytics.WINDOWED_SERVER_FIELDS:
        assert rollup[key] is None, key
    assert rollup["enabled"] is False

    with TestClient(app) as c:
        _login_as(c, grant_name, _pw(grant_name))
        body = c.get("/").text

    assert _status_cell(body, sid) == "online disabled"  # the badge is shared, the numbers are not
    assert _badge(body, sid)["label"] == "disabled"
    assert "not shown to you" in body                    # capacity and load stay withheld (#206)
    assert "*" in body                                   # and the windowed cells read `*`, not zero
    assert peer_name in body                             # #489: the owner's name is the grantee's


def test_the_flag_stays_out_of_both_withheld_field_lists():
    """A grantee who loses `enabled` loses the one fact they route by, so neither list may take it."""
    for key in NOT_WITHHELD:
        assert key not in analytics.OWNER_ONLY_SERVER_FIELDS, key
        assert key not in analytics.WINDOWED_SERVER_FIELDS, key
    # `server_rollup` spreads `server_status`, so the flag flows into the windowed rows too.
    admin_id = _ensure_admin()
    sid = _seed_server(admin_id, "badge-flow", enabled=False, guard=GUARD_ENGINE_ADDRESS)
    assert _rollup_row(admin_id, True, sid)["disable_label"] == "address off"
