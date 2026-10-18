"""#62: MCP server exposing the admin API as agent tools.

Two layers are locked:
- the MCP server registers the expected tool surface;
- the tool logic (RouterClient) drives the real admin REST API end-to-end — create a
  server, read back its routable signal, edit/enable/disable/revoke it, and list models —
  using a single admin token, exercised in-process against the ASGI app.
"""
from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager

import httpx
from sqlmodel import select

from llm_router.auth.tokens import hash_token
from llm_router.db import get_session_factory
from llm_router.main import app
from llm_router.models import AdminApiToken, ModelStatus, ServerModel, User
from llm_router_mcp.client import RouterAPIError, RouterClient
from llm_router_mcp.server import build_server

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]


async def _mint_admin_token() -> str:
    """Create a real admin API token directly in the DB and return its raw secret."""
    raw = f"lr-admin-test-{uuid.uuid4().hex}"

    async def run() -> None:
        factory = get_session_factory()
        async with factory() as s:
            admin = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None, "bootstrap admin missing (lifespan did not run)"
            s.add(AdminApiToken(user_id=admin.id, created_by=admin.id, name="mcp-test", token_hash=hash_token(raw)))
            await s.commit()

    await run()
    return raw


@asynccontextmanager
async def admin_client():
    """A RouterClient authenticated with a freshly minted admin token, hitting the ASGI app."""
    async with app.router.lifespan_context(app):
        raw = await _mint_admin_token()
        rc = RouterClient(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers={"Authorization": f"Bearer {raw}"},
            )
        )
        try:
            yield rc
        finally:
            await rc.aclose()


async def _add_model(server_id: int, model_id: str) -> None:
    factory = get_session_factory()
    async with factory() as s:
        s.add(ServerModel(server_id=server_id, model_id=model_id, status=ModelStatus.ready))
        await s.commit()


async def test_mcp_server_exposes_expected_tools():
    mcp = build_server(RouterClient(httpx.AsyncClient()))
    tools = await mcp.list_tools()
    names = {t.name for t in tools}
    required = {
        "list_servers", "get_server", "create_server", "update_server",
        "enable_server", "disable_server", "revoke_server", "list_models",
        "model_capacity", "connect_instructions",
    }
    assert required <= names, f"missing tools: {required - names}"


async def test_create_tunnel_server_returns_shown_once_secret():
    async with admin_client() as rc:
        created = await rc.create_server(name="mcp-tun", connect_mode="tunnel")
        assert created["connect_mode"] == "tunnel"
        assert created["tunnel_token"], "tunnel_token should be returned once"
        assert "docker run" in created["docker_command"]
        assert created["model_count"] == 0
        assert created["routable"] is False  # agent not connected yet
        assert created["online"] is False


async def test_connect_instructions_is_non_destructive():
    async with admin_client() as rc:
        created = await rc.create_server(name="mcp-tun-ci", connect_mode="tunnel")
        sid = created["id"]
        info = await rc.connect_instructions(sid)
        assert info["needs_agent"] is True
        # The command is copy-pasteable but the real secret is NOT embedded — it is a placeholder.
        assert "docker run" in info["docker_command"]
        assert "<PASTE_TUNNEL_TOKEN_FROM_CREATE>" in info["docker_command"]
        assert created["tunnel_token"] not in info["docker_command"]
        # A read must not mint a new token: the server is still routable-false / offline.
        again = await rc.get_server(sid)
        assert again["online"] is False


async def test_direct_server_connect_instructions_no_agent():
    async with admin_client() as rc:
        created = await rc.create_server(
            name="mcp-dir-ci", connect_mode="direct", engine_url="http://127.0.0.1:1"
        )
        info = await rc.connect_instructions(created["id"])
        assert info["needs_agent"] is False
        assert info["docker_command"] is None


async def test_enable_disable_round_trip():
    async with admin_client() as rc:
        created = await rc.create_server(name="mcp-toggle", connect_mode="tunnel")
        sid = created["id"]
        disabled = await rc.disable_server(sid)
        assert disabled["enabled"] is False
        assert disabled["routable"] is False
        enabled = await rc.enable_server(sid)
        assert enabled["enabled"] is True


async def test_update_server_changes_max_concurrent():
    async with admin_client() as rc:
        created = await rc.create_server(name="mcp-edit", connect_mode="tunnel", max_concurrent=2)
        sid = created["id"]
        assert created["max_concurrent"] == 2
        updated = await rc.update_server(sid, max_concurrent=8)
        assert updated["max_concurrent"] == 8
        # An omitted field is left unchanged.
        again = await rc.get_server(sid)
        assert again["max_concurrent"] == 8


async def test_revoke_server_drops_token_and_connection():
    async with admin_client() as rc:
        created = await rc.create_server(name="mcp-revoke", connect_mode="tunnel")
        revoked = await rc.revoke_server(created["id"])
        assert revoked["online"] is False
        assert revoked["status"] == "offline"


async def test_routable_and_list_models_flow():
    """The acceptance flow: create → (models present) → confirm routable → list exact ids."""
    async with admin_client() as rc:
        # A direct server whose engine is unreachable: discovery fails, status stays offline
        # (only `degraded` is not-live), so with a model present it is routable.
        created = await rc.create_server(
            name="mcp-routable", connect_mode="direct", engine_url="http://127.0.0.1:1"
        )
        sid = created["id"]
        assert created["routable"] is False  # no models yet

        await _add_model(sid, "gpt-test")

        got = await rc.get_server(sid)
        assert got["model_count"] == 1
        assert got["routable"] is True

        models = await rc.list_models()
        entry = next(m for m in models if m["server_id"] == sid)
        assert entry["public_id"] == "mcp-routable/gpt-test"
        assert entry["model_id"] == "gpt-test"


async def test_model_capacity_flow():
    """Capacity (#83): a live server offering a model contributes its max_concurrent."""
    async with admin_client() as rc:
        created = await rc.create_server(
            name="mcp-cap", connect_mode="direct", engine_url="http://127.0.0.1:1", max_concurrent=5
        )
        sid = created["id"]
        await _add_model(sid, "cap-model")

        agg = await rc.model_capacity()
        row = next((r for r in agg if r["model"] == "cap-model"), None)
        assert row is not None and row["capacity"] == 5

        one = await rc.model_capacity("cap-model")
        assert one["capacity"] == 5
        assert {s["server_id"] for s in one["servers"]} == {sid}

        # A model no live server offers → 404 surfaced as RouterAPIError.
        try:
            await rc.model_capacity("no-such-model")
        except RouterAPIError as exc:
            assert exc.status_code == 404
        else:  # pragma: no cover
            raise AssertionError("expected RouterAPIError for an unoffered model")


async def test_error_from_rest_is_surfaced():
    async with admin_client() as rc:
        try:
            await rc.get_server(999999)
        except RouterAPIError as exc:
            assert exc.status_code == 404
        else:  # pragma: no cover
            raise AssertionError("expected RouterAPIError for a missing server")
