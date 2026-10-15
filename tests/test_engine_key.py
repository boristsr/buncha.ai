"""Router-managed upstream engine API key (§11).

The engine key is stored encrypted in the router and attached to the outbound request as
`Authorization: Bearer …`. Direct mode: the router sends it. Tunnel mode: build_client
attaches it and TunnelTransport carries it down the tunnel for the agent to relay — so the
agent stores no key and rotating it needs no agent redeploy or router restart.
"""
from __future__ import annotations

import asyncio
import os

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router.command import generate_docker_command
from llm_router.config import get_settings
from llm_router.db import get_session_factory
from llm_router.main import app
from llm_router.models import ConnectMode, Server
from llm_router.proxy.transport import build_client
from llm_router.security import encrypt_secret

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
# An unused port: discovery probes it and fails fast, with no cross-talk to a real engine.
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


def _csrf(client: TestClient) -> str:
    client.get("/servers")
    return client.cookies.get("lr_csrf")


def _server_id_by_name(name: str) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            server = (await session.exec(select(Server).where(Server.name == name))).first()
            assert server is not None and server.id is not None
            return server.id

    return asyncio.run(_go())


def _card_has_key_badge(html: str, name: str) -> bool:
    """Scope the "key set" badge to this server's own card (the page lists all servers)."""
    i = html.find(f">{name}</strong>")
    if i == -1:
        return False
    j = html.find('class="card server-card', i + 1)
    segment = html[i: j if j != -1 else len(html)]
    return "key set" in segment


def _load_server(server_id: int) -> Server:
    async def _go() -> Server:
        factory = get_session_factory()
        async with factory() as session:
            server = await session.get(Server, server_id)
            assert server is not None
            return server

    return asyncio.run(_go())


def _auth_header(server: Server) -> str | None:
    client = build_client(server)
    try:
        return client.headers.get("authorization")
    finally:
        asyncio.run(client.aclose())


# --------------------------------------------------------------------------- transport
def test_build_client_attaches_engine_key_in_both_modes():
    secret = get_settings().secret_key

    def make(mode: ConnectMode, key: str | None) -> Server:
        return Server(
            owner_id=1, name=f"{mode.value}-srv", connect_mode=mode,
            engine_url=DEAD_ENGINE,
            engine_api_key_enc=encrypt_secret(secret, key) if key else None,
        )

    assert _auth_header(make(ConnectMode.direct, "sk-direct")) == "Bearer sk-direct"
    assert _auth_header(make(ConnectMode.tunnel, "sk-tunnel")) == "Bearer sk-tunnel"
    # No key configured → no Authorization header is injected.
    assert _auth_header(make(ConnectMode.direct, None)) is None
    assert _auth_header(make(ConnectMode.tunnel, None)) is None


def test_docker_command_never_bakes_in_the_engine_key():
    cmd = generate_docker_command(get_settings(), "tun-abc", DEAD_ENGINE)
    assert "docker run" in cmd
    assert "ENGINE_API_KEY" not in cmd  # the agent is never given the key


# --------------------------------------------------------------------------- web UI
def test_web_register_direct_stores_and_attaches_key():
    with TestClient(app) as c:
        _login(c)
        r = c.post(
            "/servers",
            data={
                "name": "keyed-direct", "engine_url": DEAD_ENGINE,
                "connect_mode": "direct", "upstream_api_key": "sk-web-direct",
                "csrf_token": _csrf(c),
            },
        )
        assert r.status_code == 200
        assert _card_has_key_badge(r.text, "keyed-direct")  # badge on this server's card
        sid = _server_id_by_name("keyed-direct")

    server = _load_server(sid)
    assert server.engine_api_key_enc and server.engine_api_key_enc != "sk-web-direct"  # encrypted at rest
    assert _auth_header(server) == "Bearer sk-web-direct"


def test_web_update_sets_then_clears_key():
    with TestClient(app) as c:
        _login(c)
        r = c.post(
            "/servers",
            data={"name": "keyed-tunnel", "engine_url": DEAD_ENGINE,
                  "connect_mode": "tunnel", "csrf_token": _csrf(c)},
        )
        sid = _server_id_by_name("keyed-tunnel")
        assert not _card_has_key_badge(r.text, "keyed-tunnel")  # not set yet

        # Set the key via the per-server settings form.
        r = c.post(
            f"/servers/{sid}",
            data={"name": "keyed-tunnel", "engine_url": DEAD_ENGINE, "max_concurrent": "8",
                  "node_type": "auto", "share_scope": "owner",
                  "upstream_api_key": "sk-tun-1", "csrf_token": _csrf(c)},
        )
        assert r.status_code == 200 and _card_has_key_badge(r.text, "keyed-tunnel")

    assert _auth_header(_load_server(sid)) == "Bearer sk-tun-1"

    with TestClient(app) as c:
        _login(c)
        # Blank key + the clear checkbox wipes the stored key.
        c.post(
            f"/servers/{sid}",
            data={"name": "keyed-tunnel", "engine_url": DEAD_ENGINE, "max_concurrent": "8",
                  "node_type": "auto", "share_scope": "owner",
                  "upstream_api_key": "", "clear_engine_key": "1", "csrf_token": _csrf(c)},
        )

    assert _load_server(sid).engine_api_key_enc is None
    assert _auth_header(_load_server(sid)) is None


# --------------------------------------------------------------------------- REST + rotation
def test_rest_api_never_leaks_the_engine_key():
    with TestClient(app) as c:
        _login(c)
        created = c.post(
            "/admin/api/v1/servers",
            json={"name": "no-leak", "connect_mode": "tunnel",
                  "engine_url": DEAD_ENGINE, "upstream_api_key": "sk-secret"},
        ).json()
        listed = c.get("/admin/api/v1/servers").json()
    blob = str(created) + str(listed)
    assert "sk-secret" not in blob and "engine_api_key" not in blob


def test_rotation_applies_without_agent_redeploy():
    with TestClient(app) as c:
        _login(c)
        sid = c.post(
            "/admin/api/v1/servers",
            json={"name": "rot", "connect_mode": "tunnel",
                  "engine_url": DEAD_ENGINE, "upstream_api_key": "sk-A"},
        ).json()["id"]

    assert _auth_header(_load_server(sid)) == "Bearer sk-A"

    # Rotate purely in the router: the next request uses the new key, agent untouched.
    with TestClient(app) as c:
        _login(c)
        r = c.patch(f"/admin/api/v1/servers/{sid}", json={"upstream_api_key": "sk-B"})
        assert r.status_code == 200

    assert _auth_header(_load_server(sid)) == "Bearer sk-B"

    # "" clears it via the API too.
    with TestClient(app) as c:
        _login(c)
        c.patch(f"/admin/api/v1/servers/{sid}", json={"upstream_api_key": ""})

    assert _load_server(sid).engine_api_key_enc is None
