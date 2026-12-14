"""#336: bulk config for one account — `GET`/`POST /admin/api/v1/config/account`.

Both config routes used to be `require_admin`, so the agent pattern the guide recommends (a dedicated
operator account, §2 of `admin-api.md`) had no bulk surface at all: the route refused the *account*,
not the row, and an operator could not export or re-apply the servers, pools, prices and overlays it
owns. This file pins the answer the maintainer's design allows — a second pair **beside** the admin
routes rather than a relaxation of them:

* **the scoped export is the caller's rows and nothing else** — `scoped: true`, and no `settings` key
  at all rather than an empty one, because instance settings are admin-only and `{}` reads to a round
  trip as "clear the overrides";
* **the admin routes are untouched** — a normal account's token still gets 403 on `/config`, over REST
  exactly as over MCP (#320's safety condition, now stated as covering the admin pair);
* **what the scoped route cannot write is reported, never silently applied** — `settings_skipped` with
  `settings_keys`, `foreign_rows_skipped` with `foreign_rows` naming each entry, and `restore_skipped`
  and `posture_ack_skipped` for the two permission flags, all present on every scoped answer;
* **an owner's own row moves the way it moves on the single-object routes** — a raised
  `max_concurrent`, a revealed hidden model and a reprice all land, because #243's reduce-only gate is
  an admin acting on somebody else's machine;
* **the shared entry-level behaviour is the same appliers**, not a second implementation: create-only
  tunnel token minting, #141's narrowing, #301's presence-only profile fields, #285's edit trail.

The admin route's own import behaviour is pinned in `tests/test_config_posture.py` (#279),
`tests/test_config_model_costs.py` (#253), `tests/test_config_capabilities.py` (#273) and the restore's
in `tests/test_config_restore.py` (#286); the MCP client's route choice is in `tests/test_mcp_tools.py`.
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid

from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select
from structlog.testing import capture_logs

from buncha_ai.auth.tokens import hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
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
    VirtualProfile,
)
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import get_runtime_overrides, reset_runtime_settings

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"
DEAD_ENGINE = "http://127.0.0.1:9/"
MODEL = "alpha"
SCOPED_GET = "/admin/api/v1/config/account"
SCOPED_POST = "/admin/api/v1/config/account?format=json"
ADMIN_GET = "/admin/api/v1/config?format=json"
ADMIN_POST = "/admin/api/v1/config?format=json"


# --------------------------------------------------------------------------- fixtures
def _ensure_tables() -> None:
    async def _go() -> None:
        async with get_engine().begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with get_session_factory()() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                session.add(User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                                 is_admin=True))
                await session.commit()

    asyncio.run(_go())


def _add_user(username: str, *, admin: bool = False, active: bool = True) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            user = User(username=username, password_hash=hash_password(USER_PASS),
                        is_admin=admin, is_active=active)
            session.add(user)
            await session.commit()
            assert user.id is not None
            return user.id

    return asyncio.run(_go())


def _add_minted_token(user_id: int) -> str:
    """A bearer token for that account — the credential an operator agent actually holds."""
    raw = f"lr-scoped-test-{uuid.uuid4().hex}"

    async def _go() -> None:
        async with get_session_factory()() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None and admin.id is not None
            session.add(AdminApiToken(user_id=user_id, created_by=admin.id, name="scoped-test",
                                      token_hash=hash_token(raw)))
            await session.commit()

    asyncio.run(_go())
    return raw


def _add_server(owner_id: int, *, prefix: str = "sc", tunnel: bool = False) -> tuple[int, str]:
    """One server with a hidden model, a low cap and a closed gate, priced.

    Every field is set to a value the caller *may* move on their own row, so an import that lands it
    proves the scoped route grants owner rights rather than only admin rights.
    """
    name = f"{prefix}-{uuid.uuid4().hex[:10]}"

    async def _go() -> tuple[int, str]:
        async with get_session_factory()() as session:
            srv = Server(
                owner_id=owner_id, name=name,
                connect_mode=ConnectMode.tunnel if tunnel else ConnectMode.direct,
                engine_url=DEAD_ENGINE, max_concurrent=2, node_type=NodeType.slow,
                model_access_mode=ModelAccessMode.blocklist,
                model_selection_json=json.dumps([MODEL]),
                allow_nested_router=False, single_model_mode=False,
                share_scope=ShareScope.owner,
                tunnel_token_hash="hash-a-scoped-update-must-not-touch" if tunnel else None,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            session.add(ServerModel(server_id=srv.id, model_id=MODEL, status=ModelStatus.ready,
                                    cost_in_per_mtok=1.0, cost_out_per_mtok=2.0))
            await session.commit()
            assert srv.id is not None
            return srv.id, srv.name

    return asyncio.run(_go())


def _add_profile(owner_id: int, name: str, *, share: str = "owner",
                 entries: list[str] | None = None) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            profile = VirtualProfile(owner_id=owner_id, name=name, share_scope=ShareScope(share),
                                     entries_json=json.dumps([{"model": m} for m in entries or []]))
            session.add(profile)
            await session.commit()
            assert profile.id is not None
            return profile.id

    return asyncio.run(_go())


def _pool_models(owner_id: int, name: str) -> list[str]:
    """The pool's model ids, in the shape the importer writes them (`{"model": …}` entries)."""
    profile = _profile(owner_id, name)
    assert profile is not None
    return [str(entry.get("model")) for entry in json.loads(profile.entries_json)]


