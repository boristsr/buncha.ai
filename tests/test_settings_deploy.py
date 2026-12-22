"""Admin-editable agent-command / deployment settings with override + reset (§10.1, §6.2).

Container name, container image, public URL, and the direct-mode SSRF toggle are now
runtime-editable from the Settings page: an override persists to the Setting table and
takes effect immediately, and each can be reset back to its environment default.
"""
from __future__ import annotations

import asyncio
import os

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models, settings_catalog
from buncha_ai.command import container_name, generate_docker_command
from buncha_ai.config import Settings, get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import User
from buncha_ai.security import hash_password
from buncha_ai.settings_catalog import SETTING_LABELS
from buncha_ai.settings_runtime import RUNTIME_SETTINGS, reset_runtime_settings

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

# Fresh env/default values (env_file is disabled in conftest, so these are the code defaults).
DEFAULT_IMAGE = Settings().tunnel_image
DEFAULT_NAME = Settings().tunnel_container_name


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


def test_settings_page_surfaces_deployment_fields():
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/settings")
    assert page.status_code == 200
    assert "Tunnel command" in page.text
    for key in ("tunnel_container_name", "tunnel_image", "public_url"):
        assert key in page.text
    # #279: the SSRF toggle left this card — it is posture, so it shares the Security posture card
    # with the other two keys, on the same page.
    assert "Security posture" in page.text
    assert "allow_private_engine_urls" in page.text
    # The account-signup gate is surfaced on the same page.
    assert "Account signup" in page.text
    assert "allow_public_signup" in page.text


