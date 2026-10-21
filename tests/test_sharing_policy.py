"""#141: sharing policy on servers the actor does not own.

Owner-or-admin still gates the object, but sharing is the owner's prerogative: an admin may
NARROW sharing on a foreign server — tighten `share_scope` (`all` → `specific` → `owner`) or
drop grantees — and every widening is rejected: REST 403, SSR error redirect (state
unchanged), bulk config import skipping just the `share_scope` field. Owner edits are free,
on their own servers, through every surface.
"""
from __future__ import annotations

import asyncio
import os

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router.db import get_session_factory
from llm_router.main import app
from llm_router.models import ConnectMode, NodeType, Server, ServerUser, ShareScope, User

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"


def _login(client: TestClient, username: str = ADMIN_USER, password: str = ADMIN_PASS) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient) -> str:
    client.get("/servers")
    return client.cookies.get("lr_csrf")


def _user_id(username: str) -> int:
    async def _go() -> int | None:
        async with get_session_factory()() as session:
            row = (await session.exec(select(User).where(User.username == username))).first()
            return row.id if row is not None else None

    return asyncio.run(_go())


def _ensure_user(username: str, password: str) -> int:
    with TestClient(app) as c:
        _login(c)  # startup creates the schema before the first DB query
        found = _user_id(username)
        if found is not None:
            return found
        c.post("/users", data={"username": username, "password": password, "csrf_token": _csrf(c)})
    created = _user_id(username)
    assert created is not None, f"user {username} was not created"
    return created


def _seed_server(name: str, owner_id: int, scope: ShareScope, grant_ids: list[int] | None = None) -> int:
    """Insert a foreign-owned tunnel server (tunnel: no discovery probing of the dead URL)."""
    async def _go() -> int:
        async with get_session_factory()() as session:
            server = Server(
                name=name, owner_id=owner_id, connect_mode=ConnectMode.tunnel,
                engine_url=DEAD_ENGINE, max_concurrent=8, node_type=NodeType.auto,
                share_scope=scope,
            )
            session.add(server)
            await session.commit()
            for uid in grant_ids or []:
                session.add(ServerUser(server_id=server.id, user_id=uid))
            await session.commit()
            return server.id

    return asyncio.run(_go())


def _server_row(name: str) -> Server:
    async def _go() -> Server:
        async with get_session_factory()() as session:
            row = (await session.exec(select(Server).where(Server.name == name))).first()
            assert row is not None
            await session.refresh(row)
            return row

    return asyncio.run(_go())


def _granted(name: str) -> set[int]:
    sid = _server_row(name).id

    async def _go() -> set[int]:
        async with get_session_factory()() as session:
            rows = (await session.exec(select(ServerUser).where(ServerUser.server_id == sid))).all()
            return {r.user_id for r in rows}

    return asyncio.run(_go())


def _form_data(name: str, scope: str, client: TestClient, **extra) -> dict:
    """The settings form's full contract for a `_seed_server` row (name/URL/slots unchanged)."""
    data = {
        "name": name, "engine_url": DEAD_ENGINE, "max_concurrent": "8",
        "node_type": "auto", "share_scope": scope, "csrf_token": client.cookies.get("lr_csrf"),
    }
    data.update(extra)
    return data


def _bob_and_friends() -> tuple[int, int, int]:
    return (
        _ensure_user("polbob", "polbobpassword"),
        _ensure_user("polcarol", "polcarolpassword"),
        _ensure_user("poldave", "poldavepassword"),
    )


def test_admin_rest_cannot_widen_foreign_scope_or_grants():
    bob, carol, _ = _bob_and_friends()
    sid1 = _seed_server("pol-widen-owner", bob, ShareScope.owner)
    sid2 = _seed_server("pol-widen-specific", bob, ShareScope.specific, [carol])

    with TestClient(app) as c:
        _login(c)
        # owner -> all is the canonical widening.
        r = c.patch(f"/admin/api/v1/servers/{sid1}", json={"share_scope": "all"})
        assert r.status_code == 403, r.text
        assert "widen" in r.json()["detail"]
        # owner -> specific with a new grantee widens too (bob had shared it with nobody).
        r = c.patch(f"/admin/api/v1/servers/{sid1}", json={"share_scope": "specific", "share_user_ids": [carol]})
        assert r.status_code == 403, r.text
        # specific -> all widens the audience beyond the named grantees.
        r = c.patch(f"/admin/api/v1/servers/{sid2}", json={"share_scope": "all"})
        assert r.status_code == 403, r.text
    assert _server_row("pol-widen-owner").share_scope == ShareScope.owner
    assert _server_row("pol-widen-specific").share_scope == ShareScope.specific
    assert _granted("pol-widen-specific") == {carol}  # untouched by the rejected PATCHes


