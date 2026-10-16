"""Phase 2 auth tests: login/logout, gated signup, CSRF, admin API tokens (§16.2)."""
from __future__ import annotations

import os

from fastapi.testclient import TestClient

from llm_router.main import app

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]


def _login(client: TestClient) -> None:
    client.get("/login")  # establishes the CSRF cookie
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "lr_session" in client.cookies


def test_login_and_me():
    with TestClient(app) as c:
        _login(c)
        r = c.get("/admin/api/v1/me")
        assert r.status_code == 200
        body = r.json()
        assert body["username"] == ADMIN_USER
        assert body["is_admin"] is True


def test_login_rejects_bad_password():
    with TestClient(app) as c:
        c.get("/login")
        token = c.cookies.get("lr_csrf")
        r = c.post(
            "/login",
            data={"username": ADMIN_USER, "password": "wrong-password", "csrf_token": token},
            follow_redirects=False,
        )
        assert r.status_code == 401


def test_csrf_enforced():
    with TestClient(app) as c:
        c.get("/login")
        r = c.post(
            "/login",
            data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": "bogus"},
            follow_redirects=False,
        )
        assert r.status_code == 403


def test_logout_clears_session():
    with TestClient(app) as c:
        _login(c)
        token = c.cookies.get("lr_csrf")
        r = c.post("/logout", data={"csrf_token": token}, follow_redirects=False)
        assert r.status_code == 303
        assert c.get("/admin/api/v1/me").status_code == 401


def test_signup_without_code_creates_pending_request():
    # §10.4: signup with no invite code submits a pending request (not a direct account).
    with TestClient(app) as c:
        c.get("/signup")
        token = c.cookies.get("lr_csrf")
        r = c.post(
            "/signup",
            data={"username": "pending-user", "password": "passw0rd123", "code": "",
                  "email": "pending-user@example.com", "csrf_token": token},
            follow_redirects=False,
        )
        assert r.status_code == 303
        # Not signed in yet — approval is required first.
        assert c.get("/admin/api/v1/me").status_code == 401

    # An admin sees the request on the Users API and approves it.
    with TestClient(app) as admin:
        _login(admin)
        pending = admin.get("/admin/api/v1/users/pending").json()
        ids = [p["id"] for p in pending if p["username"] == "pending-user"]
        assert ids, "pending signup request should be listed"
        approved = admin.post(f"/admin/api/v1/users/pending/{ids[0]}/approve")
        assert approved.status_code == 200
        assert approved.json()["username"] == "pending-user"

    # The approved account can now sign in.
    with TestClient(app) as c2:
        c2.get("/login")
        csrf = c2.cookies.get("lr_csrf")
        r = c2.post(
            "/login",
            data={"username": "pending-user", "password": "passw0rd123", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert r.status_code == 303


def test_signup_with_invite_then_login():
    # Admin mints an invite code.
    with TestClient(app) as admin:
        _login(admin)
        r = admin.post("/admin/api/v1/invite-codes", json={"max_uses": 1, "expires_in_days": 1})
        assert r.status_code == 201
        code = r.json()["code"]

    # New user signs up with the code.
    with TestClient(app) as c:
        c.get("/signup")
        token = c.cookies.get("lr_csrf")
        r = c.post(
            "/signup",
            data={"username": "alice", "password": "passw0rd123", "code": code,
                  "email": "alice@example.com", "csrf_token": token},
            follow_redirects=False,
        )
        assert r.status_code == 303
        me = c.get("/admin/api/v1/me")
        assert me.status_code == 200
        assert me.json()["username"] == "alice"
        assert me.json()["is_admin"] is False

    # The code is now exhausted (max_uses=1).
    with TestClient(app) as c2:
        c2.get("/signup")
        token = c2.cookies.get("lr_csrf")
        r = c2.post(
            "/signup",
            data={"username": "bob", "password": "passw0rd123", "code": code,
                  "email": "bob@example.com", "csrf_token": token},
            follow_redirects=False,
        )
        assert r.status_code == 422


def test_admin_token_auth_and_revoke():
    with TestClient(app) as admin:
        _login(admin)
        r = admin.post("/admin/api/v1/tokens", json={"name": "ci"})
        assert r.status_code == 201
        created = r.json()
        raw, token_id = created["token"], created["id"]

    # Bearer token authenticates on its own (no session cookie).
    with TestClient(app) as api:
        r = api.get("/admin/api/v1/me", headers={"Authorization": f"Bearer {raw}"})
        assert r.status_code == 200
        assert r.json()["username"] == ADMIN_USER

    # Revoke it.
    with TestClient(app) as admin:
        _login(admin)
        assert admin.delete(f"/admin/api/v1/tokens/{token_id}").status_code == 204

    # Revoked token no longer authenticates.
    with TestClient(app) as api:
        r = api.get("/admin/api/v1/me", headers={"Authorization": f"Bearer {raw}"})
        assert r.status_code == 401


def test_non_admin_cannot_manage_invite_codes():
    with TestClient(app) as c:
        # Sign up a non-admin via a fresh invite code.
        with TestClient(app) as admin:
            _login(admin)
            code = admin.post("/admin/api/v1/invite-codes", json={"max_uses": 1}).json()["code"]
        c.get("/signup")
        token = c.cookies.get("lr_csrf")
        c.post(
            "/signup",
            data={"username": "carol", "password": "passw0rd123", "code": code,
                  "email": "carol@example.com", "csrf_token": token},
            follow_redirects=False,
        )
        r = c.post("/admin/api/v1/invite-codes", json={"max_uses": 1})
        assert r.status_code == 403
