"""#808: the Unsupported routes tile draws a persistent underline it does not earn.

The dashboard's stat tiles are boxes, and one of them is a link: #762 made the whole Unsupported
routes tile a click target. The stylesheet sets `text-decoration: none` on the anchor and a hover rule
that underlines `.stat-value`, but the user agent's default underline on `a` reaches descendants those
two rules never mention — the line in the maintainer's screenshot sits under `.stat-label`, a `<span>`
the stylesheet decorates by nothing, and there is no global `a` reset on the page to stop it. The tile
reads as inline prose that happens to sit in a box instead of a statistic that happens to be clickable.

Pinned here is the stylesheet contract the ticket's acceptance asks for, in the static shape this
repo's layout tests already write: the cancel rule covers the descendants, the hover underline exists,
and it has a keyboard twin — a link whose only affordance appears under the pointer is invisible to a
keyboard user. How it *looks* in a browser is a screenshot check, not this file.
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
    """The cancel rule must name the descendants, not just the anchor.

    `text-decoration: none` on `a.stat-link` alone is what shipped and failed: the UA default reaches
    the tile's spans, which no rule mentioned. A rule that cancels decoration on every descendant is
    the one that keeps the line from coming back.
    """
    css = _css()
    rule = [line for line in css.splitlines()
            if line.startswith("a.stat-link, a.stat-link *")]
    assert rule, "no descendant-cancel rule for the stat tile's decoration"
    assert "text-decoration: none" in rule[0], rule[0]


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