"""#62: MCP server exposing the admin API as agent tools.

Two layers are locked:
- the MCP server registers the expected tool surface;
- the tool logic (RouterClient) drives the real admin REST API end-to-end — create a
  server, read back its routable signal, edit/enable/disable/revoke it, and list models —
  using a single admin token, exercised in-process against the ASGI app.

#297 adds the whole-config document, and it is checked on both layers too: the request the tools
build (`GET`/`POST /admin/api/v1/config`, `format`, and `acknowledge_posture` only when the caller
asked for it, #279) is asserted against a recording transport, and a refused posture row is asserted
to reach the agent as the `posture_skipped` counter rather than as a silent 200. #320 adds
`restore` to that surface — same shape (query parameter, only when asked), plus the end-to-end case
where a restore re-applies a foreign server and the answer's `restore_rows` says so. #336 adds the
credential-dependent half: the same two tool signatures, and the client posting them to the
account-scoped pair when its token belongs to a normal account.

#431 adds the admin API's own bearer credential — `list_admin_tokens`, `create_admin_token` with the
30-day floor, `revoke_admin_token` — and the two things its ruling decided: the tool surface is the same
whatever credential holds it, and a refusal reaches the agent as the router's own sentence, not a code.

#1163 checks that last rule where an agent actually reads it: at the tool boundary and over the MCP wire.
The tests above assert `RouterAPIError` around a `RouterClient` call, which the SDK's tool runner had
already turned into `Error executing tool <name>` before anything reached a caller. #1167 extends the
same check to the refusals this surface writes itself — `LocalRefusal`, eight argument shapes refused
before a route is dialled.

#1201 adds peer federation (#1177 stage 1): nine tools — eight over the peer routes and one over this
router's own identity (#1193) — so an agent holding one admin token can invite another router, paste its
code, run the handshake, revoke the relationship, and read the fingerprint §8 asks two operators to
compare without leaving the surface. The two things that make that safe are asserted here — the peering
code appears in exactly one response and nowhere else, and the rights around a peer are asymmetric in
the direction #141 rules.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from sqlmodel import select

from buncha_ai.admin.api import TOKEN_MINT_REFUSAL
from buncha_ai.admin.server_authority import PRICE_RULE
from buncha_ai.auth.tokens import hash_token, key_prefix
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    EDIT_SOURCE_CONFIG_RESTORE,
    AdminApiToken,
    ClientKey,
    ConnectMode,
    ModelAccessMode,
    ModelStatus,
    NodeType,
    Server,
    ServerEdit,
    ServerModel,
    ShareScope,
    User,
    VirtualProfile,
    VirtualStrategy,
    utcnow,
)
from buncha_ai.notify.manager import NotificationManager
from buncha_ai.security import hash_password
from buncha_ai_mcp.client import (
    ME_PATH,
    PEERING_IDENTITY_PATH,
    PEERS_PATH,
    LocalRefusal,
    ModelRowNotFound,
    RouterAPIError,
    RouterClient,
)
from buncha_ai_mcp.server import INSTRUCTIONS, build_server

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]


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
        # #430: prices are one route each, so they are three tools rather than a config round trip.
        "list_model_costs", "set_model_cost", "clear_model_cost",
        # #430 again: generation defaults, same row-address shape, six tools over five routes.
        "list_param_fields", "list_model_params", "get_model_params", "set_model_params",
        "copy_model_params", "apply_model_params_to_server",
        # #430 again: the key lifecycle in one surface — mint, audit, snippets, revoke.
        "list_client_keys", "create_client_key", "client_key_snippets", "revoke_client_key",
        # #430's last group: the pools a client addresses as <owner>/<name>.
        "list_virtual_profiles", "get_virtual_profile", "create_virtual_profile",
        "update_virtual_profile", "delete_virtual_profile",
        # #431's ruling: the admin API's own bearer credential is mintable from here, with a floor.
        "list_admin_tokens", "create_admin_token", "revoke_admin_token",
        # #297: the config document is what makes a capability overlay or a price reachable at all.
        "export_config", "import_config",
        # #464: which build is answering — one tool, one admin-only route, nothing to parameterise.
        "get_build",
        # #1201: the six peer routes, so a federation is configurable from one credential.
        "list_peers", "get_peer", "create_peer", "update_peer", "rotate_peer_code",
        "store_peer_code", "handshake_peer", "delete_peer",
        # #1201's ninth: §8's cross-check needs both fingerprints, and a peer row carries only the
        # other side's — this box's own was readable only over REST until it was wrapped.
        "get_peering_identity",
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


async def test_share_windows_round_trip_through_the_tool_surface():
    """#882: the schedule an agent writes through the tool is the schedule the door enforces.

    The write parameter, the stored blob and the read-back are one chain: a create that names
    windows, a `get_server` that returns them in the same shape, an update that replaces them, an
    update that names other fields and leaves them alone (#787's absent-field rule), and `[]` — the
    statement "no schedule", which is a real write and not the same as omitting the field. The tool
    layer is exercised through `call_tool` rather than the client alone, because the parameter has
    to survive the tool's own signature: a route that accepts a field the tool never forwards is
    the exact gap this ticket names.
    """
    windows = [{"days": [0, 1, 2, 3, 4], "start": "09:00", "end": "17:00"}]
    async with admin_client() as rc:
        mcp = build_server(rc)

        async def _call(name: str, args: dict) -> dict:
            result = await mcp.call_tool(name, args)
            assert not result.is_error, result.content[0].text
            return json.loads(result.content[0].text)

        created = await _call("create_server", {
            "name": f"mcp-win-{uuid.uuid4().hex[:8]}", "connect_mode": "tunnel",
            "share_windows": windows,
        })
        sid = created["id"]
        assert created["share_windows"] == windows
        assert isinstance(created["share_windows_now"], bool)

        read_back = await _call("get_server", {"server_id": sid})
        assert read_back["share_windows"] == windows

        # An update that names other fields leaves the schedule alone.
        await _call("update_server", {"server_id": sid, "max_concurrent": 3})
        read_back = await _call("get_server", {"server_id": sid})
        assert read_back["share_windows"] == windows, "an absent field is not an edit"
        assert read_back["max_concurrent"] == 3

        # A replacement is a whole-schedule write; `[]` is "no schedule", not "unchanged".
        nights = [{"days": [5, 6], "start": "22:00", "end": "02:00"}]
        await _call("update_server", {"server_id": sid, "share_windows": nights})
        read_back = await _call("get_server", {"server_id": sid})
        assert read_back["share_windows"] == nights

        await _call("update_server", {"server_id": sid, "share_windows": []})
        read_back = await _call("get_server", {"server_id": sid})
        assert read_back["share_windows"] == []
        assert read_back["share_windows_now"] is True, \
            "no schedule is shared whenever the scope allows"


async def test_a_non_owner_admin_may_narrow_but_not_widen_a_foreign_schedule():
    """#882: #141's gate travels with the schedule, at minute level, with no new code to re-implement.

    The schedule reaches the same route as `share_scope`, where ruling 24662 ¶2 already answers: an
    administrator may cut minutes out of a foreign schedule and may not add any, and clearing one —
    which shares every minute the deleted windows held shut — is a widening. The refusal sentence is
    the same one `share_scope` gets, because it is the same rule; an agent that reads only "403"
    tries harder, so the tool description carries it and the refusal is asserted here to be that
    sentence and not a bare status.
    """
    from buncha_ai.admin.sharing import WIDEN_DETAIL
    from buncha_ai.share_windows import json_from_payload

    weekdays = [{"days": [0, 1, 2, 3, 4], "start": "09:00", "end": "17:00"}]
    async with admin_client() as rc:
        owner_id = await _add_foreign_owner(f"mcp-win-owner-{uuid.uuid4().hex[:8]}")
        foreign = await _add_foreign_server(
            owner_id, share_windows_json=json_from_payload(weekdays),
        )

        # Narrowing is allowed: the new schedule shares a subset of the minutes already shared.
        narrowed = [{"days": [0, 1, 2, 3, 4], "start": "09:00", "end": "12:00"}]
        updated = await rc.update_server(foreign.id, share_windows=narrowed)
        assert updated["share_windows"] == narrowed

        # Widening is refused, in both directions: adding minutes, and clearing the schedule.
        for attempt in (
            rc.update_server(foreign.id, share_windows=weekdays),
            rc.update_server(foreign.id, share_windows=[]),
        ):
            with pytest.raises(RouterAPIError) as caught:
                await attempt
            assert caught.value.status_code == 403
            assert WIDEN_DETAIL in str(caught.value.detail)

        after = await rc.get_server(foreign.id)
        assert after["share_windows"] == narrowed, "a refused schedule is not a partially applied one"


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


async def test_model_cost_tools_address_the_row_by_server_and_model():
    """#430: the agent names the model it was asked to price; the row id stays internal.

    `PATCH /admin/api/v1/models/{row_id}` wants an integer nothing else in the tool surface hands out —
    `list_models` answers `<server>/<model_id>`, not row ids — so the tools resolve the pair the agent
    actually holds against the same listing the REST route calls its editing surface. The property being
    locked is that the address in the call and the row that changed are the same row: an implementation
    that priced the first row it found would pass a naive "a price appeared somewhere" assertion.
    """
    async with admin_client() as rc:
        created = await rc.create_server(
            name="mcp-cost", connect_mode="direct", engine_url="http://127.0.0.1:1"
        )
        sid = created["id"]
        await _add_model(sid, "cost-model")
        await _add_model(sid, "cost-neighbour")

        out = await rc.set_model_cost(sid, "cost-model", cost_in_per_mtok=0.68, cost_out_per_mtok=2.09)
        assert (out["server_id"], out["model"]) == (sid, "cost-model")
        assert out["cost_in_per_mtok"] == 0.68 and out["cost_out_per_mtok"] == 2.09
        assert out["cost_cached_in_per_mtok"] is None

        rows = {r["model"]: r for r in await rc.list_model_costs() if r["server_id"] == sid}
        assert rows["cost-model"]["cost_out_per_mtok"] == 2.09
        neighbour = rows["cost-neighbour"]
        assert all(neighbour[k] is None for k in
                   ("cost_in_per_mtok", "cost_out_per_mtok", "cost_cached_in_per_mtok")), (
            "the tool wrote the row that was addressed, not a row on the same machine")


async def test_set_model_cost_is_partial_and_zero_is_a_price_not_an_unset():
    """Two shapes an agent gets wrong silently, so both are pinned (#229, #243).

    *Partial*: a PATCH route leaves an unnamed field alone, so a second call naming one price must not
    erase the other. *Zero*: `0.0` is a legitimate stored price meaning free, and it is distinguishable
    from unpriced — which is exactly why clearing had to become its own route. A tool that treated `0`
    as "unset" would report a model as free to Analytics and to the cost tie-breaker forever.

    The third case is the one this client adds rather than inherits: a call naming no price at all is
    refused locally, because issuing the empty PATCH it would mean is a 200 that changed nothing.
    """
    async with admin_client() as rc:
        created = await rc.create_server(
            name="mcp-cost-partial", connect_mode="direct", engine_url="http://127.0.0.1:1"
        )
        sid = created["id"]
        await _add_model(sid, "partial-model")

        await rc.set_model_cost(sid, "partial-model", cost_in_per_mtok=1.0, cost_out_per_mtok=3.0)
        await rc.set_model_cost(sid, "partial-model", cost_in_per_mtok=0.0)

        row = next(r for r in await rc.list_model_costs() if r["server_id"] == sid)
        assert row["cost_in_per_mtok"] == 0.0, "0.0 is a price (free), and it is stored"
        assert row["cost_out_per_mtok"] == 3.0, "a field the call did not name keeps its value"

        with pytest.raises(ValueError, match="no price"):
            await rc.set_model_cost(sid, "partial-model")


async def test_clear_model_cost_is_the_only_way_to_unprice_and_is_idempotent():
    """`PATCH` cannot clear anything: a null on that route means "leave it alone" (#229).

    So the unprice is `DELETE /models/{row_id}/cost`, and it answers the unpriced row rather than
    failing on a second call — an agent asked to "take the prices off the embeddings" can run it over a
    whole set without checking which of them had any.
    """
    async with admin_client() as rc:
        created = await rc.create_server(
            name="mcp-cost-clear", connect_mode="direct", engine_url="http://127.0.0.1:1"
        )
        sid = created["id"]
        await _add_model(sid, "clear-model")
        await rc.set_model_cost(
            sid, "clear-model", cost_in_per_mtok=1.0, cost_out_per_mtok=2.0,
            cost_cached_in_per_mtok=0.1,
        )

        cleared = await rc.clear_model_cost(sid, "clear-model")
        assert all(cleared[k] is None for k in
                   ("cost_in_per_mtok", "cost_out_per_mtok", "cost_cached_in_per_mtok"))
        assert await rc.clear_model_cost(sid, "clear-model") == cleared, (
            "clearing a row with nothing on it is a no-op, not an error")

        row = next(r for r in await rc.list_model_costs() if r["server_id"] == sid)
        assert row["cost_in_per_mtok"] is None


async def test_an_admin_cannot_price_a_row_on_somebody_elses_server():
    """#243's "A, strict" answer, reached through the tool rather than only over REST.

    The read is deliberately wider than the write: an administrator *can* see this row, because knowing
    which models are unpriced is what fleet cost reporting needs. That is precisely why the write must
    answer 403 carrying the rule instead of the 404 a stranger gets — pretending the row does not exist
    would contradict a listing the same caller just got. And the rule sentence has to arrive, because an
    agent that reads only "403" tries harder, while one that reads "only the server's owner may price a
    model on it" knows to ask the owner.
    """
    async with admin_client() as rc:
        owner_id = await _add_foreign_owner(f"mcp-cost-owner-{uuid.uuid4().hex[:8]}")
        foreign = await _add_foreign_server(owner_id)

        mine = [r for r in await rc.list_model_costs() if r["server_id"] == foreign.id]
        assert [(r["model"], r["cost_in_per_mtok"]) for r in mine] == [("alpha", 1.0)], (
            "the admin reads every price in the fleet; that is what makes the 403 the honest refusal")

        for attempt in (
            rc.set_model_cost(foreign.id, "alpha", cost_in_per_mtok=9.99),
            rc.clear_model_cost(foreign.id, "alpha"),
        ):
            with pytest.raises(RouterAPIError) as caught:
                await attempt
            assert caught.value.status_code == 403
            assert PRICE_RULE in str(caught.value.detail)

        after = next(r for r in await rc.list_model_costs() if r["server_id"] == foreign.id)
        assert (after["cost_in_per_mtok"], after["cost_out_per_mtok"]) == (1.0, 2.0), (
            "a refused price is not a partially applied one")


async def test_a_foreign_row_is_absent_from_a_normal_account_and_unaddressable_by_name():
    """Sharing is routing, not administration (#206), stated on both halves of the surface.

    A server owned by somebody else contributes no rows to this credential's listing at all, so the
    model an agent was told to price may genuinely not be in its view. The write then fails as
    `ModelRowNotFound` rather than reaching a route: no REST call was refused, the address simply was
    not offered, and the message says which of the three reasons to check. The account's *own* row is
    priced normally by the same client, which is the part that keeps this from being a blanket block.
    """
    username = f"mcp-cost-user-{uuid.uuid4().hex[:8]}"
    raw = f"lr-cost-test-{uuid.uuid4().hex}"

    async with app.router.lifespan_context(app):
        async with get_session_factory()() as s:
            admin = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None and admin.id is not None
            user = User(username=username, password_hash=hash_password("costpwd1"), is_admin=False)
            s.add(user)
            await s.commit()
            await s.refresh(user)
            s.add(AdminApiToken(user_id=user.id, created_by=admin.id, name="mcp-cost",
                                token_hash=hash_token(raw)))
            await s.commit()
            own_id = user.id

        rc = RouterClient(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
            headers={"Authorization": f"Bearer {raw}"},
        ))
        try:
            own = await _add_foreign_server(own_id)
            foreign = await _add_foreign_server(await _add_foreign_owner(f"mcp-cost-x-{uuid.uuid4().hex[:8]}"))

            seen = await rc.list_model_costs()
            assert {r["server_id"] for r in seen} == {own.id}, (
                "a normal account sees only its own servers' rows")
            assert all(r["server_id"] != foreign.id for r in await rc.list_model_costs()), (
                "another account's row is not merely unwritable here, it is not listed")

            with pytest.raises(ModelRowNotFound, match="#206"):
                await rc.set_model_cost(foreign.id, "alpha", cost_in_per_mtok=0.5)

            priced = await rc.set_model_cost(own.id, "alpha", cost_in_per_mtok=0.25)
            assert priced["cost_in_per_mtok"] == 0.25, "the scoping is a scope, not a ban"
        finally:
            await rc.aclose()


async def test_a_row_its_engine_stopped_advertising_is_not_addressable():
    """A dead row is refused before any write, and the refusal names the cause (#229, #88).

    The REST route answers `410 Gone` for a tombstoned model or a deleted server, after having found the
    row by id. The tools resolve by address instead, so the same row surfaces as `ModelRowNotFound` —
    which is the better sentence of the two, because it lists "its engine stopped advertising that
    model" as a live possibility while `410` leaves the caller to guess. The audit listing still shows
    the row, so an agent can tell a dead model from a typo.
    """
    async with admin_client() as rc:
        created = await rc.create_server(
            name="mcp-cost-dead", connect_mode="direct", engine_url="http://127.0.0.1:1"
        )
        sid = created["id"]
        async with get_session_factory()() as s:
            s.add(ServerModel(server_id=sid, model_id="gone-model", status=ModelStatus.ready,
                              deleted_at=utcnow()))
            await s.commit()

        live = [r for r in await rc.list_model_costs() if r["server_id"] == sid]
        assert live == [], "a tombstoned model is out of the default listing"
        assert [r["model"] for r in await rc.list_model_costs(include_tombstoned=True)
                if r["server_id"] == sid] == ["gone-model"], "and back for the audit query"

        with pytest.raises(ModelRowNotFound, match="stopped advertising"):
            await rc.set_model_cost(sid, "gone-model", cost_in_per_mtok=1.0)


async def test_the_price_tools_make_the_calls_the_rest_routes_document():
    """The acceptance rule for #430 in wire form: one documented route per tool, no invented query.

    Resolution is the only request that is not the route itself, and it is the listing route rather than
    a new endpoint — so the trace shows exactly two calls for a write. `include_tombstoned` is sent only
    when asked, mirroring how `acknowledge_posture` rides: a default call must not widen what is listed.
    """
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "GET":
            return httpx.Response(200, json=[
                {"id": 42, "server_id": 7, "model": "m", "cost_in_per_mtok": None,
                 "cost_cached_in_per_mtok": None, "cost_out_per_mtok": None},
            ])
        return httpx.Response(200, json={"id": 42, "server_id": 7, "model": "m",
                                         "cost_in_per_mtok": 0.5, "cost_cached_in_per_mtok": None,
                                         "cost_out_per_mtok": None})

    rc = _recording_client(handler)
    try:
        await rc.list_model_costs()
        assert calls[-1].url.path == "/admin/api/v1/models"
        assert not calls[-1].url.params, "no query parameters on a default listing"

        await rc.list_model_costs(include_tombstoned=True)
        assert calls[-1].url.params.get("include_tombstoned") == "true"

        await rc.set_model_cost(7, "m", cost_in_per_mtok=0.5)
        assert [f"{r.method} {r.url.path}" for r in calls[-2:]] == [
            "GET /admin/api/v1/models", "PATCH /admin/api/v1/models/42"]
        body = json.loads(calls[-1].content)
        assert body == {"cost_in_per_mtok": 0.5}, f"a partial write names only what changed: {body}"

        calls.clear()
        await rc.clear_model_cost(7, "m")
        assert [f"{r.method} {r.url.path}" for r in calls] == [
            "GET /admin/api/v1/models", "DELETE /admin/api/v1/models/42/cost"]
    finally:
        await rc.aclose()


async def test_the_price_tools_carry_the_rules_the_routes_enforce():
    """The description is the only place an agent meets these rules before it holds a 403.

    Each route's refusal is correct and unfalsifiable from the tool schema, so the schema has to carry
    the same sentences: the owner-only price rule (#243), the difference between `null` and `0` (#229),
    and the fact that a shared server contributes no rows (#206) — the last one because "the model I was
    told to price is not here" otherwise reads as a broken tool and invites a retry loop.
    """
    mcp = build_server(RouterClient(httpx.AsyncClient()))
    tools = {t.name: t for t in await mcp.list_tools()}

    assert set(tools["list_model_costs"].input_schema["properties"]) == {"include_tombstoned"}
    props = tools["set_model_cost"].input_schema["properties"]
    assert set(props) == {"server_id", "model", "cost_in_per_mtok", "cost_out_per_mtok",
                          "cost_cached_in_per_mtok"}, props
    assert set(tools["clear_model_cost"].input_schema["properties"]) == {"server_id", "model"}

    listing = tools["list_model_costs"].description
    assert "null" in listing and "shared" in listing, "unpriced is not zero, and a grantee sees nothing"
    assert "410" in listing, "the audit query's rows are named as unwritable"

    priced = tools["set_model_cost"].description
    assert "owner only" in priced, "the rule is stated before the call, not only in the 403"
    assert "0.0" in priced and "unset" in priced, "zero is a price, and the distinction is the caller's"
    assert "403" in priced and "404" in priced, "the two refusals differ by who you are, so both appear"

    assert "owner" in tools["clear_model_cost"].description


async def test_generation_defaults_round_trip_through_the_tools():
    """#430's second group: set a model's defaults, read them back, on the same address shape.

    The pair `(server_id, model)` is what an agent holds after `list_models`, so both groups of row
    tools take it and resolve the row id themselves. This is the happy path that proves the resolution
    is wired to the write rather than to the read.
    """
    async with admin_client() as rc:
        created = await rc.create_server(
            name="mcp-params", connect_mode="direct", engine_url="http://127.0.0.1:1"
        )
        sid = created["id"]
        await _add_model(sid, "params-model")

        out = await rc.set_model_params(sid, "params-model", {"temperature": 0.7, "max_tokens": 512})
        assert (out["server_id"], out["model"]) == (sid, "params-model")
        assert out["params"] == {"temperature": 0.7, "max_tokens": 512}

        assert (await rc.get_model_params(sid, "params-model"))["params"] == out["params"]
        listed = {r["model"]: r for r in await rc.list_model_params() if r["server_id"] == sid}
        assert listed["params-model"]["params"] == out["params"]


async def test_set_model_params_replaces_rather_than_merges_and_an_empty_blob_clears():
    """The two shapes that read as merges but are not (#150).

    A defaults blob is stored as one object, so a second call carrying one knob removes the others —
    which is why `get_model_params` exists as a tool rather than as an exercise for the reader. And
    clearing is an explicit `{}`: the REST route's null means "clear", and an MCP argument defaulted to
    null would make an omitted parameter destructive, so the client keeps the parameter required and
    sends what the route clears to anyway.
    """
    async with admin_client() as rc:
        created = await rc.create_server(
            name="mcp-params-merge", connect_mode="direct", engine_url="http://127.0.0.1:1"
        )
        sid = created["id"]
        await _add_model(sid, "merge-model")
        await rc.set_model_params(sid, "merge-model", {"temperature": 0.2, "top_p": 0.9})

        after = await rc.set_model_params(sid, "merge-model", {"temperature": 0.9})
        assert after["params"] == {"temperature": 0.9}, (
            "the blob replaces: a call naming one knob does not merge into the other")

        cleared = await rc.set_model_params(sid, "merge-model", {})
        assert cleared["params"] == {}
        assert await rc.get_model_params(sid, "merge-model") == cleared


async def test_a_rejected_params_blob_is_a_400_that_wrote_nothing():
    """The route's validation answers `400` with the reason, not `422` (#152) — and the row is intact.

    Two of its rules are worth pinning from the tool side, because they are the two an agent hits first:
    a stored default may never name a *request* field, and a known knob outside its guard range is a
    typo rather than an engine disagreement. Both must fail loudly and change nothing, since a partially
    applied defaults blob is worse than the one it replaced.
    """
    async with admin_client() as rc:
        created = await rc.create_server(
            name="mcp-params-bad", connect_mode="direct", engine_url="http://127.0.0.1:1"
        )
        sid = created["id"]
        await _add_model(sid, "bad-model")
        await rc.set_model_params(sid, "bad-model", {"temperature": 0.5})

        for blob in ({"model": "gpt-4"}, {"max_tokens": -5}):
            with pytest.raises(RouterAPIError) as caught:
                await rc.set_model_params(sid, "bad-model", blob)
            assert caught.value.status_code == 400, (
                f"#152's refusal is 400 with the reason, not a 422 envelope: {caught.value}")

        assert (await rc.get_model_params(sid, "bad-model"))["params"] == {"temperature": 0.5}


async def test_the_param_fields_contract_is_the_contract_the_page_renders():
    """`GET /model-params/fields` exists so an API/MCP consumer builds a valid blob the first time (#152).

    Without it, an agent cannot tell a rejected *key* from an out-of-range *value*, and the route
    answers both as `400`. The nine knobs, their kinds and their guard ranges are therefore pinned here:
    if the page gains a knob and the tool's guidance does not say so, this fails rather than leaving the
    agent to discover the shape by collecting errors.
    """
    async with admin_client() as rc:
        fields = await rc.list_param_fields()
        by_key = {f["key"]: f for f in fields}
        assert set(by_key) == {
            "max_tokens", "temperature", "top_p", "top_k", "min_p", "repetition_penalty",
            "presence_penalty", "frequency_penalty", "reasoning_effort",
        }, "the fields route is the tool's only statement of what a blob may carry"
        assert all(f["kind"] in {"int", "float", "text"} for f in fields)
        assert by_key["max_tokens"]["min"] == 1.0
        # The guard is deliberately wider than any engine: 0-10 catches a typo, and "most engines cap
        # around 2" lives in the hint. An agent that reads the guard as the engine's limit rejects valid
        # requests, and one that never reads it accepts invalid ones — so the number itself is the point.
        assert (by_key["temperature"]["min"], by_key["temperature"]["max"]) == (0.0, 10.0)
        assert by_key["reasoning_effort"]["kind"] == "text"


async def test_copy_model_params_moves_defaults_across_servers_and_refuses_a_self_copy():
    """Copying is verbatim, not re-validated — and a source that stores nothing is a clear (#150).

    The cross-server case is the point: "same defaults as the model that works" is what an operator
    means, and the source may live on another machine. The two refusals are the same vocabulary as the
    rest of the surface — `400` for copying a row onto itself, `404` for a source this caller cannot
    see, which is not a `403` and therefore grants no information about rows that are not yours.
    """
    async with admin_client() as rc:
        source_srv = await rc.create_server(
            name="mcp-params-src", connect_mode="direct", engine_url="http://127.0.0.1:1"
        )
        target_srv = await rc.create_server(
            name="mcp-params-dst", connect_mode="direct", engine_url="http://127.0.0.1:1"
        )
        await _add_model(source_srv["id"], "src-model")
        await _add_model(target_srv["id"], "dst-model")
        blob = {"temperature": 0.35, "top_k": 40}
        await rc.set_model_params(source_srv["id"], "src-model", blob)

        copied = await rc.copy_model_params(target_srv["id"], "dst-model",
                                            source_srv["id"], "src-model")
        assert copied["server_id"] == target_srv["id"] and copied["params"] == blob

        with pytest.raises(RouterAPIError) as caught:
            await rc.copy_model_params(target_srv["id"], "dst-model",
                                       target_srv["id"], "dst-model")
        assert caught.value.status_code == 400

        emptied = await rc.copy_model_params(target_srv["id"], "dst-model", source_srv["id"], "src-model")
        await rc.set_model_params(source_srv["id"], "src-model", {})
        assert (await rc.copy_model_params(target_srv["id"], "dst-model",
                                           source_srv["id"], "src-model"))["params"] == {}
        assert emptied["params"] == blob, "the earlier copy is what the clear replaced"


async def test_apply_model_params_to_server_writes_the_machine_and_says_how_many():
    """The widest call in the group reports its own blast radius, and so does the hazard inside it (#150).

    One call overwrites every other model row on a server — including rows the server's availability mode
    currently blocks, since only tombstoned rows are skipped. The text is written as it stands, so
    applying from a row that stores nothing clears the defaults of the whole machine. Both cases are
    asserted here because the answer, `{model, server_id, updated}`, is the only thing telling an agent
    how much of a fleet it just changed.
    """
    async with admin_client() as rc:
        created = await rc.create_server(
            name="mcp-params-apply", connect_mode="direct", engine_url="http://127.0.0.1:1"
        )
        sid = created["id"]
        for name in ("apply-src", "apply-a", "apply-b"):
            await _add_model(sid, name)
        blob = {"temperature": 0.6}
        await rc.set_model_params(sid, "apply-src", blob)

        result = await rc.apply_model_params_to_server(sid, "apply-src")
        assert result["server_id"] == sid and result["model"] == "apply-src"
        assert result["updated"] == 2

        rows = {r["model"]: r["params"] for r in await rc.list_model_params() if r["server_id"] == sid}
        assert rows["apply-a"] == blob and rows["apply-b"] == blob

        # Applying from an empty row is a machine-wide clear, not a no-op.
        await rc.set_model_params(sid, "apply-src", {})
        assert await rc.apply_model_params_to_server(sid, "apply-src") == {
            "model": "apply-src", "server_id": sid, "updated": 2}
        emptied = {r["model"]: r["params"] for r in await rc.list_model_params() if r["server_id"] == sid}
        assert emptied["apply-a"] == {} and emptied["apply-b"] == {}

        alone = await rc.create_server(
            name="mcp-params-alone", connect_mode="direct", engine_url="http://127.0.0.1:1"
        )
        await _add_model(alone["id"], "only-model")
        assert await rc.apply_model_params_to_server(alone["id"], "only-model") == {
            "model": "only-model", "server_id": alone["id"], "updated": 0}


async def test_an_admin_may_write_generation_defaults_on_a_foreign_row():
    """The rights asymmetry with prices, stated as behaviour rather than as two prose paragraphs.

    A generation default changes how well a model answers, not what a machine may do, so it is
    owner-**or**-admin (#150) — the opposite of a price, which is the owner's alone because it spends
    their money (#243). The same admin, the same foreign server, the same `(server_id, model)` address:
    the write lands here and answers `403` there. An agent that has learned one rule and not the other
    otherwise reasons from the price refusal to a default refusal that does not exist.

    What the accepted write does behind the route is now stated by the row itself: `owned_by_caller` is
    false on it (#435), which is the case that gets recorded on that server's edit history and announced to
    its owner (#243 D). Before that field the tool could only tell an agent to assume the announcement —
    the assertion here is that the answer carries the fact the caveat used to guess at.
    """
    async with admin_client() as rc:
        owner_id = await _add_foreign_owner(f"mcp-params-owner-{uuid.uuid4().hex[:8]}")
        foreign = await _add_foreign_server(owner_id)

        written = await rc.set_model_params(foreign.id, "alpha", {"temperature": 0.1})
        assert written["params"] == {"temperature": 0.1}, (
            "#150's answer: an admin may set defaults on any server, unlike a price")
        assert written["owned_by_caller"] is False, (
            "#435: the write answer names the row as foreign, so the announcement is a fact to report")

        with pytest.raises(RouterAPIError) as caught:
            await rc.set_model_cost(foreign.id, "alpha", cost_in_per_mtok=9.99)
        assert caught.value.status_code == 403
        assert PRICE_RULE in str(caught.value.detail)


async def test_the_params_tools_make_the_calls_the_rest_routes_document():
    """#430's acceptance rule again, on the second group: one documented route per tool.

    The listing read is the only shared call (it is how an address becomes a row id), and `copy` is the
    interesting trace: two listings, then a `POST /{row_id}/copy` carrying `copy_from` — an id, because
    the route addresses rows and the tools address models.
    """
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "GET" and request.url.path.endswith("/fields"):
            return httpx.Response(200, json=[
                {"key": "temperature", "label": "Temperature", "kind": "float",
                 "min": 0.0, "max": 2.0, "hint": ""},
            ])
        if request.method == "GET":
            return httpx.Response(200, json=[
                {"id": 11, "server_id": 3, "model": "m", "params": {}},
                {"id": 12, "server_id": 4, "model": "m", "params": {"temperature": 0.1}},
            ])
        return httpx.Response(200, json={"id": 11, "server_id": 3, "model": "m", "params": {}})

    rc = _recording_client(handler)
    try:
        await rc.list_param_fields()
        assert calls[-1].url.path == "/admin/api/v1/model-params/fields"

        await rc.set_model_params(3, "m", {"temperature": 0.5})
        assert [f"{r.method} {r.url.path}" for r in calls[-2:]] == [
            "GET /admin/api/v1/model-params", "PATCH /admin/api/v1/model-params/11"]
        assert json.loads(calls[-1].content) == {"params": {"temperature": 0.5}}

        calls.clear()
        await rc.copy_model_params(3, "m", 4, "m")
        assert [f"{r.method} {r.url.path}" for r in calls] == [
            "GET /admin/api/v1/model-params", "GET /admin/api/v1/model-params",
            "POST /admin/api/v1/model-params/11/copy"]
        assert json.loads(calls[-1].content) == {"copy_from": 12}

        calls.clear()
        await rc.apply_model_params_to_server(3, "m")
        assert [f"{r.method} {r.url.path}" for r in calls] == [
            "GET /admin/api/v1/model-params", "POST /admin/api/v1/model-params/11/apply-to-server"]
    finally:
        await rc.aclose()


async def test_the_params_tools_carry_the_rules_the_routes_enforce():
    """The description is where an agent learns this blob replaces, and that its refusals are `400`.

    `set_model_params` is the one tool in this server whose failure is *silent success*: send one knob
    and the others are gone. So the replace-not-merge rule, the explicit-`{}`-clears rule, the `400`-not-
    `422` shape and the admin-on-a-foreign-row announcement are all asserted in the schema text, because
    the blob itself does not say them. #435 changed the last of those from a guess into a field: the
    description now has to point at `owned_by_caller` rather than tell the agent to assume the
    announcement happened, which is the difference between an agent that warns its operator first and one
    that explains itself afterwards.
    """
    mcp = build_server(RouterClient(httpx.AsyncClient()))
    tools = {t.name: t for t in await mcp.list_tools()}

    assert tools["list_param_fields"].input_schema["properties"] == {}
    assert set(tools["list_model_params"].input_schema["properties"]) == set()
    assert set(tools["get_model_params"].input_schema["properties"]) == {"server_id", "model"}
    props = tools["set_model_params"]
    assert set(props.input_schema["properties"]) == {"server_id", "model", "params"}
    assert props.input_schema["required"] == ["server_id", "model", "params"], (
        "a defaults blob must never be optional: the route reads an omitted blob as a clear")
    assert set(tools["copy_model_params"].input_schema["properties"]) == {
        "server_id", "model", "source_server_id", "source_model"}
    assert set(tools["apply_model_params_to_server"].input_schema["properties"]) == {"server_id", "model"}

    setting = props.description
    assert "replaces" in setting and "not merge" in setting.lower()
    assert "400" in setting and "422" in setting, "the refusal shape is the caller's only clue"
    assert "8192" in setting, "the blob cap is a rule no other part of the surface states"
    assert "404" in setting and "shared" in setting, "#206 and #150 arrive in the same sentence"
    assert "owned_by_caller" in setting and "announced" in setting, (
        "#435: the tool names the field that answers whose row this is, not a caveat that guesses")

    applied = tools["apply_model_params_to_server"].description
    assert "updated" in applied, "the answer is what tells you how much of a fleet you changed"
    assert "clears" in applied, "applying from an empty row is a machine-wide clear, not a no-op"
    assert "owned_by_caller" in applied, (
        "the widest defaults write in the API is the one an admin should not make blind on a foreign box")


# --------------------------------------------------------------------------- client keys (#430)
async def _admin_id() -> int:
    async with get_session_factory()() as s:
        admin = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return admin.id


async def _add_client_key(user_id: int, name: str) -> tuple[int, str]:
    """A client key built directly in the DB, returning its id and its raw secret.

    Used for rows the caller under test must **not** be able to mint itself — another account's key, so
    the scope rules have something real to apply to. The secret is generated here only so a test can
    prove `/v1` accepts the key before it is revoked; nothing prints it.
    """
    raw = f"sk-lr-mcp-{uuid.uuid4().hex}"
    async with get_session_factory()() as s:
        record = ClientKey(user_id=user_id, name=name, key_hash=hash_token(raw),
                           key_prefix=key_prefix(raw))
        s.add(record)
        await s.commit()
        await s.refresh(record)
        assert record.id is not None
        return record.id, raw


@asynccontextmanager
async def account_client(username: str, *, is_admin: bool = False, is_active: bool = True):
    """A `RouterClient` whose token belongs to one ordinary account — the non-admin half of #430.

    Identical to `admin_client` in every way that the code shares, and different in exactly one: the
    account behind the token is not an administrator. That single fact is what makes every scope rule
    these routes enforce stop being a docstring, so the tool surface needs it exercised rather than
    reasoned about. Yields the account's id alongside the client, because the tests need to plant rows
    for it.
    """
    raw = f"lr-acct-test-{uuid.uuid4().hex}"
    async with app.router.lifespan_context(app):
        async with get_session_factory()() as s:
            admin = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None and admin.id is not None
            user = User(username=username, password_hash=hash_password("acctpwd123"),
                        is_admin=is_admin, is_active=is_active)
            s.add(user)
            await s.commit()
            await s.refresh(user)
            s.add(AdminApiToken(user_id=user.id, created_by=admin.id, name="mcp-acct",
                                token_hash=hash_token(raw)))
            await s.commit()
            assert user.id is not None
            account_id = user.id

        rc = RouterClient(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
            headers={"Authorization": f"Bearer {raw}"},
        ))
        try:
            yield account_id, rc
        finally:
            await rc.aclose()


async def test_a_minted_client_key_shows_the_secret_once_and_nothing_can_read_it_back():
    """#430's shown-once acceptance item, checked against inference rather than only against the shape.

    Three things have to hold at once, and only the first is obvious:
    * `create_client_key` returns the secret, because it is the only route that ever will;
    * no later call repeats it — the listing carries `key_prefix`, and the snippets reference the key
      through `BUNCHA_AI_API_KEY` instead of printing it (#123), which is what makes the snippet safe
      to fetch after the reveal;
    * and `revoke_client_key` is real on the next request rather than "expires out of a cache": the
      same secret authenticates `/v1/models` before the call and is refused after it, since the route
      flushes the key cache (#10.1). That is the difference between "revoked" and "revoked soon".
    """
    async with admin_client() as rc:
        created = await rc.create_client_key(name="mcp-once", priority="high")
        secret = created["key"]
        assert secret.startswith("sk-lr-")
        assert created["key_prefix"] and secret.startswith(created["key_prefix"])
        assert created["revoked_at"] is None and created["last_used_at"] is None

        rows = [k for k in await rc.list_client_keys() if k["id"] == created["id"]]
        assert len(rows) == 1
        assert "key" not in rows[0], "the listing must never carry a secret"
        assert rows[0]["priority"] == "high"

        snippets = await rc.client_key_snippets(created["id"])
        assert snippets["revoked"] is False
        assert secret not in json.dumps(snippets), "a snippet describes the key, it does not print it"
        assert "BUNCHA_AI_API_KEY" in json.dumps(snippets)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://testserver") as proxy:
            before = await proxy.get("/v1/models", headers={"Authorization": f"Bearer {secret}"})
            assert before.status_code == 200, "a freshly minted key authenticates inference"

            assert await rc.revoke_client_key(created["id"]) is None, "204 has no body"

            after = await proxy.get("/v1/models", headers={"Authorization": f"Bearer {secret}"})
            assert after.status_code == 401, (
                "the cache is flushed on revocation, so the cut takes effect on the next call")

        gone = next(k for k in await rc.list_client_keys(deleted="all") if k["id"] == created["id"])
        assert gone["revoked_at"] is not None, "a revoked key stays listed for the audit"
        assert [k["id"] for k in await rc.list_client_keys()] == [], "and is out of the active view"
        assert (await rc.client_key_snippets(created["id"]))["revoked"] is True, (
            "its snippets still render, flagged, and will not authenticate (#123)")


async def test_priority_is_a_queue_tier_and_the_keyless_one_cannot_be_minted():
    """The two things an agent gets wrong when minting, both refused or both reported (#402, #208).

    `priority` is not a politeness setting: it is the tier a request queues in, and `x-priority` orders
    inside it rather than above it, so picking `low` for a real workload is a routing decision. The
    fourth enum member, `anonymous`, is the tier a *credentialless* request uses — minting it would buy
    a key the queue position its credential exists to avoid, and the schema refuses it with `422`
    rather than storing it. That refusal is asserted here **and** that nothing was minted, because a
    partially-applied create would leave a live credential behind a validation error.
    """
    async with admin_client() as rc:
        for tier in ("low", "medium", "high"):
            minted = await rc.create_client_key(name=f"mcp-prio-{tier}", priority=tier)
            assert minted["priority"] == tier

        private = await rc.create_client_key(name="mcp-private", privacy_mode=True)
        assert private["privacy_mode"] is True, "confined to its owner's own hardware"
        assert (await rc.list_client_keys(deleted="active"))[-1]["privacy_mode"] is True

        count_before = len(await rc.list_client_keys())
        with pytest.raises(RouterAPIError) as caught:
            await rc.create_client_key(name="mcp-keyless", priority="anonymous")
        assert caught.value.status_code == 422
        assert "keyless" in json.dumps(caught.value.detail)
        assert len(await rc.list_client_keys()) == count_before, "a refused mint mints nothing"


async def test_a_normal_account_lists_only_its_own_keys_and_cannot_touch_another_account_ones():
    """The scope half of #430's acceptance list, on a credential that is not an administrator.

    Every key route scopes itself — the MCP layer adds no rule of its own — so this is the test that
    says the tools inherit that rather than widening it. A normal account mints a working key for
    itself, sees only its own in the list, and is answered `404` (not `403`) when it names another
    account's key, which is how this API hides objects that are not theirs: the refusal must not confirm
    that the id exists.
    """
    username = f"mcp-keys-user-{uuid.uuid4().hex[:8]}"
    async with account_client(username) as (_, rc):
        mine = await rc.create_client_key(name="mcp-own-key")
        admin_key_id, _ = await _add_client_key(await _admin_id(), f"mcp-admin-key-{uuid.uuid4().hex[:6]}")

        listed = await rc.list_client_keys()
        assert [k["id"] for k in listed] == [mine["id"]], "own keys only"
        assert admin_key_id not in {k["id"] for k in listed}

        with pytest.raises(RouterAPIError) as rev:
            await rc.revoke_client_key(admin_key_id)
        assert rev.value.status_code == 404
        with pytest.raises(RouterAPIError) as snip:
            await rc.client_key_snippets(admin_key_id)
        assert snip.value.status_code == 404

        assert await rc.revoke_client_key(mine["id"]) is None
        assert next(k for k in await rc.list_client_keys(deleted="all")
                    if k["id"] == mine["id"])["revoked_at"] is not None, "and it cuts its own key"


async def test_an_admin_sees_every_key_and_may_cut_one_it_does_not_own():
    """Cutting off a runaway client is an administrator's job, and #338 is why the tool exists.

    An admin's list spans accounts, and revocation is owner-**or**-admin — a deliberately wider right
    than pricing (#243), because stopping traffic spends nobody's money. The revoked key is then seen
    in its own owner's listing with `revoked_at` set: the account is not left guessing why its client
    started failing.
    """
    username = f"mcp-keys-victim-{uuid.uuid4().hex[:8]}"
    async with account_client(username) as (_, account):
        victim = await account.create_client_key(name="mcp-runaway")
        assert await account.list_client_keys() != []

        async with admin_client() as admin:
            mine = [k for k in await admin.list_client_keys() if k["id"] == victim["id"]]
            assert len(mine) == 1, "an admin's list spans accounts"
            assert await admin.revoke_client_key(victim["id"]) is None

        after = next(k for k in await account.list_client_keys(deleted="all") if k["id"] == victim["id"])
        assert after["revoked_at"] is not None, "the owner can see it was cut, not merely that it fails"


async def test_a_deactivated_account_cannot_mint_a_key():
    """#292's gate on the mint route, from the tool that would otherwise hand out a dead credential.

    A deactivated account authenticates — identity is exactly what it keeps — but every route that
    *makes* something refuses it `403`. Minting a key for such an account would produce a credential
    that cannot reach inference at all, so the refusal is the kindness, and the tool has to say so
    before an agent reads `403` as a permission bug and retries.
    """
    username = f"mcp-keys-off-{uuid.uuid4().hex[:8]}"
    async with account_client(username, is_active=False) as (_, rc):
        with pytest.raises(RouterAPIError) as caught:
            await rc.create_client_key(name="mcp-should-not-exist")
        assert caught.value.status_code == 403
        assert "deactivated" in str(caught.value.detail)


async def test_the_key_tools_make_the_calls_the_rest_routes_document():
    """#430's acceptance rule on the third group: one documented route per tool, and optional query
    parameters sent only when the caller names them.

    `snippets` is the interesting trace. It has four optional query parameters, each of which changes
    what the router renders (a different base URL, a baked model, pinned params, the whole catalog), so
    a default call must reach the route **with no query at all** — the same rule `include_tombstoned`
    and `acknowledge_posture` follow. `list_client_keys` is the mirror case: the tool always sends
    `deleted`, because its own default differs from the route's.
    """
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.method == "POST":
            return httpx.Response(201, json={"id": 5, "name": "k", "key_prefix": "sk-lr-ab",
                                             "priority": "medium", "privacy_mode": False,
                                             "created_at": "2026-11-23T00:00:00Z",
                                             "revoked_at": None, "last_used_at": None,
                                             "key": "sk-lr-ab-cdef"})
        if request.url.path.endswith("/snippets"):
            return httpx.Response(200, json={"key_id": 5, "key_name": "k", "key_prefix": "sk-lr-ab",
                                             "revoked": False, "base_url": "https://r.test",
                                             "tools": []})
        return httpx.Response(200, json=[])

    rc = _recording_client(handler)
    try:
        await rc.list_client_keys()
        assert calls[-1].url.path == "/admin/api/v1/keys"
        assert calls[-1].url.params.get("deleted") == "active"
        await rc.list_client_keys(deleted="all")
        assert calls[-1].url.params.get("deleted") == "all"

        await rc.create_client_key(name="k", priority="low", privacy_mode=True)
        assert calls[-1].method == "POST" and calls[-1].url.path == "/admin/api/v1/keys"
        assert json.loads(calls[-1].content) == {"name": "k", "priority": "low",
                                                "privacy_mode": True}

        calls.clear()
        await rc.revoke_client_key(9)
        assert [f"{r.method} {r.url.path}" for r in calls] == ["DELETE /admin/api/v1/keys/9"]

        await rc.client_key_snippets(5)
        assert calls[-1].url.path == "/admin/api/v1/keys/5/snippets"
        assert not calls[-1].url.params, f"a default snippets call sends no query: {calls[-1].url}"

        await rc.client_key_snippets(5, base_url="https://edge.test", model="srv/m",
                                     include_models=True)
        params = calls[-1].url.params
        assert params.get("base_url") == "https://edge.test"
        assert params.get("model") == "srv/m"
        assert params.get("include_models") == "true"
        assert "include_params" not in params, "only what the caller named"
    finally:
        await rc.aclose()


# --------------------------------------------------------------------------- virtual profiles (#430)
async def _add_profile(owner_id: int, name: str, *, entries: list[str] | None = None,
                       share_scope: str = "owner") -> int:
    """A profile planted directly in the DB, so a caller under test has something foreign to reach for.

    Built in the DB rather than through the tools because the point of most of these cases is that the
    acting credential **cannot** create or even list the row it is about to try to edit.
    """
    async with get_session_factory()() as s:
        profile = VirtualProfile(
            owner_id=owner_id, name=name, strategy=VirtualStrategy.any,
            entries_json=json.dumps([{"model": m} for m in (entries or ["placeholder"])]),
            share_scope=ShareScope(share_scope),
        )
        s.add(profile)
        await s.commit()
        await s.refresh(profile)
        assert profile.id is not None
        return profile.id


async def test_a_virtual_profile_round_trips_and_carries_both_of_its_identifiers():
    """A pool is addressed two ways at once, and the tools have to keep both visible.

    Clients send `<owner>/<name>`; the write routes address the integer `id`. An agent that only ever
    sees one of them cannot do the other thing it was asked ("remove that model from the pool someone's
    config points at"), so the assertion here is not merely that the round trip works — it is that one
    listing row carries both, in the same response, with the public one carrying the owner this
    credential belongs to.
    """
    async with admin_client() as rc:
        entries = ["mcp-pool-a", "box-d/second"]
        created = await rc.create_virtual_profile("mcp-pool", entries, strategy="preferred_order",
                                                  params={"temperature": 0.4})
        assert created["strategy"] == "preferred_order"
        assert created["entries"] == entries, "pool order is the candidate order and is kept"
        assert created["params"] == {"temperature": 0.4}, "#992 profile defaults round-trip"
        assert created["public_id"] == f"{ADMIN_USER}/mcp-pool"
        assert created["id"] and created["owner"] == ADMIN_USER

        assert await rc.get_virtual_profile(created["id"]) == created

        rows = {p["public_id"]: p for p in await rc.list_virtual_profiles()}
        assert rows[created["public_id"]]["id"] == created["id"], (
            "the row that names the pool a client sends also names the id the write routes take")

        edited = await rc.update_virtual_profile(created["id"], strategy="fastest",
                                                 params={"top_k": 10})
        assert edited["strategy"] == "fastest"
        assert edited["params"] == {"top_k": 10}
        cleared = await rc.update_virtual_profile(created["id"], params={})
        assert cleared["params"] == {}
        assert await rc.delete_virtual_profile(created["id"]) is None


async def test_update_replaces_the_pool_and_adds_nothing_without_a_read():
    """`entries` is the pool, not a field on it — the same trap as a generation-defaults blob (#430).

    A pool *is* the candidate list a strategy resolves, so a partial-looking edit that names one model
    removes the rest. The route is honest about this and so is the tool, but the behaviour is asserted
    here because an agent that guessed "PATCH means patch" would ship a pool of one and call it done.
    """
    async with admin_client() as rc:
        created = await rc.create_virtual_profile(
            "mcp-replace", ["first", "second", "third"], strategy="custom")

        after = await rc.update_virtual_profile(created["id"], entries=["only"])
        assert after["entries"] == ["only"]
        assert after["strategy"] == "custom", "a field the call did not name is untouched"

        with pytest.raises(ValueError, match="changes nothing"):
            await rc.update_virtual_profile(created["id"])


async def test_a_pool_entry_is_never_checked_against_anything_an_existing_model_lives_on():
    """The pool's ids are not validated, which turns a typo into a live pool that never serves.

    The route accepts any string and an unroutable entry simply never wins a request, so there is no
    error to catch and no way for the tool to warn. That asymmetry — success that silently routes
    nothing — is why the tool tells the agent to read the entries back instead of trusting the create.
    """
    async with admin_client() as rc:
        created = await rc.create_virtual_profile(
            "mcp-ghost", ["nope/no-such-model", "typoed-id"])
        assert created["entries"] == ["nope/no-such-model", "typoed-id"]
        assert created in await rc.list_virtual_profiles(), "created, and listed, and routable by nobody"


async def test_a_normal_account_cannot_read_another_accounts_pool_but_meets_403_on_writing_it():
    """The read/write asymmetry of this surface, on a credential with no admin rights (#168).

    Reads are **accessibility**: a pool that is not yours and not shared to you is not in the list and
    answers `404` by id, because the read answers "may you use this". Writes are **ownership**: the same
    id answers `403` — this API does not hide the existence of a profile from someone it is about to
    refuse to edit. Both halves are asserted because an agent that only ever met the `404` would read it
    as "no such pool" and try to create its own under the same name.
    """
    username = f"mcp-virt-user-{uuid.uuid4().hex[:8]}"
    async with account_client(username) as (_, rc):
        foreign_id = await _add_profile(await _admin_id(), f"mcp-foreign-{uuid.uuid4().hex[:6]}")

        assert foreign_id not in {p["id"] for p in await rc.list_virtual_profiles()}
        with pytest.raises(RouterAPIError) as got:
            await rc.get_virtual_profile(foreign_id)
        assert got.value.status_code == 404

        for attempt in (rc.update_virtual_profile(foreign_id, strategy="preferred_order"),
                        rc.delete_virtual_profile(foreign_id)):
            with pytest.raises(RouterAPIError) as refused:
                await attempt
            assert refused.value.status_code == 403, "a stranger is refused, not misled"

        mine = await rc.create_virtual_profile("mcp-own-pool", ["some/model"])
        assert f"{username}/mcp-own-pool" == mine["public_id"]
        seen = await rc.get_virtual_profile(mine["id"])
        assert seen["public_id"] == mine["public_id"]


async def test_an_admin_cannot_see_a_foreign_pool_yet_may_edit_and_delete_it():
    """The other side of #168's split, and the one an agent is most likely to call a bug.

    `GET /virtual` has no admin branch — an administrator is answered its own pools and those shared to
    it — while `PATCH` and `DELETE` are owner-**or**-admin. So the honest sequence for an admin acting on
    a pool it was told about is: hold the id, write to it, report what changed. Pretending the list
    would show it invites an agent to conclude the pool does not exist.
    """
    async with admin_client() as rc:
        owner_id = await _add_foreign_owner(f"mcp-virt-owner-{uuid.uuid4().hex[:8]}")
        foreign_id = await _add_profile(owner_id, "mcp-admin-reach", entries=["member/one"])

        assert foreign_id not in {p["id"] for p in await rc.list_virtual_profiles()}, (
            "an admin's listing is its own pools plus what is shared to it")

        edited = await rc.update_virtual_profile(foreign_id, entries=["member/one", "member/two"])
        assert edited["entries"] == ["member/one", "member/two"] and edited["owner"] != ADMIN_USER
        assert await rc.delete_virtual_profile(foreign_id) is None


async def test_a_deleted_pool_is_immutable_yet_releasing_and_idempotent_to_deleting():
    """A tombstone stops routing, keeps history, frees the name, and is not editable (#168 gap 2).

    Four consequences of one design choice, all asserted together because they are what makes a pool
    deletion safe to do and undo by hand: the id leaves every list and read, `PATCH` answers `410` where
    `DELETE` answers `204` again, and the same `(owner, name)` can be created anew — which is precisely
    why deleting and recreating is how a rename has to be done, at the cost of breaking every client
    still sending the old public id.
    """
    async with admin_client() as rc:
        created = await rc.create_virtual_profile("mcp-tomb", ["member/one"])
        pid = created["id"]

        assert await rc.delete_virtual_profile(pid) is None
        assert await rc.delete_virtual_profile(pid) is None, "deleting a tombstone stays 204"

        assert pid not in {p["id"] for p in await rc.list_virtual_profiles()}
        with pytest.raises(RouterAPIError) as gone:
            await rc.get_virtual_profile(pid)
        assert gone.value.status_code == 404
        with pytest.raises(RouterAPIError) as edit:
            await rc.update_virtual_profile(pid, strategy="preferred_order")
        assert edit.value.status_code == 410, "a deleted pool is immutable, unlike a deleted delete"

        again = await rc.create_virtual_profile("mcp-tomb", ["member/two"])
        assert again["id"] != pid and again["entries"] == ["member/two"], "the name slot came free"


async def test_a_ghost_grantee_is_refused_before_the_write_touches_anything():
    """Grant lists are validated first, so a rejected edit keeps its fields *and* its grants (#168 gap 3).

    The create case matters because a pool half-written with a grant that resolves to nobody would route
    prompts to an account that cannot see them. The update case matters more: the route promises that a
    `422` leaves the previous state untouched, which is the only thing keeping a typo'd user id from
    quietly un-sharing a pool.
    """
    async with admin_client() as rc:
        before = len(await rc.list_virtual_profiles())
        with pytest.raises(RouterAPIError) as create:
            await rc.create_virtual_profile("mcp-ghost-grant", ["m/x"],
                                            share_scope="specific", share_user_ids=[999_999])
        assert create.value.status_code == 422
        assert len(await rc.list_virtual_profiles()) == before, "nothing was written"

        pool = await rc.create_virtual_profile("mcp-grant", ["m/x"], strategy="preferred_order")
        with pytest.raises(RouterAPIError) as edit:
            await rc.update_virtual_profile(pool["id"], share_scope="specific",
                                            share_user_ids=[999_999])
        assert edit.value.status_code == 422
        after = await rc.get_virtual_profile(pool["id"])
        assert after["entries"] == ["m/x"] and after["strategy"] == "preferred_order" \
            and after["share_scope"] == "owner", "a refused grant edit changed nothing"


async def test_the_profile_tools_make_the_calls_the_routes_document():
    """#430's acceptance rule on the last group: one documented route per tool, and nothing invented.

    `create` always names the four fields the REST schema defaults, because a create is not a partial
    edit and "omitted" would be a guess about the strategy; `update` is the opposite and sends only what
    the caller named, since that route's whole contract is partiality. No route here takes a query
    parameter, so the absence of one is also part of the contract.
    """
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.method == "GET" and request.url.path == "/admin/api/v1/virtual":
            return httpx.Response(200, json=[
                {"id": 3, "name": "fast", "strategy": "any", "entries": ["a"],
                 "owner": "u", "public_id": "u/fast", "share_scope": "owner"},
            ])
        if request.method == "GET":
            return httpx.Response(200, json={"id": 3, "name": "fast", "strategy": "any",
                                            "entries": ["a"], "owner": "u",
                                            "public_id": "u/fast", "share_scope": "owner"})
        return httpx.Response(201, json={"id": 3, "name": "fast", "strategy": "preferred_order",
                                       "entries": ["a"], "owner": "u",
                                       "public_id": "u/fast", "share_scope": "owner"})

    rc = _recording_client(handler)
    try:
        await rc.list_virtual_profiles()
        assert calls[-1].url.path == "/admin/api/v1/virtual"
        assert not calls[-1].url.params

        await rc.get_virtual_profile(3)
        assert calls[-1].url.path == "/admin/api/v1/virtual/3"

        await rc.create_virtual_profile("fast", ["a"], strategy="preferred_order")
        assert calls[-1].method == "POST" and calls[-1].url.path == "/admin/api/v1/virtual"
        assert json.loads(calls[-1].content) == {
            "name": "fast", "strategy": "preferred_order", "entries": ["a"], "share_scope": "owner"}, (
            "a create names every defaulted field rather than letting the route guess")

        await rc.update_virtual_profile(3, entries=["a", "b"])
        assert calls[-1].method == "PATCH" and calls[-1].url.path == "/admin/api/v1/virtual/3"
        assert json.loads(calls[-1].content) == {"entries": ["a", "b"]}, (
            "the edit route is partial: it names only what the caller named")

        await rc.create_virtual_profile("fast", ["a"], share_scope="specific", share_user_ids=[7])
        assert json.loads(calls[-1].content)["share_user_ids"] == [7]

        calls.clear()
        await rc.delete_virtual_profile(3)
        assert [f"{r.method} {r.url.path}" for r in calls] == ["DELETE /admin/api/v1/virtual/3"]
    finally:
        await rc.aclose()


async def test_the_profile_tools_carry_the_rules_the_routes_enforce():
    """Where an agent learns that a pool has no rename, that entries replace, and that 404 ≠ absent.

    None of these are discoverable from a response. A rename attempt is a schema omission, an entry
    removal is a successful 200 that shrank someone's pool, and a foreign pool read is a 404 that the
    write routes then contradict with a 403 — so the schema text carries them, and this test keeps it
    carrying them.
    """
    mcp = build_server(RouterClient(httpx.AsyncClient()))
    tools = {t.name: t for t in await mcp.list_tools()}

    assert set(tools["list_virtual_profiles"].input_schema["properties"]) == set()
    assert set(tools["get_virtual_profile"].input_schema["properties"]) == {"profile_id"}
    created = tools["create_virtual_profile"]
    assert set(created.input_schema["properties"]) == {
        "name", "entries", "strategy", "share_scope", "share_user_ids", "params"}
    assert created.input_schema["required"] == ["name", "entries"]
    assert set(tools["update_virtual_profile"].input_schema["properties"]) == {
        "profile_id", "strategy", "entries", "share_scope", "share_user_ids", "params"}, (
        "no `name`: this surface cannot rename a pool")
    assert set(tools["delete_virtual_profile"].input_schema["properties"]) == {"profile_id"}

    listing = tools["list_virtual_profiles"].description
    assert "no admin branch" in listing and "404" in listing, "the asymmetry, stated before the call"

    made = created.description
    assert "409" in made and "slug" in made, "name rules arrive before the create"
    assert "not checked" in made, "an unroutable entry is accepted and silent"
    assert "`preferred_order`" in made and "resident" in made, "what a strategy does, and #82's override"
    assert "422" in made and "403" in made, "ghost grants (#168) and the deactivated gate (#292)"
    assert "request > profile > answering model row" in made, "#992 precedence is stated"

    edited = tools["update_virtual_profile"].description
    assert "no rename" in edited, "the one edit this route cannot make"
    assert "replaces the whole pool" in edited, "adding one model is a read-then-write"
    assert "403" in edited and "410" in edited, "a stranger is refused, a tombstone is immutable"
    assert "request > profile > answering model row" in edited, "#992 precedence is stated"

    deleted = tools["delete_virtual_profile"].description
    assert "403" in deleted and "grantees" in deleted, "deleting breaks other people, at once"
    assert "Idempotent" in deleted and "410" in deleted, "deleting repeats, editing the same id does not"


async def test_the_key_tools_carry_the_rules_the_routes_enforce():
    """The schema text is the only place an agent learns a key's secret is gone for good.

    `create_client_key` is the second-widest tool in this server after `import_config`: it produces a
    live credential that can spend a fleet. So its description carries the shown-once rule, the revoke
    afterwards (#338 measured what a live throwaway key costs), and the queue-tier meaning of
    `priority` — none of which any response reports. The list tool's description has to say no secret
    can appear in it, because the alternative reading ("prefix only, so the full key is one call away")
    is what sends an agent looking for one.
    """
    mcp = build_server(RouterClient(httpx.AsyncClient()))
    tools = {t.name: t for t in await mcp.list_tools()}

    assert set(tools["list_client_keys"].input_schema["properties"]) == {"deleted"}
    assert set(tools["create_client_key"].input_schema["properties"]) == {
        "name", "priority", "privacy_mode"}
    assert tools["create_client_key"].input_schema["required"] == ["name"]
    assert set(tools["revoke_client_key"].input_schema["properties"]) == {"key_id"}
    assert set(tools["client_key_snippets"].input_schema["properties"]) == {
        "key_id", "base_url", "model", "include_params", "include_models"}

    listed = tools["list_client_keys"].description
    assert "key_prefix" in listed and "never" in listed, "no secret is here, and none can be added"
    assert "last_used_at" in listed, "the null that identifies an orphaned credential"

    minted = tools["create_client_key"].description
    assert "shown once" in minted and "re-mint" in minted, "the secret's lifecycle, before the call"
    assert "Revoke" in minted and "#338" in minted, "a key you mint, you retire"
    assert "422" in minted and "anonymous" in minted, "the tier that cannot be minted"
    assert "403" in minted and "deactivated" in minted, "#292's gate, as a cause not a mystery"

    revoked = tools["revoke_client_key"].description
    assert "404" in revoked and "owner-or-admin" in revoked, "hiding, not confirming"
    assert "cache" in revoked, "the cut is immediate, which is the whole point"

    snippets = tools["client_key_snippets"].description
    assert "BUNCHA_AI_API_KEY" in snippets, "how the secret is referenced instead of printed"
    assert "revoked" in snippets and "422" in snippets, "a revoked key renders, and a bad base URL does not"
    assert "#350" in snippets, "the models block is the reason this tool is in the ticket's group"


async def test_error_from_rest_is_surfaced():
    async with admin_client() as rc:
        try:
            await rc.get_server(999999)
        except RouterAPIError as exc:
            assert exc.status_code == 404
        else:  # pragma: no cover
            raise AssertionError("expected RouterAPIError for a missing server")



# --------------------------------------------------------------------------- config document (#297)
def _recording_client(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    is_admin: bool = True,
    role_calls: list[httpx.Request] | None = None,
) -> RouterClient:
    """A RouterClient whose transport only records what the tools asked for.

    The shape of the call is the contract here — which route, which query parameters, which body —
    and a recording transport states it exactly, the way `curl` would be read on the command line.

    #336 added a first call the tools make before either config verb: `GET /me`, to decide which of
    the two config routes the credential is answered with. The transport answers that probe itself and
    leaves it unrecorded, because the request under test is the config call. Pass `is_admin=False` to
    exercise the scoped route, and a `role_calls` list to see the probe itself.
    """
    def transport(request: httpx.Request) -> httpx.Response:
        if request.url.path == ME_PATH:
            if role_calls is not None:
                role_calls.append(request)
            return httpx.Response(200, json={"username": "tester", "is_admin": is_admin})
        return handler(request)

    return RouterClient(httpx.AsyncClient(
        transport=httpx.MockTransport(transport),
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

    doc = {"version": 2, "settings": {"trusted_proxy_cidrs": ["198.51.100.7/32"]}}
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

    `trusted_proxy_cidrs` is hardened at empty (#443), so naming a proxy is the laxing move an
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

            doc["settings"]["trusted_proxy_cidrs"] = ["198.51.100.7/32"]
            refused = await rc.import_config(doc)
            assert refused["posture_skipped"] == 1, refused
            assert refused["posture_applied"] == 0
            assert refused["posture_changed"] == {}
            assert (await rc.export_config())["settings"].get("trusted_proxy_cidrs") is None, (
                "the refused row must not have been written"
            )

            forced = await rc.import_config(doc, acknowledge_posture=True)
            assert forced["posture_applied"] == 1 and forced["posture_skipped"] == 0
            assert forced["posture_changed"] == {
                "trusted_proxy_cidrs": [[], ["198.51.100.7/32"]]
            }, forced["posture_changed"]
            assert (await rc.export_config())["settings"]["trusted_proxy_cidrs"] == [
                "198.51.100.7/32"
            ]
        finally:
            # Back to the hardened value — a tightening, so it needs no acknowledgement. Leaving
            # a proxy named would make every later request in this process read its client address
            # from a header nobody sent, and #277's revocation shape means a named peer is also a
            # peer whose word the address-based controls take.
            await rc.import_config({"settings": {"trusted_proxy_cidrs": []}})


# --------------------------------------------------------------------------- restore (#320)
async def test_the_import_config_tool_advertises_restore_and_tells_the_agent_to_report_it():
    """#320's tool-surface half: the parameter exists, defaults to false, and the description says
    what to do with `restore_rows`.

    The refusal this replaces was a sentence in the tool description saying there is no `restore`, so
    an agent reading the schema could not tell a restore from an ordinary import even after the route
    had gained one (#286). What the maintainer approved is exposure rather than a new privilege: the
    whole-fleet route is admin-only (`require_admin`), so an operator token gets 403 there and
    exposing the flag to an admin token grants nothing the token does not already have. #336 gave a
    normal account a bulk route of its own, and it accepts no restore at all — the client sends that
    credential to `/config/account`, where the flag is refused and counted. The description carries the
    obligation that makes exposure safe — the answer names every foreign row it crossed, and the agent
    relays those numbers instead of summarising the call.
    """
    mcp = build_server(RouterClient(httpx.AsyncClient()))
    tool = next(t for t in await mcp.list_tools() if t.name == "import_config")

    props = tool.input_schema["properties"]
    assert set(props) == {"document", "format", "acknowledge_posture", "restore"}, props
    assert props["restore"] == {"default": False, "title": "Restore", "type": "boolean"}, props
    assert props["acknowledge_posture"]["default"] is False
    assert "restore_rows" in tool.description
    assert "acknowledge_posture" in tool.description, (
        "the two permissions stay two flags: a restore is not a licence to loosen a posture (#286)")
    assert "config_restore" in tool.description, "the tool says the owner's trail records the crossing"


async def test_restore_rides_on_the_call_and_never_inside_the_document():
    """#286's rule restated as a wire shape for the MCP client: a restore is a query parameter, so
    the document a restore applies is byte-for-byte the document an ordinary import applies.

    A document is the artifact people paste between machines, so the permission to override ownership
    must not travel inside the thing it overrides — the same reason as `acknowledge_posture` (#279),
    and asserted here on the parameter the tool newly gained. Both keys are always in the answer,
    including for a call that never asked, so an agent can read "nothing crossed an owner boundary"
    rather than inferring it from a missing field.
    """
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        asked = request.url.params.get("restore") == "true"
        return httpx.Response(200, json={
            "servers_updated": 1 if asked else 0,
            "servers_skipped": 0 if asked else 1,
            "restore_applied": 1 if asked else 0,
            "restore_rows": [{"server": "gpu1", "kind": "server",
                              "change": "max concurrent 2 to 8"}] if asked else [],
        })

    doc = {"version": 2, "servers": [{"name": "gpu1", "max_concurrent": 8}]}
    rc = _recording_client(handler)
    try:
        plain = await rc.import_config(doc)
        restored = await rc.import_config(doc, restore=True)
        both = await rc.import_config(doc, acknowledge_posture=True, restore=True)
    finally:
        await rc.aclose()

    assert [(r.method, r.url.path) for r in calls] == [("POST", "/admin/api/v1/config")] * 3
    assert "restore" not in calls[0].url.params, "the default call must not cross the boundary"
    assert calls[1].url.params["restore"] == "true"
    assert calls[2].url.params["restore"] == "true"
    assert calls[2].url.params["acknowledge_posture"] == "true", (
        "one call carries both permissions only when the caller asked for both (#286)")
    # The artifact is identical in all three calls: nothing about the permission leaks into it.
    assert [json.loads(r.content) for r in calls] == [doc, doc, doc]
    assert (plain["restore_applied"], plain["restore_rows"]) == (0, [])
    assert restored["restore_applied"] == 1 and restored["restore_rows"][0]["server"] == "gpu1"
    assert both["restore_applied"] == 1


async def _add_foreign_owner(username: str) -> int:
    async with get_session_factory()() as s:
        user = User(username=username, password_hash=hash_password("foreignpwd1"), is_admin=False)
        s.add(user)
        await s.commit()
        assert user.id is not None
        return user.id


async def _add_foreign_server(owner_id: int, share_windows_json: str = "[]") -> Server:
    """Somebody else's server, capped low and priced, the way an ordinary import cannot move it.

    Mirrors `test_config_restore.py`'s fixture rather than importing it: that file's helpers call
    `asyncio.run`, so they cannot run inside an async test, and the point here is the whole flow
    through the real route rather than a second copy of #286's refusal matrix. `share_windows_json`
    (#882) carries a stored schedule blob — built by the production parser, never hand-written — so
    the #141 minute-level rule has a schedule to judge.
    """
    async with get_session_factory()() as s:
        srv = Server(
            owner_id=owner_id, name=f"mcp-rst-{uuid.uuid4().hex[:10]}",
            connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:9/",
            max_concurrent=2, node_type=NodeType.slow,
            model_access_mode=ModelAccessMode.blocklist, model_selection_json=json.dumps(["alpha"]),
            allow_nested_router=False, share_scope=ShareScope.owner,
            share_windows_json=share_windows_json,
        )
        s.add(srv)
        await s.commit()
        await s.refresh(srv)
        s.add(ServerModel(server_id=srv.id, model_id="alpha", status=ModelStatus.ready,
                          cost_in_per_mtok=1.0, cost_out_per_mtok=2.0))
        await s.commit()
        assert srv.id is not None
        return srv


class _Capture:
    """A notification provider that records what the bus delivered (#110's structural protocol)."""

    name = "capture"
    enabled = True

    def __init__(self) -> None:
        self.events: list = []

    async def send(self, event) -> None:
        self.events.append(event)


async def _read_back(name: str) -> tuple[Server, dict]:
    async with get_session_factory()() as s:
        srv = (await s.exec(select(Server).where(Server.name == name))).first()
        assert srv is not None and srv.id is not None
        sm = (await s.exec(select(ServerModel).where(
            ServerModel.server_id == srv.id, ServerModel.model_id == "alpha"))).first()
        edits = list((await s.exec(
            select(ServerEdit).where(ServerEdit.server_id == srv.id).order_by(ServerEdit.id)
        )).all())
        return srv, {"cost_in": sm.cost_in_per_mtok if sm else None,
                     "cost_out": sm.cost_out_per_mtok if sm else None,
                     "sources": [e.source for e in edits]}


async def test_a_restore_through_the_tool_names_every_foreign_row_it_crossed(monkeypatch):
    """End to end over the real route: `restore=true` puts a broken fleet back, and the answer an
    agent reads says what crossed the owner boundary (#286 loudness reached by #320's exposure).

    Asserted through `RouterClient`, not a transport double, because this is the flow the ticket is
    about: an agent exporting a fleet, then re-applying it after a bad edit. Without the flag the same
    document skips exactly what #243 says it may not change on a machine it does not own; with it the
    cap and the price land, the owner's edit trail reads `config_restore` rather than an unexplained
    raise, and the owner is notified without being asked — which is what makes exposing the parameter
    to an agent tolerable at all.
    """
    bus = NotificationManager()
    cap = _Capture()
    bus.register(cap)
    monkeypatch.setattr("buncha_ai.notify.manager._MANAGER", bus)

    owner = f"mcp-rst-owner-{uuid.uuid4().hex[:8]}"
    async with admin_client() as rc:
        try:
            srv = await _add_foreign_server(await _add_foreign_owner(owner))
            doc = {
                "version": 2,
                "servers": [{"name": srv.name, "max_concurrent": 8}],
                "model_costs": [{"server": srv.name, "model": "alpha",
                                 "cost_in_per_mtok": 0.5, "cost_out_per_mtok": 1.5}],
            }

            refused = await rc.import_config(doc)
            assert refused["restore_applied"] == 0 and refused["restore_rows"] == []
            assert refused["costs_updated"] == 0 and refused["costs_skipped"] == 1
            srv_row, state = await _read_back(srv.name)
            assert srv_row.max_concurrent == 2, "an ordinary import may not raise a foreign cap"
            assert state["cost_in"] == 1.0, "#243 reserves a foreign server's price for its owner"

            restored = await rc.import_config(doc, restore=True)
            assert restored["restore_applied"] == 2, restored
            assert {r["server"] for r in restored["restore_rows"]} == {srv.name}, restored
            assert restored["restore_rows"], "the answer has to name the crossing, not count it"

            srv_row, state = await _read_back(srv.name)
            assert srv_row.max_concurrent == 8
            assert (state["cost_in"], state["cost_out"]) == (0.5, 1.5)
            assert state["sources"] == [EDIT_SOURCE_CONFIG_RESTORE, EDIT_SOURCE_CONFIG_RESTORE], (
                "the owner's trail says a restore, not an unexplained raise (#285)")

            await bus.drain()
            notices = [e for e in cap.events if e.event_name == "server_edited_by_admin"]
            assert len(notices) == 2, cap.events
            assert all("restored from a config document" in e.headline() for e in notices), (
                [e.headline() for e in notices])
        finally:
            # Delete it rather than leaving a dead-engine server in the fleet: every other test in
            # this file reads the fleet through the same in-process app, and a foreign tombstone is
            # invisible to them (`deleted` defaults to `active` on both the list and export routes).
            await rc.delete_server(srv.id)


async def test_an_operator_token_is_refused_the_fleet_route_and_its_restore_with_it():
    """#320's safety condition, restated after #336: the route that carries `restore` is still
    admin-only, and the role is enforced there rather than on the transport that reached it.

    Before #336 this read "a non-admin token cannot reach either config route". The scoped route now
    answers an operator, so the claim that has to stay true is the narrower one: the whole-fleet pair
    refuses that token over REST and over MCP alike, which is what makes exposing `restore` on a tool
    grant nothing the token already lacks.
    """
    username = f"mcp-operator-{uuid.uuid4().hex[:8]}"
    raw = f"lr-operator-test-{uuid.uuid4().hex}"

    async with app.router.lifespan_context(app):
        async with get_session_factory()() as s:
            admin = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None and admin.id is not None
            operator = User(username=username, password_hash=hash_password("operatorpwd1"),
                            is_admin=False)
            s.add(operator)
            await s.commit()
            await s.refresh(operator)
            s.add(AdminApiToken(user_id=operator.id, created_by=admin.id, name="mcp-operator",
                                token_hash=hash_token(raw)))
            await s.commit()

        headers = {"Authorization": f"Bearer {raw}"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        ) as plain:
            for request in (
                plain.get("/admin/api/v1/config", headers=headers),
                plain.post("/admin/api/v1/config?format=json&restore=true",
                           json={"servers": []}, headers=headers),
            ):
                r = await request
                assert r.status_code == 403, (
                    f"an operator token reached the fleet route it must not: {r.status_code}")

        rc = RouterClient(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers=headers,
        ))
        try:
            other = f"mcp-op-foreign-{uuid.uuid4().hex[:8]}"
            srv = await _add_foreign_server(await _add_foreign_owner(other))
            doc = {"version": 2, "servers": [{"name": srv.name, "max_concurrent": 8}]}

            fleet = await rc.export_config()
            assert fleet["scoped"] is True and "settings" not in fleet, (
                "the client follows the credential: an operator is answered its own scope, not a 403")

            result = await rc.import_config(doc, restore=True)
            assert result["restore_skipped"] == 1 and result["restore_applied"] == 0
            assert result["foreign_rows_skipped"] == 1, (
                "the foreign server is refused as a row; the flag the tool exposes lifts nothing here")
            srv_row, state = await _read_back(srv.name)
            assert srv_row.max_concurrent == 2 and state["sources"] == []
        finally:
            # The operator cannot delete another account's server (owner-or-admin, #243), so the
            # fixture's tombstone is written directly: leaving a dead-engine foreign server in the
            # fleet would be read by every other test in this file through the same app.
            async with get_session_factory()() as s:
                srv_row = (await s.exec(select(Server).where(Server.id == srv.id))).first()
                assert srv_row is not None
                srv_row.deleted_at = utcnow()
                s.add(srv_row)
                await s.commit()
            await rc.aclose()


async def _config_route_for(is_admin: bool) -> tuple[list[tuple[str, str]], list[str], dict, dict]:
    """What the two config tools actually post for a credential of each role, on a recording transport."""
    calls: list[httpx.Request] = []
    probes: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "GET":
            body: dict = {"version": 2, "servers": []}
            body.update({"scoped": True} if is_admin is False else {"settings": {}})
            return httpx.Response(200, json=body)
        return httpx.Response(200, json={
            "servers_updated": 0, "foreign_rows_skipped": 0,
            "restore_skipped": 0 if is_admin else 1, "settings_skipped": 0 if is_admin else 1,
        })

    rc = _recording_client(handler, is_admin=is_admin, role_calls=probes)
    try:
        export = await rc.export_config()
        imported = await rc.import_config({"servers": [{"name": "gpu1"}]}, restore=True)
    finally:
        await rc.aclose()
    return ([(r.method, r.url.path) for r in calls], [p.url.path for p in probes],
            export, imported)


async def test_the_config_tools_pick_their_route_from_the_credential():
    """#336 item 5: one tool signature each, so the agent's call does not change with its token.

    The MCP surface is what an agent reads, and it has no notion of "which config route exists for my
    role". The client resolves `GET /me` once per credential and posts the same verb to whichever pair
    that role is answered with; asserting the recorded request line is the whole contract, because
    every other behaviour (#285's trail, the create-only token, the posture refusal) is the shared
    appliers' and is already pinned against the real route.
    """
    fleet = await _config_route_for(True)
    scoped = await _config_route_for(False)

    assert fleet[0] == [("GET", "/admin/api/v1/config"), ("POST", "/admin/api/v1/config")], fleet[0]
    assert scoped[0] == [("GET", "/admin/api/v1/config/account"),
                         ("POST", "/admin/api/v1/config/account")], scoped[0]
    assert fleet[1] == scoped[1] == [ME_PATH], (
        "the role is read once per credential, not once per config call")
    assert "settings" in fleet[2] and "scoped" not in fleet[2]
    assert scoped[2].get("scoped") is True, "the scoped document is what the scoped caller sees back"
    assert fleet[3]["restore_skipped"] == 0 and scoped[3]["restore_skipped"] == 1


async def test_the_config_tool_descriptions_tell_the_agent_which_scope_it_got():
    """#336's half of the tool surface: an agent reading the schema knows `scoped` is the marker.

    A document that is one account's rows is a different artifact from a whole-fleet export, and an
    agent that re-imports one believing it is the other would report a partial apply as a full one. The
    description is the only place an MCP client can learn that before it calls.
    """
    mcp = build_server(RouterClient(httpx.AsyncClient()))
    tools = {t.name: t for t in await mcp.list_tools()}

    assert "scoped" in tools["export_config"].description
    assert "scoped" in tools["import_config"].description, (
        "the import answer's own marker has to be advertised too (#336)")
    assert "config/account" in tools["import_config"].description
    assert "settings_skipped" in tools["import_config"].description
    assert "foreign_rows_skipped" in tools["import_config"].description
    assert "scoped" in tools["export_config"].description


# --------------------------------------------------------------------- admin API tokens (#431)
async def _token_count() -> int:
    async with get_session_factory()() as s:
        return len((await s.exec(select(AdminApiToken))).all())


async def _plant_expired_token(user_id: int, name: str) -> int:
    """A token already past its expiry, built in the DB — the tool cannot mint one (#431's floor)."""
    raw = f"lr-expired-test-{uuid.uuid4().hex}"
    async with get_session_factory()() as s:
        record = AdminApiToken(
            user_id=user_id, created_by=user_id, name=name, token_hash=hash_token(raw),
            expires_at=utcnow() - timedelta(days=1),
        )
        s.add(record)
        await s.commit()
        await s.refresh(record)
        assert record.id is not None
        return record.id


async def test_an_mcp_mint_authenticates_and_carries_the_expiry_it_was_told_to():
    """#431's mint end to end: a live credential, on the account that asked, expiring when promised.

    This is the only tool in the surface that hands out the admin API's own bearer secret, so the bar is
    not "a shape came back" — it is that the string in the response authenticates, that `owner_id` is the
    caller rather than somebody further up the tree, and that `expires_at` says the days named. A mint
    that silently omitted the expiry would look identical in the response and read as permanent.
    """
    async with admin_client() as rc:
        minted = await rc.create_admin_token(name="mcp-admin-tok", expires_in_days=7)
        assert minted["token"], "the plaintext is shown once, here, and nowhere else"
        assert minted["owner_id"] == await _admin_id(), "the mint lands on the caller's own account"
        assert minted["expired"] is False

        expires_at = datetime.fromisoformat(minted["expires_at"].replace("Z", "+00:00"))
        days = (expires_at - utcnow()).total_seconds() / 86_400
        assert 6.0 < days <= 7.0, f"a 7-day mint expired after {days} days"

        # The real proof: a client built on the minted secret drives the API.
        live = RouterClient(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
            headers={"Authorization": f"Bearer {minted['token']}"},
        ))
        try:
            assert isinstance(await live.list_servers(), list)
        finally:
            await live.aclose()


async def test_the_mint_refuses_a_permanent_or_too_long_expiry_and_mints_nothing():
    """#431's floor, which is the whole reason this mint needed a ruling: nothing minted lasts forever.

    REST keeps letting a human mint a token with no expiry — that behaviour is somebody's script's
    contract and does not tighten because an agent found the surface. The **tool** is where the floor
    lives, so the two refusals checked here are the local ones: an omitted expiry (which over REST means
    "never") and a figure above 30 days, including 31, because a cap that is only enforced on the absurd
    number is a suggestion. Both mints must be refused **before** the route is dialled, so a refusal
    cannot leave a live credential behind.
    """
    async with admin_client() as rc:
        before = await _token_count()
        for bad in (None, 31, 3650):
            with pytest.raises(ValueError) as caught:
                await rc.create_admin_token(name="mcp-floor", expires_in_days=bad)
            text = str(caught.value)
            assert "30" in text, f"the refusal must name the ceiling it refused, said: {text}"
            assert "nothing was minted" in text.lower(), "an agent may not have to guess whether to list"
        assert await _token_count() == before, "a refused mint mints nothing"


async def test_the_token_tools_make_the_calls_the_rest_routes_document():
    """One documented route per tool, and the mint's body carries nothing that could name another account.

    The body is the interesting trace. REST still accepts `user_id` — so a client that grew one by
    accident, or an agent that guessed the field exists, would reach the route with it and collect
    #822's refusal. The tool never sends it, which is the same boundary stated where an agent cannot
    misread it, and an exact-body assertion is what keeps it that way.
    """
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.method == "POST":
            return httpx.Response(201, json={
                "id": 7, "name": "n", "owner_id": 2, "owner_username": "n",
                "created_at": "2026-12-20T00:00:00+00:00", "last_used_at": None,
                "created_by": 2, "created_by_username": "n",
                "expires_at": "2027-01-19T00:00:00+00:00", "expired": False, "token": "lr-xyz"})
        return httpx.Response(200, json=[])

    rc = _recording_client(handler)
    try:
        await rc.list_admin_tokens()
        assert [f"{r.method} {r.url.path}" for r in calls] == ["GET /admin/api/v1/tokens"]
        assert not calls[-1].url.params, "the list takes no filter over MCP; REST lists every row anyway"

        await rc.create_admin_token(name="n", expires_in_days=30)
        assert calls[-1].method == "POST" and calls[-1].url.path == "/admin/api/v1/tokens"
        assert json.loads(calls[-1].content) == {"name": "n", "expires_in_days": 30}, (
            "no `user_id` leaves this client, so the field cannot be answered with a refusal")

        calls.clear()
        await rc.revoke_admin_token(7)
        assert [f"{r.method} {r.url.path}" for r in calls] == ["DELETE /admin/api/v1/tokens/7"]
    finally:
        await rc.aclose()


async def test_listing_admin_tokens_shows_metadata_and_nothing_replayable():
    """The audit read: which credentials exist, whose they are, and whether anything still uses them.

    A row is metadata — `id`, owner, creator, dates, expiry — and never the secret, which is the property
    that makes this list safe to pull on a hunch. `last_used_at: null` is the row an operator needs most
    (a credential that has never authenticated is a credential nobody misses), and an expired row is
    **listed** with `expired: true` rather than hidden, because a stale secret somebody is still trying is
    the finding, not the noise.
    """
    async with admin_client() as rc:
        minted = await rc.create_admin_token(name="mcp-listed", expires_in_days=5)
        rows = await rc.list_admin_tokens()
        row = next(r for r in rows if r["id"] == minted["id"])
        assert "token" not in row, "nothing in a listing can be replayed"
        assert row["owner_username"], "every row says whose it is"
        assert row["expired"] is False and row["expires_at"] is not None

        gone = await _plant_expired_token(await _admin_id(), "mcp-already-expired")
        listed = next(r for r in await rc.list_admin_tokens() if r["id"] == gone)
        assert listed["expired"] is True, "a past expiry is shown, not hidden"


async def test_a_normal_account_lists_only_its_own_tokens_and_is_answered_404_for_another_ones():
    """#822's containment, seen from the side that must not see: own rows only, and `404` when reaching.

    The read is the interesting half. An administrator may list every account's tokens, which is what
    makes a leaked credential stoppable, and the same ruling refuses an administrator a credential that
    speaks as another account — so visibility without a proxy is the shape under test, not a scope
    accident. Revoking somebody else's id answers `404`, the way this API hides objects rather than
    confirming them.
    """
    username = f"mcp-tokens-user-{uuid.uuid4().hex[:8]}"
    async with account_client(username) as (account_id, account):
        mine = await account.create_admin_token(name="mcp-own-token", expires_in_days=3)
        admin_id = await _admin_id()
        async with admin_client() as admin:
            theirs = await admin.create_admin_token(name="mcp-admin-token", expires_in_days=3)

        listed = await account.list_admin_tokens()
        ids = {r["id"] for r in listed}
        assert mine["id"] in ids, "its own mint is there"
        assert theirs["id"] not in ids, "an administrator's token is not, whatever an admin can see"
        assert all(r["owner_id"] == account_id for r in listed), (
            "own rows only, including the credential this client is calling with — which is why the "
            "row count is never one less than the list")

        with pytest.raises(RouterAPIError) as caught:
            await account.revoke_admin_token(theirs["id"])
        assert caught.value.status_code == 404, "hiding, not confirming"
        assert await account.revoke_admin_token(mine["id"]) is None

        async with admin_client() as admin:
            seen = {r["id"]: r for r in await admin.list_admin_tokens()}
            assert admin_id in {seen[r]["owner_id"] for r in seen}, "an admin sees every account"


async def test_an_administrator_may_cut_a_foreign_token_and_the_cut_is_immediate():
    """Visibility with a lever: the administrator who can see a credential can also stop it.

    Immediacy is the claim worth pinning — the route looks the hash up per request, so there is no TTL
    during which a revoked token still works. That is also the hazard of revoking the token you are
    calling with, which is why the test revokes a second token rather than its own, and the description
    says so in those terms.
    """
    username = f"mcp-tokens-victim-{uuid.uuid4().hex[:8]}"
    async with account_client(username) as (_, account):
        doomed = await account.create_admin_token(name="mcp-runaway", expires_in_days=2)
        # Proof it authenticates before the cut.
        victim = RouterClient(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
            headers={"Authorization": f"Bearer {doomed['token']}"},
        ))
        try:
            assert isinstance(await victim.list_servers(), list)
            async with admin_client() as admin:
                assert await admin.revoke_admin_token(doomed["id"]) is None
            with pytest.raises(RouterAPIError) as after:
                await victim.list_servers()
            assert after.value.status_code == 401, "the cut lands on the next call"
        finally:
            await victim.aclose()


async def test_a_deactivated_account_cannot_mint_an_admin_token_and_reads_the_rule():
    """#292's gate on this mint, and #431's verbatim rule reaching the agent rather than a bare code.

    A suspended account authenticates — identity is what it keeps — but every route that *makes*
    something refuses it. The value here is in the sentence: `403` alone sends an agent to retry with a
    different argument, while the route's own wording tells it which of its assumptions is wrong.
    """
    username = f"mcp-tokens-off-{uuid.uuid4().hex[:8]}"
    async with account_client(username, is_active=False) as (_, rc):
        before = await _token_count()
        with pytest.raises(RouterAPIError) as caught:
            await rc.create_admin_token(name="mcp-should-not-exist", expires_in_days=7)
        assert caught.value.status_code == 403
        assert "deactivated" in str(caught.value), "the rule sentence, in the text the agent reads"
        assert await _token_count() == before


def test_a_rest_refusal_arrives_with_the_rule_sentence_and_not_the_envelope():
    """#431's Q2 ruling on one class: the refusal an agent can act on is a sentence, not a repr.

    A router refusal used to surface as `router API error 403: {'detail': '…'}`, which buries the one
    part worth quoting under a dict prefix. The agent's useful move is to tell its operator **which
    permission** is missing, and that move is only possible if the rule text is in the message. Both
    shapes a refusal arrives in are rendered: the ordinary `{"detail": "sentence"}`, and a validation
    error's list of `{loc, msg}` entries, where naming the field is the whole point.
    """
    plain = RouterAPIError(403, {"detail": TOKEN_MINT_REFUSAL})
    assert str(plain).startswith("router refused 403")
    assert TOKEN_MINT_REFUSAL in str(plain), "the rule verbatim, not paraphrased or truncated"

    invalid = RouterAPIError(422, {"detail": [{"loc": ["body", "name"], "msg": "missing"}]})
    assert "body.name: missing" in str(invalid), "the field named, so the argument can be fixed"

    weird = RouterAPIError(502, "<html>gateway bad</html>")
    assert "gateway bad" in str(weird), "a refusal that was never JSON is still readable"


async def test_the_token_tools_carry_the_rules_the_routes_enforce():
    """The schema text is where an agent learns, before calling, what this mint may and may not do.

    `create_admin_token` is the widest credential this surface can produce — it authenticates the admin
    API itself, not one account's slice of inference — so its description carries the three things no
    response reports: that the secret is shown once, that the expiry floor exists and why, and that the
    question "mint it for user 7" cannot be asked at all. The list's description has to say an
    administrator sees every account's rows, because the alternative reading of a foreign `id` is that it
    is somebody's bug rather than #822's containment view.
    """
    mcp = build_server(RouterClient(httpx.AsyncClient()))
    tools = {t.name: t for t in await mcp.list_tools()}

    # Re-wrapped to one line: these assertions are about wording an agent reads, and a docstring's own
    # line breaks are not part of it.
    def text(name: str) -> str:
        return " ".join(tools[name].description.split())

    assert set(tools["list_admin_tokens"].input_schema["properties"]) == set()
    assert set(tools["create_admin_token"].input_schema["properties"]) == {"name", "expires_in_days"}
    assert sorted(tools["create_admin_token"].input_schema["required"]) == [
        "expires_in_days", "name"], "the expiry is not an option an agent may forget to set"
    assert set(tools["revoke_admin_token"].input_schema["properties"]) == {"token_id"}

    minted = text("create_admin_token")
    assert "shown once" in minted, "the secret's lifecycle, before the call"
    assert "30" in minted and "expires_in_days" in minted, "the floor, as a number not a vibe"
    assert "own account" in minted and "another account" in minted, (
        "#822's boundary, in the form an agent asking the wrong question would recognise")
    assert "403" in minted and "deactivated" in minted, "#292 as a cause, not a mystery"
    assert "revoke" in minted.lower(), "a mint that does not mention its own retirement"

    listed = text("list_admin_tokens")
    assert "metadata" in listed, "and no secret, which is the property that makes it safe to pull"
    assert "last_used_at" in listed, "the null that identifies an orphaned credential"
    assert "#822" in listed, "why an admin sees somebody else's row"

    revoked = text("revoke_admin_token")
    assert "404" in revoked and "owner-or-admin" in revoked, "hiding, not confirming"
    assert "you are calling with" in revoked, "the one revocation that ends the caller's own task"


_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
                 "eight": 8, "nine": 9, "ten": 10}


async def test_the_instructions_count_the_shown_once_tools_correctly():
    """The sentence an agent plans around has to add up.

    #431 put a fourth shown-once secret into a sentence that named three, and the mistake it made on the
    way — the number left standing while the list grew — is exactly what this guard is for. An agent told
    "exactly three tools" and shown four either trusts the number and misses a credential, or distrusts
    the surface and goes to REST. The count is checked against the names in the same sentence, and those
    names are checked against the tools that actually exist.
    """
    sentence = re.search(r"exactly (\w+) tools — (.*?) —", INSTRUCTIONS)
    assert sentence, "the shown-once sentence has to keep the shape this guard can read"
    listing = re.sub(r"\s*\([^)]*\)", "", sentence.group(2))
    names = [n.strip().rstrip(".").strip() for n in listing.replace(", and ", ", ").split(",")]

    stated = _NUMBER_WORDS.get(sentence.group(1))
    assert stated == len(names), (
        f"the instructions say {sentence.group(1)} tools and then name {len(names)}: {names}")

    registered = {t.name for t in await build_server(RouterClient(httpx.AsyncClient())).list_tools()}
    assert set(names) <= registered, f"the instructions name tools that do not exist: {set(names) - registered}"


async def test_the_instructions_count_the_peering_tools_correctly():
    """#1202's review: `INSTRUCTIONS` said six peering tools while the surface registered eight.

    The same failure #431 hit with the shown-once sentence, in a second sentence this guard did not
    read: the number stayed written while the list grew, so an agent that trusts it never discovers
    `update_peer` or `rotate_peer_code` and reaches for REST. The stated count is checked against the
    peer tools that actually exist, and every one of them has to be named in the sentence.
    """
    sentence = re.search(r"Peering \(#1177 stage 1\) is (\w+) tools about another router: (.*?)\. ",
                         INSTRUCTIONS)
    assert sentence, "the peering sentence has to keep the shape this guard can read"

    registered = {t.name for t in await build_server(RouterClient(httpx.AsyncClient())).list_tools()}
    peer_tools = {name for name in registered if "peer" in name}

    stated = _NUMBER_WORDS.get(sentence.group(1))
    assert stated == len(peer_tools), (
        f"the instructions say {sentence.group(1)} peering tools and the surface has "
        f"{len(peer_tools)}: {sorted(peer_tools)}")
    unnamed = {name for name in peer_tools if name not in sentence.group(2)}
    assert not unnamed, f"the instructions never name these peering tools: {sorted(unnamed)}"


async def test_the_tool_surface_is_the_same_whatever_the_credential():
    """#431's Q2 item 1: every tool is advertised to everyone, and the refusal is what teaches.

    A hidden tool is the worse failure. An agent that cannot see `revoke_admin_token` does not conclude
    it lacks the rights — it concludes the router cannot revoke a token, and goes looking for a `curl`, a
    database, or a human. Advertising everything and answering with the route's own sentence leaves the
    agent one step: report which permission is missing. The role is resolved before either server is
    built, because a conditional registration keyed off that answer is exactly the shape this rule
    forbids.
    """
    async with account_client(f"mcp-surface-{uuid.uuid4().hex[:8]}") as (_, account):
        await account.config_scope()
        for_account = {t.name for t in await build_server(account).list_tools()}
    async with admin_client() as admin:
        await admin.config_scope()
        for_admin = {t.name for t in await build_server(admin).list_tools()}

    assert for_account == for_admin, (
        f"the surface differs by role: {for_account ^ for_admin}")


# The tools whose route has no rights refusal to describe: the credential decides **how much** comes
# back, not whether anything does. Every entry is the reason, so a tool added to this list has to
# arrive with one, and a tool that gains a rights refusal has to leave it.
_NO_RIGHTS_REFUSAL: dict[str, str] = {
    "export_config": "the credential picks the route and the document narrows rather than refusing (#336)",
    "get_model_params": "resolution is local — the sentence naming the three reasons IS the refusal",
    "list_client_keys": "a listing answers what this account may see (#206)",
    "list_model_params": "a listing answers what this account may edit (#141)",
    "list_models": "the catalog answers this credential's view of the fleet",
    "list_param_fields": "the field contract is the same for every active account; its 400s are about "
                         "values an agent sent, never about who sent them",
    "list_peers": "the listing answers what this account invited (#141), and an admin's wider read is "
                  "a superset rather than a refusal",
    "list_servers": "the listing answers what this token can manage",
}


async def test_every_tool_says_what_a_caller_without_rights_gets():
    """#431's Q2 item 2: the rule is visible **before** the call, not only in the failure.

    The description is the only place an agent reads before it commits to a call, and this is the guard
    that keeps the convention from decaying: a tool whose route answers `403` or `404` for a caller who
    does not hold the right has to say which, and in whose words, so the agent's next move is to report
    the missing permission instead of retrying with a different argument. Anything on the exempt list is
    a route that narrows rather than refuses, and it has to carry the reason.
    """
    mcp = build_server(RouterClient(httpx.AsyncClient()))
    silent = [
        t.name for t in await mcp.list_tools()
        if t.name not in _NO_RIGHTS_REFUSAL
        and not re.search(r"\b40[134]\b|\b41[0-9]\b|\b42[0-9]\b", t.description or "")
    ]
    assert not silent, (
        f"these tools can be refused and their description does not say how: {silent}")
    assert set(_NO_RIGHTS_REFUSAL) <= {t.name for t in await mcp.list_tools()}, (
        "the exempt list names a tool that no longer exists")


# ------------------------------------------- the refusal an agent actually reads (#1163)


async def test_a_route_refusal_is_an_anticipated_tool_failure_not_a_crash():
    """#1163: the branch the SDK's tool runner takes decides what the caller reads.

    The runner answers a `ToolError` with the tool result carrying its message, and anything else as
    a crash — `Error executing tool <name>`, the exception's own text kept on the server. A
    `RouterAPIError` was a crash, so #431's Q2 ruling (*the refusal must arrive verbatim, rule
    sentence included*) held only in process: the tests above assert `RouterAPIError` around a
    `RouterClient` call and never cross the boundary an agent actually stands on. An inactive account
    minting a key is refused `403` by the route (#292), and that sentence is what has to survive here.
    """
    username = f"mcp-refusal-{uuid.uuid4().hex[:8]}"
    async with account_client(username, is_active=False) as (_, rc):
        mcp = build_server(rc)
        with pytest.raises(ToolError) as caught:
            await mcp.call_tool("create_client_key", {"name": "mcp-deactivated-mint"})
        assert not isinstance(caught.value, UnexpectedToolError), (
            "a crash carries only the tool name, and the route's sentence stays in the server log")
        text = str(caught.value)
        assert "deactivated" in text, f"the route's sentence is missing: {text!r}"
        assert "403" in text, "and who refused it"
        assert "create_client_key" in text, "the SDK names the tool ahead of the sentence"


async def test_a_refused_tools_call_answers_the_wire_with_the_route_s_sentence():
    """The same refusal read from the end of a real MCP request rather than a Python call.

    Every test above stops at the client, which is exactly why the logged failure stayed invisible.
    This drives the SDK's own streamable-HTTP app in one process, stateless and JSON-framed — the
    shape the router serves these tools in at `/mcp` (#1160) — so the string asserted below is the
    one an agent's harness puts in front of a model.
    """
    username = f"mcp-refusal-wire-{uuid.uuid4().hex[:8]}"
    async with account_client(username, is_active=False) as (_, rc):
        mcp_app = build_server(rc).streamable_http_app(json_response=True, stateless_http=True)
        async with mcp_app.router.lifespan_context(mcp_app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=mcp_app),
                base_url="http://127.0.0.1:8000",
                timeout=10.0,
            ) as caller:
                answer = await caller.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "create_client_key",
                                     "arguments": {"name": "mcp-deactivated-mint"}}},
                    headers={"content-type": "application/json", "accept": "application/json",
                             "mcp-protocol-version": "2025-06-18"},
                )

    assert answer.status_code == 200, "a refused call is a completed call, not a failed request"
    payload = answer.json()["result"]
    assert payload["isError"] is True
    text = payload["content"][0]["text"]
    assert "deactivated" in text, f"the agent read: {text!r}"
    assert "create_client_key" in text


async def test_an_unexpected_failure_is_still_reported_as_a_crash():
    """The two branches stay two: #1163 reframes refusals, not bugs.

    A client that cannot reach a router at all is not a route refusing anything. The SDK's crash
    branch is the one that logs a traceback at ERROR, and carrying its text to the caller would say
    "the router refused" about a machine that never answered while the operator's log lost the stack.
    """
    mcp = build_server(RouterClient(httpx.AsyncClient()))  # no base URL: the request cannot be sent
    with pytest.raises(UnexpectedToolError):
        await mcp.call_tool("get_server", {"server_id": 1})


async def test_the_surface_s_own_refusals_are_carried_as_well():
    """#1167: the refusals this surface writes itself are the fixable ones.

    A mint past the ceiling, a price call naming no price, a pool edit naming no field, a config
    document sent as the format its own `format` says it is not, and #1201's two peer shapes — an edit
    naming nothing to change and a code paste that is empty. Each sentence names what to send
    instead and says nothing was written, so a caller that reads only `Error executing tool <name>`
    sends the same call again. These are `LocalRefusal`, which #1163's boundary carries the way it
    carries a route's sentence, and all six refuse before any route is dialled — a refusal here
    cannot half-apply anything.
    """
    async with admin_client() as rc:
        mcp = build_server(rc)
        cases = {
            # #431's ceiling: the refusal has to name 30, or the retry guesses another big number.
            "create_admin_token": ({"name": "mcp-floor", "expires_in_days": 90}, "30"),
            # Names no price: the sentence points at a field, or at the tool that clears one.
            "set_model_cost": ({"server_id": 1, "model": "any-model"}, "clear_model_cost"),
            # Names nothing to change.
            "update_virtual_profile": ({"profile_id": 1}, "pass at least one of"),
            # YAML asked for, an object sent.
            "import_config": ({"document": {"servers": []}, "format": "yaml"}, "as text"),
            # #1201, same two shapes on the peer surface: an edit with nothing in it writes nothing,
            # and an empty paste would leave the handshake to fail later with a stranger's sentence.
            "update_peer": ({"peer_id": 1}, "pass at least one of"),
            "store_peer_code": ({"peer_id": 1, "code": "   "}, "empty value"),
        }
        for name, (arguments, needle) in cases.items():
            with pytest.raises(ToolError) as caught:
                await mcp.call_tool(name, arguments)
            assert not isinstance(caught.value, UnexpectedToolError), (
                f"{name}: a crash carries only the tool name, and this refusal exists to be read")
            text = str(caught.value)
            assert needle in text, f"{name} said: {text!r}"
            assert "nothing" in text.lower() or "instead" in text.lower(), (
                f"{name}'s sentence does not say what to do next: {text!r}")

        assert issubclass(LocalRefusal, ValueError), (
            "a caller of RouterClient keeps catching these as ValueError — the floor test above does")


async def test_wrapping_the_bodies_leaves_the_published_schema_and_description_alone():
    """Every tool body is now wrapped, so the wrapper must publish what it wrapped.

    Registration builds the input schema from the function's signature and the description from its
    docstring. A wrapper that hid either would advertise every tool with arguments no caller could
    name, while every in-process call still worked — so this is checked on the published surface, on
    a tool with defaults, nullable fields and an optional schedule.
    """
    mcp = build_server(RouterClient(httpx.AsyncClient()))
    published = {t.name: t for t in await mcp.list_tools()}

    create = published["create_server"]
    properties = create.input_schema["properties"]
    assert {"name", "display_name", "connect_mode", "engine_url", "max_concurrent",
            "share_windows", "single_model_mode"} <= set(properties), (
        f"the published schema lost create_server's parameters: {sorted(properties)}")
    assert properties["connect_mode"].get("default") == "tunnel"
    assert "default" in properties["max_concurrent"], "a defaulted parameter lost its default"
    assert "shown-once" in (create.description or ""), "the docstring is still the description"

    assert all(t.description for t in published.values()), "a wrapped tool lost its description"


def _peer_row(peer_id: int = 7, **extra: Any) -> dict[str, Any]:
    """A `PeerOut` body for the recording transport: the shape the routes answer, with holes filled.

    The peer tools are mostly *not* parameterised, so what a recording transport can prove is the
    address each tool dials. This keeps the read bodies realistic rather than empty, because two of
    the assertions below are about what a response must not contain.
    """
    row = {
        "id": peer_id,
        "handle": "lab-b",
        "display_name": None,
        "base_url": "https://127.0.0.1:8443",
        "state": "invited",
        "created_at": "2026-12-28T00:00:00Z",
        "updated_at": None,
        "deleted": False,
        "peering_code_present": True,
        "peering_code_expires_at": "2027-01-04T00:00:00Z",
        "remote_code_present": False,
        "remote_instance_id": None,
        "remote_public_key": None,
        "remote_key_fingerprint": None,
        "verified_at": None,
        "challenge_pending": False,
        "last_error": None,
    }
    row.update(extra)
    return row


async def test_the_peer_tools_dial_the_routes_the_rest_guide_documents():
    """#1201's acceptance rule on the peer group: one documented route each, and nothing extra sent.

    Five of the nine take no optional argument at all, so the only contract here is the address and
    the verb — and a tool that quietly drifted onto a neighbouring route would still "work" against a
    stub. Two refusals are written locally and are asserted to dial nothing, which is the property
    #1167 exists for: a call this surface refuses cannot half-apply anything.
    """
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        path, method = request.url.path, request.method
        if method == "DELETE":
            return httpx.Response(204)
        if path == PEERING_IDENTITY_PATH:
            return httpx.Response(200, json={"instance_id": "box-a", "public_key": "k",
                                             "fingerprint": "00:11:22:33:44:55:66:77",
                                             "created_at": "2026-12-01T00:00:00Z"})
        if path == PEERS_PATH and method == "GET":
            return httpx.Response(200, json=[_peer_row()])
        if path == PEERS_PATH and method == "POST":
            return httpx.Response(201, json=_peer_row(peering_code="peer-invite-once"))
        if path.endswith("/remote-code"):
            return httpx.Response(200, json=_peer_row(remote_code_present=True))
        return httpx.Response(200, json=_peer_row())

    rc = _recording_client(handler)
    try:
        await rc.list_peers()
        await rc.get_peer(7)
        await rc.create_peer("lab-b", "https://127.0.0.1:8443", display_name="Lab B")
        await rc.create_peer("lab-c", "https://127.0.0.1:8443")
        await rc.update_peer(7, state="paused")
        await rc.rotate_peer_code(7)
        await rc.store_peer_code(7, "peer-from-them")
        await rc.handshake_peer(7)
        await rc.delete_peer(7)
        await rc.get_peering_identity()
    finally:
        await rc.aclose()

    traced = [(c.method, c.url.path, dict(json.loads(c.content)) if c.content else None) for c in calls]
    assert traced == [
        ("GET", PEERS_PATH, None),
        ("GET", f"{PEERS_PATH}/7", None),
        ("POST", PEERS_PATH, {"handle": "lab-b", "base_url": "https://127.0.0.1:8443",
                              "display_name": "Lab B"}),
        # An unlabelled invite sends two fields, not a null: `display_name` is the route's own
        # "leave it alone" signal (#243), and writing null would clear an existing label.
        ("POST", PEERS_PATH, {"handle": "lab-c", "base_url": "https://127.0.0.1:8443"}),
        ("PATCH", f"{PEERS_PATH}/7", {"state": "paused"}),
        ("POST", f"{PEERS_PATH}/7/rotate-code", None),
        ("POST", f"{PEERS_PATH}/7/remote-code", {"code": "peer-from-them"}),
        ("POST", f"{PEERS_PATH}/7/handshake", None),
        ("DELETE", f"{PEERS_PATH}/7", None),
        ("GET", PEERING_IDENTITY_PATH, None),
    ]


async def test_a_peer_edit_with_nothing_in_it_dials_nothing():
    """#1201: `update_peer()` is partial, so a call naming no field is a no-op the route would still bill.

    `PATCH` with `{}` writes `updated_at` and answers 200. Against a live router that is a row touched
    for nothing and a listing that now sorts differently; refusing it here is cheaper than explaining
    the difference later, and it is the same rule `update_virtual_profile` already enforces.
    """
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=_peer_row())

    rc = _recording_client(handler)
    try:
        with pytest.raises(LocalRefusal) as caught:
            await rc.update_peer(7)
        assert "nothing" in str(caught.value).lower()
        assert calls == []
        # Whitespace is not a code either: it would store a secret the handshake cannot dial.
        with pytest.raises(LocalRefusal):
            await rc.store_peer_code(7, "   ")
        assert calls == []
    finally:
        await rc.aclose()


async def test_a_federation_round_trips_through_the_mcp_surface():
    """#1201's acceptance item: invite → paste → read → pause → revoke, on one credential, in process.

    Three properties are checked rather than the happy path alone:
    * **the peering code exists in exactly one answer.** `create_peer` returns it; the listing, the
      single read, and everything after it carry presence flags only. A listing that leaked it would
      turn "audit who may federate" into a secret dump.
    * **the rights are asymmetric in #141's direction.** An administrator may pause a peer it does not
      own (narrowing), and is refused the two writes that widen — resuming and minting a code.
    * **delete releases the handle.** The tombstone keeps the row for attribution; the namespace root
      it held must become free, or #207's collision guard would refuse a federation that replaced one.
    """
    handle = f"lab-{uuid.uuid4().hex[:8]}"
    peer_id: int | None = None

    async with account_client(f"mcp-peer-{uuid.uuid4().hex[:8]}") as (_, owner):
        created = await owner.create_peer(handle, "https://127.0.0.1:8443")
        peer_id = created["id"]
        code = created["peering_code"]
        assert code.startswith("peer-"), "an invite secret is its own kind, not a client key (#1198)"
        assert created["state"] == "invited" and created["verified_at"] is None

        listed = await owner.list_peers()
        row = next(p for p in listed if p["id"] == peer_id)
        assert row["peering_code_present"] is True and row["peering_code_expires_at"]
        assert "peering_code" not in row, "the listing is an audit, not a secret dump"
        assert code not in json.dumps(listed)
        assert code not in json.dumps(await owner.get_peer(peer_id))

        stored = await owner.store_peer_code(peer_id, "peer-theirs-code")
        assert stored["remote_code_present"] is True
        assert "peer-theirs-code" not in json.dumps(stored), "the pasted code is never echoed back"

        # §3 through the tool surface: an invite that never handshook cannot be edited into `active`.
        paused = await owner.update_peer(peer_id, state="paused")
        assert paused["state"] == "paused"
        with pytest.raises(RouterAPIError) as resume:
            await owner.update_peer(peer_id, state="active")
        assert resume.value.status_code == 400 and "handshake" in str(resume.value)

        # A paused peer cannot be dialled either, so the order an operator has to learn is one refusal
        # rather than a handshake that silently dials a relationship they switched off.
        with pytest.raises(RouterAPIError) as dial:
            await owner.handshake_peer(peer_id)
        assert dial.value.status_code == 409 and "paused" in str(dial.value)

    assert peer_id is not None

    async with admin_client() as admin:
        seen = [p for p in await admin.list_peers() if p["id"] == peer_id]
        assert len(seen) == 1 and seen[0]["handle"] == handle, "an admin's listing is the wider read"

        assert (await admin.update_peer(peer_id, state="paused"))["state"] == "paused", (
            "pausing is narrowing (#141), so it is the one write an admin holds here")
        with pytest.raises(RouterAPIError) as widen:
            await admin.update_peer(peer_id, state="active")
        assert widen.value.status_code == 403, "resuming decides where this router's traffic goes"
        with pytest.raises(RouterAPIError) as mint:
            await admin.rotate_peer_code(peer_id)
        assert mint.value.status_code == 403, "minting a code decides who may prove into it (#822)"

        assert await admin.delete_peer(peer_id) is None
        with pytest.raises(RouterAPIError) as gone:
            await admin.get_peer(peer_id)
        assert gone.value.status_code == 404, "a tombstoned peer is hidden, not described"
        # A second delete answers that same `404` and not a second `204`: the tombstone is hidden the
        # way another account's row is, so the tool description must not call it idempotent.
        with pytest.raises(RouterAPIError) as again:
            await admin.delete_peer(peer_id)
        assert again.value.status_code == 404, "deleting twice is a 404, not a second removal"

        # The handle is free again: the collision guard that protected it must not outlive the peer.
        assert (await admin.create_peer(handle, "https://127.0.0.1:8443"))["id"] != peer_id


async def test_the_peering_identity_answer_is_the_public_half_and_nothing_more():
    """#1201's ninth tool: §8 needs this box's fingerprint, and the field list is what keeps it safe.

    The route answers three derived values and `created_at`; the private half is not a field on its
    model, so the property worth locking is the **exact key set** of the answer an agent receives. A
    test that only asserted "no private key mentioned" would pass a future field that names it
    indirectly, and the whole point of leaving it out of the schema is that no caller can be talked into
    asking.

    Asserted twice, from two accounts: one identity per box (§2) means a second account reads the same
    fingerprint its own peers will, which is why the gate is a sign-in rather than an administrator.
    """
    async with admin_client() as rc:
        identity = await rc.get_peering_identity()
        assert set(identity) == {"instance_id", "public_key", "fingerprint", "created_at"}, identity
        assert identity["instance_id"] and identity["public_key"]
        assert identity["fingerprint"].count(":") == 7, (
            "eight bytes of the key, colon-separated — the string two operators read aloud")

        async with account_client("mcp-identity-reader") as (_, reader):
            assert (await reader.get_peering_identity())["fingerprint"] == identity["fingerprint"], (
                "one identity per router, not one per account")
