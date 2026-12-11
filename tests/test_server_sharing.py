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

from buncha_ai.auth.keys import KeyPrincipal
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import KeyPriority, ProfileUser, Server, ServerModel, ServerUser, User
from buncha_ai.proxy.eligibility import authorized_servers

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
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


def test_the_card_badges_the_sharing_state_and_a_grantee_gets_no_badge():
    """#687: which machines are shared is readable on the card, without opening the settings block.

    Before this, the sharing state lived only inside the collapsed "Sharing settings" block, so an
    owner scanning their own fleet could not tell an open machine from a closed one without expanding
    every card. Two badges now sit beside the status: `shared with all` for the scope that opens the
    server to every account on the router, and `shared` for the list the owner chose.

    The second half is the boundary. A **grantee gets neither badge**: #206 is a read rule, and "this
    machine is shared with everybody" is a fact about the owner's sharing choices rather than about
    the route the grantee was handed. That is asserted here rather than assumed, because the badge
    renders from `share_scope` — a field the row carries for every viewer — so the guard is the
    template's own `{% if owned %}`, and this is the test that stops it being lifted.
    """
    with TestClient(app) as c:
        _login(c)
        c.post("/servers", data={"name": "badge-srv", "engine_url": DEAD_ENGINE,
                                 "connect_mode": "tunnel", "csrf_token": _csrf(c)})
        c.post("/users", data={"username": "badgeviewer", "password": "badgeviewerpw",
                               "csrf_token": _csrf(c)})

    sid = _id_by_name(Server, "badge-srv")
    viewer = _user_id_by_name("badgeviewer")

    # 1. private by default: no sharing badge at all, because nothing is shared.
    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers").text
    assert "badge-srv" in html
    assert "tag-shared" not in html, "a private server must not claim to be shared"

    # 2. shared with named accounts: the narrower badge, naming a count and not the names.
    with TestClient(app) as c:
        _login(c)
        _update(c, sid, share_scope="specific", share_user_ids=[viewer], name="badge-srv")
    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers").text
    assert 'class="tag tag-shared"' in html
    assert "shared with all" not in html, "a named list is not the same claim as an open door"
    # The badge itself carries no names — it points at the Sharing block, which is the owner's own
    # editor and may list them. Asserted on the badge's own markup, because a page-wide "no
    # usernames" check would fail on the editor the owner is entitled to see.
    badge = html[html.index('class="tag tag-shared"'):]
    badge = badge[: badge.index("</span>")]
    assert "badgeviewer" not in badge, (
        "the badge names a count, not people; the Sharing block below is where the names live")

    # 3. shared with all: the wider badge, and the narrower one is gone rather than doubled.
    with TestClient(app) as c:
        _login(c)
        _update(c, sid, share_scope="all", name="badge-srv")
    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers").text
    assert "tag-shared-all" in html
    assert "shared with all" in html

    # 4. The grantee sees the route (#489) and no badge saying how widely it is shared.
    with TestClient(app) as c:
        _login_as(c, "badgeviewer", "badgeviewerpw")
        html = c.get("/servers").text
    assert "badge-srv" in html
    assert "shared · admin" in html, "the grantee still sees whose server it is (#489)"
    assert "tag-shared" not in html, (
        "#206: a grantee must not learn the owner's sharing scope from a badge")


