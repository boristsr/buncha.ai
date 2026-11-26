"""Server sharing via the web UI (§10.3): share_scope == specific grants named users.

The settings form's "Share scope" dropdown offers `specific`, and the picker now lets an
owner/admin choose which users may route through the server. Grants back the ServerUser
rows; switching scope away from `specific` clears them; the owner is never a grantee.
The last two tests pin #168 gap 3: REST grant lists — servers and virtual profiles alike —
must name existing, active accounts; unknown, disabled, or tombstoned ids get a 422 before
any write, and a rejected edit leaves previous grants untouched.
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
from llm_router.models import KeyPriority, ProfileUser, Server, ServerModel, ServerUser, User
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
        c.post("/users", data={"username": "bobby", "password": "bobpassword",
                               "csrf_token": _csrf(c)})

    sid = _id_by_name(Server, "share-srv")
    bob = _user_id_by_name("bobby")

    # Grant bobby via the settings form.
    with TestClient(app) as c:
        _login(c)
        r = _update(c, sid, share_scope="specific", share_user_ids=[bob])
        assert r.status_code == 303

    assert _granted_user_ids(sid) == {bob}

    # The picker renders bobby checked on the servers page.
    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers").text
    assert re.search(rf'value="{bob}"[^>]*\bchecked\b', html), "bobby should be checked in the picker"
    assert "bobby" in html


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
        _update(c, sid, share_scope="specific", share_user_ids=[carol, owner], name="share-owner")

    assert _granted_user_ids(sid) == {carol}


def test_switching_scope_away_from_specific_clears_grants():
    with TestClient(app) as c:
        _login(c)
        c.post("/servers", data={"name": "share-clear", "engine_url": DEAD_ENGINE,
                                 "connect_mode": "tunnel", "csrf_token": _csrf(c)})
        c.post("/users", data={"username": "davey", "password": "davepasswd",
                               "csrf_token": _csrf(c)})

    sid = _id_by_name(Server, "share-clear")
    dave = _user_id_by_name("davey")

    with TestClient(app) as c:
        _login(c)
        _update(c, sid, share_scope="specific", share_user_ids=[dave], name="share-clear")
    assert _granted_user_ids(sid) == {dave}

    # Move to "all" — the specific grants must be cleared so they never linger.
    with TestClient(app) as c:
        _login(c)
        _update(c, sid, share_scope="all", name="share-clear")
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
    """The model browser shows namespaced ids per user: `server/model` concrete, `username/profile` virtual (§6.5)."""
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

    # Grant only the viewer to the server, so the outsider is excluded from the concrete model.
    with TestClient(app) as c:
        _login(c)
        _update(c, sid, share_scope="specific", share_user_ids=[viewer], name="browse-srv")

    # Admin (server + profile owner) sees the namespaced concrete id and their own profile.
    with TestClient(app) as c:
        _login(c)
        html = c.get("/models").text
    assert 'data-copy="browse-srv/browse-model"' in html
    assert "admin/fast-chat" in html

    # The granted viewer sees the concrete model, but not the admin's private (owner-scope) profile.
    with TestClient(app) as c:
        _login_as(c, "viewer", "viewerpasswd")
        html = c.get("/models").text
    assert "browse-srv/browse-model" in html
    assert "admin/fast-chat" not in html

    # The outsider (not granted) sees neither.
    with TestClient(app) as c:
        _login_as(c, "outsider", "outsiderpasswd")
        html = c.get("/models").text
    assert "browse-model" not in html


def test_dashboard_lists_shared_servers_for_granted_user():
    """The dashboard lists every server a user can access, not only the ones they own."""
    with TestClient(app) as c:
        _login(c)
        c.post("/servers", data={"name": "dash-shared", "engine_url": DEAD_ENGINE,
                                 "connect_mode": "direct", "csrf_token": _csrf(c)})
        c.post("/users", data={"username": "dashviewer", "password": "dashviewerpw",
                               "csrf_token": _csrf(c)})
        c.post("/users", data={"username": "dashoutsider", "password": "dashoutsiderpw",
                               "csrf_token": _csrf(c)})

    sid = _id_by_name(Server, "dash-shared")
    viewer = _user_id_by_name("dashviewer")

    with TestClient(app) as c:
        _login(c)
        _update(c, sid, share_scope="specific", share_user_ids=[viewer], name="dash-shared")

    # The granted viewer sees the shared server on their dashboard, tagged `shared · <owner>`:
    # #489 reversed #206's clause that the owner's name is theirs to know, so a grantee can tell
    # whose machine they are spending capacity on.
    with TestClient(app) as c:
        _login_as(c, "dashviewer", "dashviewerpw")
        html = c.get("/").text
    assert "dash-shared" in html
    assert "shared · admin" in html
    assert "who shares it with you" in html
    assert "not shown to you" in html  # its capacity and live load are withheld from the grantee

    # The outsider (not granted) does not see it at all.
    with TestClient(app) as c:
        _login_as(c, "dashoutsider", "dashoutsiderpw")
        html = c.get("/").text
    assert "dash-shared" not in html

    # The owner/admin sees their own server (no shared tag on it).
    with TestClient(app) as c:
        _login(c)
        html = c.get("/").text
    assert "dash-shared" in html


def test_servers_page_hides_management_for_shared_servers():
    """Shared servers appear on the servers page, but only their owner sees the controls."""
    with TestClient(app) as c:
        _login(c)
        c.post("/servers", data={"name": "gate-srv", "engine_url": DEAD_ENGINE,
                                 "connect_mode": "tunnel", "csrf_token": _csrf(c)})
        c.post("/users", data={"username": "gateviewer", "password": "gateviewerpw",
                               "csrf_token": _csrf(c)})

    sid = _id_by_name(Server, "gate-srv")
    viewer = _user_id_by_name("gateviewer")

    with TestClient(app) as c:
        _login(c)
        _update(c, sid, share_scope="specific", share_user_ids=[viewer], name="gate-srv")

    # The granted viewer sees the server, labelled `shared · <owner>`, with no controls and no
    # engine URL (#489 names the owner; #206's operating picture stays withheld).
    with TestClient(app) as c:
        _login_as(c, "gateviewer", "gateviewerpw")
        html = c.get("/servers").text
    assert "gate-srv" in html
    assert "shared · admin" in html
    assert "how busy it is stays its owner" in html     # the chip says what a grantee may not read
    assert f'action="/servers/{sid}"' not in html       # no settings form
    assert f"/servers/{sid}/delete" not in html          # no delete
    assert f"/servers/{sid}/regenerate" not in html      # no token regeneration
    assert DEAD_ENGINE not in html                       # internal engine URL not leaked

    # The owner sees the full management controls.
    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers").text
    assert f'action="/servers/{sid}"' in html
    assert f"/servers/{sid}/delete" in html
    assert f"/servers/{sid}/regenerate" in html
    assert DEAD_ENGINE in html


def test_rest_share_grants_reject_invalid_targets():
    """#168 gap 3: REST share grants are validated against live accounts before any write.

    An unknown id gets a clean 422 (previously it crashed the grant commit on the FK
    constraint), and a disabled or tombstoned account gets a 422 instead of landing as a
    ghost grant — a ServerUser row that resolves to nobody and can only ever be narrowed.
    Rejected edits run before the grant-replacement block, so existing grants survive.
    """
    with TestClient(app) as c:
        _login(c)
        c.post("/servers", data={"name": "target-srv", "engine_url": DEAD_ENGINE,
                                 "connect_mode": "tunnel", "csrf_token": _csrf(c)})
        for uname in ("gap3-active", "gap3-off", "gap3-gone"):
            c.post("/users", data={"username": uname, "password": "gap3password",
                                   "csrf_token": _csrf(c)})
    sid = _id_by_name(Server, "target-srv")
    active = _user_id_by_name("gap3-active")
    off = _user_id_by_name("gap3-off")
    gone = _user_id_by_name("gap3-gone")

    with TestClient(app) as c:
        _login(c)
        # Disable one target account, tombstone the other.
        assert c.patch(f"/admin/api/v1/users/{off}", json={"is_active": False}).status_code == 200
        assert c.delete(f"/admin/api/v1/users/{gone}").status_code == 204

        # A valid grant lands under `specific`.
        r = c.patch(f"/admin/api/v1/servers/{sid}",
                    json={"share_scope": "specific", "share_user_ids": [active]})
        assert r.status_code == 200
        assert _granted_user_ids(sid) == {active}

        # Unknown id: 422, not an FK crash at commit.
        r = c.patch(f"/admin/api/v1/servers/{sid}", json={"share_user_ids": [active, 999999]})
        assert r.status_code == 422
        # Disabled account: ghost grant refused.
        r = c.patch(f"/admin/api/v1/servers/{sid}", json={"share_user_ids": [off]})
        assert r.status_code == 422
        # Tombstoned account: ghost grant refused.
        r = c.patch(f"/admin/api/v1/servers/{sid}", json={"share_user_ids": [gone]})
        assert r.status_code == 422

        # All-or-nothing: every rejection left the earlier grants untouched.
        assert _granted_user_ids(sid) == {active}


def test_rest_profile_grants_reject_invalid_targets():
    """#168 gap 3, virtual-profile side: profile share lists are validated like server
    grants. A create naming a dead account is 422 before anything is written; a PATCH
    naming unknown, disabled, or tombstoned ids is 422 and leaves the existing grants —
    and the profile's other fields — untouched.
    """
    with TestClient(app) as c:
        _login(c)
        for uname in ("g3p-active", "g3p-off", "g3p-gone"):
            c.post("/users", data={"username": uname, "password": "g3ppassword",
                                   "csrf_token": _csrf(c)})
    active = _user_id_by_name("g3p-active")
    off = _user_id_by_name("g3p-off")
    gone = _user_id_by_name("g3p-gone")

    def _granted_profile_user_ids(pid: int) -> set[int]:
        async def _go() -> set[int]:
            factory = get_session_factory()
            async with factory() as session:
                rows = (await session.exec(select(ProfileUser).where(ProfileUser.profile_id == pid))).all()
                return {r.user_id for r in rows}

        return asyncio.run(_go())

    with TestClient(app) as c:
        _login(c)
        assert c.patch(f"/admin/api/v1/users/{off}", json={"is_active": False}).status_code == 200
        assert c.delete(f"/admin/api/v1/users/{gone}").status_code == 204

        # Create with a tombstoned grantee: 422, and no profile row behind it.
        r = c.post("/admin/api/v1/virtual", json={"name": "pool-a", "strategy": "any",
                                                  "entries": ["m1"], "share_scope": "specific",
                                                  "share_user_ids": [gone]})
        assert r.status_code == 422

        # Create with a valid grant lands.
        r = c.post("/admin/api/v1/virtual", json={"name": "pool-a", "strategy": "any",
                                                  "entries": ["m1"], "share_scope": "specific",
                                                  "share_user_ids": [active]})
        assert r.status_code == 201
        pid = r.json()["id"]
        assert _granted_profile_user_ids(pid) == {active}

        # Unknown id and disabled id are both refused; grants untouched.
        assert c.patch(f"/admin/api/v1/virtual/{pid}",
                       json={"share_user_ids": [active, 999999]}).status_code == 422
        assert c.patch(f"/admin/api/v1/virtual/{pid}",
                       json={"share_user_ids": [off]}).status_code == 422
        assert _granted_profile_user_ids(pid) == {active}
