"""#1034: a publicly-addressed box gets one startup WARNING and a settings-card line for lax posture.

Only the public-address combinations warn: a dev box or LAN install keeps its defaults silently.
The four conditions are the ruling's: cookie_secure off with an https:// public_url, unset
engine_secret, ephemeral/unset session_secret, and public signup with no invite gate.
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
                     session_secret_is_ephemeral=True, allow_public_signup=True)
    post = inspect_public_posture(settings)
    assert post.host == "router.example.com"
    assert post.cookie_secure_off and post.engine_secret_unset
    assert post.session_secret_unset and post.public_signup_open
    warning = public_posture_warning(settings)
    assert warning and "router.example.com" in warning
    for needle in ("cookie_secure", "engine_secret", "session_secret",
                   "allow_public_signup", "invite"):
        assert needle in warning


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
        "session_secret_is_ephemeral", "allow_public_signup",
    )}
    try:
        settings.public_url = "https://router.example.com"
        settings.cookie_secure = False
        settings.engine_secret = ""
        settings.session_secret = ""
        settings.session_secret_is_ephemeral = True
        settings.allow_public_signup = True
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
                       "public signup is open with no invite gate"):
            assert needle in html
    finally:
        for k, v in saved.items():
            setattr(settings, k, v)
