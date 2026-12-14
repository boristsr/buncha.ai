"""IP allow list (§11): CIDR parsing/matching, runtime settings, and /v1 enforcement."""
from __future__ import annotations

import asyncio
import os

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai import models
from buncha_ai.auth.keys import clear_key_cache
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ClientKey, KeyPriority, User
from buncha_ai.net import ip_in_allowlist, parse_allowlist
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import reset_runtime_settings

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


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
    original = (list(settings.ip_allowlist), list(settings.trusted_proxy_cidrs))
    try:
        with TestClient(app) as c:
            # Set after lifespan so a persisted override (if any) cannot shadow these.
            settings.ip_allowlist = parse_allowlist("10.0.0.0/8")
            settings.trusted_proxy_cidrs = []
            body = {"model": "any-model", "messages": [{"role": "user", "content": "hi"}]}
            auth = {"Authorization": f"Bearer {key}"}

            # TestClient's peer is "testclient" (not an IP) → rejected once a list is set.
            blocked = c.post("/v1/chat/completions", json=body, headers=auth)
            assert blocked.status_code == 403
            assert blocked.json()["error"]["code"] == "ip_not_allowed"

            # And an `X-Forwarded-For` naming an address inside the range does not open the door
            # (#443): nothing is listed as a proxy, so the header is not read at all and the
            # un-forgeable peer still decides. Before #443 this request was admitted on the
            # caller's own word.
            for forwarded in ("10.5.5.5, 203.0.113.9", "10.5.5.5"):
                spoofed = c.post(
                    "/v1/chat/completions", json=body,
                    headers={**auth, "X-Forwarded-For": forwarded},
                )
                assert spoofed.status_code == 403, forwarded
                assert spoofed.json()["error"]["code"] == "ip_not_allowed", forwarded

            # The listed-proxy path — where the chain *is* read, from the right — is proven in
            # tests/test_trusted_proxies.py, which rewrites the TCP peer to an address it lists.
    finally:
        settings.ip_allowlist, settings.trusted_proxy_cidrs = original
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
    try:
        with TestClient(app) as c:
            _login(c)

            # REST: a list of addresses / CIDRs is normalized and applied live.
            updated = c.put(
                "/admin/api/v1/settings",
                json={"ip_allowlist": ["10.0.0.0/8", "203.0.113.7"],
                      "trusted_proxy_cidrs": ["10.0.0.1", "127.0.0.0/8"]},
            )
            assert updated.status_code == 200
            assert updated.json()["overrides"]["ip_allowlist"] == ["10.0.0.0/8", "203.0.113.7/32"]
            assert get_settings().ip_allowlist == ["10.0.0.0/8", "203.0.113.7/32"]
            # #443's list is normalized the same way an allow list is: a bare address is a host.
            assert updated.json()["overrides"]["trusted_proxy_cidrs"] == ["10.0.0.1/32", "127.0.0.0/8"]
            assert get_settings().trusted_proxy_cidrs == ["10.0.0.1/32", "127.0.0.0/8"]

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
