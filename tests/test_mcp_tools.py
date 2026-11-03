"""#62: MCP server exposing the admin API as agent tools.

Two layers are locked:
- the MCP server registers the expected tool surface;
- the tool logic (RouterClient) drives the real admin REST API end-to-end — create a
  server, read back its routable signal, edit/enable/disable/revoke it, and list models —
  using a single admin token, exercised in-process against the ASGI app.

#297 adds the whole-config document, and it is checked on both layers too: the request the tools
build (`GET`/`POST /admin/api/v1/config`, `format`, and `acknowledge_posture` only when the caller
asked for it, #279) is asserted against a recording transport, and a refused posture row is asserted
to reach the agent as the `posture_skipped` counter rather than as a silent 200.
"""
from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager

import httpx
import pytest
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
        # #297: the config document is what makes a capability overlay or a price reachable at all.
        "export_config", "import_config",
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


# --------------------------------------------------------------------------- config document (#297)
def _recording_client(handler: Callable[[httpx.Request], httpx.Response]) -> RouterClient:
    """A RouterClient whose transport only records what the tools asked for.

    The shape of the call is the contract here — which route, which query parameters, which body —
    and a recording transport states it exactly, the way `curl` would be read on the command line.
    """
    return RouterClient(httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="http://testserver",
        headers={"Authorization": "Bearer test-token"},
    ))


async def test_export_config_reads_the_config_route_in_either_format():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.params.get("format") == "yaml":
            # The route answers YAML text, which is why the client cannot always call `.json()`.
            return httpx.Response(200, text="version: 2\nservers: []\n",
                                  headers={"content-type": "application/x-yaml"})
        return httpx.Response(200, json={"version": 2, "settings": {}, "servers": []})

    rc = _recording_client(handler)
    try:
        doc = await rc.export_config()
        yaml_doc = await rc.export_config("yaml")
    finally:
        await rc.aclose()

    assert doc["version"] == 2
    assert yaml_doc.startswith("version: 2")  # text, not a parsed object
    assert [(r.method, r.url.path) for r in calls] == [
        ("GET", "/admin/api/v1/config"), ("GET", "/admin/api/v1/config")]
    assert [r.url.params["format"] for r in calls] == ["json", "yaml"]


async def test_import_config_posts_the_document_and_adds_the_acknowledgement_only_when_asked():
    """#279's rule stated as a wire shape: the permission rides on the call, and the default call
    must be byte-for-byte an unacknowledged import."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"settings": 1, "posture_skipped": 1,
                                         "posture_applied": 0})

    doc = {"version": 2, "settings": {"trust_forwarded_for": True}}
    rc = _recording_client(handler)
    try:
        first = await rc.import_config(doc)
        second = await rc.import_config(doc, acknowledge_posture=True)
    finally:
        await rc.aclose()

    assert first["posture_skipped"] == 1, "the counter a refused row produces must survive"
    assert second["posture_applied"] == 0
    assert [(r.method, r.url.path) for r in calls] == [
        ("POST", "/admin/api/v1/config"), ("POST", "/admin/api/v1/config")]
    assert "acknowledge_posture" not in calls[0].url.params  # the plain call cannot loosen
    assert calls[1].url.params["acknowledge_posture"] == "true"
    assert [json.loads(r.content) for r in calls] == [doc, doc]  # the document never carries it
    assert [r.url.params["format"] for r in calls] == ["json", "json"]


async def test_a_yaml_document_is_sent_as_text_with_its_content_type():
    """`POST /config` reads the body verbatim and decides by `format`, so YAML cannot be sent as JSON."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"settings": 0})

    rc = _recording_client(handler)
    try:
        await rc.import_config("version: 2\nsettings:\n  server_name: Omni\n", fmt="yaml")
    finally:
        await rc.aclose()

    assert len(calls) == 1
    assert calls[0].headers["content-type"] == "application/x-yaml"
    assert calls[0].content.decode().startswith("version: 2")
    assert calls[0].url.params["format"] == "yaml"


async def test_a_document_and_a_format_that_do_not_match_are_refused_before_the_call():
    """The mistake an agent actually makes: pasting YAML text into a json import, or the reverse."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - must not run
        calls.append(request)
        return httpx.Response(200, json={})

    rc = _recording_client(handler)
    try:
        with pytest.raises(ValueError, match="yaml config document must be sent as text"):
            await rc.import_config({"version": 2}, fmt="yaml")
        with pytest.raises(ValueError, match="json config document must be the exported object"):
            await rc.import_config("version: 2\n", fmt="json")
    finally:
        await rc.aclose()
    assert calls == []


async def test_a_refused_posture_row_reaches_the_agent_as_a_counter():
    """End to end, through the real route: the tool result says what was refused (#279).

    `trust_forwarded_for` is hardened at `false` here, so proposing `true` is the laxing move an
    import must refuse. Asserting it through `RouterClient` is the point — a tool that returned only
    "200 OK" would leave an agent re-importing the same document twice to "fix" a row that was never
    going to apply.
    """
    async with admin_client() as rc:
        try:
            doc = await rc.export_config()
            assert {"version", "settings", "servers", "virtual_profiles"} <= set(doc)

            replay = await rc.import_config(doc)
            assert replay["posture_skipped"] == 0 and replay["servers_created"] == 0

            doc["settings"]["trust_forwarded_for"] = True
            refused = await rc.import_config(doc)
            assert refused["posture_skipped"] == 1, refused
            assert refused["posture_applied"] == 0
            assert refused["posture_changed"] == {}
            assert (await rc.export_config())["settings"].get("trust_forwarded_for") is None, (
                "the refused row must not have been written"
            )

            forced = await rc.import_config(doc, acknowledge_posture=True)
            assert forced["posture_applied"] == 1 and forced["posture_skipped"] == 0
            assert forced["posture_changed"] == {"trust_forwarded_for": [False, True]}
            assert (await rc.export_config())["settings"]["trust_forwarded_for"] is True
        finally:
            # Back to the hardened value — a tightening, so it needs no acknowledgement. Leaving
            # `trust_forwarded_for` on would make every later request in this process read its
            # client address from a header nobody sent.
            await rc.import_config({"settings": {"trust_forwarded_for": False}})
