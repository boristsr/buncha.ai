"""Selective-sharing picker (#65): the flat checkbox list becomes a searchable picker.

The server still renders a plain checkbox fallback (`.user-picker-fallback`) so the form works with
no JavaScript, and `share_user_ids` remains the submitted contract (the web handlers are unchanged).
When JS runs, `static/share-picker.js` reads those checkboxes, removes the fallback, and rebuilds the
selection as a search box + candidate list + removable chips. These tests assert the server-rendered
side: the picker scaffolding, the shared script include, and that existing grantees come back checked
so the picker seeds them as chips.
"""
from __future__ import annotations

import asyncio
import os

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router.db import get_session_factory
from llm_router.main import app
from llm_router.models import Server, User

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient, path: str = "/servers") -> str:
    client.get(path)
    return client.cookies.get("lr_csrf")


def _user_id_by_name(username: str) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            row = (await session.exec(select(User).where(User.username == username))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _seed_server_and_user(name: str, peer: str) -> None:
    with TestClient(app) as c:
        _login(c)
        c.post("/servers", data={"name": name, "engine_url": DEAD_ENGINE,
                                 "connect_mode": "tunnel", "csrf_token": _csrf(c)})
        c.post("/users", data={"username": peer, "password": "peerpassword",
                               "csrf_token": _csrf(c)})


def test_servers_page_renders_searchable_picker():
    _seed_server_and_user("picker-srv", "pickerpeer")
    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers").text

    # Picker scaffolding + the shared script that drives it.
    assert "data-share-picker" in html
    assert 'class="user-picker"' in html
    assert 'class="user-search"' in html
    assert "/static/share-picker.js" in html
    # The no-JS fallback is still present and still submits share_user_ids.
    assert "user-picker-fallback" in html
    assert 'name="share_user_ids"' in html
    assert 'data-name="pickerpeer"' in html


def _server_id_by_name(name: str) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            row = (await session.exec(select(Server).where(Server.name == name))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def test_servers_page_marks_existing_grantee_checked():
    _seed_server_and_user("picker-grant", "grantpeer")
    sid = _server_id_by_name("picker-grant")
    peer = _user_id_by_name("grantpeer")
    with TestClient(app) as c:
        _login(c)
        c.post(
            f"/servers/{sid}",
            data={"name": "picker-grant", "engine_url": DEAD_ENGINE, "max_concurrent": "8",
                  "node_type": "auto", "share_scope": "specific", "share_user_ids": [peer],
                  "csrf_token": _csrf(c)},
            follow_redirects=False,
        )
        html = c.get("/servers").text

    # The granted peer comes back checked so the JS picker seeds it as a removable chip.
    checked = f'value="{peer}"'
    idx = html.find(checked)
    assert idx != -1
    window = html[idx:idx + 200]
    assert "checked" in window


def test_virtual_page_renders_searchable_picker():
    _seed_server_and_user("picker-virtual", "virtualpeer")
    with TestClient(app) as c:
        _login(c)
        html = c.get("/virtual").text

    assert "data-share-picker" in html
    assert 'class="user-picker"' in html
    assert 'class="user-search"' in html
    assert "/static/share-picker.js" in html
    assert "user-picker-fallback" in html
    assert 'data-name="virtualpeer"' in html
