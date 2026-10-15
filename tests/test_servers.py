"""Phase 3 server-registration flow: API + SSR page + generated Docker command (§16.3).

engine_url uses a dead local port (59999), never 127.0.0.1:8000, so this suite can never
dial a developer's running dev instance.
"""
from __future__ import annotations

import os

from fastapi.testclient import TestClient

from llm_router.main import app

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


def test_api_server_registration_and_command():
    with TestClient(app) as c:
        _login(c)
        r = c.post(
            "/admin/api/v1/servers",
            json={"name": "vllm-1", "connect_mode": "tunnel", "engine_url": "http://127.0.0.1:59999"},
        )
        assert r.status_code == 201
        body = r.json()
        sid = body["id"]
        assert body["tunnel_token"].startswith("tun-")
        assert "docker run" in body["docker_command"]
        assert body["tunnel_token"] in body["docker_command"]

        # Listed for the owner.
        listed = c.get("/admin/api/v1/servers").json()
        assert any(s["id"] == sid for s in listed)

        # Regenerate issues a new token.
        regen = c.post(f"/admin/api/v1/servers/{sid}/regenerate-token")
        assert regen.status_code == 200
        assert regen.json()["tunnel_token"] != body["tunnel_token"]

        # Revoke then delete.
        assert c.post(f"/admin/api/v1/servers/{sid}/revoke").status_code == 200
        assert c.delete(f"/admin/api/v1/servers/{sid}").status_code == 204


def test_ssr_servers_page_and_register():
    with TestClient(app) as c:
        _login(c)
        page = c.get("/servers")
        assert page.status_code == 200
        assert "Register a server" in page.text

        token = c.cookies.get("lr_csrf")
        r = c.post(
            "/servers",
            data={"name": "ssr-vllm", "engine_url": "http://127.0.0.1:59999", "csrf_token": token},
        )
        assert r.status_code == 200
        assert "docker run" in r.text
        assert "ssr-vllm" in r.text


def test_servers_require_login():
    with TestClient(app) as c:
        r = c.get("/servers", follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == "/login"
