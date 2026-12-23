"""Phase 2 auth tests: login/logout, gated signup, CSRF, admin API tokens (§16.2)."""
from __future__ import annotations

import asyncio
import os
import time
import uuid

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.auth import keys as keys_module
from buncha_ai.auth.keys import authenticate_client_key, clear_key_cache
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ClientKey, User, utcnow
from buncha_ai.security import hash_password, sha256_hex

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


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


def test_signing_out_leaves_a_copy_of_the_cookie_working():
    """#966: signing out ends this browser, and this is that sentence's behaviour.

    There is no server-side session store (`auth/sessions.py`), so nothing marks a cookie as spent: a
    copy taken before signing out keeps authenticating until it expires (12 h) or until one of the four
    revocations reaches it — a password change (#276), a deletion (#292), a raised session epoch (#247),
    or a rotated `session_secret`. `docs/authentication.md` §1 and `docs/security.md` §4 say exactly
    that, and `tests/test_docs_currency.py` guards the wording; this guards the fact underneath it, so
    the sentence cannot become a promise. The alternative the review suggested — a per-account session
    generation checked on every request — is #1021 and is deliberately not assumed here: if that lands,
    this test is what names the change. The revocation side is already proven beside it, in
    `tests/test_session_epoch.py::test_bumping_the_epoch_invalidates_a_live_session` and
    `tests/test_session_invalidation.py::test_a_password_change_refuses_every_browser_signed_in_before_it`.
    """
    with TestClient(app) as c:
        _login(c)
        copied = c.cookies.get("lr_session")
        assert copied, "no session cookie to copy"
        c.post("/logout", data={"csrf_token": c.cookies.get("lr_csrf")}, follow_redirects=False)
        assert c.get("/admin/api/v1/me").status_code == 401, "the browser that signed out stayed signed in"

        with TestClient(app) as other:
            other.cookies.set("lr_session", copied)
            r = other.get("/admin/api/v1/me")
            assert r.status_code == 200, f"the copy stopped working: HTTP {r.status_code}"
            assert r.json()["username"] == ADMIN_USER


def test_sign_out_all_browsers_refuses_every_copied_cookie():
    """#1021: the Profile page's Sign out all browsers stamps sessions_invalidated_at."""
    with TestClient(app) as c:
        _login(c)
        copied = c.cookies.get("lr_session")
        page = c.get("/profile")
        assert page.status_code == 200
        assert "Sign out all browsers" in page.text
        r = c.post("/profile/sign-out-all", data={"csrf_token": c.cookies.get("lr_csrf")},
                   follow_redirects=False)
        assert r.status_code == 303, r.text
        assert c.get("/admin/api/v1/me").status_code == 401, "this browser must be signed out"
        with TestClient(app) as other:
            other.cookies.set("lr_session", copied)
            assert other.get("/admin/api/v1/me").status_code == 401, (
                "a cookie copied before Sign out all browsers must be refused"
            )
    # A fresh sign-in after the cut-off works normally.
    with TestClient(app) as fresh:
        _login(fresh)
        assert fresh.get("/admin/api/v1/me").status_code == 200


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
            data={"username": "bobby", "password": "passw0rd123", "code": code,
                  "email": "bobby@example.com", "csrf_token": token},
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


def test_key_cache_staleness_is_bounded_by_ttl(monkeypatch):
    """#168 gap 5: pin the documented key-cache staleness bound. A cached principal
    survives an invalidation that never reached this cache — exactly what a *non-acting*
    worker in a multi-worker deployment sees after a revoke/disable flushed only the
    acting worker — but the staleness is bounded by the TTL: once it expires the DB is
    consulted again and the invalidation sticks. A short TTL is patched to keep the test
    fast; the shipped 60 s bound and its per-mode meaning are documented in
    docs/security.md §2.
    """
    with TestClient(app):  # ensure schema + bootstrap admin exist
        pass
    monkeypatch.setattr(keys_module, "_CACHE_TTL", 0.4)
    clear_key_cache()  # isolate from principals cached by earlier tests

    raw = "sk-lr-" + uuid.uuid4().hex

    async def _seed() -> None:
        factory = get_session_factory()
        async with factory() as session:
            user = User(username=f"ttl-{uuid.uuid4().hex[:8]}", password_hash=hash_password("passw0rd123"))
            session.add(user)
            await session.commit()
            await session.refresh(user)
            session.add(ClientKey(user_id=user.id, name="ttl-key", key_hash=sha256_hex(raw),
                                  key_prefix="sk-lr-x"))
            await session.commit()

    async def _auth() -> bool:
        factory = get_session_factory()
        async with factory() as session:
            return await authenticate_client_key(raw, session) is not None

    async def _revoke_out_of_band() -> None:
        # Revoke WITHOUT calling clear_key_cache(): this worker's view of the key stays
        # stale, like every worker that did not handle the admin request.
        factory = get_session_factory()
        async with factory() as session:
            key = (await session.exec(select(ClientKey).where(ClientKey.key_hash == sha256_hex(raw)))).first()
            key.revoked_at = utcnow()
            session.add(key)
            await session.commit()

    asyncio.run(_seed())
    assert asyncio.run(_auth()) is True  # DB path: the principal is now cached

    asyncio.run(_revoke_out_of_band())
    assert asyncio.run(_auth()) is True  # staleness window: the warm cache short-circuits the DB

    time.sleep(0.5)  # patched TTL (0.4 s) elapses
    assert asyncio.run(_auth()) is False  # bounded: cache miss, DB consulted, revoked key rejected
