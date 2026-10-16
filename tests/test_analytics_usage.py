"""Analytics grouped by user and by API key (#30): requests + tokens per account and per key,
verified against seeded RequestLog rows and the SSR / REST surfaces."""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router import models
from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import ClientKey, RequestLog, User, utcnow
from llm_router.monitor import analytics
from llm_router.security import hash_password

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]


def _seed() -> dict:
    """Two accounts, three keys, and request rows with distinct counts / token sums.

    alice: key a1 (2 req, one a 500) + key a2 (1 req) -> 3 req, 1 error, 160 in / 920 out.
    bob:   key b1 (2 req)                              -> 2 req, 0 errors,   2 in /   4 out.
    """
    tag = uuid.uuid4().hex[:10]
    alice, bob = f"alice-{tag}", f"bob-{tag}"
    info: dict = {}

    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True)
                session.add(admin)
                await session.commit()
                await session.refresh(admin)

            u_a = User(username=alice, password_hash=hash_password("passw0rd123"), is_admin=False)
            u_b = User(username=bob, password_hash=hash_password("passw0rd123"), is_admin=False)
            session.add_all([u_a, u_b])
            await session.commit()
            await session.refresh(u_a)
            await session.refresh(u_b)

            def mk_key(user_id: int, name: str) -> ClientKey:
                return ClientKey(
                    user_id=user_id, name=name, key_hash=hash_token(generate_client_key()),
                    key_prefix="sk-lr-usage",
                )

            k_a1, k_a2, k_b1 = mk_key(u_a.id, f"a1-{tag}"), mk_key(u_a.id, f"a2-{tag}"), mk_key(u_b.id, f"b1-{tag}")
            session.add_all([k_a1, k_a2, k_b1])
            await session.commit()
            for k in (k_a1, k_a2, k_b1):
                await session.refresh(k)

            model = f"usage-{tag}"

            def log(key_id, user_id, status, latency, ptok, ctok) -> RequestLog:
                return RequestLog(
                    ts=utcnow(), model_requested=model, model_resolved=model,
                    user_id=user_id, key_id=key_id, status=status, latency_ms=latency,
                    prompt_tokens=ptok, completion_tokens=ctok,
                )

            session.add_all([
                log(k_a1.id, u_a.id, 200, 1000, 100, 800),  # alice / a1 served
                log(k_a1.id, u_a.id, 500, 300, 50, 100),    # alice / a1 errored
                log(k_a2.id, u_a.id, 200, 200, 10, 20),     # alice / a2 served
                log(k_b1.id, u_b.id, 200, 400, 1, 2),       # bob / b1 served
                log(k_b1.id, u_b.id, 200, 600, 1, 2),       # bob / b1 served
            ])
            await session.commit()
            info.update(
                alice=alice, bob=bob, alice_id=u_a.id, bob_id=u_b.id,
                a1=k_a1.name, a2=k_a2.name, b1=k_b1.name,
            )

    asyncio.run(_go())
    return info


def _run(coro_fn):
    async def _go():
        factory = get_session_factory()
        async with factory() as session:
            return await coro_fn(session)

    return asyncio.run(_go())


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


# --------------------------------------------------------------------------- query layer
def test_usage_by_user_aggregates_requests_tokens_and_errors():
    info = _seed()
    rows = _run(lambda s: analytics.usage_by_user(s, since=utcnow() - timedelta(hours=1), limit=1000))
    a = next((r for r in rows if r["username"] == info["alice"]), None)
    b = next((r for r in rows if r["username"] == info["bob"]), None)
    assert a is not None and b is not None
    assert a["count"] == 3 and a["errors"] == 1
    assert a["prompt_tokens"] == 160 and a["completion_tokens"] == 920 and a["total_tokens"] == 1080
    assert b["count"] == 2 and b["errors"] == 0
    assert b["prompt_tokens"] == 2 and b["completion_tokens"] == 4 and b["total_tokens"] == 6


def test_usage_by_key_aggregates_requests_tokens_and_errors():
    info = _seed()
    rows = _run(lambda s: analytics.usage_by_key(s, since=utcnow() - timedelta(hours=1), limit=1000))
    a1 = next((r for r in rows if r["key_name"] == info["a1"]), None)
    a2 = next((r for r in rows if r["key_name"] == info["a2"]), None)
    b1 = next((r for r in rows if r["key_name"] == info["b1"]), None)
    assert a1 and a2 and b1
    assert a1["count"] == 2 and a1["errors"] == 1 and a1["total_tokens"] == 1050
    assert a2["count"] == 1 and a2["errors"] == 0 and a2["total_tokens"] == 30
    assert b1["count"] == 2 and b1["errors"] == 0 and b1["total_tokens"] == 6


def test_usage_grouping_is_scoped_to_the_requesting_user():
    info = _seed()
    # A non-admin (bob) sees only his own account / key, never alice's.
    users = _run(lambda s: analytics.usage_by_user(
        s, since=utcnow() - timedelta(hours=1), user_id=info["bob_id"], limit=1000))
    assert {r["username"] for r in users} == {info["bob"]}
    keys = _run(lambda s: analytics.usage_by_key(
        s, since=utcnow() - timedelta(hours=1), user_id=info["bob_id"], limit=1000))
    assert {r["key_name"] for r in keys} == {info["b1"]}


# --------------------------------------------------------------------------- SSR + REST surfaces
def test_analytics_page_renders_by_user_and_by_key_sections():
    _seed()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/analytics?window=1")
        assert page.status_code == 200
        assert "By user" in page.text
        assert "By API key" in page.text


def test_analytics_rest_users_and_keys():
    info = _seed()
    with TestClient(app) as c:
        _login(c)

        users = c.get("/admin/api/v1/analytics/users?window=1&limit=200")
        assert users.status_code == 200
        body = users.json()
        assert {info["alice"], info["bob"]} <= {r["username"] for r in body}
        assert all({"count", "errors", "prompt_tokens", "completion_tokens", "total_tokens"} <= set(r) for r in body)

        keys = c.get("/admin/api/v1/analytics/keys?window=1&limit=200")
        assert keys.status_code == 200
        kbody = keys.json()
        assert {info["a1"], info["a2"], info["b1"]} <= {r["key_name"] for r in kbody}
