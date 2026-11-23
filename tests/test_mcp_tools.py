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

from llm_router.admin.server_authority import PRICE_RULE
from llm_router.auth.tokens import hash_token
from llm_router.db import get_session_factory
from llm_router.main import app
from llm_router.models import (
    EDIT_SOURCE_CONFIG_RESTORE,
    AdminApiToken,
    ConnectMode,
    ModelAccessMode,
    ModelStatus,
    NodeType,
    Server,
    ServerEdit,
    ServerModel,
    ShareScope,
    User,
    utcnow,
)
from llm_router.notify.manager import NotificationManager
from llm_router.security import hash_password
from llm_router_mcp.client import ME_PATH, ModelRowNotFound, RouterAPIError, RouterClient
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
        # #430: prices are one route each, so they are three tools rather than a config round trip.
        "list_model_costs", "set_model_cost", "clear_model_cost",
        # #430 again: generation defaults, same row-address shape, six tools over five routes.
        "list_param_fields", "list_model_params", "get_model_params", "set_model_params",
        "copy_model_params", "apply_model_params_to_server",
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

    What the accepted write does behind the route is outside what any response says: it is recorded on
    that server's edit history and announced to its owner (#243 D).
    """
    async with admin_client() as rc:
        owner_id = await _add_foreign_owner(f"mcp-params-owner-{uuid.uuid4().hex[:8]}")
        foreign = await _add_foreign_server(owner_id)

        written = await rc.set_model_params(foreign.id, "alpha", {"temperature": 0.1})
        assert written["params"] == {"temperature": 0.1}, (
            "#150's answer: an admin may set defaults on any server, unlike a price")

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
    nothing in the response says them.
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

    applied = tools["apply_model_params_to_server"].description
    assert "updated" in applied, "the answer is what tells you how much of a fleet you changed"
    assert "clears" in applied, "applying from an empty row is a machine-wide clear, not a no-op"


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


async def _add_foreign_server(owner_id: int) -> Server:
    """Somebody else's server, capped low and priced, the way an ordinary import cannot move it.

    Mirrors `test_config_restore.py`'s fixture rather than importing it: that file's helpers call
    `asyncio.run`, so they cannot run inside an async test, and the point here is the whole flow
    through the real route rather than a second copy of #286's refusal matrix.
    """
    async with get_session_factory()() as s:
        srv = Server(
            owner_id=owner_id, name=f"mcp-rst-{uuid.uuid4().hex[:10]}",
            connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:9/",
            max_concurrent=2, node_type=NodeType.slow,
            model_access_mode=ModelAccessMode.blocklist, model_selection_json=json.dumps(["alpha"]),
            allow_nested_router=False, share_scope=ShareScope.owner,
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
    monkeypatch.setattr("llm_router.notify.manager._MANAGER", bus)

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
