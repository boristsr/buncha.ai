"""#808: the Unsupported routes tile's underline is hover-only, and the UA default cannot reach it.

The dashboard's stat tiles are boxes, and one of them is a link: #762 made the whole Unsupported routes
tile a click target. The tile drew a persistent underline under its label, and the mechanism the ticket
body proposed was wrong. A real Chromium measured the shipped tile and reported `a.stat-link -> none,
label -> none`: the anchor's `text-decoration: none` (#762) already cancels the user agent's default
across the whole subtree, because a text decoration propagates from the ancestor rather than being
inherited by a child. What reproduces the screenshot is a stale stylesheet — one that loses the tile's
`display: flex` as well, which is what puts the value and the label on a single line.

So what is pinned here is the contract the tile owes its readers, in the static shape this repo's layout
tests already write: the anchor cancels decoration and the cancel is repeated on the descendants as a
defence against a future rule that re-decorates one of them, the hover underline exists, and it has a
keyboard twin — a link whose only affordance appears under the pointer is invisible to a keyboard user.
How it *looks* in a browser is a screenshot check, not this file.
"""
from __future__ import annotations

import os

from fastapi.testclient import TestClient

from buncha_ai.main import app

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


def _login(client: TestClient) -> None:
    client.get("/login")
    assert client.post(
        "/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                        "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    ).status_code == 303


def _css() -> str:
    with TestClient(app) as client:
        css = client.get("/static/style.css").text
    assert css, "the stylesheet is not served"
    return css


def test_the_dashboard_still_serves_the_linked_tile():
    """The contract needs a subject: the Unsupported routes tile is the one stat tile that is a link."""
    with TestClient(app) as client:
        _login(client)
        html = client.get("/").text
    assert 'class="stat-link"' in html, "the linked tile is gone, and this file's subject moved"


def test_the_ua_underline_cannot_reach_a_descendant_of_the_stat_tile():
    """The cancel is repeated on the descendants; the anchor's own rule is what does the work.

    Chromium measured this tile and the label span already reports `text-decoration-line: none`, because
    the anchor's `text-decoration: none` propagates to the subtree rather than being inherited. This rule
    is therefore a defence, not a repair: it cancels decoration a second time, so a future rule that
    re-decorates one of these spans cannot bring the line back. The assertion below pins that the
    selector still names the descendants — the anchor's own rule is a separate line, checked elsewhere.
    """
    css = _css()
    rule = [line for line in css.splitlines()
            if line.startswith("a.stat-link, a.stat-link *")]
    assert rule, "no descendant-cancel rule for the stat tile's decoration"
    assert "text-decoration: none" in rule[0], rule[0]


def test_the_anchor_still_cancels_its_own_decoration():
    """The rule that actually does the work, pinned separately.

    Measured in Chromium on the shipped tile: the anchor reports `none`, and so does its label span. The
    descendant-cancel rule beside it is a defence against a future re-decoration; this one is what keeps
    the UA's default link underline off the tile today. Losing it is what would put the line back.
    """
    css = _css()
    rule = [line for line in css.splitlines()
            if line.startswith("a.stat-link {") and "text-decoration: none" in line]
    assert rule, "the stat tile's anchor no longer cancels its own decoration"


def test_the_hover_underline_exists_and_has_a_keyboard_twin():
    """The affordance stays, and it is not pointer-only.

    The hover rule is the one #762's pattern recorded; the ticket's acceptance adds the keyboard half,
    because a link whose only affordance appears under the pointer is invisible to a keyboard user.
    Both name the value, which is the figure the tile exists to show.
    """
    css = _css()
    underline = [line for line in css.splitlines()
                 if "a.stat-link:hover" in line and "text-decoration: underline" in line]
    assert underline, "the hover underline is gone"
    focus = [line for line in css.splitlines()
             if "a.stat-link:focus-visible" in line and "text-decoration: underline" in line]
    assert focus, "the hover underline has no keyboard twin"