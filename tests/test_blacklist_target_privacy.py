"""#962: a blacklist entry must not name a server its viewer cannot see.

`GET /admin/api/v1/blacklist` returns the caller's own rows, and every row used to carry
`server_name` resolved without asking who was reading it. `POST /admin/api/v1/blacklist` takes a
`server_id`, so an ordinary account could walk 1, 2, 3… and read back each machine's name from its
own list — a name #206 withholds from it everywhere else, because a server name is the prefix of
every public model id on that machine and the Servers page shows a non-admin only their own rows.
The Profile page rendered the same resolution, so the leak also appeared as a table cell.

The fix is one predicate, `analytics.server_is_visible()`, which is the single-row form of the
`_visible_servers` rule the Analytics and Servers reads already use: own it, it is shared with
everybody, or a specific grant names this account. Both readers of a blacklist row go through it, so
a page and an API endpoint cannot disagree about the same question — which is the shape #206 was
written to prevent.

The withheld name is `None` on the REST surface and `server #<id>` on the page: the entry still has to
be readable and removable by something, and `null` is this router's convention for "not yours to
know" rather than a value or a zero (#206).

Two things are deliberately **not** changed here. An account's username is still returned, because
#645 publishes usernames to every signed-in account on the Leaderboard, so naming the fleet the caller
excluded tells them nothing they cannot already read. And the `201`/`404` distinction on the POST is
kept, because #691's ruling says the target must exist and says an exclusion is "independent of who
owns them" — restricting targets to visible servers, or collapsing the answers so an id cannot be
tested, is a reversal of that ruling rather than a fix. It is logged as its own decision ticket.
"""
from __future__ import annotations

import asyncio
import html
import os
import uuid
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import or_
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import Server, ServerUser, ShareScope, User
from buncha_ai.monitor import analytics
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
PASSWORD = "passw0rd123"
DEAD_ENGINE = "http://127.0.0.1:59999"


# --------------------------------------------------------------------------- harness
def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": username, "password": password,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303, f"sign-in failed for {username}: {r.status_code}"


def _login_admin(client: TestClient) -> None:
    _login(client, ADMIN_USER, ADMIN_PASS)


