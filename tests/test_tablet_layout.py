"""#219 commit 1: the tablet band, and a content column that gives wide tables room.

The admin UI had one width breakpoint (`max-width: 640px`) and a content column capped at 720 px at
every viewport, so an iPad at 768–1024 px got the desktop layout — the same column a 27-inch monitor
gets — and the desktop layout is what breaks there: the shared 12-column per-server table squeezed
instead of scrolling, and up to five stat tiles crammed across 720 px with their values wrapping.

Pinned here is the contract, not the rendering: the pages whose content is a wide table opt into a
wider column, the scroll wrapper now has a rule that makes it do something, and the tablet band
exists with the tile and graph behaviour in it. How it *feels* at 768 px is a human check — this
ticket deliberately does not claim a browser-side measurement.
"""
from __future__ import annotations

import os
import re

from fastapi.testclient import TestClient

from llm_router.main import app

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]

# The pages whose content is a wide table: the three sharing `_server_stats.html`, plus the model
# browser, the request log, model costs and the key list. The dashboard is the home page for a
# signed-in visitor (`GET /`), which is why `/` is here rather than in the narrow set.
WIDE_PAGES = {
    "/": "Dashboard",
    "/analytics": "Analytics",
    "/servers": "Servers",
    "/models": "Model Browser",
    "/requests": "Request log",
    "/model-costs": "Model Costs",
    "/keys": "Client Keys",
}
# Prose and form pages keep the 720 px measure: an input or a paragraph should not stretch to
# 1100 px just because a table on another page needed the room.
NARROW_PAGES = {"/settings": "Settings", "/users": "Users", "/profile": "Profile"}
# Signed-out pages, checked with a separate client: `/login` redirects to the dashboard once the
# session is authenticated, so it cannot be fetched from the logged-in client.
ANONYMOUS_PAGES = {"/login": "Sign in", "/": "One OpenAI-compatible endpoint"}


def _login(client: TestClient) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _css(client: TestClient) -> str:
    css = client.get("/static/style.css").text
    assert css, "the stylesheet is not served"
    return css


def test_wide_pages_opt_into_the_wider_content_column():
    with TestClient(app) as c:
        _login(c)
        for path, heading in WIDE_PAGES.items():
            page = c.get(path)
            assert page.status_code == 200, path
            assert heading in page.text, path
            assert '<main class="wide">' in page.text, f"{path} did not opt into the wide column"


def test_prose_and_form_pages_keep_the_reading_measure():
    """The hook is per-page, so widening the table pages cannot stretch a form to 1100 px."""
    with TestClient(app) as c:
        _login(c)
        for path, heading in NARROW_PAGES.items():
            page = c.get(path)
            assert page.status_code == 200, path
            assert heading in page.text, path
            assert '<main class="wide">' not in page.text, f"{path} should stay at 720 px"
            assert '<main class=""' in page.text, f"{path} lost the empty content class"


def test_signed_out_pages_keep_the_reading_measure():
    """The landing page is prose and the sign-in form is a form — neither takes the wide column.

    Checked without a session: `/login` and `/` both redirect to the dashboard once signed in.
    """
    with TestClient(app) as c:
        for path, marker in ANONYMOUS_PAGES.items():
            page = c.get(path)
            assert page.status_code == 200, path
            assert marker in page.text, path
            assert '<main class="wide">' not in page.text, f"{path} should stay at 720 px"


def test_the_wider_cap_is_a_ceiling_not_an_removal():
    css = _css(TestClient(app))
    assert "main { max-width: 720px" in css, "the default measure disappeared"
    assert "main.wide { max-width: 1100px; }" in css


def test_the_scroll_wrapper_now_has_a_rule_that_does_something():
    """#68 wrapped every `table.data` in `.table-scroll`, but `table.data` is `width: 100%`, so a
    table never exceeded its container and the wrapper scrolled nothing. Inside the wrapper the
    table takes its intrinsic width and at least the container's, which is what makes a wide table
    scrollable and still lets a narrow one fill the card."""
    css = _css(TestClient(app))
    rule = [line for line in css.splitlines() if line.startswith("main.wide .table-scroll > table.data")]
    assert rule, "no intrinsic-width rule for tables inside the scroll wrapper"
    assert "width: auto" in rule[0] and "min-width: 100%" in rule[0]
    # Scoped to the wide pages: the Settings tables stay `width: 100%` at the narrow measure.
    assert ".table-scroll > table.data" not in css.replace("main.wide .table-scroll > table.data", "")


def test_the_tablet_band_exists_between_the_phone_and_desktop_rules():
    """`max-width: 640px` was the only width breakpoint, so 641–1100 px had no rules of its own."""
    css = _css(TestClient(app))
    assert "@media (min-width: 641px) and (max-width: 1100px)" in css
    band = css.split("@media (min-width: 641px) and (max-width: 1100px)", 1)[1].split("}", 2)[0]
    # Two tiles per row rather than five crammed ones: half the row minus half the 0.75rem gap.
    assert ".stat" in band
    assert "calc(50% - 0.375rem)" in band


def test_the_last_hour_graph_still_spans_its_figure_at_the_wide_measure():
    """The graph SVG scales its height from its width, so a cap below the wide column's natural
    height binds and `xMidYMid meet` letterboxes the drawing inside a wider empty box — the graph
    would stop short of the figure it is drawn in."""
    css = _css(TestClient(app))
    base = [line for line in css.splitlines() if line.startswith(".graph svg")]
    wide = [line for line in css.splitlines() if line.startswith("main.wide .graph svg")]
    assert base and wide, "the graph lost one of its two rules"

    def cap_of(rule: str) -> float:
        found = re.search(r"max-height: (\d+(?:\.\d+)?)px", rule)
        assert found, rule
        return float(found.group(1))

    # The narrow measure is ~656 px inside the figure, whose natural height is ~186 px, so the
    # original cap never binds there either: it stays exactly as #120 shipped it.
    assert cap_of(base[0]) == 210, "the original cap was changed, and it never bound"
    natural_at_wide = (1100 - 40 - 24) * 170 / 600  # column minus main and figure padding
    assert cap_of(wide[0]) >= natural_at_wide, (
        "the wide cap binds, so the drawing letterboxes instead of spanning"
    )


def test_the_phone_breakpoint_is_untouched():
    """The ticket is about the band above the phone layout, not about changing the phone layout."""
    css = _css(TestClient(app))
    assert ".stat { min-width: 45%; }" in css