def test_admin_rest_can_narrow_foreign_and_freely_widen_own():
    bob, carol, dave = _bob_and_friends()
    sid_all = _seed_server("pol-narrow-all", bob, ShareScope.all)
    sid_spec = _seed_server("pol-narrow-spec", bob, ShareScope.specific, [carol, dave])

    with TestClient(app) as c:
        _login(c)
        r = c.patch(f"/admin/api/v1/servers/{sid_all}", json={"share_scope": "owner"})
        assert r.status_code == 200, r.text
        # `specific` with no grants is owner-only in effect: narrowing from `all`, allowed.
        r = c.patch(f"/admin/api/v1/servers/{sid_all}", json={"share_scope": "specific"})
        assert r.status_code == 200, r.text
        # Drop one grantee, then all of them: a shrinking grant set is always fine.
        r = c.patch(f"/admin/api/v1/servers/{sid_spec}", json={"share_scope": "specific", "share_user_ids": [carol]})
        assert r.status_code == 200, r.text
        r = c.patch(f"/admin/api/v1/servers/{sid_spec}", json={"share_user_ids": []})
        assert r.status_code == 200, r.text
        # Admins are unconstrained on servers they own (the creator is always the owner).
        r = c.post("/admin/api/v1/servers", json={"name": "pol-own-admin", "connect_mode": "tunnel"})
        assert r.status_code == 201, r.text
        r = c.patch(f"/admin/api/v1/servers/{r.json()['id']}", json={"share_scope": "all", "share_user_ids": [bob]})
        assert r.status_code == 200, r.text
    assert _server_row("pol-narrow-all").share_scope == ShareScope.specific
    assert _granted("pol-narrow-spec") == set()
    assert _server_row("pol-own-admin").share_scope == ShareScope.all


def test_admin_cannot_activate_dormant_grants():
    # Grant rows under `owner` scope are inert today — flipping to `specific` would switch
    # them on, so that PATCH is a widening for a non-owner even with no new ids.
    bob, carol, _ = _bob_and_friends()
    sid = _seed_server("pol-dormant", bob, ShareScope.owner, [carol])

    with TestClient(app) as c:
        _login(c)
        r = c.patch(f"/admin/api/v1/servers/{sid}", json={"share_scope": "specific"})
        assert r.status_code == 403, r.text
        # An explicit empty grant list stays owner-only and clears the dormant rows: allowed.
        r = c.patch(f"/admin/api/v1/servers/{sid}", json={"share_scope": "specific", "share_user_ids": []})
        assert r.status_code == 200, r.text
    assert _server_row("pol-dormant").share_scope == ShareScope.specific
    assert _granted("pol-dormant") == set()


def test_owner_widens_own_server_via_settings_form():
    bob, _, _ = _bob_and_friends()
    sid = _seed_server("pol-owner-form", bob, ShareScope.owner)

    with TestClient(app) as c:
        _login(c, "polbob", "polbobpassword")  # the owner, not an admin
        c.get("/servers")  # csrf cookie for bob's session
        r = c.post(f"/servers/{sid}", data=_form_data("pol-owner-form", "all", c), follow_redirects=False)
        assert r.status_code == 303, r.text
    assert _server_row("pol-owner-form").share_scope == ShareScope.all


def test_admin_form_can_narrow_but_not_widen():
    bob, _, _ = _bob_and_friends()
    sid_all = _seed_server("pol-ssr-all", bob, ShareScope.all)
    sid_own = _seed_server("pol-ssr-owner", bob, ShareScope.owner)

    with TestClient(app) as c:
        _login(c)
        r = c.post(f"/servers/{sid_own}", data=_form_data("pol-ssr-owner", "all", c), follow_redirects=False)
        assert r.status_code == 303, r.text  # error redirect…
        assert _server_row("pol-ssr-owner").share_scope == ShareScope.owner  # …leaves sharing untouched
        r = c.post(f"/servers/{sid_all}", data=_form_data("pol-ssr-all", "owner", c), follow_redirects=False)
        assert r.status_code == 303, r.text
    assert _server_row("pol-ssr-all").share_scope == ShareScope.owner  # the narrowing was applied


def test_config_import_skips_widening_on_foreign_servers():
    bob, _, _ = _bob_and_friends()
    admin = _user_id(ADMIN_USER)
    _seed_server("pol-cfg-foreign", bob, ShareScope.owner)
    _seed_server("pol-cfg-owned", admin, ShareScope.owner)

    with TestClient(app) as c:
        _login(c)
        r = c.post("/admin/api/v1/config", json={"servers": [
            {"name": "pol-cfg-foreign", "share_scope": "all", "max_concurrent": 5},
            {"name": "pol-cfg-owned", "share_scope": "all"},
        ]})
        assert r.status_code == 200, r.text
    foreign = _server_row("pol-cfg-foreign")
    assert foreign.share_scope == ShareScope.owner  # the widening share_scope was skipped…
    assert foreign.max_concurrent == 5  # …while the entry's other fields applied
    assert _server_row("pol-cfg-owned").share_scope == ShareScope.all  # own servers unconstrained


def test_servers_page_notes_the_admin_sharing_rule():
    bob, _, _ = _bob_and_friends()
    _seed_server("pol-note", bob, ShareScope.owner)
    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers").text
    assert "never widen it" in html  # the sharing card's #141 hint on a foreign server