def _make_account(username: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            row = User(username=username, password_hash=hash_password(PASSWORD),
                       is_admin=False, is_active=True)
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row.id

    return asyncio.run(_go())


def _make_server(name: str, owner_id: int) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            row = Server(name=name, connect_mode="direct", engine_url=DEAD_ENGINE,
                         owner_id=owner_id, share_scope=ShareScope.owner)
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row.id

    return asyncio.run(_go())


def _share(server_id: int, *, scope: ShareScope, grantee_id: int | None = None) -> None:
    async def _go() -> None:
        async with get_session_factory()() as session:
            row = await session.get(Server, server_id)
            assert row is not None
            row.share_scope = scope
            session.add(row)
            if grantee_id is not None:
                session.add(ServerUser(server_id=server_id, user_id=grantee_id))
            await session.commit()

    asyncio.run(_go())


def _seed_entry(user_id: int, *, server_id: int | None = None,
                owner_id: int | None = None) -> None:
    """Insert a pre-#1017 entry directly, to prove the read side still withholds invisible names."""
    async def _go() -> None:
        from buncha_ai.models import UserBlacklist

        async with get_session_factory()() as session:
            session.add(UserBlacklist(user_id=user_id, server_id=server_id, owner_id=owner_id))
            await session.commit()

    asyncio.run(_go())


def _tombstone(server_id: int) -> None:
    with TestClient(app) as admin:
        _login_admin(admin)
        assert admin.delete(f"/admin/api/v1/servers/{server_id}").status_code == 204


def _add(user_client: TestClient, *, server_id: int | None = None, owner_id: int | None = None) -> dict:
    body: dict = {}
    if server_id is not None:
        body["server_id"] = server_id
    if owner_id is not None:
        body["owner_id"] = owner_id
    r = user_client.post("/admin/api/v1/blacklist", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def _entries(user_client: TestClient) -> list[dict]:
    r = user_client.get("/admin/api/v1/blacklist")
    assert r.status_code == 200, r.text
    return r.json()


def _clean(user_ids: list[int], server_ids: list[int]) -> None:
    """Drop the entries and grants this fixture made.

    The servers and accounts themselves stay: a tombstone is the router's own way to retire a row,
    and deleting one outright means clearing every table that points at it (models, metrics, scores,
    request rows) for a fixture whose rows die with the module anyway — `tests/conftest.py` builds a
    fresh database per module, so nothing here can leak into the next test.
    """

    async def _go() -> None:
        from buncha_ai.models import ServerUser, UserBlacklist

        async with get_session_factory()() as session:
            for sid in server_ids:
                for row in (await session.exec(
                    select(ServerUser).where(ServerUser.server_id == sid))).all():
                    await session.delete(row)
                for row in (await session.exec(
                    select(UserBlacklist).where(UserBlacklist.server_id == sid))).all():
                    await session.delete(row)
            for uid in user_ids:
                # Both columns point at a user: the account that owns the entry, and the account an
                # owner-exclusion names. Dropping only the first leaves the second holding the FK.
                both = select(UserBlacklist).where(or_(
                    UserBlacklist.user_id == uid, UserBlacklist.owner_id == uid))
                for row in (await session.exec(both)).all():
                    await session.delete(row)
            await session.commit()

    asyncio.run(_go())


def _fixture(tag: str) -> dict:
    """One owner with three servers (private, public, granted) and two non-owners."""
    owner = _make_account(f"bl-owner-{tag}")
    grantee = _make_account(f"bl-grantee-{tag}")
    stranger = _make_account(f"bl-stranger-{tag}")
    private = _make_server(f"bl-priv-{tag}", owner)
    public = _make_server(f"bl-pub-{tag}", owner)
    granted = _make_server(f"bl-grant-{tag}", owner)
    _share(public, scope=ShareScope.all)
    _share(granted, scope=ShareScope.specific, grantee_id=grantee)
    return {"owner": owner, "grantee": grantee, "stranger": stranger,
            "private": private, "public": public, "granted": granted,
            "names": {private: f"bl-priv-{tag}", public: f"bl-pub-{tag}", granted: f"bl-grant-{tag}"},
            "usernames": {owner: f"bl-owner-{tag}"}}


# --------------------------------------------------------------------------- the leak
def test_a_stranger_cannot_blacklist_a_private_server_by_id_or_read_its_name():
    """#962 + #1017: creating for an invisible target is refused 404, and legacy rows withhold the name."""
    tag = uuid.uuid4().hex[:8]
    fx = _fixture(tag)
    try:
        with TestClient(app) as c:
            _login(c, f"bl-stranger-{tag}", PASSWORD)
            refused = c.post("/admin/api/v1/blacklist", json={"server_id": fx["private"]})
            assert refused.status_code == 404, refused.text
            assert _entries(c) == [], "an invisible target must not store an entry"
            _seed_entry(fx["stranger"], server_id=fx["private"])
            listed = _entries(c)
            row = next(r for r in listed if r["server_id"] == fx["private"])
            assert row["server_name"] is None, "GET /blacklist is the read half of the same leak"
    finally:
        _clean([fx["owner"], fx["grantee"], fx["stranger"]],
               [fx["private"], fx["public"], fx["granted"]])


def test_the_profile_page_does_not_render_a_name_the_viewer_cannot_see():
    """The page's table is the second reader, and it shows a name rather than an id."""
    tag = uuid.uuid4().hex[:8]
    fx = _fixture(tag)
    try:
        with TestClient(app) as c:
            _login(c, f"bl-stranger-{tag}", PASSWORD)
            _seed_entry(fx["stranger"], server_id=fx["private"])
            page = c.get("/profile").text
        assert f"bl-priv-{tag}" not in page, (
            "the Profile page rendered the private server's name, which is the prefix of every "
            "public model id on that machine"
        )
        assert f"server #{fx['private']}" in page, "the entry still has to be readable and removable"
    finally:
        _clean([fx["owner"], fx["grantee"], fx["stranger"]],
               [fx["private"], fx["public"], fx["granted"]])


# --------------------------------------------------------------------------- what stays visible
def test_a_grantee_and_a_publicly_shared_server_keep_their_names():
    """The predicate is the fleet rule, not a blanket withhold: sharing is what buys the name."""
    tag = uuid.uuid4().hex[:8]
    fx = _fixture(tag)
    try:
        with TestClient(app) as grantee:
            _login(grantee, f"bl-grantee-{tag}", PASSWORD)
            _add(grantee, server_id=fx["granted"])
            _add(grantee, server_id=fx["public"])
            listed = {r["server_id"]: r for r in _entries(grantee)}
        assert listed[fx["granted"]]["server_name"] == fx["names"][fx["granted"]]
        assert listed[fx["public"]]["server_name"] == fx["names"][fx["public"]]
        assert fx["names"][fx["private"]] not in str(listed.values())
    finally:
        _clean([fx["owner"], fx["grantee"], fx["stranger"]],
               [fx["private"], fx["public"], fx["granted"]])


def test_the_owner_and_an_admin_still_see_their_own_names():
    tag = uuid.uuid4().hex[:8]
    fx = _fixture(tag)
    try:
        with TestClient(app) as owner:
            _login(owner, f"bl-owner-{tag}", PASSWORD)
            _add(owner, server_id=fx["private"])
            assert _entries(owner)[0]["server_name"] == fx["names"][fx["private"]]
        with TestClient(app) as admin:
            _login_admin(admin)
            _add(admin, server_id=fx["private"])
            assert any(r["server_id"] == fx["private"] and
                       r["server_name"] == fx["names"][fx["private"]] for r in _entries(admin))
    finally:
        _clean([fx["owner"], fx["grantee"], fx["stranger"]],
               [fx["private"], fx["public"], fx["granted"]])


def test_a_tombstoned_server_keeps_its_name_for_its_owner_and_loses_it_for_a_stranger():
    """Tombstones are judged by the same predicate: relationship, not deletion.

    #677 keeps a deleted server's name on the row for analytics attribution, so the owner's entry
    still reads as the machine they excluded. A stranger's entry for the same row reads as an id:
    deletion removed the grants, so nothing entitles them to the prefix.
    """
    tag = uuid.uuid4().hex[:8]
    fx = _fixture(tag)
    try:
        with TestClient(app) as owner:
            _login(owner, f"bl-owner-{tag}", PASSWORD)
            _add(owner, server_id=fx["private"])
        _seed_entry(fx["stranger"], server_id=fx["private"])
        _tombstone(fx["private"])
        with TestClient(app) as owner:
            _login(owner, f"bl-owner-{tag}", PASSWORD)
            assert _entries(owner)[0]["server_name"] == fx["names"][fx["private"]]
        with TestClient(app) as stranger:
            _login(stranger, f"bl-stranger-{tag}", PASSWORD)
            assert _entries(stranger)[0]["server_name"] is None
    finally:
        _clean([fx["owner"], fx["grantee"], fx["stranger"]],
               [fx["private"], fx["public"], fx["granted"]])


def test_an_owner_entry_still_names_the_account_it_excludes():
    """A username is not withheld, because #645 publishes them to every signed-in account."""
    tag = uuid.uuid4().hex[:8]
    fx = _fixture(tag)
    try:
        with TestClient(app) as stranger:
            _login(stranger, f"bl-stranger-{tag}", PASSWORD)
            created = _add(stranger, owner_id=fx["owner"])
        assert created["owner_id"] == fx["owner"]
        assert created["owner_name"] == fx["usernames"][fx["owner"]]
    finally:
        _clean([fx["owner"], fx["grantee"], fx["stranger"]],
               [fx["private"], fx["public"], fx["granted"]])


def test_the_profile_by_name_form_refuses_invisible_and_missing_servers_alike():
    """#1017: one sentence for "not live" and "not yours", and no row stored."""
    tag = uuid.uuid4().hex[:8]
    fx = _fixture(tag)
    try:
        with TestClient(app) as c:
            _login(c, f"bl-stranger-{tag}", PASSWORD)
            c.get("/profile")
            token = c.cookies.get("lr_csrf")
            missing = c.post("/profile/blacklist",
                             data={"server": f"missing-{tag}", "csrf_token": token})
            invisible = c.post("/profile/blacklist",
                               data={"server": fx["names"][fx["private"]], "csrf_token": token})
            assert missing.status_code == 422 and invisible.status_code == 422
            for response, wanted in ((missing, f"missing-{tag}"),
                                     (invisible, fx["names"][fx["private"]])):
                body = html.unescape(response.text)
                assert f"No server you can see is named \"{wanted}\"." in body
            assert _entries(c) == []
    finally:
        _clean([fx["owner"], fx["grantee"], fx["stranger"]],
               [fx["private"], fx["public"], fx["granted"]])


# --------------------------------------------------------------------------- the rule cannot drift
def test_the_single_row_predicate_agrees_with_the_fleet_rule():
    """`server_is_visible()` must answer what `_visible_servers()` already lists.

    The leak existed because one reader resolved a name on its own. Keeping the new predicate checked
    against the fleet query is what stops a third reader from inventing a looser rule.
    """
    tag = uuid.uuid4().hex[:8]
    fx = _fixture(tag)

    async def _check() -> None:
        async with get_session_factory()() as session:
            for viewer_id, is_admin in ((fx["stranger"], False), (fx["grantee"], False),
                                        (fx["owner"], False), (None, True)):
                visible = {s.id for s in await analytics._visible_servers(
                    session, user_id=viewer_id, is_admin=is_admin)}
                for sid in (fx["private"], fx["public"], fx["granted"]):
                    single = await analytics.server_is_visible(
                        session, sid, user_id=viewer_id, is_admin=is_admin
                    )
                    assert single == (sid in visible), (
                        f"viewer {viewer_id} (admin={is_admin}) disagrees about server {sid}: "
                        f"the single-row predicate says {single}, the fleet read lists it "
                        f"as {sid in visible}"
                    )

    try:
        asyncio.run(_check())
    finally:
        _clean([fx["owner"], fx["grantee"], fx["stranger"]],
               [fx["private"], fx["public"], fx["granted"]])


# --------------------------------------------------------------------------- the docs
def test_the_documented_entry_shape_says_a_name_can_be_null():
    """`docs/admin-api.md` promises the entry fields, so it has to say one of them can be withheld."""
    api = (Path(__file__).resolve().parents[1] / "docs" / "admin-api.md").read_text(encoding="utf-8")
    assert "#962" in api
    assert "server_name" in api


def test_the_visibility_model_in_security_md_covers_this_door():
    security = (Path(__file__).resolve().parents[1] / "docs" / "security.md").read_text(encoding="utf-8")
    assert "#962" in security
