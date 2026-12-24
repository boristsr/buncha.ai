"""#1034: a publicly-addressed box gets one startup WARNING and a settings-card line for lax posture.

Only the public-address combinations warn: a dev box or LAN install keeps its defaults silently.
The conditions are the ruling's: cookie_secure off with an https:// public_url, unset
engine_secret, ephemeral/unset session_secret, and public signup **with auto-approve on** —
#1123: a gated signup (auto-approve off) is the gate working, gets a calm line and no WARNING.
"""
from __future__ import annotations

import os

from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from buncha_ai.config import Settings, get_settings
from buncha_ai.main import app
from buncha_ai.public_posture import (
    inspect_public_posture,
    log_public_posture,
    public_posture_warning,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


def _base(**overrides):
    values = {
        "public_url": "https://router.example.com",
        "cookie_secure": True,
        "engine_secret": "engine-secret",
        "session_secret": "session-secret",
        "session_secret_is_ephemeral": False,
        "allow_public_signup": False,
        "signup_auto_approve": False,
    }
    values.update(overrides)
    return Settings(**values)


def test_private_and_blank_public_urls_never_warn():
    for url in (None, "", "http://localhost:8000", "http://127.0.0.1:8000",
                "http://192.168.1.20:8000", "https://router.local",
                "http://gpu-box", "https://[::1]:8000"):
        settings = _base(public_url=url, cookie_secure=False, engine_secret="",
                         session_secret="", session_secret_is_ephemeral=True,
                         allow_public_signup=True)
        post = inspect_public_posture(settings)
        assert not post.any, (url, post)
        assert public_posture_warning(settings) is None


def test_public_url_fires_every_lax_condition():
    settings = _base(cookie_secure=False, engine_secret="", session_secret="",
                     session_secret_is_ephemeral=True, allow_public_signup=True,
                     signup_auto_approve=True)
    post = inspect_public_posture(settings)
    assert post.host == "router.example.com"
    assert post.cookie_secure_off and post.engine_secret_unset
    assert post.session_secret_unset and post.signup_ungated
    warning = public_posture_warning(settings)
    assert warning and "router.example.com" in warning
    for needle in ("cookie_secure", "engine_secret", "session_secret",
                   "allow_public_signup", "signup_auto_approve", "approval"):
        assert needle in warning


def test_gated_signup_is_informational_not_lax():
    """#1123: signup open with auto-approve off is the gate working, not a lax posture.

    The maintainer's own box runs this way, and the old wording called it "no invite gate" —
    false, and over the top. A gated signup alone must not fire the banner's condition set
    (`any`), the startup WARNING, or an issues() bullet; the page carries one calm line instead
    (asserted in the page test below).
    """
    settings = _base(allow_public_signup=True, signup_auto_approve=False)
    post = inspect_public_posture(settings)
    assert post.public_signup_open and post.signup_gated and not post.signup_ungated
    assert not post.any
    assert public_posture_warning(settings) is None
    assert post.issues() == []
    with capture_logs() as logs:
        log_public_posture(settings, __import__("structlog").get_logger())
    assert not [e for e in logs if e.get("event") == "public_posture_lax"]


def test_public_posture_logs_one_warning_and_is_silent_when_hardened():
    with capture_logs() as logs:
        log_public_posture(_base(cookie_secure=False, allow_public_signup=True),
                           __import__("structlog").get_logger())
    events = [e for e in logs if e.get("event") == "public_posture_lax"]
    assert len(events) == 1 and events[0]["log_level"] == "warning"
    assert "router.example.com" in events[0]["note"]
    with capture_logs() as quiet:
        log_public_posture(_base(), __import__("structlog").get_logger())
    assert not [e for e in quiet if e.get("event") == "public_posture_lax"]


def test_http_public_url_does_not_fire_the_https_cookie_condition():
    settings = _base(public_url="http://router.example.com", cookie_secure=False)
    post = inspect_public_posture(settings)
    assert post.host == "router.example.com"
    assert not post.cookie_secure_off
    assert post.any is False  # secrets set, signup closed -> only the https cookie condition was lax


def test_the_settings_page_names_the_lax_public_conditions():
    settings = get_settings()
    saved = {k: getattr(settings, k) for k in (
        "public_url", "cookie_secure", "engine_secret", "session_secret",
        "session_secret_is_ephemeral", "allow_public_signup", "signup_auto_approve",
    )}
    try:
        settings.public_url = "https://router.example.com"
        settings.cookie_secure = False
        settings.engine_secret = ""
        settings.session_secret = ""
        settings.session_secret_is_ephemeral = True
        settings.allow_public_signup = True
        settings.signup_auto_approve = True
        with TestClient(app) as c:
            c.get("/login")
            r = c.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                       "csrf_token": c.cookies.get("lr_csrf")},
                       follow_redirects=False)
            assert r.status_code == 303
            html = c.get("/settings").text
        assert "router.example.com" in html
        for needle in ("lax production posture", "Secure cookies are off",
                       "BUNCHA_AI_ENGINE_SECRET is unset",
                       "BUNCHA_AI_SESSION_SECRET is unset",
                       "public signup is open with auto-approve on"):
            assert needle in html
        # The gated case's calm line must not appear when signup really is ungated (#1123).
        assert "Public sign-ups are enabled, but new accounts require approval." not in html
    finally:
        for k, v in saved.items():
            setattr(settings, k, v)


