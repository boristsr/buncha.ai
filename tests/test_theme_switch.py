"""Light/dark theme switch (#153).

The theme resolves in three tiers: an explicit per-browser choice (localStorage ``lr-theme``,
carried onto ``<html data-theme>`` by a head bootstrap script) beats the browser's
``prefers-color-scheme`` (CSS media query), which beats the dark default token set (``:root``).
These tests pin the server side of that contract: the bootstrap runs before the stylesheet so
the page never flashes, the toggle control is rendered on every page with its cycle wiring, the
CSS encodes all three tiers, and the colors that used to hardcode dark assumptions are
tokenized so the light palette can override them.

Both scripts were inline blocks until #281 moved them into ``/static``, so the two halves of the
contract are asserted where they now live: the page for the load order (which is the no-flash
behaviour) and the served files for the code itself.
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from llm_router.main import app


def test_theme_contract() -> None:
    with TestClient(app) as c:
        page = c.get("/login")
        assert page.status_code == 200
        html = page.text

        # Bootstrap resolves the stored theme before the stylesheet is applied (no flash) and
        # flags the document html.js so CSS reveals the toggle control. #281 moved it out of the
        # template, so what the page owns is the load order — that order *is* the behaviour, since a
        # script blocks parsing where it sits and the theme must be set before the CSS is applied.
        assert html.index("/static/theme.js") < html.index("/static/style.css")
        bootstrap = c.get("/static/theme.js").text
        assert 'localStorage.getItem("lr-theme")' in bootstrap
        assert 'document.documentElement.classList.add("js")' in bootstrap
        # The control is server-rendered in the base topbar (every page, public ones too) ...
        assert 'id="theme-toggle"' in html
        # ... with its Auto -> Light -> Dark cycle wiring shipped by base.js, loaded with the rest of
        # the chrome on every page.
        chrome = c.get("/static/base.js").text
        assert 'localStorage.setItem("lr-theme"' in chrome
        assert 'removeAttribute("data-theme")' in chrome

        css = c.get("/static/style.css").text
        # All three resolution tiers are encoded: the dark default, the media-query
        # auto-detect guarded against an explicit dark choice, and the attribute overrides.
        assert "color-scheme: dark" in css
        assert "@media (prefers-color-scheme: light)" in css
        assert ':root:not([data-theme="dark"])' in css
        assert ':root[data-theme="light"]' in css
        # The toggle is hidden without JS — auto-detect is the no-JS path.
        assert "html.js .theme-toggle" in css
        # The light palette exists exactly twice (media block + attribute block) — counting the
        # declarations only, since the media query header itself contains "color-scheme: light".
        assert css.count("color-scheme: light;") == 2
        # ... and the dark-assumption colors are tokenized: each dark-only color appears
        # exactly once in the file — as its token definition in :root — never raw in a rule.
        assert "rgba(255,255,255," not in css
        assert "rgba(79,140,255," not in css
        assert css.count("#0b0d11") == 1  # the --well token
        assert css.count("#d7e0ff") == 1  # the --cmd-fg token
        assert css.count("#ffb347") == 1  # the --warn token
        for token in (
            "--overlay-rgb",
            "--accent-rgb",
            "--well",
            "--cmd-fg",
            "--warn",
            "--scrim",
            "--sh-bar",
            "--sh-pop",
            "--sh-lift",
            "--sh-card",
        ):
            assert token in css
