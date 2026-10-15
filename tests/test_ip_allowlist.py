"""IP allow list (§11): CIDR parsing/matching, runtime settings, and /v1 enforcement."""
from __future__ import annotations

import asyncio
import os

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router import models
from llm_router.auth.keys import clear_key_cache
from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.config import get_settings
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import ClientKey, KeyPriority, User
from llm_router.net import ip_in_allowlist, parse_allowlist
from llm_router.security import hash_password
from llm_router.settings_runtime import reset_runtime_settings

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]


# --------------------------------------------------------------------------- unit: parsing + matching
def test_parse_allowlist_normalizes_addresses_and_ranges():
    assert parse_allowlist("192.168.0.0/16") == ["192.168.0.0/16"]
    assert parse_allowlist("203.0.113.7") == ["203.0.113.7/32"]  # bare IPv4 → host network
    assert parse_allowlist("2001:db8::1") == ["2001:db8::1/128"]  # bare IPv6 → host network
    # Newline / comma / space separated, de-duplicated, order preserved.
    assert parse_allowlist("10.0.0.0/8, 172.16.0.0/12\n10.0.0.0/8") == ["10.0.0.0/8", "172.16.0.0/12"]
    assert parse_allowlist(["10.0.0.0/8", "203.0.113.7"]) == ["10.0.0.0/8", "203.0.113.7/32"]
    assert parse_allowlist(None) == []
    assert parse_allowlist("") == []


def test_parse_allowlist_rejects_invalid_entries():
    for bad in ("not-an-ip", "10.0.0.0/999", "999.1.1.1"):
        try:
            parse_allowlist(bad)
        except ValueError:
            continue
        raise AssertionError(f"expected ValueError for {bad!r}")


def test_ip_in_allowlist_matches_and_fails_closed():
    allow = parse_allowlist("10.0.0.0/8 203.0.113.7 2001:db8::/32")
    assert ip_in_allowlist("10.5.5.5", allow)
    assert ip_in_allowlist("203.0.113.7", allow)
    assert ip_in_allowlist("2001:db8::5", allow)
    assert not ip_in_allowlist("192.168.1.1", allow)
    assert not ip_in_allowlist("11.0.0.1", allow)
    # Empty list allows everything, including unknown addresses.
    assert ip_in_allowlist("8.8.8.8", [])
    assert ip_in_allowlist(None, [])
    # A non-empty list fails closed on unknown / unparseable addresses.
    assert not ip_in_allowlist(None, allow)
    assert not ip_in_allowlist("testclient", allow)
    # IPv4-mapped IPv6 (uvicorn dual-stack peers) matches an IPv4 range.
    assert ip_in_allowlist("::ffff:10.5.5.5", allow)


# --------------------------------------------------------------------------- helpers
def _ensure_admin_and_key() -> str:
    raw = generate_client_key()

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
            session.add(ClientKey(
                user_id=admin.id, name="ip-test-key", key_hash=hash_token(raw),
                key_prefix="sk-lr-iptest", priority=KeyPriority.medium,
            ))
            await session.commit()

    asyncio.run(_go())
    return raw


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


# --------------------------------------------------------------------------- integration: /v1 gating
def test_ip_allowlist_gates_v1_requests():
    key = _ensure_admin_and_key()
    clear_key_cache()
    settings = get_settings()
    original = (list(settings.ip_allowlist), settings.trust_forwarded_for)
    try:
        with TestClient(app) as c:
            # Set after lifespan so a persisted override (if any) cannot shadow these.
            settings.ip_allowlist = parse_allowlist("10.0.0.0/8")
            settings.trust_forwarded_for = False
            body = {"model": "any-model", "messages": [{"role": "user", "content": "hi"}]}
            auth = {"Authorization": f"Bearer {key}"}

            # TestClient's peer is "testclient" (not an IP) → rejected once a list is set.
            blocked = c.post("/v1/chat/completions", json=body, headers=auth)
            assert blocked.status_code == 403
            assert blocked.json()["error"]["code"] == "ip_not_allowed"

            # Behind a proxy: a leftmost X-Forwarded-For inside the range is allowed
            # (reaches routing, which 404s because no server hosts the model).
            settings.trust_forwarded_for = True
            allowed = c.post(
                "/v1/chat/completions", json=body,
                headers={**auth, "X-Forwarded-For": "10.5.5.5, 203.0.113.9"},
            )
            assert allowed.status_code == 404
            assert allowed.json()["error"]["code"] == "model_not_found"

            # An X-Forwarded-For address outside the range is still blocked.
            denied = c.post(
                "/v1/chat/completions", json=body,
                headers={**auth, "X-Forwarded-For": "9.9.9.9"},
            )
            assert denied.status_code == 403
            assert denied.json()["error"]["code"] == "ip_not_allowed"
    finally:
        settings.ip_allowlist, settings.trust_forwarded_for = original
        clear_key_cache()


def test_empty_allowlist_accepts_every_client():
    key = _ensure_admin_and_key()
    clear_key_cache()
    settings = get_settings()
    original = list(settings.ip_allowlist)
    try:
        with TestClient(app) as c:
            settings.ip_allowlist = []
            resp = c.post(
                "/v1/chat/completions",
                json={"model": "any-model", "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": f"Bearer {key}"},
            )
            assert resp.status_code == 404  # allowed through to routing
            assert resp.json()["error"]["code"] == "model_not_found"
    finally:
        settings.ip_allowlist = original
        clear_key_cache()


# --------------------------------------------------------------------------- settings surface (§10.1)
def test_ip_allowlist_runtime_settings_rest_and_ssr():
    _ensure_admin_and_key()
    settings = get_settings()
    try:
        with TestClient(app) as c:
            _login(c)

            # REST: a list of addresses / CIDRs is normalized and applied live.
            updated = c.put(
                "/admin/api/v1/settings",
                json={"ip_allowlist": ["10.0.0.0/8", "203.0.113.7"], "trust_forwarded_for": True},
            )
            assert updated.status_code == 200
            assert updated.json()["overrides"]["ip_allowlist"] == ["10.0.0.0/8", "203.0.113.7/32"]
            assert get_settings().ip_allowlist == ["10.0.0.0/8", "203.0.113.7/32"]
            assert get_settings().trust_forwarded_for is True

            # Invalid entry rejected with 422.
            bad = c.put("/admin/api/v1/settings", json={"ip_allowlist": ["not-an-ip"]})
            assert bad.status_code == 422

            # SSR textarea (newline separated) round-trips through the same coercion.
            saved = c.post(
                "/settings",
                data={"csrf_token": c.cookies.get("lr_csrf"), "ip_allowlist": "172.16.0.0/12\n8.8.8.8"},
                follow_redirects=False,
            )
            assert saved.status_code == 303
            assert get_settings().ip_allowlist == ["172.16.0.0/12", "8.8.8.8/32"]

            # The settings page renders the allow-list card with the current entries.
            page = c.get("/settings")
            assert page.status_code == 200
            assert "Client IP allow list" in page.text
            assert "172.16.0.0/12" in page.text
    finally:
        asyncio.run(reset_runtime_settings())
