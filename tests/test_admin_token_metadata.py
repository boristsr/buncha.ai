"""#60: admin API token metadata (name, created_by, expiry) + least-privilege minting.

Locks the contract an AI agent relies on:
- a token records who minted it and can carry a hard expiry that the auth layer enforces;
- an admin can mint a token for a dedicated *operator* account, giving an agent
  owner-scoped server-management access without admin privileges.
"""
from __future__ import annotations

import asyncio
import os
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router.db import get_session_factory
from llm_router.main import app
from llm_router.models import AdminApiToken, utcnow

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


def _login_as(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _create_user(client: TestClient, username: str, *, password: str = "operpass123") -> dict:
    r = client.post(
        "/admin/api/v1/users",
        json={"username": username, "password": password, "email": f"{username}@example.com", "is_admin": False},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _expire_token(token_id: int) -> None:
    async def run() -> None:
        factory = get_session_factory()
        async with factory() as s:
            tok = await s.get(AdminApiToken, token_id)
            tok.expires_at = utcnow() - timedelta(minutes=1)
            s.add(tok)
            await s.commit()
    asyncio.run(run())


def test_token_carries_metadata_and_expiry():
    with TestClient(app) as c:
        _login(c)
        r = c.post("/admin/api/v1/tokens", json={"name": "agent", "expires_in_days": 30})
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["name"] == "agent"
        assert body["created_by"] is not None
        assert body["created_by_username"] == ADMIN_USER
        assert body["expires_at"] is not None
        assert body["expired"] is False

        # The list surfaces the same metadata.
        row = next(t for t in c.get("/admin/api/v1/tokens").json() if t["id"] == body["id"])
        assert row["created_by_username"] == ADMIN_USER
        assert row["expires_at"] is not None
        assert row["expired"] is False


def test_token_without_expiry_never_expires():
    with TestClient(app) as c:
        _login(c)
        body = c.post("/admin/api/v1/tokens", json={"name": "no-exp"}).json()
        assert body["expires_at"] is None
        assert body["expired"] is False


def test_expired_token_is_rejected():
    with TestClient(app) as c:
        _login(c)
        created = c.post("/admin/api/v1/tokens", json={"name": "expiring", "expires_in_days": 1}).json()
        raw, token_id = created["token"], created["id"]

    _expire_token(token_id)

    # An expired token no longer authenticates.
    with TestClient(app) as api:
        assert api.get("/admin/api/v1/me", headers={"Authorization": f"Bearer {raw}"}).status_code == 401

    # ...and the list flags it as expired (so operators can clean it up).
    with TestClient(app) as c:
        _login(c)
        row = next(t for t in c.get("/admin/api/v1/tokens").json() if t["id"] == token_id)
        assert row["expired"] is True


def test_admin_can_mint_least_privilege_operator_token():
    with TestClient(app) as c:
        _login(c)
        op = _create_user(c, "opmeta1")
        created = c.post(
            "/admin/api/v1/tokens",
            json={"name": "operator-token", "user_id": op["id"], "expires_in_days": 30},
        ).json()
        raw = created["token"]
        assert created["created_by_username"] == ADMIN_USER

    # The token acts as the operator (non-admin)...
    with TestClient(app) as api:
        me = api.get("/admin/api/v1/me", headers={"Authorization": f"Bearer {raw}"}).json()
        assert me["username"] == "opmeta1"
        assert me["is_admin"] is False
        # ...is blocked from admin-only routes...
        assert api.get("/admin/api/v1/settings", headers={"Authorization": f"Bearer {raw}"}).status_code == 403
        # ...but can reach owner-scoped server management.
        assert api.get("/admin/api/v1/servers", headers={"Authorization": f"Bearer {raw}"}).status_code == 200


def test_non_admin_cannot_mint_for_another_user():
    with TestClient(app) as c:
        _login(c)
        target = _create_user(c, "opmeta2")
        _create_user(c, "opmeta3")  # the acting operator
    with TestClient(app) as o:
        _login_as(o, "opmeta3", "operpass123")
        r = o.post("/admin/api/v1/tokens", json={"name": "sneaky", "user_id": target["id"]})
        assert r.status_code == 403
