"""Public landing page + instance branding (#45).

Anonymous visitors to `/` get a sales-pitch landing page (login / sign-up entry points, a repo
link, and image placeholders) instead of being bounced to the login form. An admin can set a
`server_name` (shown before the project name in the header and on the landing page) on the
Settings page. The repository link is a fixed source constant (#73), not an instance setting.
"""
from __future__ import annotations

import asyncio
import os

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.config import REPO_URL, get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import User
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import reset_runtime_settings

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

# Code defaults (env_file is disabled in conftest). The repo link is a fixed source constant.
DEFAULT_REPO = REPO_URL
TAGLINE = "One endpoint, two doors — OpenAI-compatible and Anthropic Messages — in front of all your inference engines."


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


def _set_branding(client: TestClient, **values: str) -> None:
    data = {"csrf_token": _csrf(client), **values}
    r = client.post("/settings", data=data, follow_redirects=False)
    assert r.status_code == 303


def _brand(text: str) -> str:
    """The inner HTML of the header brand anchor."""
    return text.split('<a class="brand"', 1)[1].split("</a>", 1)[0]


# --------------------------------------------------------------------------- landing page

def test_anonymous_root_renders_landing_page():
    """An anonymous visitor to `/` gets the landing page (200), not a redirect to /login."""
    with TestClient(app) as c:
        r = c.get("/")
    assert r.status_code == 200
    assert TAGLINE in r.text
    assert "What it does" in r.text
    # Login / sign-up entry points are present on the page body, not just the side nav.
    assert 'href="/login"' in r.text
    assert 'href="/signup"' in r.text
    assert "Log in" in r.text
    assert "Create an account" in r.text


def test_landing_page_links_the_project_repo_by_default():
    with TestClient(app) as c:
        r = c.get("/")
    assert DEFAULT_REPO in r.text
    assert "View the project repository" in r.text


def test_landing_repo_link_is_a_button():
    """#69: the repo link renders as a button, matching Log in / Create an account."""
    with TestClient(app) as c:
        html = c.get("/").text
    idx = html.find(DEFAULT_REPO)
    assert idx != -1
    anchor = html.rfind("<a", 0, idx)
    tag = html[anchor:idx]
    assert 'class="btn landing-repo"' in tag


def test_logged_out_side_nav_has_home_link():
    """The logged-out drawer nav exposes a Home link back to the landing page (#67)."""
    with TestClient(app) as c:
        html = c.get("/login").text
    nav = html.split('<aside class="sidenav">', 1)[1].split("</aside>", 1)[0]
    assert 'href="/"' in nav
    assert ">Home<" in nav
    # Sign in / sign up are still there alongside it.
    assert 'href="/login"' in nav
    assert 'href="/signup"' in nav


def test_landing_page_has_image_placeholders_with_alt_text():
    """Screenshot boxes carry the alt text describing what each image will show."""
    with TestClient(app) as c:
        r = c.get("/")
    assert "img-placeholder" in r.text
    for alt in (
        "Dashboard: live server status",
        "Virtual models: an ordered model pool",
        "Servers: register a tunnel server",
        "Analytics: request usage broken down by user",
    ):
        assert alt in r.text