def test_settings_page_is_grouped_into_section_cards():
    """#68: the settings form is broken into labelled section cards, and each wide table sits
    inside a horizontal-scroll wrapper so it degrades on mobile. #205 replaced the single
    "Routing & system" card with one card per setting group. #251 moved the wholly demoted groups
    into one collapsed Advanced card, so those groups are sub-sections of it rather than cards."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/settings")
    assert page.status_code == 200
    # Each labelled group is its own card: the six dedicated ones (the allow list, branding,
    # deployment, key encryption, sessions, signup) plus #279's Security posture card, the groups that
    # keep a setting on the default page, and the Advanced card.
    default_groups = sum(
        1 for _n, _t, _b, ks in settings_catalog.ROUTING_GROUPS
        if any(k not in settings_catalog.ADVANCED_KEYS for k in ks)
    )
    assert default_groups < len(settings_catalog.ROUTING_GROUPS), "expected a group to move wholesale"
    assert page.text.count('class="settings-section"') >= 7 + default_groups + 1
    # Every group's table is wrapped for horizontal scroll, wherever its heading ended up. (Jinja
    # escapes the '&' in a group title, hence the entity in the heading lookup.) The window is the
    # group's own section rather than a fixed byte count: a group's blurb is prose that grows with
    # what the group needs explaining (#439's residency blurb says which two switches must both be
    # on before any hold acts), and the invariant here is "the table belongs to this heading, before
    # the next one starts", not "the table is near the heading".
    headings = ("<h2>", '<h3 class="settings-subhead">')
    for _name, title, _blurb, _keys in settings_catalog.ROUTING_GROUPS:
        escaped = title.replace("&", "&amp;")
        anchor = max(
            page.text.find(f"<h2>{escaped}</h2>"),
            page.text.find(f'<h3 class="settings-subhead">{escaped}</h3>'),
        )
        assert anchor != -1, title
        nxt = min(
            (i for i in (page.text.find(tag, anchor + 1) for tag in headings) if i != -1),
            default=len(page.text),
        )
        assert 'class="table-scroll"' in page.text[anchor:nxt], title

    # #236: the slow-response guard keeps its prose and a real home instead of falling through to
    # the catch-all, so that card has no member left and must not render. #251 demoted the key into
    # the Advanced card; `test_settings_advanced_tier.py` pins where it sits now.
    assert page.text.find("<h2>Logging</h2>") != -1
    assert 'name="log_level"' in page.text
    assert "<h2>Other</h2>" not in page.text


def test_settings_page_has_floating_save_bar():
    """#74: the settings form ships a floating Save bar (hidden until a change) plus the
    change-detection script, while keeping the inline Save button for the no-JS path.

    #281 moved the wiring out of the page into `/static/settings.js`, so the bar is asserted as
    markup here and as code in the file that drives it.
    """
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/settings")
        wiring = c.get("/static/settings.js").text
    assert page.status_code == 200
    # The floating bar is present but hidden until JS reveals it on a change.
    assert 'class="save-bar" id="save-bar" hidden' in page.text
    assert 'src="/static/settings.js"' in page.text
    # Change-detection wiring: reveal the bar on input/change of the settings form.
    assert 'getElementById("save-bar")' in wiring
    assert "addEventListener(\"input\", markDirty)" in wiring
    assert "addEventListener(\"change\", markDirty)" in wiring
    # The inline Save button (no-JS path) is still there, alongside the floating one.
    assert page.text.count(">Save settings<") >= 2


def test_routing_settings_have_tooltips_and_help():
    """#76: every setting row carries a ? affordance and its help text renders. #205 extended the
    badge to every registered key and moved the identifier into the tooltip."""
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        html = c.get("/settings").text
        # #219: the badge binding moved out of this page into the shared script, so the wiring is
        # asserted as served content — no browser runs under TestClient.
        script = c.get("/static/ui.js").text
    # Shared tooltip container, one shared script, and that script binds the badges.
    assert 'id="tooltip"' in html
    assert 'src="/static/ui.js"' in html
    assert "[data-tip]" in script
    # Each setting renders a ? badge labelled by its display name and carrying its key.
    for key in ("queue_global_depth", "upstream_read_timeout", "tunnel_head_timeout_s",
                "score_w_tps", "trusted_proxy_cidrs", "slow_response_log_ms"):
        assert f'aria-label="More about {SETTING_LABELS[key]} ({key})"' in html
    # The help text itself is rendered (representative phrases from distinct settings).
    assert "rejected with 413" in html
    assert "X-Forwarded-For" in html  # #443: the trusted-proxy list, read from the right
    # #236: the one key that used to render with no prose now describes what turning it does.
    assert "takes at least this many milliseconds" in html
    # One ? badge per registered runtime setting.
    assert html.count('class="tip"') == len(RUNTIME_SETTINGS)


def test_agent_command_settings_editable_and_reset():
    _ensure_admin()
    try:
        with TestClient(app) as c:
            _login(c)

            # Override the agent-command fields via the SSR form.
            saved = c.post(
                "/settings",
                data={
                    "csrf_token": _csrf(c),
                    "tunnel_container_name": "my-agent",
                    "tunnel_image": "registry.local/my-agent:2",
                    "public_url": "https://router.example.com",
                },
                follow_redirects=False,
            )
            assert saved.status_code == 303

            # The cached Settings instance is mutated live (no restart).
            assert get_settings().tunnel_container_name == "my-agent"
            assert get_settings().tunnel_image == "registry.local/my-agent:2"
            assert get_settings().public_url == "https://router.example.com"

            # The generated docker command reflects the overrides.
            cmd = generate_docker_command(get_settings(), "tun-abc", "http://127.0.0.1:9")
            assert "--name my-agent" in cmd
            assert "registry.local/my-agent:2" in cmd
            assert "wss://router.example.com/tunnel" in cmd

            # All three are recorded as overrides.
            overrides = c.get("/admin/api/v1/settings").json()["overrides"]
            assert overrides["tunnel_container_name"] == "my-agent"
            assert overrides["tunnel_image"] == "registry.local/my-agent:2"
            assert overrides["public_url"] == "https://router.example.com"

            # Per-field reset clears only tunnel_image; the others stay overridden.
            r = c.post("/settings/reset/tunnel_image", data={"csrf_token": _csrf(c)},
                       follow_redirects=False)
            assert r.status_code == 303
            assert get_settings().tunnel_image == DEFAULT_IMAGE
            assert get_settings().tunnel_container_name == "my-agent"
            overrides = c.get("/admin/api/v1/settings").json()["overrides"]
            assert "tunnel_image" not in overrides
            assert overrides["tunnel_container_name"] == "my-agent"

            # Global reset restores every field to its env default.
            r = c.post("/settings/reset", data={"csrf_token": _csrf(c)}, follow_redirects=False)
            assert r.status_code == 303
            assert get_settings().tunnel_container_name == DEFAULT_NAME
            assert get_settings().public_url is None
            assert c.get("/admin/api/v1/settings").json()["overrides"] == {}
    finally:
        asyncio.run(reset_runtime_settings())


def test_saving_a_default_value_leaves_no_override():
    """Submitting a field at its env default must not freeze it as an override."""
    _ensure_admin()
    try:
        with TestClient(app) as c:
            _login(c)
            saved = c.post(
                "/settings",
                data={"csrf_token": _csrf(c), "tunnel_container_name": DEFAULT_NAME},
                follow_redirects=False,
            )
            assert saved.status_code == 303
            overrides = c.get("/admin/api/v1/settings").json()["overrides"]
            assert "tunnel_container_name" not in overrides
            assert get_settings().tunnel_container_name == DEFAULT_NAME
    finally:
        asyncio.run(reset_runtime_settings())


def test_blank_public_url_follows_env_default():
    _ensure_admin()
    try:
        with TestClient(app) as c:
            _login(c)
            c.post("/settings", data={"csrf_token": _csrf(c),
                                      "public_url": "https://router.example.com"},
                   follow_redirects=False)
            assert get_settings().public_url == "https://router.example.com"

            # Clearing the field removes the override so it follows the (unset) env default.
            c.post("/settings", data={"csrf_token": _csrf(c), "public_url": ""},
                   follow_redirects=False)
            assert get_settings().public_url is None
            assert "public_url" not in c.get("/admin/api/v1/settings").json()["overrides"]
    finally:
        asyncio.run(reset_runtime_settings())


def test_allow_private_engine_urls_toggle():
    _ensure_admin()
    try:
        with TestClient(app) as c:
            _login(c)
            assert get_settings().allow_private_engine_urls is True

            saved = c.post("/settings", data={"csrf_token": _csrf(c),
                                              "allow_private_engine_urls": "false"},
                           follow_redirects=False)
            assert saved.status_code == 303
            assert get_settings().allow_private_engine_urls is False
            assert c.get("/admin/api/v1/settings").json()["overrides"]["allow_private_engine_urls"] is False

            # Per-field reset returns it to the env default (True).
            c.post("/settings/reset/allow_private_engine_urls", data={"csrf_token": _csrf(c)},
                   follow_redirects=False)
            assert get_settings().allow_private_engine_urls is True
    finally:
        asyncio.run(reset_runtime_settings())


def test_container_name_appends_sanitized_name_and_unique_id():
    """The generated --name is <base>-<sanitized friendly name>-<id>, so reused friendly
    names still produce distinct, docker-legal container names."""
    s = Settings()  # default base "buncha-ai-tunnel"

    # Friendly name is sanitized (spaces / '#' collapse to dashes) and the id is appended.
    assert container_name(s, "My VLLM #1", 42) == "buncha-ai-tunnel-My-VLLM-1-42"

    # Two servers that reuse a friendly name still differ, by their unique id.
    assert container_name(s, "prod", 7) != container_name(s, "prod", 8)

    # No server context → the base name is unchanged (bare preview).
    assert container_name(s, None, None) == "buncha-ai-tunnel"

    # The full command carries the composed name.
    cmd = generate_docker_command(s, "tun-abc", "http://127.0.0.1:9", None, "my vllm", 5)
    assert "--name buncha-ai-tunnel-my-vllm-5" in cmd
