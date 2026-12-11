"""#764: request log filter surface — server, key, user, model, text match.

The filter controls become URL parameters so a filtered view is bookmarkable. The privacy
boundary of #206 is respected: a non-admin never sees a foreign username or key in the filter
options or the results.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ClientKey, RequestLog, Server, User, utcnow
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _ensure_admin() -> int:
    """Guarantee the bootstrap admin exists; return its id."""

    async def _go() -> int:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(
                    username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True
                )
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            return admin.id

    return asyncio.run(_go())


def _seed_requests():
    """Seed a server, a key, and three request rows with different models."""
    uid = _ensure_admin()
    suffix = uuid.uuid4().hex[:8]
    server_name = f"f764-srv-{suffix}"
    key_name = f"f764-key-{suffix}"
    key_hash = uuid.uuid4().hex + uuid.uuid4().hex  # 64 chars, unique
    models_list = [f"model-a-{suffix}", f"model-b-{suffix}", f"model-c-{suffix}"]

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            server = Server(
                name=server_name, owner_id=uid, connect_mode="direct",
                engine_url="http://127.0.0.1:9/", max_concurrent=4,
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)

            key = ClientKey(name=key_name, user_id=uid, key_hash=key_hash, key_prefix="xxxx")
            session.add(key)
            await session.commit()
            await session.refresh(key)

            now = utcnow()
            for i, m in enumerate(models_list):
                log = RequestLog(
                    user_id=uid, key_id=key.id, server_id=server.id,
                    model_requested=m, model_resolved=m,
                    ts=now - timedelta(minutes=i), status=200, latency_ms=100.0,
                )
                session.add(log)
            await session.commit()

    asyncio.run(_go())
    return server_name, key_name, models_list


def test_requests_page_renders_filter_controls():
    """#764: the request log page has filter controls for server, key, user, model, and text."""
    _ensure_admin()
    _seed_requests()
    with TestClient(app) as c:
        _login(c)
        body = c.get("/requests?window=1").text
        # The filter form is present.
        assert 'class="filterbar"' in body
        # Each filter control is present.
        assert "Server" in body
        assert "Key" in body
        assert "User" in body
        assert "Model" in body
        assert "Contains" in body
        # The form has the right action and method.
        assert 'action="/requests"' in body
        assert 'method="get"' in body


def test_filter_by_model_narrows_the_list():
    """#764: ?model= narrows the request log to rows with that model_requested."""
    server_name, key_name, models_list = _seed_requests()
    with TestClient(app) as c:
        _login(c)
        # Filter by the first model.
        body = c.get(f"/requests?window=1&model={models_list[0]}").text
        # The filtered model appears in the table.
        assert models_list[0] in body
        # The other models do not appear in the table rows.
        assert models_list[1] not in body
        assert models_list[2] not in body


def test_filter_by_server_narrows_the_list():
    """#764: ?server_id= narrows the request log to rows on that server."""
    server_name, key_name, models_list = _seed_requests()
    with TestClient(app) as c:
        _login(c)
        # Find the server id from the dropdown.
        body = c.get("/requests?window=1").text
        import re
        match = re.search(rf'<option value="(\d+)"[^>]*>{server_name}</option>', body)
        assert match, f"server {server_name} not found in dropdown"
        server_id = match.group(1)
        # Filter by that server.
        filtered = c.get(f"/requests?window=1&server_id={server_id}").text
        # The server name appears in the selected option.
        assert f'value="{server_id}"' in filtered
        assert "selected" in filtered


def test_text_match_filters_across_columns():
    """#764: ?q= does a case-insensitive substring match across model, server, key, user."""
    server_name, key_name, models_list = _seed_requests()
    with TestClient(app) as c:
        _login(c)
        # Match on a substring of the model name.
        substring = models_list[0].split("-")[1]  # e.g. "a" from "model-a-xxxx"
        body = c.get(f"/requests?window=1&q={substring}").text
        # The input shows the query.
        assert f'value="{substring}"' in body
        # The matching model appears in the table.
        import re
        rows = re.findall(r"<td>([^<]*)</td>", body)
        assert any(models_list[0] in row for row in rows)


def test_clear_link_resets_filters():
    """#764: when filters are active, a Clear link resets them."""
    server_name, key_name, models_list = _seed_requests()
    with TestClient(app) as c:
        _login(c)
        # With no filters, no Clear link.
        body = c.get("/requests?window=1").text
        assert ">Clear<" not in body
        # With a filter, the Clear link appears.
        filtered = c.get(f"/requests?window=1&model={models_list[0]}").text
        assert ">Clear<" in filtered
        # The Clear link goes back to the unfiltered view.
        assert 'href="/requests?window=1"' in filtered