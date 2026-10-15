"""Server sharing via the web UI (§10.3): share_scope == specific grants named users.

The settings form's "Share scope" dropdown offers `specific`, and the picker now lets an
owner/admin choose which users may route through the server. Grants back the ServerUser
rows; switching scope away from `specific` clears them; the owner is never a grantee.
"""
from __future__ import annotations

import asyncio
import os
import re

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router.auth.keys import KeyPrincipal
from llm_router.db import get_session_factory
from llm_router.main import app
from llm_router.models import KeyPriority, Server, ServerModel, ServerUser, User
from llm_router.proxy.eligibility import authorized_servers

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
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


def _id_by_name(model, name: str) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            row = (await session.exec(select(model).where(model.name == name))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _user_id_by_name(username: str) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            row = (await session.exec(select(User).where(User.username == username))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _granted_user_ids(server_id: int) -> set[int]:
    async def _go() -> set[int]:
        factory = get_session_factory()
        async with factory() as session:
            rows = (
                await session.exec(select(ServerUser).where(ServerUser.server_id == server_id))
            ).all()
            return {r.user_id for r in rows}

    return asyncio.run(_go())


def _update(client: TestClient, sid: int, *, share_scope: str, share_user_ids=None, name="share-srv"):
    data = {
        "name": name, "engine_url": DEAD_ENGINE, "max_concurrent": "8",
        "node_type": "auto", "share_scope": share_scope, "csrf_token": _csrf(client),
    }
    if share_user_ids is not None:
        data["share_user_ids"] = share_user_ids  # repeated form key → list[int]
    return client.post(f"/servers/{sid}", data=data, follow_redirects=False)


def test_specific_share_grants_named_users():
    with TestClient(app) as c:
        _login(c)
        # Register a server and create a second user to share it with.
        c.post("/servers", data={"name": "share-srv", "engine_url": DEAD_ENGINE,
                                 "connect_mode": "tunnel", "csrf_token": _csrf(c)})
        c.post("/users", data={"username": "bob", "password": "bobpassword",
                               "csrf_token": _csrf(c)})

    sid = _id_by_name(Server, "share-srv")
    bob = _user_id_by_name("bob")
    owner = _user_id_by_name(ADMIN_USER)

    # Grant bob via the settings form.
    with TestClient(app) as c:
        _login(c)
        r = _update(c, sid, share_scope="specific", share_user_ids=[bob])
        assert r.status_code == 303

    assert _granted_user_ids(sid) == {bob}

    # The picker renders bob checked on the servers page.
    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers").text
    assert re.search(rf'value="{bob}"\s+checked', html), "bob should be checked in the picker"
    assert "bob" in html


def test_owner_is_never_a_grantee():
    with TestClient(app) as c:
        _login(c)
        c.post("/servers", data={"name": "share-owner", "engine_url": DEAD_ENGINE,
                                 "connect_mode": "tunnel", "csrf_token": _csrf(c)})
        c.post("/users", data={"username": "carol", "password": "carolpasswd",
                               "csrf_token": _csrf(c)})

    sid = _id_by_name(Server, "share-owner")
    carol = _user_id_by_name("carol")
    owner = _user_id_by_name(ADMIN_USER)

    # Try to grant both the owner and carol; the owner must be filtered out.
    with TestClient(app) as c:
        _login(c)
        _update(c, sid, share_scope="specific", share_user_ids=[carol, owner])

    assert _granted_user_ids(sid) == {carol}


def test_switching_scope_away_from_specific_clears_grants():
    with TestClient(app) as c:
        _login(c)
        c.post("/servers", data={"name": "share-clear", "engine_url": DEAD_ENGINE,
                                 "connect_mode": "tunnel", "csrf_token": _csrf(c)})
        c.post("/users", data={"username": "dave", "password": "davepasswd",
                               "csrf_token": _csrf(c)})

    sid = _id_by_name(Server, "share-clear")
    dave = _user_id_by_name("dave")

    with TestClient(app) as c:
        _login(c)
        _update(c, sid, share_scope="specific", share_user_ids=[dave])
    assert _granted_user_ids(sid) == {dave}

    # Move to "all" — the specific grants must be cleared so they never linger.
    with TestClient(app) as c:
        _login(c)
        _update(c, sid, share_scope="all")
    assert _granted_user_ids(sid) == set()


def test_private_key_only_uses_own_servers():
    """privacy_mode is a routing restriction, not a logging toggle (§6.5).

    A private key may only route to servers it owns; it never uses servers shared to it
    by others. Request logs never contain message contents for any key regardless.
    """
    with TestClient(app) as c:
        _login(c)
        # A direct server owned by the admin, made shareable to everyone.
        c.post("/servers", data={"name": "priv-srv", "engine_url": DEAD_ENGINE,
                                 "connect_mode": "direct", "csrf_token": _csrf(c)})
        c.post("/users", data={"username": "friend", "password": "friendpasswd",
                               "csrf_token": _csrf(c)})

    sid = _id_by_name(Server, "priv-srv")
    friend = _user_id_by_name("friend")
    owner = _user_id_by_name(ADMIN_USER)

    with TestClient(app) as c:
        _login(c)
        _update(c, sid, share_scope="all", name="priv-srv")

    def eligible(user_id: int, privacy: bool) -> list[int]:
        principal = KeyPrincipal(key_id=1, user_id=user_id, priority=KeyPriority.medium,
                                 privacy_mode=privacy, is_admin=False)

        async def _go() -> list[int]:
            factory = get_session_factory()
            async with factory() as session:
                return [s.id for s in await authorized_servers(session, principal)]

        return asyncio.run(_go())

    # A normal key may route through the shared server.
    assert sid in eligible(friend, privacy=False)
    # A private key never leaves the servers it owns — the shared server is excluded.
    assert sid not in eligible(friend, privacy=True)
    # A private key still uses its own server.
    assert sid in eligible(owner, privacy=True)


def _seed_model(server_id: int, model_id: str) -> None:
    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            session.add(ServerModel(server_id=server_id, model_id=model_id))
            await session.commit()

    asyncio.run(_go())


def _login_as(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def test_model_browser_lists_advertised_models():
    """The model browser shows the concrete models /v1/models advertises, per user (§6.5)."""
    with TestClient(app) as c:
        _login(c)
        c.post("/servers", data={"name": "browse-srv", "engine_url": DEAD_ENGINE,
                                 "connect_mode": "direct", "csrf_token": _csrf(c)})
        c.post("/users", data={"username": "viewer", "password": "viewerpasswd",
                               "csrf_token": _csrf(c)})
        c.post("/users", data={"username": "outsider", "password": "outsiderpasswd",
                               "csrf_token": _csrf(c)})
        c.post("/virtual", data={"name": "fast-chat", "strategy": "any",
                                 "entries": "browse-model", "csrf_token": _csrf(c)})

    sid = _id_by_name(Server, "browse-srv")
    viewer = _user_id_by_name("viewer")
    _seed_model(sid, "browse-model")

    # Grant only the viewer, so the outsider is excluded from the concrete model.
    with TestClient(app) as c:
        _login(c)
        _update(c, sid, share_scope="specific", share_user_ids=[viewer], name="browse-srv")

    # Admin sees the concrete model (with a copy affordance) and the virtual profile.
    with TestClient(app) as c:
        _login(c)
        html = c.get("/models").text
    assert 'data-copy="browse-model"' in html
    assert "fast-chat" in html

    # The granted viewer sees the concrete model; virtual profiles are advertised to all.
    with TestClient(app) as c:
        _login_as(c, "viewer", "viewerpasswd")
        html = c.get("/models").text
    assert "browse-model" in html
    assert "fast-chat" in html

    # The outsider (not granted) does not see the concrete model.
    with TestClient(app) as c:
        _login_as(c, "outsider", "outsiderpasswd")
        html = c.get("/models").text
    assert "browse-model" not in html