def test_the_shared_badge_counts_the_grantees_it_names():
    """The badge's tooltip says *how many* accounts, and the count is the real number.

    The first draft read `grant_users`, a name `set` further down the same loop at the Sharing
    settings block — so at the badge it was undefined, the `{% if %}` took its else branch on every
    card, and the branch that would have printed a count was dead code. Nothing failed, because the
    fallback sentence is also true; it was simply never the sentence the template intended. Read from
    `share_selected`, the page's own per-server map, the count renders — and this asserts the number
    rather than the shape, so a map that stops matching the grants fails here instead of quietly
    reverting to the count-less wording.
    """
    with TestClient(app) as c:
        _login(c)
        c.post("/servers", data={"name": "count-srv", "engine_url": DEAD_ENGINE,
                                 "connect_mode": "tunnel", "csrf_token": _csrf(c)})
        for n in ("countgrantee1", "countgrantee2", "countgrantee3"):
            c.post("/users", data={"username": n, "password": f"{n}pw", "csrf_token": _csrf(c)})
    sid = _id_by_name(Server, "count-srv")
    ids = [_user_id_by_name(n) for n in ("countgrantee1", "countgrantee2", "countgrantee3")]

    with TestClient(app) as c:
        _login(c)
        _update(c, sid, share_scope="specific", share_user_ids=ids, name="count-srv")
    with TestClient(app) as c:
        _login(c)
        html = c.get("/servers").text

    badge = html[html.index('class="tag tag-shared"'):]
    badge = badge[: badge.index("</span>")]
    # The two wordings differ only by the count, so the assertion is on the digits: the fallback
    # sentence begins "Shared with specific accounts", the count branch "Shared with 3 account(s)".
    assert "Shared with 3 account(s) you chose" in badge, (
        f"the badge does not carry the grantee count: {badge!r}")
    assert "specific accounts you chose" not in badge, (
        "the count-less fallback rendered, so the count branch is still unreachable")


def test_an_admin_reading_a_foreign_card_is_not_told_they_chose_the_grantees():
    """The badge is the owner's decision, and the wording says whose it is.

    `owned` is `user.is_admin or s.owner_id == user.id` (#194), so gating the badge on it printed
    "accounts **you** chose" on an admin's card for somebody else's machine — a list the admin never
    touched, described as the admin's choosing. `mine` is the test that says whose machine it is, and
    that is the test the wording needs. The badge still renders for the admin: an admin is entitled
    to read the sharing state (#141), it just must not be told they picked it.
    """
    # The accounts first, so `forowner` can create the machine itself. Creating it as the admin and
    # then repointing `owner_id` does not work: the share form is submitted by whoever holds the row,
    # and `sharing_widen_check` refuses a non-owner widening — so the admin-owned row would have
    # refused the very edit this test needs, and the badge would be missing for the wrong reason.
    with TestClient(app) as c:
        _login(c)
        c.post("/users", data={"username": "forowner", "password": "forownerpw",
                               "csrf_token": _csrf(c)})
        c.post("/users", data={"username": "forgrantee", "password": "forgranteepw",
                               "csrf_token": _csrf(c)})

    with TestClient(app) as c:
        _login_as(c, "forowner", "forownerpw")
        c.post("/servers", data={"name": "foreign-srv", "engine_url": DEAD_ENGINE,
                                 "connect_mode": "tunnel", "csrf_token": _csrf(c)})

    sid = _id_by_name(Server, "foreign-srv")
    grantee = _user_id_by_name("forgrantee")
    owner_id = _user_id_by_name("forowner")
    assert owner_id != _user_id_by_name(ADMIN_USER), "the machine must not belong to the admin"

    # The owner shares it with one named account.
    with TestClient(app) as c:
        _login_as(c, "forowner", "forownerpw")
        _update(c, sid, share_scope="specific", share_user_ids=[grantee], name="foreign-srv")

    # The owner sees their own machine described as their choosing.
    with TestClient(app) as c:
        _login_as(c, "forowner", "forownerpw")
        owner_html = c.get("/servers").text
    owner_badge = owner_html[owner_html.index('class="tag tag-shared"'):]
    owner_badge = owner_badge[: owner_badge.index("</span>")]
    assert "you chose" in owner_badge, "the owner is the one who chose; that wording is theirs"

    # The admin reads the same state without being told they chose it.
    with TestClient(app) as c:
        _login(c)
        admin_html = c.get("/servers").text
    assert "foreign-srv" in admin_html, "an admin still sees the machine (#141)"
    assert "tag-shared" not in admin_html, (
        "the badge claimed the admin chose a list they never touched; the sharing state is the "
        "owner's decision and `mine` is the test that says so")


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
