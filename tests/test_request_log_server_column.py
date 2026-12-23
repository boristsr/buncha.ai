"""#986: the request log Server column shows display_name first and the relay machine on refusals.

The maintainer's ruling (2026-12-23): (A) a route-level refusal whose `relay_server_id` names the
machine the chain could not reach reads `relay · <name> #<id>` instead of an em dash, and (C) the
Server cell prints the server's `display_name` first, matching the server card, with the slug as
tooltip/fallback. The per-server error rate (#133) is a different reader and is untouched.
"""
from __future__ import annotations

import asyncio
import os
import re
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import delete, select

from buncha_ai import models
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import RequestLog, Server, User, utcnow
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                    "csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303


def _ensure_admin() -> int:
    async def _go() -> int:
        async with get_engine().begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        async with get_session_factory()() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                             is_admin=True)
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            assert admin.id is not None
            return admin.id
    return asyncio.run(_go())


def _seed():
    uid = _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    slug = f"studio-{tag}"
    display = f"Studio GPU {tag}"
    plain_slug = f"plain-{tag}"
    served_model = f"served-{tag}"
    relay_model = f"relay-{tag}"
    plain_model = f"plain-{tag}"

    async def _go():
        async with get_session_factory()() as session:
            named = Server(name=slug, display_name=display, owner_id=uid,
                           connect_mode="direct", engine_url="http://127.0.0.1:9/")
            plain = Server(name=plain_slug, owner_id=uid,
                           connect_mode="direct", engine_url="http://127.0.0.1:9/")
            session.add_all([named, plain])
            await session.commit()
            await session.refresh(named)
            await session.refresh(plain)
            now = utcnow()
            served = RequestLog(user_id=uid, server_id=named.id, model_requested=served_model,
                                model_resolved=served_model, ts=now, status=200, latency_ms=10.0)
            relay = RequestLog(user_id=uid, server_id=None, relay_server_id=named.id,
                               model_requested=relay_model, model_resolved=relay_model,
                               ts=now - timedelta(seconds=1), status=502,
                               error_class="relay_transport_failure", latency_ms=5.0)
            plain_row = RequestLog(user_id=uid, server_id=plain.id,
                                   model_requested=plain_model, model_resolved=plain_model,
                                   ts=now - timedelta(seconds=2), status=200, latency_ms=8.0)
            session.add_all([served, relay, plain_row])
            await session.commit()
            for row in (served, relay, plain_row):
                await session.refresh(row)
            return {
                "slug": slug, "display": display, "plain_slug": plain_slug,
                "served_model": served_model, "relay_model": relay_model,
                "plain_model": plain_model, "named_id": named.id, "plain_id": plain.id,
                "served_id": served.id, "relay_id": relay.id, "plain_row_id": plain_row.id,
            }
    return asyncio.run(_go())


def _cleanup(seed: dict) -> None:
    async def _go():
        async with get_session_factory()() as session:
            await session.exec(delete(RequestLog).where(
                RequestLog.id.in_([seed["served_id"], seed["relay_id"], seed["plain_row_id"]])))
            await session.exec(delete(Server).where(
                Server.id.in_([seed["named_id"], seed["plain_id"]])))
            await session.commit()
    asyncio.run(_go())


def _row_cells(html: str, model: str) -> list[str]:
    """The <td> cells of the table row whose model cell names `model`."""
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.DOTALL):
        if model in row:
            return re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL)
    raise AssertionError(f"row for {model} not found")


def test_server_cell_prefers_display_name_with_slug_tooltip_and_falls_back():
    seed = _seed()
    try:
        with TestClient(app) as c:
            _login(c)
            body = c.get("/requests?window=1").text
            named = _row_cells(body, seed["served_model"])[6]
            assert seed["display"] in named
            assert f'title="{seed["slug"]}"' in named
            assert f'#{seed["named_id"]}' in named
            plain = _row_cells(body, seed["plain_model"])[6]
            assert seed["plain_slug"] in plain and f'#{seed["plain_id"]}' in plain
            # Detail page uses the same cell shape.
            detail = c.get(f"/requests/{seed['served_id']}").text
            assert seed["display"] in detail and f'title="{seed["slug"]}"' in detail
            # Dashboard recent activity agrees with the request log (#679).
            dashboard = c.get("/").text
            assert seed["display"] in dashboard
            # Text search reaches the display name the page now prints.
            found = c.get(f"/requests?window=1&q=Studio GPU {seed['display'].split()[-1]}").text
            assert seed["served_model"] in found
    finally:
        _cleanup(seed)


def test_relay_refusal_shows_the_machine_the_chain_could_not_reach():
    seed = _seed()
    try:
        with TestClient(app) as c:
            _login(c)
            body = c.get("/requests?window=1").text
            relay_cell = _row_cells(body, seed["relay_model"])[6]
            assert "relay ·" in relay_cell
            assert seed["display"] in relay_cell
            assert f'#{seed["named_id"]}' in relay_cell
            assert "an em dash means no server was chosen" in body  # header tooltip still explains blanks
            detail = c.get(f"/requests/{seed['relay_id']}").text
            assert "relay ·" in detail and seed["display"] in detail
            assert "named a machine the router could not reach" in detail
    finally:
        _cleanup(seed)