def test_the_settings_page_says_gated_signup_calmly():
    """#1123: the maintainer's box — signup open, auto-approve off, everything else hardened.

    The page carries one informational line in the maintainer's wording and no lax banner at all.
    The public URL is http:// on purpose: a Secure cookie would not ride TestClient's http
    requests, and the https cookie condition only fires on an https:// public URL, so this keeps
    the cookie half out of the way without loosening it.
    """
    settings = get_settings()
    saved = {k: getattr(settings, k) for k in (
        "public_url", "cookie_secure", "engine_secret", "session_secret",
        "session_secret_is_ephemeral", "allow_public_signup", "signup_auto_approve",
    )}
    try:
        settings.public_url = "http://router.example.com"
        settings.cookie_secure = False
        settings.engine_secret = "engine-secret"
        settings.session_secret = "session-secret"
        settings.session_secret_is_ephemeral = False
        settings.allow_public_signup = True
        settings.signup_auto_approve = False
        with TestClient(app) as c:
            c.get("/login")
            r = c.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                       "csrf_token": c.cookies.get("lr_csrf")},
                       follow_redirects=False)
            assert r.status_code == 303
            html = c.get("/settings").text
        assert "Public sign-ups are enabled, but new accounts require approval." in html
        assert "lax production posture" not in html
    finally:
        for k, v in saved.items():
            setattr(settings, k, v)


def test_startup_reads_a_public_address_stored_on_the_settings_page(monkeypatch):
    """#1034's amendment: the startup line judged the environment, and operators type on the Settings page.

    `main.lifespan` called `log_public_posture(settings, log)` before `load_runtime_settings()` applied
    the persisted rows, so a box whose `public_url` was saved there — with Secure cookies still off —
    started with no WARNING while the posture card on that very page said the combination was lax. The
    claim is an order, so this drives a real startup with stored rows and asks what the call was handed:
    the environment value is the failure, not a missing sentence.
    """
    import asyncio
    import json

    from buncha_ai import main as router_main
    from buncha_ai.db import get_session_factory
    from buncha_ai.models import Setting

    stored = "https://stored.example.com"

    async def store(key: str, raw: str) -> None:
        async with get_session_factory()() as session:
            row = await session.get(Setting, key)
            if row is None:
                row = Setting(key=key, value_json=raw)
            else:
                row.value_json = raw
            session.add(row)
            await session.commit()

    async def drop() -> None:
        async with get_session_factory()() as session:
            for key in ("public_url", "cookie_secure"):
                row = await session.get(Setting, key)
                if row is not None:
                    await session.delete(row)
            await session.commit()

    asyncio.run(drop())  # a row another test left behind is not this test's premise
    asyncio.run(store("public_url", json.dumps(stored)))
    asyncio.run(store("cookie_secure", "false"))  # the lax half that does not depend on env secrets
    seen: list[tuple[str | None, list[str]]] = []
    real = router_main.log_public_posture

    def spy(settings, log):
        # Captured inside the call on purpose: startup's `configure_logging` re-runs
        # `structlog.configure`, so a capture opened before startup would be replaced before this line.
        with capture_logs() as logs:
            real(settings, log)
        seen.append((settings.public_url,
                     [e["note"] for e in logs if e.get("event") == "public_posture_lax"]))

    monkeypatch.setattr(router_main, "log_public_posture", spy)
    try:
        with TestClient(app):
            pass
    finally:
        asyncio.run(drop())

    assert len(seen) == 1, "the startup posture line did not run at all"
    public_url, notes = seen[0]
    assert public_url == stored, (
        f"startup evaluated the settings before the stored rows were applied: got {public_url!r}")
    assert notes and "stored.example.com" in notes[0], f"no WARNING for a stored public address: {notes}"
