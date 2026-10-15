"""Signup UX and profile password-confirmation tests (§10.4, §10.1).

Signup is request-based (no invite code required on the public page — no web UI can
mint one); requests land in the pending queue an admin approves on the Users page.
Changing a password requires the new password twice to guard against typos.
"""
from __future__ import annotations

import os
import uuid

from fastapi.testclient import TestClient

from llm_router.main import app

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


# --------------------------------------------------------------------------- signup UX (§10.4)
def test_signup_page_is_request_based_not_invite_gated():
    """The public signup page must not demand an invite code (no web UI can mint one);
    it submits a request an admin approves on the Users page."""
    with TestClient(app) as c:
        page = c.get("/signup")
        assert page.status_code == 200
        assert "Request an account" in page.text
        assert "reviewed by an admin" in page.text
        # No invite-code field on the form, and the old "you need an invite code" copy is gone.
        assert 'name="code"' not in page.text
        assert "you need an invite code" not in page.text


def test_signup_form_without_code_creates_pending_request():
    """Submitting the new form (which posts no `code` field) creates a pending request."""
    username = "req-" + uuid.uuid4().hex[:8]
    with TestClient(app) as c:
        c.get("/signup")
        token = c.cookies.get("lr_csrf")
        r = c.post(
            "/signup",
            data={"username": username, "password": "passw0rd123", "csrf_token": token},
            follow_redirects=False,
        )
        assert r.status_code == 303
        assert c.get("/admin/api/v1/me").status_code == 401  # not signed in until approved

    with TestClient(app) as admin:
        _login(admin)
        pending = admin.get("/admin/api/v1/users/pending").json()
        ids = [p["id"] for p in pending if p["username"] == username]
        assert ids, "signup request should appear for admin approval"
        admin.post(f"/admin/api/v1/users/pending/{ids[0]}/deny")  # clean up


# --------------------------------------------------------------------------- profile password (§10.1)
def test_profile_password_requires_confirmation():
    """Changing a password must require the new password twice (typo guard)."""
    username = "pwtest-" + uuid.uuid4().hex[:8]
    initial = "initial-pass-123"
    changed = "changed-pass-123"

    with TestClient(app) as admin:
        _login(admin)
        created = admin.post(
            "/admin/api/v1/users", json={"username": username, "password": initial}
        )
        assert created.status_code in (200, 201)

    with TestClient(app) as c:
        c.get("/login")
        token = c.cookies.get("lr_csrf")
        assert c.post(
            "/login",
            data={"username": username, "password": initial, "csrf_token": token},
            follow_redirects=False,
        ).status_code == 303

        page = c.get("/profile")
        assert page.status_code == 200
        assert "Confirm new password" in page.text

        csrf = c.cookies.get("lr_csrf")
        # Mismatched confirmation is rejected and the password is left unchanged.
        bad = c.post(
            "/profile/password",
            data={
                "current_password": initial,
                "new_password": changed,
                "confirm_password": changed + "x",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert bad.status_code == 422
        assert "do not match" in bad.text

        # Matching confirmation succeeds.
        ok = c.post(
            "/profile/password",
            data={
                "current_password": initial,
                "new_password": changed,
                "confirm_password": changed,
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        assert ok.status_code == 303

    # The new password now works and the old one no longer does.
    with TestClient(app) as c2:
        c2.get("/login")
        t = c2.cookies.get("lr_csrf")
        assert c2.post(
            "/login",
            data={"username": username, "password": changed, "csrf_token": t},
            follow_redirects=False,
        ).status_code == 303
    with TestClient(app) as c3:
        c3.get("/login")
        t = c3.cookies.get("lr_csrf")
        assert c3.post(
            "/login",
            data={"username": username, "password": initial, "csrf_token": t},
            follow_redirects=False,
        ).status_code == 401