def test_landing_page_has_animated_background():
    """#77: the landing page renders a behind-content animated background — a dense node-link
    network (varied-size nodes + wires + data-flow orbs on a subset of edges), filled geometric
    shapes, and soft radial-gradient glows, in the app's blue accent — landing-only, with motion
    gated behind prefers-reduced-motion."""
    with TestClient(app) as c:
        html = c.get("/").text
    # The background layer and its geometry are present and hidden from assistive tech.
    assert 'class="landing-bg"' in html
    assert 'aria-hidden="true"' in html
    assert 'class="landing-geo"' in html
    assert "landing-glow" in html
    # #813: the shared topbar's locale flag is an inline SVG with `<rect>` and `<circle>` in
    # `base.html`, so it appears on every page. The geometry rules below are about the landing
    # background's own artwork (#77), not the chrome around it — reading the whole page would let
    # the flag trip the no-rect rule and inflate the node counts.
    bg = html.split('class="landing-bg"', 1)[1].split("</div>", 1)[0]
    # Dense network: many nodes (cores + halos) and many wires, plus the data-flow orb layer.
    assert bg.count("<circle") >= 30
    assert bg.count("<line") >= 50
    assert 'class="geo-flow"' in bg
    # Orbs were reduced to a subset of the wires (18 of 36) to cut per-frame paint.
    assert 12 <= bg.count('pathLength="100"') <= 20
    assert bg.count('pathLength="100"') < bg.count("<line")
    # Trails were removed (they looked off and cost extra animated lines).
    assert 'class="geo-trail"' not in bg
    # Halos are a gradient def, not a blur filter.
    assert "<radialGradient" in bg and 'id="haloGrad"' in bg
    # Nodes have a clear size hierarchy: large hubs and small minor nodes.
    assert '<circle cx="430" cy="420" r="19"' in bg   # a large hub core
    assert '<circle cx="300" cy="90" r="5"' in bg     # a tiny minor-node core
    # Filled shapes (triangles + hexagon); the old wireframe boxes are gone.
    assert bg.count("<polygon") >= 3
    assert "<rect" not in bg
    # Landing-only: the login page has no animated background layer.
    with TestClient(app) as c:
        assert "landing-bg" not in c.get("/login").text

    # CSS: static geometry styles are always present, and the motion lives inside a
    # prefers-reduced-motion: no-preference media query (so opting out keeps shapes visible but
    # static and hides the flow orbs).
    css = TestClient(app).get("/static/style.css").text
    assert ".landing-geo .node-cores circle { fill:" in css
    assert ".landing-geo .node-halos circle { fill: url(#haloGrad)" in css   # gradient, not blur
    assert ".landing-geo .geo-flow line {" in css          # orb hidden (opacity 0) by default
    assert ".landing-hero, .landing-features, .landing-shots { position: relative; z-index: 1; }" in css
    assert "@keyframes landing-geo-drift" in css
    assert "@keyframes landing-node-pulse" in css
    assert "@keyframes landing-flow" in css
    # Palette: the background reuses the app's blue accent (--accent); no separate green theme.
    assert "--landing-accent" not in css
    assert "background: #000" not in css
    assert ".landing-geo .node-cores circle { fill: var(--accent)" in css
    assert ".landing-geo .geo-edges line { stroke: var(--accent)" in css
    # glow-a takes its blue from the theme token (#153); the dark palette defines that token as
    # the app's blue, so the #77 palette intent (blue accent, no separate green theme) still holds.
    assert "rgba(var(--accent-rgb), 0.20)" in css          # blue glow-a, themed via --accent-rgb
    assert "--accent-rgb: 79,140,255" in css               # dark default = the app's blue
    assert "rgba(126,86,255,0.15)" in css                  # purple glow-b
    # Perf: the expensive blur filters are gone (gradients replace them).
    assert "blur(7px)" not in css
    assert "blur(34px)" not in css
    gate = css.index("@media (prefers-reduced-motion: no-preference)", css.index("landing-node-pulse"))
    window = css[gate:gate + 1600]
    assert ".geo-net { animation: landing-geo-drift" in window
    assert ".node-halos circle { animation: landing-node-pulse" in window
    # Orbs: a bright head-dot dash animated as four offset waves.
    assert ".geo-flow line {" in window and "stroke-dasharray: 3 97" in window
    assert "animation: landing-flow" in window
    assert "animation-delay: 0.85s" in window


def test_authenticated_root_still_renders_the_dashboard():
    """A signed-in user at `/` gets the dashboard, not the landing page."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        r = c.get("/")
    assert r.status_code == 200
    assert TAGLINE not in r.text          # landing-only copy is absent
    assert "Create an account" not in r.text
    assert "Sign out" in r.text           # authenticated nav is present


# --------------------------------------------------------------------------- branding

def test_default_brand_is_just_the_project_name():
    with TestClient(app) as c:
        r = c.get("/")
    brand = _brand(r.text)
    assert "buncha" in brand
    assert 'class="brand-tld"' in brand   # the website's stylisation (#936): gradient ".ai"
    assert "brand-sep" not in brand       # no separator when no instance name is set


def test_server_name_shows_before_the_project_name():
    _ensure_admin()
    try:
        with TestClient(app) as c:
            _login(c)
            _set_branding(c, server_name="Acme Inference")
            assert get_settings().server_name == "Acme Inference"

        # The branding is global: an anonymous visitor sees it too.
        with TestClient(app) as c:
            r = c.get("/")
        brand = _brand(r.text)
        assert "Acme Inference" in brand
        assert "buncha" in brand
        assert brand.index("Acme Inference") < brand.index("buncha")
        assert "brand-sep" in brand
        # The landing hero uses the instance name as its title.
        assert "Acme Inference" in r.text
    finally:
        asyncio.run(reset_runtime_settings())


def test_repo_url_is_fixed_not_editable():
    """#73: the repo link is a source constant — the Settings UI / config API cannot repoint it."""
    _ensure_admin()
    try:
        with TestClient(app) as c:
            _login(c)
            # Attempting to override repo_url via the settings form is ignored (not a runtime key).
            c.post("/settings", data={"csrf_token": _csrf(c),
                                      "repo_url": "https://evil.example.com/fork"},
                   follow_redirects=False)
            overrides = c.get("/admin/api/v1/settings").json()["overrides"]
            assert "repo_url" not in overrides

        # The landing page still links the fixed constant, never the submitted value.
        with TestClient(app) as c:
            r = c.get("/")
        assert DEFAULT_REPO in r.text
        assert "https://evil.example.com/fork" not in r.text
    finally:
        asyncio.run(reset_runtime_settings())


def test_settings_page_surfaces_branding_fields():
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/settings")
    assert page.status_code == 200
    assert "Branding" in page.text
    assert "server_name" in page.text
    # #73: repo_url is a fixed source constant, so it is no longer a surfaced setting.
    assert "repo_url" not in page.text