def _server(name: str) -> Server:
    async def _go() -> Server:
        async with get_session_factory()() as session:
            srv = (await session.exec(select(Server).where(Server.name == name))).first()
            assert srv is not None
            return srv

    return asyncio.run(_go())


def _price(name: str) -> dict[str, float | None]:
    async def _go() -> dict[str, float | None]:
        async with get_session_factory()() as session:
            srv = (await session.exec(select(Server).where(Server.name == name))).first()
            assert srv is not None and srv.id is not None
            row = (await session.exec(select(ServerModel).where(
                ServerModel.server_id == srv.id, ServerModel.model_id == MODEL))).first()
            assert row is not None
            return {"in": row.cost_in_per_mtok, "out": row.cost_out_per_mtok}

    return asyncio.run(_go())


def _profile(owner_id: int, name: str) -> VirtualProfile | None:
    async def _go() -> VirtualProfile | None:
        async with get_session_factory()() as session:
            return (await session.exec(select(VirtualProfile).where(
                VirtualProfile.owner_id == owner_id, VirtualProfile.name == name,
                VirtualProfile.deleted_at.is_(None)))).first()

    return asyncio.run(_go())


def _edit_count(name: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            srv = (await session.exec(select(Server).where(Server.name == name))).first()
            assert srv is not None and srv.id is not None
            return len((await session.exec(
                select(ServerEdit).where(ServerEdit.server_id == srv.id))).all())

    return asyncio.run(_go())


# --------------------------------------------------------------------------- callers
def _login(client: TestClient, username: str, password: str = USER_PASS) -> None:
    """Sign in for the browser session; the admin REST routes accept the same cookie (§2)."""
    client.get("/login")
    r = client.post("/login", data={"username": username, "password": password,
                                    "csrf_token": client.cookies.get("lr_csrf")},
                    follow_redirects=False)
    assert r.status_code == 303, f"sign-in failed for {username}: {r.status_code}"


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _doc(name: str, *, max_concurrent: int = 8, model: str = MODEL) -> dict:
    """A document that asks, of one server, for everything an admin import may not raise (#243)."""
    return {
        "servers": [{
            "name": name,
            "max_concurrent": max_concurrent,
            "node_type": "fast",
            "allow_nested_router": True,
            "model_access_mode": "blocklist",
            "model_selection": [],
        }],
        "model_costs": [{"server": name, "model": model,
                         "cost_in_per_mtok": 0.5, "cost_out_per_mtok": 1.5}],
    }


# --------------------------------------------------------------------------- the scoped export
def test_a_scoped_export_carries_this_accounts_rows_and_no_settings():
    _ensure_tables()
    owner = f"own-{uuid.uuid4().hex[:8]}"
    other = f"other-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        owner_id = _add_user(owner)
        other_id = _add_user(other)
        _, mine = _add_server(owner_id)
        _, theirs = _add_server(other_id)

        _login(c, owner)
        r = c.get(SCOPED_GET)
        assert r.status_code == 200, r.text
        doc = r.json()
        assert doc["scoped"] is True, "a scoped document must say so, or a reader cannot tell"
        assert "settings" not in doc, (
            "instance settings are admin-only; an empty section would read as 'clear the overrides'")
        assert [s["name"] for s in doc["servers"]] == [mine]
        assert [e["server"] for e in doc["model_costs"]] == [mine], (
            "a price on somebody else's server is not the caller's to export (#243)")
        assert theirs not in json.dumps(doc), "a foreign server must not appear in the document"


def test_a_scoped_export_excludes_a_server_shared_with_the_caller():
    """A grant is a read on someone else's machine, not a row the grantee owns (#243, #141)."""
    _ensure_tables()
    owner = f"own-{uuid.uuid4().hex[:8]}"
    other = f"grantee-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        owner_id = _add_user(owner)
        _add_user(other)

        async def _share() -> None:
            async with get_session_factory()() as session:
                srv = (await session.exec(select(Server).where(Server.owner_id == owner_id))).first()
                assert srv is not None and srv.id is not None
                srv.share_scope = ShareScope.all
                session.add(srv)
                await session.commit()

        _, theirs = _add_server(owner_id)
        asyncio.run(_share())

        _login(c, other)
        doc = c.get(SCOPED_GET).json()
        assert doc["servers"] == [], "a shared server is visible to route, not owned to configure"
        assert theirs not in json.dumps(doc), (
            "a grant is not an ownership: neither the row nor its price belongs to the grantee")
        assert doc["model_costs"] == []


def test_a_scoped_export_answers_yaml_and_a_suspended_account_can_still_read_it():
    """#356's rule for read routes: suspension costs an account its authority, not its own records."""
    _ensure_tables()
    owner = f"own-{uuid.uuid4().hex[:8]}"
    parked = f"parked-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        owner_id = _add_user(owner)
        _, mine = _add_server(owner_id)
        parked_id = _add_user(parked, active=False)
        _, parked_server = _add_server(parked_id)

        _login(c, owner)
        yaml_doc = c.get(f"{SCOPED_GET}?format=yaml")
        assert yaml_doc.status_code == 200, yaml_doc.text
        assert yaml_doc.headers["content-type"].startswith("application/x-yaml")
        assert "scoped: true" in yaml_doc.text
        assert "settings:" not in yaml_doc.text

        _login(c, parked)
        assert c.get(SCOPED_GET).status_code == 200, "a suspended account keeps its own records"
        parked_doc = c.get(SCOPED_GET).json()
        assert [s["name"] for s in parked_doc["servers"]] == [parked_server]
        assert c.post(SCOPED_POST, json={"servers": []}).status_code == 403, (
            "and it still cannot write (#292)")
        assert _server(mine).max_concurrent == 2


def test_the_admin_export_still_answers_the_whole_fleet_and_scoped_export_narrows_an_admin():
    _ensure_tables()
    other = f"other-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        other_id = _add_user(other)
        _, theirs = _add_server(other_id)

        _login(c, ADMIN_USER, ADMIN_PASS)
        fleet = c.get(ADMIN_GET)
        assert fleet.status_code == 200
        assert "settings" in fleet.json(), "the admin document keeps the runtime settings (#279)"
        assert theirs in [s["name"] for s in fleet.json()["servers"]]

        narrowed = c.get(SCOPED_GET)
        assert narrowed.status_code == 200
        assert narrowed.json()["scoped"] is True, (
            "the scoped route is scoped for every caller, an admin included")
        assert theirs not in [s["name"] for s in narrowed.json()["servers"]]
        assert "settings" not in narrowed.json()


# --------------------------------------------------------------------------- the admin routes are untouched
def test_the_admin_routes_still_refuse_a_normal_account_token():
    """#320's safety condition restated for #336: the fleet pair is still admin-only.

    Before #336 this read "both config routes are admin-only"; the scoped route changed that sentence,
    so the assertion moved onto the pair the restore flag actually rides on rather than being dropped.
    """
    _ensure_tables()
    operator = f"op-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        operator_id = _add_user(operator)
        token = _add_minted_token(operator_id)
        _, theirs = _add_server(_add_user(f"o-{uuid.uuid4().hex[:8]}"))

        assert c.get(ADMIN_GET, headers=_bearer(token)).status_code == 403
        assert c.post(ADMIN_POST, json=_doc(theirs), headers=_bearer(token)).status_code == 403, (
            "a normal token must not reach the route that carries `restore` (#286, #320)")
        assert c.get(ADMIN_GET).status_code == 401, "no credential at all is still 401"
        assert _server(theirs).max_concurrent == 2

        assert c.get(SCOPED_GET, headers=_bearer(token)).status_code == 200, (
            "the scoped route answers a normal account's bearer token")


# --------------------------------------------------------------------------- an owner's own rows
def test_a_scoped_import_applies_what_its_owner_may_do_to_their_own_server():
    """The ticket's point: raising a cap on one's own machine is not an admin privilege."""
    _ensure_tables()
    owner = f"own-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        owner_id = _add_user(owner)
        _, mine = _add_server(owner_id)

        _login(c, owner)
        r = c.post(SCOPED_POST, json=_doc(mine))
        assert r.status_code == 200, r.text
        result = r.json()
        assert result["servers_updated"] == 1, result
        assert result["costs_updated"] == 1, result
        assert result["servers_skipped"] == 0 and result["costs_skipped"] == 0
        assert result["foreign_rows_skipped"] == 0 and result["foreign_rows"] == []

        srv = _server(mine)
        assert srv.max_concurrent == 8
        assert srv.node_type == NodeType.fast
        assert srv.allow_nested_router is True
        assert srv.model_selection_json == "[]", "a hidden model of one's own may be revealed"
        assert _price(mine) == {"in": 0.5, "out": 1.5}
        assert _edit_count(mine) == 0, (
            "#285's trail is for a foreign actor's edit; an owner changing their own row tells nobody")


def test_a_scoped_import_mints_a_tunnel_token_only_on_create_and_never_on_an_update():
    _ensure_tables()
    owner = f"own-{uuid.uuid4().hex[:8]}"
    name = f"new-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        owner_id = _add_user(owner)

        _login(c, owner)
        created = c.post(SCOPED_POST, json={
            "servers": [{"name": name, "connect_mode": "tunnel", "max_concurrent": 4}]})
        assert created.status_code == 200, created.text
        assert created.json()["servers_created"] == 1
        srv = _server(name)
        assert srv.owner_id == owner_id, "an entry nobody owns becomes the importer's own"
        assert srv.tunnel_token_hash is not None, "a created tunnel server needs a credential"

        kept = srv.tunnel_token_hash
        updated = c.post(SCOPED_POST, json={"servers": [{"name": name, "max_concurrent": 3}]})
        assert updated.json()["servers_updated"] == 1
        assert _server(name).tunnel_token_hash == kept, (
            "an update must not re-credential a connected agent (the create-only rule)")


# --------------------------------------------------------------------------- what is refused, and how it is reported
def test_a_scoped_import_refuses_the_settings_section_whole_and_names_its_keys():
    _ensure_tables()
    owner = f"own-{uuid.uuid4().hex[:8]}"
    asyncio.run(reset_runtime_settings())
    with TestClient(app) as c:
        owner_id = _add_user(owner)
        _, mine = _add_server(owner_id)
        _login(c, owner)
        with capture_logs() as logs:
            result = c.post(SCOPED_POST, json={
                "settings": {"server_name": "Borrowed",
                           "trusted_proxy_cidrs": ["198.51.100.7/32"]},
                "servers": [{"name": mine, "max_concurrent": 5}],
            }).json()

        assert result["settings"] == 0, "no settings row may be written by a scoped call"
        assert result["settings_skipped"] == 1
        assert result["settings_keys"] == ["server_name", "trusted_proxy_cidrs"]
        assert result["posture_skipped"] == 1, (
            "#279's counter keeps meaning 'a posture row this call refused', wherever it arrived")
        assert result["posture_applied"] == 0
        assert result["servers_updated"] == 1, "refusing settings does not fail the rest"
        assert asyncio.run(get_runtime_overrides()) == {}, (
            "a scoped import leaves the instance settings alone")
        assert _server(mine).max_concurrent == 5
        events = [e["event"] for e in logs]
        assert "config_scoped_settings_skipped" in events
        assert "config_scoped_import_refusals" in events


def test_a_scoped_import_reports_both_permission_flags_and_uses_neither():
    """`restore` (#286) has no owner boundary here to cross, and the posture ack nothing to force."""
    _ensure_tables()
    owner = f"own-{uuid.uuid4().hex[:8]}"
    asyncio.run(reset_runtime_settings())
    with TestClient(app) as c:
        _add_user(owner)
        _, mine = _add_server(_add_user(f"o2-{uuid.uuid4().hex[:8]}"))

        _login(c, owner)
        with capture_logs() as logs:
            result = c.post(
                f"{SCOPED_POST}&restore=true&acknowledge_posture=true",
                json={"settings": {"trusted_proxy_cidrs": ["198.51.100.7/32"]}, **_doc(mine)},
            ).json()

        assert result["restore_skipped"] == 1 and result["restore_applied"] == 0
        assert result["restore_rows"] == []
        assert result["posture_ack_skipped"] == 1 and result["posture_applied"] == 0
        assert result["foreign_rows_skipped"] == 2, (
            "the foreign server and its price are each refused as a row, not lifted by the flag")
        assert result["servers_updated"] == 0 and result["costs_updated"] == 0
        assert _server(mine).max_concurrent == 2, "a normal account's call must not move another's cap"
        assert asyncio.run(get_runtime_overrides()) == {}
        events = [e["event"] for e in logs]
        assert "config_scoped_restore_skipped" in events
        assert "config_scoped_posture_ack_skipped" in events


def test_a_scoped_import_skips_anothers_rows_and_names_them_while_applying_its_own():
    """Replaying a fleet export as an ordinary account applies its own half and says what it did not."""
    _ensure_tables()
    owner = f"own-{uuid.uuid4().hex[:8]}"
    other = f"other-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        owner_id = _add_user(owner)
        other_id = _add_user(other)
        _, mine = _add_server(owner_id)
        _, theirs = _add_server(other_id)
        _add_profile(other_id, "theirs-pool", entries=["x"])

        _login(c, owner)
        with capture_logs() as logs:
            result = c.post(SCOPED_POST, json={
                "servers": [{"name": mine, "max_concurrent": 6},
                            {"name": theirs, "max_concurrent": 6}],
                "model_costs": [{"server": mine, "model": MODEL, "cost_in_per_mtok": 0.1,
                                 "cost_out_per_mtok": 0.2},
                                {"server": theirs, "model": MODEL, "cost_in_per_mtok": 0.1,
                                 "cost_out_per_mtok": 0.2}],
                "virtual_profiles": [{"name": "theirs-pool", "strategy": "any", "entries": ["y"]}],
            }).json()

        assert result["servers_updated"] == 1 and result["costs_updated"] == 1
        assert result["profiles_updated"] == 0
        assert result["foreign_rows_skipped"] == 3, result
        sections = {row["section"] for row in result["foreign_rows"]}
        assert sections == {"servers", "model_costs", "virtual_profiles"}
        assert any(row.get("server") == theirs for row in result["foreign_rows"])
        assert any(row.get("name") == "theirs-pool" for row in result["foreign_rows"])
        assert _server(theirs).max_concurrent == 2
        assert _price(theirs) == {"in": 1.0, "out": 2.0}
        assert _pool_models(other_id, "theirs-pool") == ["x"], (
            "a pool somebody else owns is not narrowed, widened or rewritten by this call")
        assert _server(mine).max_concurrent == 6
        assert _price(mine) == {"in": 0.1, "out": 0.2}
        events = [e["event"] for e in logs]
        assert events.count("config_scoped_row_skipped") == 3
        assert "config_scoped_import_refusals" in events


def test_a_scoped_import_creates_a_pool_of_its_own_name_and_refuses_another_owners_name():
    """Profile names are per-owner (#686), so "owned by somebody else" is a question about the pair.

    A name the caller owns is applied even when a third account owns a pool of the same name — those
    are two rows. A name only somebody else owns is refused rather than answered by creating the
    caller's own pool under it, which would silently mint a second object under a name in use.
    """
    _ensure_tables()
    owner = f"own-{uuid.uuid4().hex[:8]}"
    other = f"other-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        owner_id = _add_user(owner)
        other_id = _add_user(other)
        _add_profile(owner_id, "shared-name", entries=["mine-old"])
        _add_profile(other_id, "shared-name", entries=["theirs"])
        _add_profile(other_id, "only-theirs", entries=["t"])

        _login(c, owner)
        result = c.post(SCOPED_POST, json={
            "virtual_profiles": [
                {"name": "shared-name", "strategy": "any", "entries": ["mine"]},
                {"name": "fresh-pool", "strategy": "fastest", "entries": ["a", "b"]},
            ]}).json()

        assert result["profiles_updated"] == 1 and result["profiles_created"] == 1, result
        assert result["foreign_rows_skipped"] == 0, (
            "the caller owns a row of that name, so the other account's same-named pool is not a "
            "foreign row here — its own row is what this entry addresses")
        assert _pool_models(owner_id, "shared-name") == ["mine"]
        assert _pool_models(other_id, "shared-name") == ["theirs"], (
            "a same-named pool on another account is untouched (#141's ownership rule)")

        refused = c.post(SCOPED_POST, json={
            "virtual_profiles": [{"name": "only-theirs", "strategy": "any", "entries": ["x"]}]
        }).json()
        assert refused["profiles_created"] == 0
        assert refused["foreign_rows_skipped"] == 1
        assert refused["foreign_rows"][0] == {"section": "virtual_profiles", "name": "only-theirs"}
        assert _profile(owner_id, "only-theirs") is None, (
            "a name only somebody else owns is not answered by creating the caller's pool under it")


def test_a_scoped_import_of_a_document_that_refuses_nothing_still_reports_every_counter():
    """`0` has to mean "nothing was refused this way", never "this router does not say"."""
    _ensure_tables()
    owner = f"own-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        owner_id = _add_user(owner)
        _, mine = _add_server(owner_id)

        _login(c, owner)
        result = c.post(SCOPED_POST, json={"servers": [{"name": mine, "max_concurrent": 2}]}).json()

        for key in ("foreign_rows_skipped", "settings_skipped", "restore_skipped",
                    "posture_ack_skipped", "posture_skipped", "restore_applied"):
            assert result[key] == 0, (key, result)
        assert result["foreign_rows"] == [] and result["settings_keys"] == []
        assert result["restore_rows"] == [] and result["posture_changed"] == {}


def test_the_scoped_route_shares_the_document_cap_and_the_object_check():
    """#258's cap and the 422 are the shared helper's, so a scoped body is bounded the same way."""
    _ensure_tables()
    owner = f"own-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _add_user(owner)
        _login(c, owner)

        big = {"servers": [{"name": f"x{i}", "engine_url": DEAD_ENGINE} for i in range(60_000)]}
        r = c.post(SCOPED_POST, json=big)
        assert r.status_code == 413, r.status_code
        assert "2 MB" in r.json()["detail"]

        assert c.post(SCOPED_POST, json=[1, 2, 3]).status_code == 422
        assert c.post(f"{SCOPED_GET}?format=yaml", content="version: 2\n",
                      headers={"Content-Type": "application/x-yaml"}).status_code == 200, (
            "a YAML body is read on the same `format` switch the admin route uses (#297)")
