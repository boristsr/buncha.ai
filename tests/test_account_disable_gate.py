"""Suspending an account (#292): what it stops, what it leaves alone, and what it says.

#142's "no user, no server" used to be one mechanism — write `enabled = False` on every live server
of the account, and refuse to sign the account in. Both halves were wrong in opposite directions: the
account lost every way to see why its fleet stopped or to reduce its own exposure, and a blanket
write cannot be undone selectively, so a reactivation could not tell a server its owner had switched
off from one the suspension had switched off (#194 says an enable belongs to the owner).

#292 keeps the rule and changes the mechanism, and this file pins each half of the answer:

* **Routing is a gate on live account state** (`proxy/eligibility.inactive_owner_ids`), so a parked
  owner's servers leave candidacy — for the owner's own key and for every grantee — and come back on
  their own when the account is reactivated, with the servers the owner switched off still off.
* **Authentication answers identity, not state** (`auth/account_state.py`): a suspended account signs
  in and keeps its admin token resolving, while `deleted_at` becomes the credential-inert rule.
* **Writes answer state** — a server, a client key, a virtual profile, an admin API token (#356), a
  fresh tunnel credential, an enable, a notification channel and its *Send a test* button, a routing
  exclusion (#956), and administrative authority all refuse, in one sentence on both surfaces. Editing,
  hiding, disabling, revoking and deleting stay open: that recourse is why the door stays unlocked.
* **The router stops dialling** a parked owner's engines, without advancing their offline backoff
  (#32), and both refresh surfaces answer 403 rather than claiming an unreachable engine.
* **The act is recorded and announced** (#243 D, `accountedit.kind`), one event per account rather
  than one per grantee, and a reactivation is announced as loudly as the stop.

The enable/disable authority half lives in `tests/test_server_enabled.py`; the login-timing half in
`tests/test_login_guard.py`.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy import Column, DateTime, Index, Integer, MetaData, String, Table, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateIndex, CreateTable
from sqlmodel import select

from buncha_ai.admin.api import TOKEN_MINT_REFUSAL
from buncha_ai.auth.account_state import (
    DISABLED_ACCOUNT_REFUSAL,
    DISABLED_ADMIN_REFUSAL,
    account_may_route,
)
from buncha_ai.auth.keys import KeyPrincipal
from buncha_ai.config import Settings
from buncha_ai.db import get_session_factory
from buncha_ai.engine_keys import encrypt_credential
from buncha_ai.main import app
from buncha_ai.models import (
    ACCOUNT_EDIT_KIND_DISABLED,
    ACCOUNT_EDIT_KIND_ENABLED,
    ACCOUNT_EDIT_KIND_REVOCATION,
    AccountEdit,
    ClientKey,
    ConnectMode,
    KeyPriority,
    NotifyChannel,
    Server,
    ServerModel,
    ServerStatus,
    ServerUser,
    ShareScope,
    User,
    UserBlacklist,
    VirtualProfile,
    account_edit_kind_label,
    utcnow,
)
from buncha_ai.monitor.health import health_check_cycle
from buncha_ai.notify import AccountDisabled, AccountEnabled
from buncha_ai.notify.manager import _EVENT_FLAGS, NotificationManager
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.proxy.eligibility import (
    OWNER_DISABLED,
    authorized_servers,
    inactive_owner_ids,
    resolve_candidates_full,
)
from buncha_ai.proxy.errors import OpenAIAPIError
from buncha_ai.security import sha256_hex
from buncha_ai.settings_runtime import RUNTIME_SETTINGS
from buncha_ai.tunnel.endpoint import _lookup_server

# Long set (#354): 13.3 s measured — each test pays real argon2 hashing for accounts and sign-ins.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"
DEAD_ENGINE = "http://127.0.0.1:59999"
MODEL = "gate-model"

VERSIONS_DIR = os.path.abspath(
    os.path.join(__file__, "..", "..", "packages", "router", "alembic", "versions")
)
MIGRATION_FILE = "d1f4a9c7b2e8_account_edit_kind.py"
MIGRATION_REVISION = "d1f4a9c7b2e8"
PREVIOUS_HEAD = "c9e4a2f6d8b3"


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


def _csrf(client: TestClient) -> str:
    client.get("/servers")
    return client.cookies.get("lr_csrf") or ""


def _flash_error(html: str) -> str:
    """The error flash alone. A page-wide `in r.text` would match the tooltips on the row this test
    is about, and the Servers card has plenty of unrelated prose about unreachable engines."""
    marker = 'class="flash flash-error">'
    start = html.index(marker) + len(marker)
    return html[start:html.index("</div>", start)]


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
    """Suspend or lift an account through the REST half, as the bootstrap admin."""
    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.patch(f"/admin/api/v1/users/{user_id}", json={"is_active": active})
        assert r.status_code == 200, r.text


def _seed_server(owner_id: int, *, enabled: bool = True, tunnel_token: str | None = None) -> int:
    """A direct server with a model row, owned by `owner_id`, looking exactly like a routable one —
    so what changes when its account is parked can only be the account. `tunnel_token` makes it a
    tunnel row for the handshake assertion."""

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            srv = Server(
                owner_id=owner_id,
                name=f"gate-{uuid.uuid4().hex[:8]}",
                connect_mode=ConnectMode.tunnel if tunnel_token else ConnectMode.direct,
                engine_url=DEAD_ENGINE,
                enabled=enabled,
                tunnel_token_hash=sha256_hex(tunnel_token) if tunnel_token else None,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            sid = srv.id
            assert sid is not None
            session.add(ServerModel(server_id=sid, model_id=MODEL))
            await session.commit()
            return sid

    return asyncio.run(_go())


def _share(scope: ShareScope, server_id: int, grantee_id: int | None = None) -> None:
    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            srv = await session.get(Server, server_id)
            assert srv is not None
            srv.share_scope = scope
            session.add(srv)
            if grantee_id is not None:
                session.add(ServerUser(server_id=server_id, user_id=grantee_id))
            await session.commit()

    asyncio.run(_go())


def _raw_key(user_id: int) -> str:
    """A client key belonging to `user_id`, minted while the account is live."""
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


def _key_id(user_id: int) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            row = (await session.exec(
                select(ClientKey).where(ClientKey.user_id == user_id)
            )).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _username_of(user_id: int) -> str:
    async def _go() -> str:
        async with get_session_factory()() as session:
            row = (await session.exec(select(User).where(User.id == user_id))).first()
            assert row is not None
            return row.username

    return asyncio.run(_go())


def _token_for(user_id: int) -> str:
    """An admin API token for the account behind `user_id`, minted **by that account itself while it
    is live** — #292's posture is that a suspension does not retire the credentials an account
    already holds, and #822 is that no surface mints as another account, so the hand-out path is the
    account's own session cookie (the same one Swagger's recipe documents)."""
    username = _username_of(user_id)
    with TestClient(app) as c:
        _login(c, username, USER_PASS)
        r = c.post("/admin/api/v1/tokens", json={"name": f"t-{uuid.uuid4().hex[:6]}"})
        assert r.status_code == 201, r.text
        return r.json()["token"]


def _server_field(server_id: int, attr: str) -> object:
    async def _go() -> object:
        factory = get_session_factory()
        async with factory() as session:
            return getattr(await session.get(Server, server_id), attr)

    return asyncio.run(_go())


# A Discord-shaped webhook target that *resolves* — it is an IP literal — and dials the discard port, so
# a send attempt against it costs one refused connection and nothing else. This is the shape an account
# can genuinely store today (#955 is the question of whether it should be able to).
WEBHOOK = "http://127.0.0.1:9/api/webhooks/1234567890/a-very-secret-token"


def _add_channel(user_id: int, *, target: str = WEBHOOK) -> int:
    """Store one notification channel while the account is live, bypassing the doors, so a gate test
    starts from a row that exists and a *Send a test* button that has something to dial."""

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            row = NotifyChannel(
                user_id=user_id, provider="discord", label=f"gate-{uuid.uuid4().hex[:6]}",
                target_enc=encrypt_credential(target),
            )
            session.add(row)
            await session.commit()
            assert row.id is not None
            return row.id

    return asyncio.run(_go())


def _owned_ids(user_id: int, model: type) -> list[int]:
    """Every row of `model` this account holds — the assertion that a refusal stored nothing."""

    async def _go() -> list[int]:
        factory = get_session_factory()
        async with factory() as session:
            return [row.id for row in (
                await session.exec(select(model).where(model.user_id == user_id))
            ).all()]

    return asyncio.run(_go())


def _add_blacklist(user_id: int, server_id: int) -> int:
    """One routing exclusion stored while the account is live, bypassing the doors."""

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            row = UserBlacklist(user_id=user_id, server_id=server_id)
            session.add(row)
            await session.commit()
            assert row.id is not None
            return row.id

    return asyncio.run(_go())


def _profile_csrf(client: TestClient) -> str:
    client.get("/profile")
    return client.cookies.get("lr_csrf") or ""


def _user_field(user_id: int, attr: str) -> object:
    async def _go() -> object:
        factory = get_session_factory()
        async with factory() as session:
            return getattr(await session.get(User, user_id), attr)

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


def _principal(user_id: int) -> KeyPrincipal:
    """An inference principal for `user_id` — the same shape routing reads a resolved key into."""
    return KeyPrincipal(
        key_id=1, user_id=user_id, priority=KeyPriority.medium, privacy_mode=False, is_admin=False
    )


def _resolve(user_id: int, model: str) -> OpenAIAPIError | list[int]:
    """What routing answers for this account right now: candidate server ids, or the error."""

    async def _go() -> OpenAIAPIError | list[int]:
        factory = get_session_factory()
        async with factory() as session:
            try:
                candidates, _profile = await resolve_candidates_full(session, _principal(user_id), model)
            except OpenAIAPIError as exc:
                return exc
            return [s.id for s, _sm in candidates]

    return asyncio.run(_go())


def _eligible(user_id: int) -> list[int]:
    async def _go() -> list[int]:
        factory = get_session_factory()
        async with factory() as session:
            return [s.id for s in await authorized_servers(session, _principal(user_id))]

    return asyncio.run(_go())


@pytest.fixture
def notify_bus(monkeypatch):
    """A notification bus whose provider records everything delivered (#243's pattern).

    `emit()` only queues; delivery is the loop's pass, so a test drains the bus explicitly rather
    than waiting on the bus's poll interval.
    """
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


# --------------------------------------------------------------------------- routing gate (#142, as #292 keeps it)
def test_a_parked_owner_stops_its_own_key_and_every_grantee_with_owner_disabled():
    """Every caller of a parked fleet gets the same attributable refusal, and none of them is told
    whose account it was: the code is `owner_disabled` rather than a retryable 503, there is no
    `Retry-After`, and the message names no account (#206). Two share shapes, because a grantee under
    `all` and a grantee named on the server are different queries and both must lose the route."""
    owner_name = f"gate-own-{uuid.uuid4().hex[:8]}"
    owner = _create_user(owner_name)
    everyone = _create_user(f"gate-all-{uuid.uuid4().hex[:8]}")
    named = _create_user(f"gate-sp-{uuid.uuid4().hex[:8]}")
    shared_to_all = _seed_server(owner)
    shared_to_one = _seed_server(owner)
    _share(ShareScope.all, shared_to_all)
    _share(ShareScope.specific, shared_to_one, named)

    assert set(_resolve(owner, MODEL)) == {shared_to_all, shared_to_one}
    assert _resolve(everyone, MODEL) == [shared_to_all]
    # A server shared to everyone is shared to everybody, so the named grantee's candidate list
    # carries one public host as well as the one it was granted: two share shapes, one owner.
    assert set(_resolve(named, MODEL)) == {shared_to_all, shared_to_one}

    _set_state(owner, active=False)

    for caller in (owner, everyone, named):
        err = _resolve(caller, MODEL)
        assert isinstance(err, OpenAIAPIError), f"caller {caller} still routed, to {err}"
        assert err.status == 403, err.status
        assert err.code == OWNER_DISABLED
        assert err.err_type == "permission_error" and err.param == "model"
        assert not err.headers, "a suspension is not load, so a retry date would be a lie"
        assert owner_name not in err.message, "an inference error must not name an account (#206)"
        assert "reactivate" in err.message.lower()

    # The rows themselves are untouched: only the account moved.
    for sid in (shared_to_all, shared_to_one):
        assert _server_field(sid, "enabled") is True
        assert _server_field(sid, "status") is not ServerStatus.degraded

    _set_state(owner, active=True)
    assert set(_resolve(owner, MODEL)) == {shared_to_all, shared_to_one}
    assert _resolve(everyone, MODEL) == [shared_to_all]
    # A server shared to everyone is shared to everybody, so the named grantee's candidate list
    # carries one public host as well as the one it was granted: two share shapes, one owner.
    assert set(_resolve(named, MODEL)) == {shared_to_all, shared_to_one}


def test_a_model_with_one_retryable_host_still_answers_503_not_403():
    """#64's ordering survives the split: retrying is honest while any host could still serve, so a
    parked host alongside an engine that is merely down stays a 503 with a `Retry-After`. The caller
    is a third account, because that is who has to be told the difference — the parked host is not
    theirs to reactivate and the down one is not theirs to fix."""
    parked_owner = _create_user(f"gate-mix-{uuid.uuid4().hex[:8]}")
    down_owner = _create_user(f"gate-down-{uuid.uuid4().hex[:8]}")
    caller = _create_user(f"gate-caller-{uuid.uuid4().hex[:8]}")
    parked = _seed_server(parked_owner)
    down = _seed_server(down_owner)
    _share(ShareScope.specific, parked, caller)
    _share(ShareScope.specific, down, caller)

    async def _degrade() -> None:
        """The other host is genuinely unavailable: a health check said degraded (#32's case)."""
        factory = get_session_factory()
        async with factory() as session:
            srv = await session.get(Server, down)
            assert srv is not None
            srv.status = ServerStatus.degraded
            session.add(srv)
            await session.commit()

    asyncio.run(_degrade())
    _set_state(parked_owner, active=False)

    err = _resolve(caller, MODEL)
    assert isinstance(err, OpenAIAPIError), f"a caller of both hosts must not resolve: {err}"
    assert err.status == 503 and err.code == "model_unavailable"
    assert err.headers and "Retry-After" in err.headers

    # Parking the *last* other host is what turns the answer into 403: nothing left to retry.
    _set_state(down_owner, active=False)
    err = _resolve(caller, MODEL)
    assert isinstance(err, OpenAIAPIError) and err.status == 403 and err.code == OWNER_DISABLED
    assert _server_field(parked, "enabled") is True and _server_field(down, "enabled") is True


def test_disabling_writes_nothing_and_reactivation_restores_only_what_the_owner_had_enabled():
    """The point of removing #142's cascade, as a diff on the fleet: nothing is flipped on the way in,
    and on the way back only the servers the owner had enabled are candidates again. A server
    switched off during the suspension stays off (#194: an enable is the owner's call)."""
    owner = f"gate-rest-{uuid.uuid4().hex[:8]}"
    uid = _create_user(owner)
    on = _seed_server(uid, enabled=True)
    off = _seed_server(uid, enabled=False)
    key = _raw_key(uid)

    assert on in _eligible(uid) and off not in _eligible(uid)
    _set_state(uid, active=False)

    assert _server_field(on, "enabled") is True and _server_field(off, "enabled") is False
    assert _eligible(uid) == []

    # The owner's client key stops authenticating on this worker immediately (#168 gap 4), with the
    # generic answer: whoever holds the key is not told an account was suspended.
    with TestClient(app) as c:
        assert c.get("/v1/models", headers={"Authorization": f"Bearer {key}"}).status_code == 401

    # The owner signs in during the suspension and manages what they own.
    with TestClient(app) as c:
        _login(c, owner, USER_PASS)
        assert c.get("/keys").status_code == 200

    _set_state(uid, active=True)
    assert _eligible(uid) == [on], "a reactivation restores routing with no enable call"
    assert _server_field(off, "enabled") is False


# --------------------------------------------------------------------------- the door answers identity
def test_a_suspended_account_signs_in_and_a_deleted_one_does_not():
    """#292's posture: a suspension is a suspension, not an evaporation. The tombstone is the
    credential-inert rule, so `deleted_at` is what refuses — not `is_active`, which a suspension also
    clears. #294's self-deletion is only reachable because of this."""
    suspended = f"gate-susp-{uuid.uuid4().hex[:8]}"
    uid = _create_user(suspended)
    _set_state(uid, active=False)

    with TestClient(app) as c:
        _login(c, suspended, USER_PASS)  # asserts the 303
        assert c.get("/servers").status_code == 200
        assert c.get("/keys").status_code == 200
        assert c.get("/profile").status_code == 200
        me = c.get("/admin/api/v1/me")
        assert me.status_code == 200 and me.json()["username"] == suspended
        # The banner is on every page, or an owner reads an unchanged Servers page as a broken engine.
        assert "Your account is deactivated" in c.get("/servers").text

    deleted_name = f"gate-del-{uuid.uuid4().hex[:8]}"
    doomed = _create_user(deleted_name)
    with TestClient(app) as admin:
        _login_admin(admin)
        assert admin.delete(f"/admin/api/v1/users/{doomed}").status_code == 204

    with TestClient(app) as c:
        c.get("/login")
        r = c.post("/login", data={"username": deleted_name, "password": USER_PASS,
                                   "csrf_token": c.cookies.get("lr_csrf")},
                   follow_redirects=False)
        assert r.status_code == 401, "a tombstoned account must not sign in"
        assert c.get("/admin/api/v1/me").status_code == 401


def test_an_admin_token_keeps_resolving_for_a_suspended_account():
    """The bearer half of the same decision: identity stays, so `/me` answers; the write gates and
    administrative authority are what refuse. A deleted account answers 401, because that is the
    credential-inert rule."""
    uid = _create_user(f"gate-bearer-{uuid.uuid4().hex[:8]}")
    token = _token_for(uid)
    assert _me_status(token) == 200, "a live account's token must resolve"

    _set_state(uid, active=False)
    assert _me_status(token) == 200  # who you are is not revoked by a suspension
    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {token}"
        assert c.get("/admin/api/v1/servers").status_code == 200
        assert c.get("/admin/api/v1/users").status_code == 403

    _set_state(uid, active=True)
    assert _me_status(token) == 200


def _me_status(token: str) -> int:
    with TestClient(app) as c:
        return c.get("/admin/api/v1/me", headers={"Authorization": f"Bearer {token}"}).status_code


def test_a_deleted_account_s_token_is_inert():
    uid = _create_user(f"gate-bearer2-{uuid.uuid4().hex[:8]}")
    token = _token_for(uid)
    assert _me_status(token) == 200
    with TestClient(app) as admin:
        _login_admin(admin)
        assert admin.delete(f"/admin/api/v1/users/{uid}").status_code == 204
    assert _me_status(token) == 401


# --------------------------------------------------------------------------- writes answer state
def test_a_suspended_account_cannot_create_anything_and_every_surface_says_why():
    """One sentence on both surfaces (#292's rule that a browser and an API must not tell two stories
    about the same flag): servers, keys, profiles, a fresh tunnel credential, an enable."""
    owner = f"gate-no-create-{uuid.uuid4().hex[:8]}"
    uid = _create_user(owner)
    token = _token_for(uid)
    tunnel_sid = _seed_server(uid, tunnel_token="t-old")
    _set_state(uid, active=False)

    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {token}"
        assert c.get("/admin/api/v1/me").status_code == 200  # identity survives
        for route, body in (
            ("/admin/api/v1/servers", {"name": "nope", "engine_url": DEAD_ENGINE}),
            ("/admin/api/v1/keys", {"name": "nope"}),
            ("/admin/api/v1/virtual", {"name": "nope", "entries": []}),
        ):
            r = c.post(route, json=body)
            assert r.status_code == 403, f"{route} answered {r.status_code}: {r.text}"
            assert "deactivated" in r.json()["detail"]
        # A fresh tunnel credential is a mint, so it refuses too — and the agent's old token still
        # works (#245), which is exactly why a parked account must not be able to replace it.
        reg = c.post(f"/admin/api/v1/servers/{tunnel_sid}/regenerate-token")
        assert reg.status_code == 403 and "deactivated" in reg.json()["detail"]
        assert c.post(f"/admin/api/v1/servers/{tunnel_sid}/enable").status_code == 409

    with TestClient(app) as c:
        _login(c, owner, USER_PASS)
        for path, fields in (
            ("/servers", {"name": "nope", "engine_url": DEAD_ENGINE, "connect_mode": "direct"}),
            ("/keys", {"name": "nope"}),
            ("/virtual", {"name": "nope", "entries": ""}),
            (f"/servers/{tunnel_sid}/regenerate", {}),
        ):
            r = c.post(path, data={**fields, "csrf_token": _csrf(c)}, follow_redirects=True)
            assert "Your account is deactivated" in r.text, f"{path}: {r.text[:300]}"

    # Nothing was created by any of the refusals: one server (the seeded tunnel row), no key, no pool.
    async def _counts() -> tuple[int, int, int]:
        factory = get_session_factory()
        async with factory() as session:
            servers = await session.scalar(
                sa.select(sa.func.count()).select_from(Server).where(Server.owner_id == uid)
            )
            keys = await session.scalar(
                sa.select(sa.func.count()).select_from(ClientKey).where(ClientKey.user_id == uid)
            )
            pools = await session.scalar(
                sa.select(sa.func.count()).select_from(VirtualProfile).where(
                    VirtualProfile.owner_id == uid
                )
            )
            return int(servers or 0), int(keys or 0), int(pools or 0)

    assert asyncio.run(_counts()) == (1, 0, 0)


def test_a_parked_account_cannot_add_a_webhook_or_a_routing_exclusion_on_either_surface():
    """#956: `require_active_account` guarded these two creates on the REST side, and the Profile page's
    handlers never called `_refuse_suspended_write`, so the page was the way through — an account that
    routes nothing could still register an outbound webhook, and press *Send a test* to dial it."""
    owner = f"gate-profile-add-{uuid.uuid4().hex[:8]}"
    uid = _create_user(owner)
    token = _token_for(uid)
    sid = _seed_server(uid)
    name = str(_server_field(sid, "name"))
    chan = _add_channel(uid)
    _set_state(uid, active=False)

    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {token}"
        channel = c.post("/admin/api/v1/channels",
                         json={"provider": "discord", "label": "nope", "target": WEBHOOK})
        assert channel.status_code == 403 and "deactivated" in channel.json()["detail"]
        exclusion = c.post("/admin/api/v1/blacklist", json={"server_id": sid})
        assert exclusion.status_code == 403 and "deactivated" in exclusion.json()["detail"]

    with TestClient(app) as c:
        _login(c, owner, USER_PASS)
        csrf = _profile_csrf(c)
        for path, fields in (
            ("/profile/channels", {"provider": "discord", "label": "nope", "target": WEBHOOK}),
            # The button is the dangerous half: without the gate it dials the stored target.
            ("/profile/channels/test", {"channel_id": str(chan)}),
            ("/profile/blacklist", {"server": name}),
        ):
            r = c.post(path, data={**fields, "csrf_token": csrf}, follow_redirects=True)
            flash = _flash_error(r.text)
            assert DISABLED_ACCOUNT_REFUSAL in flash, f"{path} answered: {flash[:200]!r}"

    assert _owned_ids(uid, NotifyChannel) == [chan], "a refused channel post stored a row"
    assert _owned_ids(uid, UserBlacklist) == [], "a refused blacklist post stored a row"


def test_a_parked_account_keeps_the_page_remove_that_the_rest_route_still_refuses():
    """#292's recourse half reaches these rows too — and this pins the one door where the two surfaces
    disagree today, which #1010 has to settle. `DELETE /admin/api/v1/channels/{id}` takes
    `require_active_account`; `POST /profile/channels/remove` takes the identity dependency, as every
    other remove on this router does. Both answers are asserted, so whichever side #1010 moves turns a
    test red here rather than letting one surface drift away from the other unnoticed."""
    owner = f"gate-profile-remove-{uuid.uuid4().hex[:8]}"
    uid = _create_user(owner)
    token = _token_for(uid)
    sid = _seed_server(uid)
    keep = _add_channel(uid)
    drop = _add_channel(uid)
    exclusion = _add_blacklist(uid, sid)
    _set_state(uid, active=False)

    with TestClient(app) as c:
        _login(c, owner, USER_PASS)
        csrf = _profile_csrf(c)
        r = c.post("/profile/channels/remove", data={"channel_id": str(drop), "csrf_token": csrf},
                   follow_redirects=False)
        assert r.status_code == 303, (r.status_code, r.headers.get("location"))
        # A blacklist exclusion is its own kind of thing the account owns, and REST leaves this remove
        # open (`admin/blacklist.py` takes `require_user`), so the page must too.
        gone = c.post("/profile/blacklist/remove", data={"entry_id": str(exclusion),
                                                         "csrf_token": csrf},
                      follow_redirects=False)
        assert gone.status_code == 303, (gone.status_code, gone.headers.get("location"))

    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {token}"
        refused = c.delete(f"/admin/api/v1/channels/{keep}")
        assert refused.status_code == 403 and "deactivated" in refused.json()["detail"]

    assert _owned_ids(uid, NotifyChannel) == [keep]
    assert _owned_ids(uid, UserBlacklist) == []


def test_a_suspended_account_still_edits_hides_disables_revokes_and_deletes():
    """The recourse the ticket exists to keep: an admin flipping one flag must not strip somebody of
    control over their own machines, and must not leave a tunnel token they cannot revoke."""
    owner = f"gate-recourse-{uuid.uuid4().hex[:8]}"
    uid = _create_user(owner)
    sid = _seed_server(uid, tunnel_token="t-mine")
    _raw_key(uid)
    key_id = _key_id(uid)
    _set_state(uid, active=False)

    with TestClient(app) as c:
        _login(c, owner, USER_PASS)
        patch = c.patch(f"/admin/api/v1/servers/{sid}", json={"display_name": "still mine"})
        assert patch.status_code == 200 and patch.json()["display_name"] == "still mine"
        assert c.patch(f"/admin/api/v1/servers/{sid}", json={"share_scope": "owner"}).status_code == 200
        assert c.post(f"/admin/api/v1/servers/{sid}/disable").status_code == 200
        assert c.delete(f"/admin/api/v1/keys/{key_id}").status_code == 204
        assert c.post(f"/admin/api/v1/servers/{sid}/revoke").status_code == 200
        # Deleting their own server is theirs too — and #294's self-deletion rides the same door.
        assert c.post(f"/servers/{sid}/delete", data={"csrf_token": _csrf(c)},
                      follow_redirects=False).status_code == 303

    assert _server_field(sid, "deleted_at") is not None
    assert _user_field(uid, "is_active") is False  # they cannot reactivate themselves


def test_a_suspended_admin_keeps_its_own_pages_and_loses_the_operators_ones():
    """Administrative authority is the router's, not the account's (#292). The last-active-admin
    guard means this can never be the router's lockout, so both surfaces can refuse honestly, and the
    nav hides what the routes would answer."""
    admin_name = f"gate-admin2-{uuid.uuid4().hex[:8]}"
    uid = _create_user(admin_name, is_admin=True)
    token = _token_for(uid)
    _set_state(uid, active=False)

    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {token}"
        assert c.get("/admin/api/v1/me").status_code == 200
        assert c.get("/admin/api/v1/servers").status_code == 200
        assert c.get("/admin/api/v1/keys").status_code == 200
        for route in ("/admin/api/v1/users", "/admin/api/v1/settings", "/admin/api/v1/config"):
            r = c.get(route)
            assert r.status_code == 403, f"{route} answered {r.status_code}"
            assert "administrative authority is suspended" in r.json()["detail"]

    with TestClient(app) as c:
        _login(c, admin_name, USER_PASS)
        # #347: `/tokens` is a self-management page like Keys, not an administrative one — a parked
        # account must still reach the list of credentials it holds, because revoking is its recourse
        # (#356). Minting from it refuses; reading and revoking do not.
        for path in ("/servers", "/keys", "/tokens", "/virtual", "/profile"):
            assert c.get(path).status_code == 200, f"{path} refused a suspended admin"
        for path in ("/users", "/settings"):
            r = c.get(path, follow_redirects=True)
            assert "administrative authority is suspended" in r.text, f"{path}: {r.text[:300]}"
        page = c.get("/servers").text
        assert 'href="/users"' not in page and 'href="/settings"' not in page


def test_a_parked_account_cannot_be_handed_a_new_admin_token():
    """#822 covers #292's parked-target rule and #60's 404-for-deleted rule with one sentence: no
    surface hands a credential to another account, whatever state that account is in — the refusal
    is the rule's, not a state's, and no row is left behind either way."""
    uid = _create_user(f"gate-mint-{uuid.uuid4().hex[:8]}")
    _set_state(uid, active=False)
    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.post("/admin/api/v1/tokens", json={"name": "late", "user_id": uid})
        assert r.status_code == 403 and r.json()["detail"] == TOKEN_MINT_REFUSAL

    doomed = _create_user(f"gate-mint2-{uuid.uuid4().hex[:8]}")
    with TestClient(app) as admin:
        _login_admin(admin)
        assert admin.delete(f"/admin/api/v1/users/{doomed}").status_code == 204
        r = admin.post("/admin/api/v1/tokens", json={"name": "x", "user_id": doomed})
        assert r.status_code == 403 and r.json()["detail"] == TOKEN_MINT_REFUSAL


def test_a_parked_account_cannot_mint_an_admin_token_for_itself():
    """#356: `POST /tokens` took `require_user` while every other mint route took
    `require_active_account`, so the one account that is refused everywhere else could still add an
    unlimited number of fresh, non-expiring bearer credentials to its own parked row — and the sentence
    it was reading claimed the opposite. Minting is a create, so the gate is now the same dependency,
    stating the same sentence on both surfaces. Revoking stays open, which is the half below."""
    name = f"gate-self-mint-{uuid.uuid4().hex[:8]}"
    uid = _create_user(name)
    token = _token_for(uid)
    _set_state(uid, active=False)

    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {token}"
        assert c.get("/admin/api/v1/me").status_code == 200, \
            "identity is not what this gate takes — the parked account still knows who it is"
        r = c.post("/admin/api/v1/tokens", json={"name": "again"})
        assert r.status_code == 403, r.text
        assert r.json()["detail"] == DISABLED_ACCOUNT_REFUSAL, \
            "one sentence for a parked account, not a surface that disagrees with the rest"

    with TestClient(app) as c:
        _login(c, name, USER_PASS)
        assert c.post("/admin/api/v1/tokens", json={"name": "again"}).status_code == 403
        # The asymmetry is the posture: revoke is the lever a parked account keeps (#292's rule, and
        # `auth/deps.py` says so about its session). If this ever 403s, a suspended account is left
        # holding credentials it cannot cut.
        mine = c.get("/admin/api/v1/tokens").json()
        assert mine, "the token minted while live is still listed"
        assert c.delete(f"/admin/api/v1/tokens/{mine[0]['id']}").status_code == 204
        assert _me_status(token) == 401, "cutting it is immediate, parked or not"


# --------------------------------------------------------------------------- the router stops dialling
def test_the_health_cycle_skips_a_parked_owner_without_advancing_its_backoff():
    """#32's backoff belongs to an engine's unavailability. A suspension says nothing about the
    machine, so parking an account must not leave its fleet answering `Retry-After` after an
    administrator un-parks it — while a genuinely disabled server still grows its backoff."""
    uid = _create_user(f"gate-health-{uuid.uuid4().hex[:8]}")
    parked = _seed_server(uid)
    disabled = _seed_server(uid, enabled=False)
    _set_state(uid, active=False)

    asyncio.run(health_check_cycle())
    assert _server_field(parked, "backoff_attempt") == 0, "a suspension advanced an engine's backoff"
    assert _server_field(parked, "status") is not ServerStatus.degraded
    assert _server_field(disabled, "backoff_attempt") == 0  # not visited either: the owner is parked

    _set_state(uid, active=True)
    asyncio.run(health_check_cycle())
    assert _server_field(disabled, "backoff_attempt") == 1, "#32: a disabled server still grows"


def test_discovery_dials_nothing_for_a_parked_owner_and_refresh_answers_403():
    """A suspension is not an outage, so neither surface may claim the engine failed to answer.
    Discovery returns False before contacting anything, leaving status and cached models as they
    were, and both refresh surfaces name the account state instead of "unreachable"."""
    owner = f"gate-probe-{uuid.uuid4().hex[:8]}"
    uid = _create_user(owner)
    sid = _seed_server(uid)
    token = _token_for(uid)
    _set_state(uid, active=False)

    assert asyncio.run(discover_server(sid, force_reprobe=True)) is False
    assert _server_field(sid, "status") is not ServerStatus.degraded
    assert _server_field(sid, "engine_type") is None

    with TestClient(app) as c:
        _login_admin(c)
        r = c.post(f"/admin/api/v1/servers/{sid}/refresh")
        assert r.status_code == 403 and "deactivated" in r.json()["detail"]
        assert "does not probe" in r.json()["detail"]

    with TestClient(app) as o:
        _login(o, owner, USER_PASS)
        r = o.post(f"/servers/{sid}/refresh", data={"csrf_token": _csrf(o)}, follow_redirects=True)
        flash = _flash_error(r.text)
        assert "the account that owns" in flash and "does not probe" in flash
        assert "unreachable" not in flash, "the refusal must not blame the engine for the account"

    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {token}"
        row = c.get(f"/admin/api/v1/servers/{sid}").json()
        assert row["owner_active"] is False and row["routable"] is False


def test_a_parked_owner_s_tunnel_agent_still_connects_but_serves_nothing():
    """#245's answer, unchanged by #292: the handshake consults `deleted_at` only, so a parked
    account's agent keeps its socket and its reconnects — routing is what goes quiet, not the
    connection. Pinning the handshake's own lookup keeps this honest about which predicate it uses."""
    uid = _create_user(f"gate-tunnel-{uuid.uuid4().hex[:8]}")
    sid = _seed_server(uid, tunnel_token="t-live")
    _set_state(uid, active=False)

    assert _eligible(uid) == []

    async def _handshake() -> int | None:
        server = await _lookup_server("t-live")
        return server.id if server is not None else None

    assert asyncio.run(_handshake()) == sid, "a suspension must not cut the agent off"
    assert _server_field(sid, "tunnel_token_hash") is not None, "the token is not revoked by a suspension"


# --------------------------------------------------------------------------- record and announcement (#243 D)
def test_a_foreign_suspension_is_recorded_once_and_names_the_shared_routes(notify_bus):
    """One event per account, not one per grantee: a fleet shared with several accounts must not
    produce several notifications about one act, and the owner needs the counts and the shared
    names — and no secrets (#243 D's shape, #288's discipline)."""
    uid = _create_user(f"gate-notify-{uuid.uuid4().hex[:8]}")
    grantee_a = _create_user(f"gate-g1-{uuid.uuid4().hex[:8]}")
    grantee_b = _create_user(f"gate-g2-{uuid.uuid4().hex[:8]}")
    shared_all = _seed_server(uid)
    shared_named = _seed_server(uid)
    private = _seed_server(uid)
    _share(ShareScope.all, shared_all)
    _share(ShareScope.specific, shared_named, grantee_a)
    _share(ShareScope.specific, shared_named, grantee_b)
    _share(ShareScope.owner, private)
    _raw_key(uid)
    _raw_key(uid)

    _set_state(uid, active=False)
    assert notify_bus.drain() == 1, "one event per account, whatever the grantee count"
    event = notify_bus.events[0]
    assert isinstance(event, AccountDisabled) and event.event_name == "account_disabled"
    payload = event.payload()
    assert payload["keys"] == 2 and payload["servers"] == 3
    assert sorted(payload["shared_servers"]) == sorted(
        [str(_server_field(shared_all, "name")), str(_server_field(shared_named, "name"))]
    )
    assert "deactivated by admin" in event.headline() and ADMIN_USER in event.headline()
    assert "stopped shared routes" in event.headline()
    assert str(_server_field(private, "name")) not in event.headline(), \
        "a server nobody was sharing is not a stopped shared route"
    for text in (event.headline(), str(payload)):
        assert "sk-lr" not in text and "sha256" not in text.lower(), "a notification is not a leak"

    rows = _edit_rows(uid)
    assert rows and rows[0].kind == ACCOUNT_EDIT_KIND_DISABLED
    assert rows[0].actor_name == ADMIN_USER


def test_the_lift_is_announced_too_and_counts_only_what_actually_came_back(notify_bus):
    """The fix has to be as visible as the stop: nothing has to be re-enabled by hand, so an owner
    whose fleet starts answering again sees no action of their own in front of it unless the event
    says what came back — and the servers they switched off are not counted."""
    uid = _create_user(f"gate-lift-{uuid.uuid4().hex[:8]}")
    _seed_server(uid, enabled=True)
    _seed_server(uid, enabled=False)
    _raw_key(uid)
    _set_state(uid, active=False)
    notify_bus.drain()

    _set_state(uid, active=True)
    assert notify_bus.drain() == 1
    event = notify_bus.events[-1]
    assert isinstance(event, AccountEnabled) and event.event_name == "account_enabled"
    assert event.payload()["servers"] == 1 and event.payload()["keys"] == 1
    assert "can route again" in event.headline()
    assert _edit_rows(uid)[0].kind == ACCOUNT_EDIT_KIND_ENABLED


def test_a_self_inflicted_act_records_nothing_and_the_last_admin_cannot_be_parked(notify_bus):
    """A self-inflicted change has nobody to tell (#288's rule, kept for #292's acts) — and the
    last-active-admin guard is what makes `require_admin`'s refusal safe rather than a lockout."""
    uid = _user_id_by_name(ADMIN_USER)
    with TestClient(app) as c:
        _login_admin(c)
        r = c.patch(f"/admin/api/v1/users/{uid}", json={"is_active": False})
        assert r.status_code == 409 and "last active admin" in r.json()["detail"].lower()
    assert notify_bus.drain() == 0
    assert _edit_rows(uid) == []


def test_the_history_route_and_the_pages_word_each_act_from_the_row(notify_bus):
    """`kind` is the only thing that lets three acts read as three sentences (#285's discipline
    applied to the trail). A row that never recorded one says "act not recorded" and is not guessed
    at (#66)."""
    uid = _create_user(f"gate-history-{uuid.uuid4().hex[:8]}")
    _seed_server(uid)
    _set_state(uid, active=False)
    notify_bus.drain()

    with TestClient(app) as admin:
        _login_admin(admin)
        rows = admin.get(f"/admin/api/v1/users/{uid}/edits").json()
        assert rows[0]["kind"] == ACCOUNT_EDIT_KIND_DISABLED
        assert rows[0]["kind_label"] == "account deactivated"
        assert any("server(s)" in change for change in rows[0]["changes"])
        assert "account deactivated" in admin.get("/users").text

    async def _insert_legacy() -> None:
        """A row in the shape #288 left behind: no kind, and an actor who may since have moved."""
        factory = get_session_factory()
        async with factory() as session:
            actor = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert actor is not None and actor.id is not None
            session.add(AccountEdit(
                user_id=uid, actor_id=actor.id, actor_name="somebody", changes_json="[]",
            ))
            await session.commit()

    asyncio.run(_insert_legacy())
    assert account_edit_kind_label(None) == "act not recorded"
    assert account_edit_kind_label(ACCOUNT_EDIT_KIND_REVOCATION) == "credentials revoked"
    with TestClient(app) as admin:
        _login_admin(admin)
        rows = admin.get(f"/admin/api/v1/users/{uid}/edits").json()
        legacy = [row for row in rows if row["kind"] is None]
        assert legacy and legacy[0]["kind_label"] == "act not recorded"
        page = admin.get("/users").text
        assert "act not recorded" in page


# --------------------------------------------------------------------------- the schema half
def _migration_module():
    spec = importlib.util.spec_from_file_location(
        "account_edit_kind_migration", os.path.join(VERSIONS_DIR, MIGRATION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_revision_extends_the_chain_without_forking_it():
    module = _migration_module()
    assert module.revision == MIGRATION_REVISION
    assert module.down_revision == PREVIOUS_HEAD


def test_the_revision_adds_a_nullable_kind_and_keeps_the_history_indexes(tmp_path):
    """Round-trip on the revision's own body: a `accountedit` as #288 left it, with one legacy row.

    The column arrives nullable with no default — a default would relabel every existing #288
    revocation as an account act — and the batched copy-recreate must leave the three indexes
    #288 created serving the history query. That is why the revision does not re-assert them:
    Alembic reflects this table's own indexes and rebuilds them, and a revision that added them
    again would only put skip noise in a clean run's output (#257's rule).
    """
    module = _migration_module()
    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'history.db'}"))
    meta = MetaData()
    legacy = Table(
        "accountedit", meta,
        Column("id", Integer, primary_key=True),
        Column("user_id", Integer, nullable=False),
        Column("actor_id", Integer, nullable=False),
        Column("actor_name", String, nullable=False),
        Column("changes_json", String, nullable=False),
        Column("at", DateTime, nullable=False),
    )
    history = Index("ix_accountedit_user_at", legacy.c.user_id, legacy.c.at)
    indexes = [
        Index("ix_accountedit_actor_id", legacy.c.actor_id),
        Index("ix_accountedit_user_id", legacy.c.user_id),
        history,
    ]
    with engine.begin() as conn:
        conn.execute(CreateTable(legacy))
        for index in indexes:  # CreateTable does not emit secondary indexes
            conn.execute(CreateIndex(index))
        conn.execute(legacy.insert().values(
            id=1, user_id=1, actor_id=2, actor_name="admin", changes_json="[]",
            at=utcnow().replace(microsecond=0),
        ))

    def names(conn) -> set[str]:
        return {i["name"] for i in inspect(conn).get_indexes("accountedit")}

    with engine.connect() as conn:
        assert names(conn) == {"ix_accountedit_actor_id", "ix_accountedit_user_id",
                               "ix_accountedit_user_at"}, "the fixture is not #288's schema"
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()
        columns = {c["name"]: c for c in inspect(conn).get_columns("accountedit")}
        assert "kind" in columns
        assert columns["kind"]["nullable"] is True, "a default would rewrite existing rows"
        assert conn.execute(sa.text("SELECT kind FROM accountedit WHERE id = 1")).scalar() is None
        assert names(conn) == {"ix_accountedit_actor_id", "ix_accountedit_user_id",
                               "ix_accountedit_user_at"}, \
            "the history query lost an index to the copy-recreate"
        assert conn.execute(sa.text(
            "SELECT count(*) FROM accountedit WHERE user_id = 1 ORDER BY at DESC"
        )).scalar() == 1

        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        conn.commit()
        assert "kind" not in {c["name"] for c in inspect(conn).get_columns("accountedit")}
        assert conn.execute(sa.text("SELECT count(*) FROM accountedit")).scalar() == 1


# --------------------------------------------------------------------------- the one rule, both shapes
def test_the_predicate_says_no_to_a_row_it_cannot_read():
    """Every caller of `account_may_route` is deciding whether to *allow* something, so a row that
    cannot be read must never become an accidental yes — and a tombstone counts whatever its flag
    says, because deletion clears `is_active` and a row anonymized by hand may not."""
    assert account_may_route(None) is False
    assert account_may_route(User(username="u", password_hash="h", is_active=True)) is True
    assert account_may_route(User(username="u", password_hash="h", is_active=False)) is False
    assert account_may_route(
        User(username="u", password_hash="h", is_active=True, deleted_at=utcnow())
    ) is False


def test_the_bulk_gate_and_the_row_guard_agree_about_which_account_is_live():
    """#292's rule against two definitions, tested as an equivalence rather than asserted as a comment.

    `eligibility.inactive_owner_ids` is the SQL mirror of `account_may_route` — one query per request
    against a per-row Python check. Two ways to spell "this account is live" is how an account ends up
    routable in one path and parked in another, so every state an account can be in must read the same
    way to both, including the shape the predicate spells out for: a tombstoned row whose flag is still
    set.
    """
    live = _create_user(f"gate-eq-live-{uuid.uuid4().hex[:8]}")
    parked = _create_user(f"gate-eq-park-{uuid.uuid4().hex[:8]}")
    doomed = _create_user(f"gate-eq-del-{uuid.uuid4().hex[:8]}")
    anonymized = _create_user(f"gate-eq-half-{uuid.uuid4().hex[:8]}")
    _set_state(parked, active=False)
    with TestClient(app) as admin:
        _login_admin(admin)
        assert admin.delete(f"/admin/api/v1/users/{doomed}").status_code == 204

    async def _tombstone_without_clearing_the_flag() -> None:
        """Not reachable through the API — a delete clears both — but reachable through a hand-edited
        or future-state row, which is why the predicate names both conditions instead of one."""
        factory = get_session_factory()
        async with factory() as session:
            row = await session.get(User, anonymized)
            assert row is not None
            row.deleted_at = utcnow()
            session.add(row)
            await session.commit()

    asyncio.run(_tombstone_without_clearing_the_flag())

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            inactive = await inactive_owner_ids(session)
            for user_id in (live, parked, doomed, anonymized):
                user = await session.get(User, user_id)
                assert (user_id in inactive) is (not account_may_route(user)), \
                    f"account {user_id} is live to one shape and parked to the other"

    asyncio.run(_go())


def test_the_ticket_adds_no_setting_and_no_notification_switch():
    """Nothing in #292 is configurable: a suspension that could be switched off from Settings is not a
    suspension, and an announcement an administrator could mute from the page that performs the act is
    not an announcement (#288's and #279's reasoning, kept for #292's events).

    So the settings-count signposts stay true untouched (#242's currency assertion, asserted here
    because this ticket promised to add no field), and neither account-act event joins `_EVENT_FLAGS`.
    """
    fields, runtime = len(Settings.model_fields), len(RUNTIME_SETTINGS)
    # #293 added one field (`deleted_account_pii_retention_days`) and one boot-only secret, #322
    # added one runtime switch (`cancel_inflight_on_disconnect`), and #325 moved Gotify's URL and app
    # token from boot-only to runtime rows, so the signpost moved to (112, 89); #352 added the two
    # pin-displacement knobs, moving it to (114, 91), and #353's `ui_locale` — the interface language
    # default — took it to (115, 92), #344's eviction shadow switch to (116, 93), #334's pre-warm
    # switch with its three tuning knobs to (120, 97), #315's shared-backlog kill switch to (121, 98),
    # and #393's ruled award-order switch to (122, 99) — that last one is a default-off kill switch for
    # a ruled reversal, so it adds a field without adding a behaviour an operator gets by default.
    # #400's model-swap quiet period then took it to (123, 100): unlike a kill switch, this one is a
    # shipped behaviour change, so both numbers move. #413's on-demand benchmark took it to (126, 103)
    # — three knobs describing the *job* a benchmark runs (fixed prompt, fixed output, presses per
    # machine per day), because a benchmark is only comparable across machines if every machine is
    # asked the same question, and the only way to make that question adjustable at all is to make it
    # configurable. It adds no behaviour an operator gets by default: the button is the switch, and
    # owner-or-admin plus the idle-only rule are its guards. #381 Phase 1's rotation-lease kill switch
    # then took it to (127, 104): one field, and unlike the residency and eviction shadows it defaults
    # **on**, so a field really is a behaviour — the intervals a future rotation ceiling is chosen from
    # start being recorded the moment the image is deployed.
    # #432 took it to (128, 105): one field, `tunnel_head_timeout_s`. It is not a new behaviour but
    # the making-real of an old one — the tunnel transport waited 30 s for an engine's first byte
    # with no way to ask it for more, and this is that number as a setting, defaulting to the same
    # patience `upstream_read_timeout` already offers a direct-mode engine.
    # #439's enforcement switch with the two knobs that price a hold then took it to (131, 108), and
    # #441 rewrote what those knobs mean and added the grace boundary, to (132, 109): enforcement is
    # default-off fleet-wide and per server, so the fields add a behaviour only where an operator
    # switches both on — which is exactly the rule that lets this pair move without an operator
    # getting anything new by default.
    # #478 renamed #400's `model_swap_quiet_period_s` as `model_lease_idle_release_s` and added the
    # ceiling it never had, `model_lease_s`, taking it to (134, 110): two fields, and the runtime set
    # grows by one because the retired name left it (it is read at startup, never written) while the two
    # ruled knobs joined it.
    # #480 added the reply half of the residency slice and its floor, to (136, 112): both
    # runtime-editable, because a slice bounds a behaviour an operator has already switched on rather
    # than adding one.
    # #494 took it back to (135, 111) by *retiring* a field: `fleet_wide_queue_enabled` (#393) chose
    # between two award orders, and SPEC-P1's ladder replaced both, so there is no switch left to
    # offer. The stored row is still read at boot and logged as `setting_retired`, the same way #478
    # treats the renamed quiet period, but a retired name is not an editable setting.
    # #342's bound on how much one key may have waiting takes it back to (136, 112): the number is a
    # router-wide limit the maintainer approved as admin-tunable, so it has to be settable without a
    # restart, and the per-key exception beside it lives on the key row rather than in the registry.
    # SPEC-R1 then takes it back to (135, 111), by retirement rather than by addition: #393 comment
    # 14939 ruled the per-machine waiting cap `queue_per_server_factor` away, since after #497 a
    # waiter is any machine's to award and a depth counted per box measures which box the caller
    # walked up to. Like #494's award switch it keeps no card and takes no write — a stored row is
    # read at boot and logged as `setting_retired` — so it leaves both counts.
    # #355's chain-reconstructability shadow takes it back to (136, 112): one field, default **on**,
    # so the four facts #355's ruling has to be judged from are being recorded by default on a fleet
    # nobody can shell into. It adds no behaviour — §6.8's hard route is untouched — which is the same
    # reason #381's lease shadow and #352's flip switch each cost one field and no new card face.
    # #475's start-vs-wait shadow takes it to (137, 113): one field, default **on**, for the same reason
    # again — SPEC-Q2's blind spot can only be ruled on from a live fleet's numbers, so the instrument
    # has to be recording by default. It adds no behaviour either: `_prefer_startable`'s order is
    # #314's and this reads it, which is why it lands in the Advanced tier like the other shadows.
    # #355's acting half takes it to (138, 114): one field, default **on**, and — unlike the shadows
    # above — this one moves something, which is why it sits on its card rather than in the tier the
    # record-only instruments share. It is the rollback handle for a routing rule that is now real.
    # #513's queue rank displacement takes it to (139, 115): one field, default **on**, that moves
    # traffic — an arrival that outranks the weakest waiter now takes its place instead of being
    # refused — so it sits on the queueing card rather than in the Advanced tier, the same shape as
    # #355's re-home above. It needed no second field: the three columns a displacement writes are
    # ledger columns, not settings.
    # #632's borrower residency cap takes it to (140, 116): one field, default **on**, in the Advanced
    # tier on the residency card. It moves traffic — a machine's owner held out by another account's
    # conversation stops waiting once its cumulative held-out time reaches 20 s and goes to the
    # scheduler's queue — but it is the one residency rule that asks *who* is waiting, and it asks only
    # to cap, never to reorder, so residency itself stays owner-blind. One field and no second knob:
    # 0 turns the bound off and restores every population's behaviour from before the rule existed.
    # #664 takes it back to (139, 115) by retiring a field rather than adding one: the yield rule became
    # an AND of `conv_residency_window_s` and `conv_residency_min_replies`, so #480's upper reply
    # bound `conv_residency_slice_replies` no longer ends anything — a run that fits 20 replies inside its
    # window keeps the window. It leaves the way #494's switch and SPEC-R1's cap did: no field, no card,
    # no write, and a stored row read at boot and logged as `setting_retired`.
    # #716's `db_vacuum_interval_s` takes it back to (140, 116): one runtime field on the retention card,
    # the cadence the database file is rewritten on so deleted rows return their space. It adds no
    # behaviour an operator has to ask for — deleting has always been the job, and this is the half of it
    # that was missing — but it does move something an operator can watch, so it is a field and not a
    # shadow. `0` means the router never rewrites the file itself.
    # #452's sign-up budget takes it to (142, 118): two runtime fields on the sign-in card, the
    # submission budget for the whole router and the cap on the wait it announces. #292 itself still
    # adds nothing configurable. #793's key-lookup bound takes it to (143, 119): one more runtime
    # field on the guards card, the paste-a-key identify door's per-account cap.
    # #668's rename then takes it to (144, 119) — the new name `conv_residency_min_replies` joins the
    # runtime set as the retired one leaves it, and the field count moves because the deprecated
    # `conv_residency_slice_floor_replies` reader stays on the row so a stored value from before the
    # rename is still read at boot. #714's owner-grace gap takes it to (145, 120), #616's
    # `request_timeout_s` to (146, 121), and #381's swap-defer price test — one runtime field on the
    # warm-handoff card, the switch that lets #475's measurement decide a candidate — to (147, 122).
    # None of those three updated this pair. Keep the reason, because it is structural: this file is
    # `pytestmark = pytest.mark.slow`, so `make test-quick` — the inner loop all three ran — never
    # reaches this line. The quick set does guard the same fact, twice: `test_docs_currency.py`
    # recomputes both counts and asserts the four prose copies in the docs, and
    # `test_signup_throttle.py` hardcodes the current pair. That is why the docs moved and this copy
    # did not — the guard is not weak, it is duplicated, and the duplicate lives in the set nobody
    # runs per change (#878, which also floats a cheap quick-set check that this pair equals the
    # live counts). The numbers are current again here so the long set's copy stays worth reading.
    # #954 moves both again, to (148, 123): one runtime field on the guards card, the bound on
    # the three doors that ask a signed-in account for its password again — keyed per account like
    # #793's, because those doors are already authenticated.
    assert (fields, runtime) == (148, 123)
    repo = Path(__file__).resolve().parents[1]
    assert f"Of the {fields} settings fields, {runtime} are runtime-editable" in \
        (repo / "docs" / "deployment.md").read_text(encoding="utf-8")
    assert f"{runtime} of the {fields} settings fields" in \
        (repo / "docs" / "admin-api.md").read_text(encoding="utf-8")
    assert "account_disabled" not in _EVENT_FLAGS and "account_enabled" not in _EVENT_FLAGS


def test_the_refusal_sentences_name_the_state_and_the_recourse():
    """One sentence, both surfaces, and it has to answer three questions at once (#292): what state the
    account is in, what that state stops, and who can change it.

    The sentences carry no ticket number: #496's sweep took them off the page-adjacent copy, so the
    check is the recourse, not a pointer.
    """
    for sentence in (DISABLED_ACCOUNT_REFUSAL, DISABLED_ADMIN_REFUSAL):
        assert "deactivated" in sentence
    assert "edit, hide, disable, revoke and delete" in DISABLED_ACCOUNT_REFUSAL
    assert "admin API tokens" in DISABLED_ACCOUNT_REFUSAL, \
        "#356: the sentence has to name this mint too, or an account reading it still believes one door is open"
    assert "administrator" in DISABLED_ACCOUNT_REFUSAL
    assert "administrative authority is suspended" in DISABLED_ADMIN_REFUSAL


def test_the_documented_rules_match_the_code():
    """`docs/security.md` §4 and §2, `docs/api.md` §7 and `docs/admin-api.md` state this posture to
    operators; if the answer changes, the sentence has to change with it (#288's pattern)."""
    root = Path(__file__).resolve().parents[1]
    security = (root / "docs" / "security.md").read_text(encoding="utf-8")
    section = security.split("### What suspending an account stops, and what it does not (#292)")[1]
    assert "gate on live account state" in section
    assert "account_may_route" in section
    assert "`403 owner_disabled`" in section
    assert "without advancing the offline backoff" in section
    assert "credential-inert" in section
    assert "#294" in section  # the self-delete this door makes reachable

    api = (root / "docs" / "api.md").read_text(encoding="utf-8")
    assert "`owner_disabled` | 403" in api

    admin_api = (root / "docs" / "admin-api.md").read_text(encoding="utf-8")
    assert "No server row is touched" in admin_api
    assert "account_disabled" in admin_api and "account_enabled" in admin_api
    # #822 subsumes #292's parked-target rule: a `user_id` naming another account is refused a mint
    # for any caller whatever that account's state, with the containment sentence instead.
    assert "**must be the caller's own** (#822)" in admin_api
    assert "403` for any caller" in admin_api
    # #356's asymmetry, stated where an operator reads it: minting refuses, revoking does not.
    auth_doc = (root / "docs" / "authentication.md").read_text(encoding="utf-8")
    assert "deactivated account cannot mint" in " ".join(auth_doc.split())
    assert "`DELETE /tokens/{id}` takes\n  `require_user`" in auth_doc or "require_user" in auth_doc
    assert "Creating a server, minting a client key, creating a virtual profile, minting an admin API token" \
        in security, "the security table's refusal list must name this mint (#356)"
