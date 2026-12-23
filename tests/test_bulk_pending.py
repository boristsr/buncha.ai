"""#1041: the Users page can bulk-deny pending signups older than N days."""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import PendingSignup, User, utcnow

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


def _login(c: TestClient, username: str = ADMIN_USER, password: str = ADMIN_PASS) -> None:
    c.get("/login")
    r = c.post("/login", data={"username": username, "password": password,
                               "csrf_token": c.cookies.get("lr_csrf")},
               follow_redirects=False)
    assert r.status_code == 303, r.text


def _seed() -> tuple[str, str]:
    tag = uuid.uuid4().hex[:8]
    old_name, fresh_name = f"oldpend-{tag}", f"freshpend-{tag}"
    async def _go() -> None:
        async with get_session_factory()() as session:
            session.add(PendingSignup(username=old_name, email=f"{old_name}@example.com",
                                      password_hash="x",
                                      requested_at=utcnow() - timedelta(days=20)))
            session.add(PendingSignup(username=fresh_name, email=f"{fresh_name}@example.com",
                                      password_hash="x", requested_at=utcnow()))
            await session.commit()
    asyncio.run(_go())
    return old_name, fresh_name


def _pending_names() -> set[str]:
    async def _go() -> set[str]:
        async with get_session_factory()() as session:
            return {r.username for r in (await session.exec(select(PendingSignup))).all()}
    return asyncio.run(_go())


def _user_exists(username: str) -> bool:
    async def _go() -> bool:
        async with get_session_factory()() as session:
            return (await session.exec(select(User).where(User.username == username))).first() is not None
    return asyncio.run(_go())


def test_bulk_deny_removes_only_old_pending_rows_and_never_a_live_account():
    old_name, fresh_name = _seed()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/users").text
        assert "Deny old pending requests" in page
        assert "Live accounts are not affected" in page
        r = c.post("/users/pending/deny-older", data={"days": "7", "csrf_token": c.cookies.get("lr_csrf")},
                   follow_redirects=False)
        assert r.status_code == 303, r.text
    names = _pending_names()
    assert old_name not in names and fresh_name in names
    assert _user_exists(ADMIN_USER), "bulk deny must never touch a live account"


def test_bulk_deny_refuses_invalid_days_without_deleting_anything():
    old_name, _ = _seed()
    with TestClient(app) as c:
        _login(c)
        for bad in ("0", "-1", "banana", "99999"):
            r = c.post("/users/pending/deny-older", data={"days": bad, "csrf_token": c.cookies.get("lr_csrf")},
                       follow_redirects=False)
            assert r.status_code == 303, (bad, r.text)
        assert old_name in _pending_names()


def test_bulk_deny_is_admin_only():
    old_name, _ = _seed()
    name = f"nonadmin-{uuid.uuid4().hex[:8]}"
    async def _make() -> None:
        from buncha_ai.security import hash_password
        async with get_session_factory()() as session:
            session.add(User(username=name, password_hash=hash_password("pass-word-123"),
                             is_admin=False, is_active=True))
            await session.commit()
    asyncio.run(_make())
    with TestClient(app) as c:
        _login(c, name, "pass-word-123")
        c.get("/users")
        r = c.post("/users/pending/deny-older", data={"days": "1", "csrf_token": c.cookies.get("lr_csrf")},
                   follow_redirects=False)
        assert r.status_code == 303, r.text
    assert old_name in _pending_names()
