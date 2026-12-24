"""Public landing page + instance branding (#45).

Anonymous visitors to `/` get a landing page modelled on the project website (buncha.ai): the hero
with login and sign-up buttons, the hardware and agent stories, the routing features, the shared-pool
and tunnel sections, operations, call to action and the footer. The public header stays the app's
shared top bar, and the instance page leaves out the website's video, Quickstart and FAQ sections. An admin can set a `server_name` (shown before the project name in the header and on
the landing page) on the Settings page. The repository link is a fixed source constant (#73), not an
instance setting.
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
HERO = "Share your AI."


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
    assert HERO in r.text
    assert "You already own the hardware" in r.text
    assert "Routing that knows your fleet" in r.text
    assert "<video" not in r.text
    assert "Quickstart" not in r.text
    assert ">FAQ<" not in r.text
    # Login / sign-up entry points are present on the page body, not just the side nav.
    assert 'href="/login"' in r.text
    assert 'href="/signup"' in r.text
    assert "Log in" in r.text
    assert "Create an account" in r.text


def test_landing_page_links_the_project_repo_by_default():
    with TestClient(app) as c:
        r = c.get("/")
    assert DEFAULT_REPO in r.text
    assert "Read the code" in r.text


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


def test_landing_page_follows_the_project_website_sections():
    """The page carries the project website's story and its section anchors, scoped to the landing."""
    with TestClient(app) as c:
        html = c.get("/").text
    for section in ("why", "agents", "pool", "share", "teams", "private", "ops"):
        assert f'id="{section}"' in html, section
    # Quickstart and FAQ are website-only sections, not shown on an instance landing page.
    assert 'id="quickstart"' not in html and 'id="faq"' not in html
    assert "landing-steps" not in html and "landing-faq" not in html
    assert "landing-features" in html
    assert html.count('class="landing-feature"') == 6
    assert "landing-term" in html
    # The website's demo video is not included on an instance landing page.
    assert "<video" not in html
    assert "llm-switching" not in html and "poster-thrashing" not in html
    for path in ("/static/llm-switching.mp4", "/static/poster-thrashing.png"):
        with TestClient(app) as c:
            assert c.get(path).status_code == 404, path
    # The old animated background and screenshot placeholders are gone.
    assert "landing-bg" not in html
    assert "img-placeholder" not in html
    # Landing-only: the login page has none of this copy or styling hooks.
    with TestClient(app) as c:
        login = c.get("/login").text
    assert 'class="landing"' not in login
    assert HERO not in login


def test_landing_styles_are_scoped_to_the_landing_page():
    css = TestClient(app).get("/static/style.css").text
    assert ".landing-page { max-width: 880px; }" in css
    assert ".landing-page .landing-hero" in css
    assert "landing-video" not in css
    assert "landing-faq" not in css and "landing-steps" not in css
    assert "landing-bg" not in css
    assert "@keyframes landing-" not in css


def test_authenticated_root_still_renders_the_dashboard():
    """A signed-in user at `/` gets the dashboard, not the landing page."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        r = c.get("/")
    assert r.status_code == 200
    assert HERO not in r.text             # landing-only copy is absent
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
        # The landing page shows the instance name in its hero.
        assert 'class="landing-instance">Acme Inference' in r.text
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
