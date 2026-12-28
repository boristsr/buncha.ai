"""Self-service erasure (#294): an account can delete itself, active or suspended, and what that leaves.

The ticket comes from the maintainer's reason for #292's sign-in posture: "a disabled user should be
able to delete their account and tombstone their records, for privacy and GDPR requirements." Before
this there was no self-delete at all — `DELETE /admin/api/v1/users/{id}` refused `user.id == admin.id`
and the Profile page offered only a password change, so the privacy right had no path.

What this file pins:

* **One cascade.** The self route runs #168's `deactivate_user` unchanged, so an account erasing
  itself and an administrator deleting it cannot mean two different things: keys revoked not deleted,
  servers and profiles tombstoned not removed, grant rows dropped, sockets closed, row kept so
  `RequestLog` stays attributed.
* **The password is the proof, not the credential.** A bearer token is an account's *access*; the act
  has no undo, so a wrong or missing password refuses with nothing written, and the browser's session
  is cleared on the success response.
* **A suspended account reaches it.** That is the whole point of #292 unlocking the door.
* **The last active admin cannot**, and learns so from the page before submitting rather than from a
  refusal afterwards.
* **Nothing resurrects the erased identity.** The audit row says `self`, the notification names the
  servers that were shared and no username, and neither the REST body nor the flash after the act
  prints the account's name.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.auth.keys import KeyPrincipal
from buncha_ai.config import Settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ACCOUNT_EDIT_KIND_DELETED,
    AccountEdit,
    ClientKey,
    ConnectMode,
    KeyPriority,
    ProfileUser,
    RequestLog,
    Server,
    ServerMetrics,
    ServerModel,
    ServerUser,
    ShareScope,
    User,
    VirtualProfile,
    account_edit_kind_label,
    utcnow,
)
from buncha_ai.notify import AccountDeleted, NotificationManager
from buncha_ai.notify.manager import _EVENT_FLAGS
from buncha_ai.proxy.eligibility import resolve_candidates_full
from buncha_ai.proxy.errors import OpenAIAPIError
from buncha_ai.security import sha256_hex, verify_password
from buncha_ai.settings_runtime import RUNTIME_SETTINGS
from buncha_ai.tunnel.endpoint import _lookup_server

# Long set (#354): 7.4 s measured — each test pays real argon2 hashing for accounts and sign-ins.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"
DEAD_ENGINE = "http://127.0.0.1:59999"
MODEL = "erase-model"


# --------------------------------------------------------------------------- harness
def _login(client: TestClient, username: str, password: str) -> bool:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": username, "password": password,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    return r.status_code == 303


def _login_admin(client: TestClient) -> None:
    assert _login(client, ADMIN_USER, ADMIN_PASS)


def _csrf(client: TestClient) -> str:
    client.get("/profile")
    return client.cookies.get("lr_csrf") or ""


def _flash_text(html: str) -> str:
    """The flash element alone, not the page. The sign-in page has its own prose, and the point of
    these assertions is what the router *says* about an erasure."""
    marker = '<div class="flash flash-'
    start = html.rindex(marker)
    return html[start + len(marker):html.index("</div>", start)]


def _user_id_by_name(username: str) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            row = (await session.exec(select(User).where(User.username == username))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _create_user(username: str, *, is_admin: bool = False) -> int:
    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.post(
            "/admin/api/v1/users",
            json={"username": username, "password": USER_PASS, "is_admin": is_admin},
        )
        assert r.status_code == 201, r.text
        return r.json()["id"]


def _set_state(user_id: int, *, active: bool) -> None:
    with TestClient(app) as admin:
        _login_admin(admin)
        assert admin.patch(f"/admin/api/v1/users/{user_id}", json={"is_active": active}).status_code == 200


def _user_row(user_id: int) -> User:
    async def _go() -> User:
        factory = get_session_factory()
        async with factory() as session:
            row = await session.get(User, user_id)
            assert row is not None
            return row

    return asyncio.run(_go())


def _seed_server(owner_id: int, *, tunnel_token: str | None = None, share: ShareScope = ShareScope.owner,
                 grantee: int | None = None) -> int:
    """A live server with a model row, so its disappearance is a fact about routing and not about an
    empty fleet. `share`/`grantee` make it somebody else's route as well."""

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            srv = Server(
                owner_id=owner_id,
                name=f"erase-{uuid.uuid4().hex[:8]}",
                connect_mode=ConnectMode.tunnel if tunnel_token else ConnectMode.direct,
                engine_url=DEAD_ENGINE,
                share_scope=share,
                tunnel_token_hash=sha256_hex(tunnel_token) if tunnel_token else None,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            sid = srv.id
            assert sid is not None
            session.add(ServerModel(server_id=sid, model_id=MODEL))
            session.add(ServerMetrics(server_id=sid, ts=utcnow()))
            session.add(RequestLog(server_id=sid, model_requested=MODEL, status=200))
            if grantee is not None:
                session.add(ServerUser(server_id=sid, user_id=grantee))
            await session.commit()
            return sid

    return asyncio.run(_go())


def _seed_profile(owner_id: int, *, grantee: int | None = None) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            profile = VirtualProfile(
                owner_id=owner_id, name=f"pool-{uuid.uuid4().hex[:8]}", entries_json="[]",
            )
            session.add(profile)
            await session.commit()
            await session.refresh(profile)
            pid = profile.id
            assert pid is not None
            if grantee is not None:
                session.add(ProfileUser(profile_id=pid, user_id=grantee))
                await session.commit()
            return pid

    return asyncio.run(_go())


def _raw_key(user_id: int) -> str:
    raw = "sk-lr-" + uuid.uuid4().hex

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            session.add(ClientKey(
                user_id=user_id, name=f"k-{uuid.uuid4().hex[:8]}",
                key_hash=sha256_hex(raw), key_prefix="sk-lr-test",
            ))
            await session.commit()

    asyncio.run(_go())
    return raw


def _key_status(raw: str) -> int:
    with TestClient(app) as c:
        return c.get("/v1/models", headers={"Authorization": f"Bearer {raw}"}).status_code


def _token_for(user_id: int) -> str:
    """An admin API token for the account behind `user_id`, minted **by that account itself** —
    #822's rule that no surface mints as another account makes the account's own session the only
    hand-out path, and these tests are about what the account's own credentials do to the account."""
    async def _go() -> str:
        factory = get_session_factory()
        async with factory() as session:
            row = (await session.exec(select(User).where(User.id == user_id))).first()
            assert row is not None
            return row.username

    username = asyncio.run(_go())
    with TestClient(app) as c:
        _login(c, username, USER_PASS)
        r = c.post("/admin/api/v1/tokens", json={"name": f"t-{uuid.uuid4().hex[:6]}"})
        assert r.status_code == 201, r.text
        return r.json()["token"]


def _me_status(token: str) -> int:
    with TestClient(app) as c:
        return c.get("/admin/api/v1/me", headers={"Authorization": f"Bearer {token}"}).status_code


def _principal(user_id: int) -> KeyPrincipal:
    return KeyPrincipal(
        key_id=1, user_id=user_id, priority=KeyPriority.medium, privacy_mode=False, is_admin=False
    )


def _resolve(user_id: int, model: str) -> OpenAIAPIError | list[int]:
    async def _go() -> OpenAIAPIError | list[int]:
        factory = get_session_factory()
        async with factory() as session:
            try:
                candidates, _profile = await resolve_candidates_full(session, _principal(user_id), model)
            except OpenAIAPIError as exc:
                return exc
            return [s.id for s, _sm in candidates]

    return asyncio.run(_go())


def _edit_rows(user_id: int) -> list[AccountEdit]:
    async def _go() -> list[AccountEdit]:
        factory = get_session_factory()
        async with factory() as session:
            return list((await session.exec(
                select(AccountEdit).where(AccountEdit.user_id == user_id)
                .order_by(AccountEdit.at.desc(), AccountEdit.id.desc())
            )).all())

    return asyncio.run(_go())


def _field(model: type, row_id: int, attr: str) -> object:
    async def _go() -> object:
        factory = get_session_factory()
        async with factory() as session:
            return getattr(await session.get(model, row_id), attr)

    return asyncio.run(_go())


def _self_delete(client: TestClient, password: str, *, confirm: bool = True):
    data = {"password": password, "csrf_token": _csrf(client)}
    if confirm:
        data["confirm"] = "on"
    return client.post("/profile/delete", data=data, follow_redirects=False)


@pytest.fixture
def notify_bus(monkeypatch):
    """A notification bus whose provider records everything delivered (#243's pattern)."""
    captured: list = []

    class Capture:
        name = "capture"

        async def send(self, event) -> None:
            captured.append(event)

    bus = NotificationManager()
    bus.register(Capture())  # type: ignore[arg-type]
    monkeypatch.setattr("buncha_ai.notify.manager._MANAGER", bus)

    class Bus:
        events = captured

        def drain(self) -> int:
            return asyncio.run(bus.drain())

    return Bus()


# --------------------------------------------------------------------------- the page path
def test_an_active_account_erases_itself_from_its_profile_page():
    """The privacy path exists, and one request does all of it: cascade, sign-out, and a sentence
    that says what went without printing the name that has just gone."""
    name = f"erase-self-{uuid.uuid4().hex[:8]}"
    uid = _create_user(name)
    sid = _seed_server(uid)
    raw = _raw_key(uid)
    assert _key_status(raw) == 200

    with TestClient(app) as c:
        assert _login(c, name, USER_PASS)
        assert "Delete my account" in c.get("/profile").text
        r = _self_delete(c, USER_PASS)
        assert r.status_code == 303 and r.headers["location"] == "/login"
        flash = _flash_text(c.get("/login").text)
        assert "Your account is deleted" in flash
        assert "This cannot be undone" in flash
        assert name not in flash, "the flash is on a public page; the erased name must not be in it"
        assert c.get("/admin/api/v1/me").status_code == 401, "the browser kept a cookie for a dead account"

    row = _user_row(uid)
    assert row.deleted_at is not None and row.is_active is False and row.is_admin is False
    assert row.username != name and row.username.startswith(f"deleted-{uid}-")
    assert row.email is None
    assert verify_password(row.password_hash, USER_PASS) is False, "the old password still verifies"
    assert _key_status(raw) == 401, "a revoked-by-cascade key still authenticated"
    assert _server_field(sid, "deleted_at") is not None
    assert _server_field(sid, "engine_url") == "", "the dial target survives the erasure"


def _server_field(server_id: int, attr: str) -> object:
    async def _go() -> object:
        factory = get_session_factory()
        async with factory() as session:
            return getattr(await session.get(Server, server_id), attr)

    return asyncio.run(_go())


def test_a_wrong_password_or_an_unticked_box_writes_nothing():
    """Both refusals are ordinary, and both leave the account exactly as it was — including the
    session, because an attempt is not an act."""
    name = f"erase-no-{uuid.uuid4().hex[:8]}"
    uid = _create_user(name)
    raw = _raw_key(uid)

    with TestClient(app) as c:
        assert _login(c, name, USER_PASS)
        wrong = _self_delete(c, "not-the-password")
        assert wrong.status_code == 303 and wrong.headers["location"] == "/profile"
        assert "does not match this account" in _flash_text(c.get("/profile").text)

        unticked = _self_delete(c, USER_PASS, confirm=False)
        assert unticked.status_code == 303
        assert "cannot be undone" in _flash_text(c.get("/profile").text)

        assert c.get("/admin/api/v1/me").status_code == 200, \
            "a refused attempt signed the account out of the browser that made it"

    assert _user_row(uid).deleted_at is None, "a refused attempt erased the account"
    assert _key_status(raw) == 200
    assert _edit_rows(uid) == [], "a refusal is not an act worth recording"


def test_a_suspended_account_can_erase_itself_too():
    """#292's purpose in one test: the door stays unlocked so the account can do the largest reduction
    available to it, and a suspension does not have to be lifted first."""
    name = f"erase-parked-{uuid.uuid4().hex[:8]}"
    uid = _create_user(name)
    raw = _raw_key(uid)
    _set_state(uid, active=False)

    with TestClient(app) as c:
        assert _login(c, name, USER_PASS), "a suspended account could not reach its own Profile page"
        page = c.get("/profile").text
        assert "Your account is deactivated" in page  # #292's banner says what is parked
        assert "Delete my account" in page
        assert _self_delete(c, USER_PASS).status_code == 303

    assert _user_row(uid).deleted_at is not None
    assert _key_status(raw) == 401


def test_the_only_active_admin_is_told_before_it_submits():
    """The lockout rule (#10.4) applies to an erasure as much as to a disable, and a sole admin
    learning it from a page with no form is better than learning it from a refusal after the click."""
    with TestClient(app) as c:
        _login_admin(c)
        page = c.get("/profile").text
        # The section is still there — an account must not have to wonder whether the feature exists —
        # but there is no form to submit, and the sentence says why and what to do instead.
        assert "Delete my account" in page
        assert 'action="/profile/delete"' not in page
        assert "Make another account an administrator first" in page

        refused = _self_delete(c, ADMIN_PASS)
        assert refused.status_code == 303 and refused.headers["location"] == "/profile"
        assert "only active admin" in _flash_text(c.get("/profile").text)

        with TestClient(app) as api:
            _login_admin(api)
            r = api.post("/admin/api/v1/users/me/delete", json={"password": ADMIN_PASS})
            assert r.status_code == 409 and "last active admin" in r.json()["detail"].lower()

    assert _user_row(_user_id_by_name(ADMIN_USER)).deleted_at is None, "the guard ran after the cascade"


def test_the_admin_row_delete_now_says_whose_routes_stopped():
    """The admin path keeps its semantics and gains the sentence: it used to answer "User deleted",
    which told an operator nothing about the servers somebody else was routing against."""
    name = f"erase-admin-{uuid.uuid4().hex[:8]}"
    uid = _create_user(name)
    sid = _seed_server(uid, share=ShareScope.all)

    with TestClient(app) as c:
        _login_admin(c)
        r = c.post(f"/users/{uid}/delete", data={"csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code == 303
        flash = _flash_text(c.get("/users").text)
        assert "Account deleted" in flash and "1 server(s)" in flash
        assert "cannot be restored" in flash
        assert name not in flash

    assert _user_row(uid).deleted_at is not None
    assert _server_field(sid, "deleted_at") is not None


def test_the_admin_route_still_refuses_a_self_delete_and_points_at_the_self_route():
    """The two entry points stay distinct: the admin route is an administrator acting on somebody
    else, and the self route is the account proving it owns itself."""
    with TestClient(app) as c:
        _login_admin(c)
        admin_id = _user_id_by_name(ADMIN_USER)
        r = c.delete(f"/admin/api/v1/users/{admin_id}")
        assert r.status_code == 400
        assert "/admin/api/v1/users/me/delete" in r.json()["detail"] and "#294" in r.json()["detail"]


# --------------------------------------------------------------------------- the REST path
def test_the_rest_self_route_needs_the_password_and_erases_only_its_own_account():
    """#108's rule: the feature is reachable through the documented interface. `/me` is the caller, so
    a token can erase only the account it belongs to — whatever the caller's authority elsewhere."""
    name = f"erase-rest-{uuid.uuid4().hex[:8]}"
    uid = _create_user(name)
    other = _create_user(f"erase-rest-other-{uuid.uuid4().hex[:8]}")
    token = _token_for(uid)
    raw = _raw_key(uid)

    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {token}"
        assert c.post("/admin/api/v1/users/me/delete", json={}).status_code == 400
        assert c.post("/admin/api/v1/users/me/delete",
                      json={"password": "wrong"}).status_code == 400
        assert _user_row(uid).deleted_at is None, "a refused request wrote something"

        # A body naming somebody else is not a way to delete them: the route has no such field, and
        # `/me` is the caller whatever the caller's authority is elsewhere.
        ok = c.post("/admin/api/v1/users/me/delete",
                    json={"password": USER_PASS, "user_id": other})
        assert ok.status_code == 200, ok.text
        body = ok.json()
        assert body["self_service"] is True and body["keys_revoked"] == 1
        assert "username" not in body, "the response body would hand back the identity just erased"

    assert _user_row(uid).deleted_at is not None
    assert _user_row(other).deleted_at is None, "a body field steered the erasure onto another account"
    assert _me_status(token) == 401, "the token outlived the account it belongs to"
    assert _key_status(raw) == 401


def test_a_suspended_admin_token_can_still_erase_its_own_account():
    """#292 keeps a suspended account's admin token resolving, and the erasure route is the one place
    that authority matters: `require_active_account` would refuse the act the suspension exists to
    leave available."""
    name = f"erase-parked-token-{uuid.uuid4().hex[:8]}"
    uid = _create_user(name)
    token = _token_for(uid)
    _set_state(uid, active=False)

    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {token}"
        assert c.get("/admin/api/v1/me").status_code == 200
        assert c.post("/admin/api/v1/servers",
                      json={"name": "nope", "engine_url": DEAD_ENGINE}).status_code == 403
        assert c.post("/admin/api/v1/users/me/delete", json={"password": USER_PASS}).status_code == 200

    assert _user_row(uid).deleted_at is not None


# --------------------------------------------------------------------------- what survives, what goes
def test_the_rows_are_tombstones_so_the_history_keeps_reading():
    """#168's cascade is reused, not reimplemented: the account row, its metrics and its request rows
    outlive it, while the operational rows (models, grants, sockets) go."""
    name = f"erase-history-{uuid.uuid4().hex[:8]}"
    uid = _create_user(name)
    grantee = _create_user(f"erase-grantee-{uuid.uuid4().hex[:8]}")
    sid = _seed_server(uid, share=ShareScope.specific, grantee=grantee)
    pid = _seed_profile(uid, grantee=grantee)
    _raw_key(uid)
    key_id = _key_id(uid)

    with TestClient(app) as c:
        _login_admin(c)
        assert c.post(f"/users/{uid}/delete", data={"csrf_token": _csrf(c)},
                      follow_redirects=False).status_code == 303

    assert _field(Server, sid, "deleted_at") is not None
    assert _field(VirtualProfile, pid, "deleted_at") is not None
    assert _model_rows(sid) == [], \
        "the server's model rows must go with it, or a tombstoned host would still be a candidate"
    assert _field(ClientKey, key_id, "revoked_at") is not None, "a cascade must revoke, not delete"
    assert _grants(sid, grantee) is None and _profile_grants(pid, grantee) is None
    assert _metrics_survive(sid) and _request_rows_survive(sid), "analytics lost rows to an erasure"

    with TestClient(app) as c:
        _login_admin(c)
        servers = c.get("/admin/api/v1/servers", params={"deleted": "all"}).json()
        assert any(s["id"] == sid for s in servers), "the tombstone is invisible to the admin list"


def _key_id(user_id: int) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            row = (await session.exec(select(ClientKey).where(ClientKey.user_id == user_id))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _grants(sid: int, user_id: int) -> object:
    async def _go() -> object:
        factory = get_session_factory()
        async with factory() as session:
            return (await session.exec(
                select(ServerUser).where(ServerUser.server_id == sid, ServerUser.user_id == user_id)
            )).first()

    return asyncio.run(_go())


def _profile_grants(pid: int, user_id: int) -> object:
    async def _go() -> object:
        factory = get_session_factory()
        async with factory() as session:
            return (await session.exec(
                select(ProfileUser).where(ProfileUser.profile_id == pid,
                                          ProfileUser.user_id == user_id)
            )).first()

    return asyncio.run(_go())


def _model_rows(server_id: int) -> list[str]:
    """Which models this server still claims. `tombstone_server` drops these rows (#168), which is why
    a grantee of an erased account's server reads `404 model_not_found` rather than `403`."""
    async def _go() -> list[str]:
        factory = get_session_factory()
        async with factory() as session:
            return list((await session.exec(
                select(ServerModel.model_id).where(ServerModel.server_id == server_id)
            )).all())

    return asyncio.run(_go())


def _metrics_survive(sid: int) -> bool:
    async def _go() -> bool:
        factory = get_session_factory()
        async with factory() as session:
            return (await session.exec(
                select(ServerMetrics).where(ServerMetrics.server_id == sid)
            )).first() is not None

    return asyncio.run(_go())


def _request_rows_survive(sid: int) -> bool:
    async def _go() -> bool:
        factory = get_session_factory()
        async with factory() as session:
            return (await session.exec(select(RequestLog).where(RequestLog.server_id == sid))
                    ).first() is not None

    return asyncio.run(_go())


def test_the_tunnel_agent_is_cut_off_and_cannot_reconnect():
    """#168 gap 1 on the self path too: the socket closes with the row, and the token it connected
    with no longer resolves. A suspension leaves this working (#292); an erasure ends it."""
    name = f"erase-tunnel-{uuid.uuid4().hex[:8]}"
    uid = _create_user(name)
    _seed_server(uid, tunnel_token="t-dead")

    async def _handshake() -> bool:
        return await _lookup_server("t-dead") is not None

    assert asyncio.run(_handshake()) is True
    with TestClient(app) as c:
        assert _login(c, name, USER_PASS)
        assert _self_delete(c, USER_PASS).status_code == 303
    assert asyncio.run(_handshake()) is False


def test_a_grantee_hears_which_servers_went_and_not_who_erased_them(notify_bus):
    """The announcement is for the people left routing against nothing, and it must not resurrect the
    identity the erasure removed: the servers are named, the account is not."""
    name = f"erase-own-{uuid.uuid4().hex[:8]}"
    uid = _create_user(name)
    grantee = _create_user(f"erase-grantee2-{uuid.uuid4().hex[:8]}")
    shared = _seed_server(uid, share=ShareScope.all)
    assert _resolve(grantee, MODEL) == [shared]

    with TestClient(app) as c:
        assert _login(c, name, USER_PASS)
        assert _self_delete(c, USER_PASS).status_code == 303

    assert notify_bus.drain() == 1
    event = notify_bus.events[0]
    assert isinstance(event, AccountDeleted) and event.event_name == "account_deleted"
    payload = event.payload()
    assert "username" not in payload and name not in str(payload), "a notification is a copy of identity"
    assert payload["self_service"] is True and payload["servers"] == 1
    assert payload["shared_servers"] == [_server_field(shared, "name")]
    headline = event.headline()
    assert str(_server_field(shared, "name")) in headline and name not in headline
    assert "account itself" in headline

    err = _resolve(grantee, MODEL)
    assert isinstance(err, OpenAIAPIError) and err.status == 404, \
        "a tombstoned host must leave the model unknown rather than route something else"


# --------------------------------------------------------------------------- the record
def test_the_record_names_self_for_a_self_delete_and_the_admin_for_an_admin_delete():
    """`actor_name` answers "who did this to me", so an administrator's username is copied — and a
    self-delete has no name worth printing, because the account that acted has just been erased."""
    erased_by_admin = f"erase-byadmin-{uuid.uuid4().hex[:8]}"
    admin_target = _create_user(erased_by_admin)
    erased_by_self = f"erase-byself-{uuid.uuid4().hex[:8]}"
    self_target = _create_user(erased_by_self)

    with TestClient(app) as c:
        _login_admin(c)
        assert c.post(f"/users/{admin_target}/delete", data={"csrf_token": _csrf(c)},
                      follow_redirects=False).status_code == 303
    with TestClient(app) as o:
        assert _login(o, erased_by_self, USER_PASS)
        assert _self_delete(o, USER_PASS).status_code == 303

    admin_rows = _edit_rows(admin_target)
    self_rows = _edit_rows(self_target)
    assert [r.kind for r in admin_rows] == [ACCOUNT_EDIT_KIND_DELETED]
    assert [r.kind for r in self_rows] == [ACCOUNT_EDIT_KIND_DELETED]
    assert admin_rows[0].actor_name == ADMIN_USER
    assert self_rows[0].actor_name == "self", "a self-delete row must not carry the erased username"
    assert account_edit_kind_label(ACCOUNT_EDIT_KIND_DELETED) == "account deleted"
    assert "tombstoned" in admin_rows[0].changes_json

    with TestClient(app) as c:
        _login_admin(c)
        rows = c.get(f"/admin/api/v1/users/{admin_target}/edits").json()
        assert rows[0]["kind"] == ACCOUNT_EDIT_KIND_DELETED and rows[0]["kind_label"] == "account deleted"
        page = c.get("/users", params={"deleted": "all"}).text
        assert "account deleted" in page
        # The tombstone view says how each account ended and prints nothing that identifies the person:
        # the username column carries the `deleted-<id>-<rand>` marker, and the trail's own sentences
        # count servers and keys rather than naming anybody.
        assert erased_by_admin not in page and erased_by_self not in page


# --------------------------------------------------------------------------- the promises
def test_the_ticket_adds_no_setting_and_no_notification_switch():
    """No field, so the settings-count signposts stay true untouched (#242), and `account_deleted`
    joins the account-act events that cannot be muted from the page that performs the act (#288, #292)."""
    fields, runtime = len(Settings.model_fields), len(RUNTIME_SETTINGS)
    # (112, 89) since #293 added the vault's window and its secret, #322 added the dispatched
    # cancel switch, and #325 made Gotify's URL and token runtime rows; #352's two shadow knobs took
    # it to (114, 91), #353's `ui_locale` to (115, 92), #344's eviction shadow to (116, 93), #334's
    # idle-time pre-warm plus its three tuning knobs to (120, 97), #315's shared-backlog kill switch to
    # (121, 98), #393's ruled award-order switch to (122, 99), and #400's model-swap quiet period to
    # (123, 100) — a shipped behaviour change, not another default-off switch, so both numbers move,
    # and #413's three benchmark-job knobs (fixed prompt, fixed output, presses per machine per day)
    # to (126, 103): a benchmark compares machines only if every machine is asked the same question,
    # and #381 Phase 1's rotation-lease kill switch to (127, 104) — one field, default **on**, so the
    # machine-rotation intervals a future ceiling is chosen from are being recorded by default.
    # #432's tunneled head-wait knob took it to (128, 105), #439's enforcement switch with the two
    # knobs that price a hold to (131, 108), and #441's grace boundary to (132, 109): enforcement is
    # default-off both fleet-wide and per server, so those fields add a behaviour only where an
    # operator switches them on.
    # #478 renamed #400's `model_swap_quiet_period_s` as `model_lease_idle_release_s` and added
    # `model_lease_s`, its ceiling, to (134, 110): the retired name stayed a field so a stored value is
    # still read, but left the runtime set, which gains the two ruled knobs instead.
    # #480's slice replies and slice floor took it to (136, 112): a bound on the residency behaviour an
    # operator has already switched on, so both halves are tunable without a restart.
    # #494 took it back to (135, 111) by retiring a field rather than adding one: SPEC-P1's ladder
    # replaced both award orders `fleet_wide_queue_enabled` (#393) chose between, so the switch has no
    # successor and no card. A stored row on the old name is still read at boot and logged as
    # `setting_retired`, the way #478 treats the renamed quiet period, but it is not an editable setting.
    # #342's per-key waiting bound takes it to (136, 112): a limit the maintainer approved as
    # admin-tunable, so the number has to be settable on the card rather than only at boot.
    # SPEC-R1 (#393 comment 14939) takes it back to (135, 111): the per-machine waiting cap
    # `queue_per_server_factor` is retired, and it leaves the way #494's switch did — no field, no
    # card, no write, a stored row read at boot and logged as `setting_retired`.
    # #355's chain-reconstructability shadow takes it back to (136, 112): one field, default **on**,
    # because the evidence its ruling is waiting for can only come from a live fleet. Records-only, so
    # the count moves without any behaviour moving with it — the same shape as #381's lease shadow.
    # #475's start-vs-wait shadow takes it to (137, 113) for the same reason once more: one field,
    # default **on**, five nullable columns, and nothing in the admission order moved.
    # #355's acting chain re-home takes it to (138, 114): one field, default **on**, and unlike the
    # shadows above it does move traffic — which is why it is the one control on its card that is not
    # demoted into the Advanced tier. The two ledger columns it writes needed no new field.
    # #513's queue rank displacement takes it to (139, 115): the same shape again — one field, default
    # **on**, and it moves traffic, since an arrival that outranks the weakest waiter in a full queue now
    # takes that place rather than being refused. It sits on the queueing card, not in the Advanced tier,
    # and its three ledger columns cost no field of their own.
    # #632's borrower residency cap takes it to (140, 116): the same shape again — one field, default
    # **on**, in the Advanced tier on the residency card, and it moves traffic, since a machine's owner
    # held out by another account's conversation stops waiting after 20 s of cumulative held-out time
    # and goes through the queue behind the turn it was waiting on.
    # #664 takes it back to (139, 115) by retiring a field rather than adding one: the residency yield is
    # now an AND of the window and `conv_residency_min_replies`, so #480's upper reply bound has
    # nothing left to bound. A stored row on `conv_residency_slice_replies` is still read at boot and
    # logged as `setting_retired`, the way #494 treats the award switch, but it is not a setting.
    # #716's `db_vacuum_interval_s` takes it back to (140, 116): one runtime field, the cadence the
    # database file is rewritten on so that pruned rows return their space to the filesystem.
    # #452's sign-up budget with its delay cap takes it to (142, 118) — two runtime fields on the
    # sign-in card, neither to do with accounts being deleted. #294 still adds nothing here.
    # #793's key-lookup bound takes it to (143, 119) — one more runtime field on the guards card,
    # also with nothing to do with accounts being deleted.
    # #668's rename takes it to (144, 119): the new name `conv_residency_min_replies` joins the runtime set
    # as the retired one leaves it, and the field count moves because the deprecated
    # `conv_residency_slice_floor_replies` reader stays on the row. #714's owner-grace gap takes it to
    # (145, 120), #616's `request_timeout_s` to (146, 121), and #381's swap-defer price test — one
    # runtime field on the warm-handoff card — to (147, 122).
    # None of those three updated this pair, and the reason is structural, not carelessness: this file is
    # `pytestmark = pytest.mark.slow`, so `make test-quick` — the loop all three ran — never reaches this
    # line. It is the second copy of that sentence in the long set: #878 found and fixed the same stale
    # pair in `test_account_disable_gate.py` and its write-back assumed the remaining copies were the
    # quick-set ones that recompute the counts live. They are not — this one hardcodes them too, and it
    # was red from `91e2cffa` (#616) until here. The quick set does guard the fact twice over
    # (`test_docs_currency.py` recomputes both counts; `test_signup_throttle.py` hardcodes the current
    # pair), which is why the docs moved and both slow copies did not — #879 is the `decision` ticket about
    # whether the quick set should police these.
    # #954 moves both again, to (148, 123): one runtime field on the guards card, the bound on the
    # three doors that ask a signed-in account for its password again — one of which is this route.
    # #1023's sign-up expiry takes it to (149, 124): one runtime field beside #452's budget, the age a
    # pending signup request reaches before the retention job drops it. #1039's two container caps take
    # it to (151, 126): `tunnel_cpus` and `tunnel_memory_limit`, both on the Tunnel command card, stamped
    # into the docker command an operator pastes onto an inference host. Neither ticket touched this pair,
    # for the structural reason named above: this line is in the slow set, and the quick-set guards that
    # recompute both counts moved while it did not.
    assert (fields, runtime) == (151, 126)
    assert "account_deleted" not in _EVENT_FLAGS


def test_the_documented_rules_match_the_code():
    """`docs/security.md` §2, `docs/admin-api.md` and the page copy state this posture to operators;
    an erasure promise that drifts from the code is the one drift a privacy request cannot forgive."""
    root = Path(__file__).resolve().parents[1]
    security = (root / "docs" / "security.md").read_text(encoding="utf-8")
    section = security.split("### Erasing an account, by its owner or by an administrator (#294)")[1]
    assert "delete_account" in section
    assert "actor_name" in section and "self" in section
    assert "account_deleted" in section
    assert "RequestLog" in section

    admin_api = (root / "docs" / "admin-api.md").read_text(encoding="utf-8")
    assert "`POST /admin/api/v1/users/me/delete`" in admin_api
    assert "`DELETE /admin/api/v1/users/{id}`" in admin_api
    assert "409" in admin_api

    profile = (
        root / "packages" / "router" / "src" / "buncha_ai" / "templates" / "profile.html"
    ).read_text(encoding="utf-8")
    assert 'action="/profile/delete"' in profile
    assert "cannot be undone" in profile
    assert "deactivated" in profile  # #292's posture, stated where the control lives

    # The sign-up page says the same thing in the same words, because that is where an account learns
    # what deleting itself means — and it says it from the handler's constant, not a re-typed copy.
    #
    # #391 wrapped the sentence, which moved the interpolation's shape but not the thing this guard
    # asks. `{{ erase_consequence }}` became `consequence=erase_consequence` on a `{% trans %}`, and
    # the value is still handed in from the handler rather than typed out again in the template —
    # which is the promise a privacy-facing sentence cannot break. Anchoring on the trans's own
    # argument keeps the guard asking the same question through any further copy work.
    signup = (
        root / "packages" / "router" / "src" / "buncha_ai" / "templates" / "signup.html"
    ).read_text(encoding="utf-8")
    assert "consequence=erase_consequence" in signup
    assert "{{ consequence }}" in signup
    assert "delete this account yourself" in signup
