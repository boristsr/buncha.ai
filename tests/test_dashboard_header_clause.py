"""#809: the dashboard's opening clause renders lowercase after the page title.

Under `<h1>Dashboard</h1>` the first line read `your activity: **boristsr**. Metrics below cover the
last 24 hours.` — a paragraph directly under a page title reads as the start of one, so it should open
with a capital. The lowercase was not a typo in a string: the msgids are the bare clauses
(`your activity`, `admin (all activity)`), because #353 ruled these ids are clauses rather than whole
sentences — a translator is not handed a message id containing an element they might break. The fix
keeps that ruling and moves the capital into the clause itself, so the catalogs and the page agree on
what the sentence opens with, instead of the template capitalising a msgstr the catalogue holds
lowercase. Both branches move together, as the ticket asks.

Pinned here is the served page in both shapes — the admin branch the test client sees, and the
member branch the screenshot showed — because the two clauses are separate msgids and either could
drift back.
"""
from __future__ import annotations

import asyncio
import os
import uuid

from fastapi.testclient import TestClient

from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import User
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    assert client.post(
        "/login", data={"username": username, "password": password,
                        "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    ).status_code == 303


def _member(username: str, password: str) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            s.add(User(username=username, password_hash=hash_password(password),
                       is_admin=False, is_active=True))
            await s.commit()

    asyncio.run(_go())


def test_the_admin_branch_opens_with_a_capital():
    with TestClient(app) as client:
        _login(client, ADMIN_USER, ADMIN_PASS)
        html = client.get("/").text
    assert "Admin (all activity): <strong>" in html, "the header clause opens lowercase again"
    assert "admin (all activity): <strong>" not in html


def test_the_member_branch_opens_with_a_capital():
    username = f"cap-{uuid.uuid4().hex[:8]}"
    password = "Cap-Test-9413!"
    _member(username, password)
    with TestClient(app) as client:
        _login(client, username, password)
        html = client.get("/").text
    assert f"Your activity: <strong>{username}</strong>" in html, \
        "the member's header clause opens lowercase again"
    assert "your activity: <strong>" not in html