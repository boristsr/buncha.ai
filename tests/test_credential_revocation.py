"""#288: a password change can retire bearer credentials too — but only when asked.

#276 made a password change evict the account's browsers, which is safe on every change: a cookie
belongs to the account holding it. An admin API token and a client key are not that browser — they
are credentials handed to scripts, agents and inference clients, and stopping them during ordinary
password hygiene breaks working programs that cannot "log in again" (a script cannot re-authenticate
itself; only the owner can mint a replacement). So the bearer half is opt-in at the moment of the
change: a checkbox, off by default.

Covers: the tick retiring pre-change credentials and the counts it reports, the unticked default
leaving them alive, the refusal wording on each credential, a credential minted afterwards working,
the rows surviving for statistics, the key cache being flushed so the acting worker stops at once,
counts ignoring already-dead credentials, a failed change writing neither hash nor stamp, the browser
half staying unconditional, a foreign reset recording and announcing itself (#243's rule) while a
self-inflicted one announces nothing, the two pages, the history route, the migration, and the docs.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy import Column, DateTime, Integer, MetaData, String, Table, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateTable
from sqlmodel import SQLModel, select

from buncha_ai.auth.keys import _CACHE_TTL
from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import AccountEdit, AdminApiToken, ClientKey, User, utcnow
from buncha_ai.notify import CredentialsInvalidatedByAdmin
from buncha_ai.notify.manager import NotificationManager
from buncha_ai.security import sha256_hex

# Long set (#354): 10.0 s measured — each test pays real argon2 hashing for accounts and sign-ins.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
VERSIONS_DIR = os.path.abspath(
    os.path.join(__file__, "..", "..", "packages", "router", "alembic", "versions")
)
MIGRATION_FILE = "fa7b2c9e4d15_credential_revocation_and_account_edit.py"
MIGRATION_REVISION = "fa7b2c9e4d15"
PREVIOUS_HEAD = "f9b4d6e0a2c3"


# --------------------------------------------------------------------------- harness
def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": username, "password": password,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _login_as_admin(client: TestClient) -> None:
    _login(client, ADMIN_USER, ADMIN_PASS)


def _csrf(client: TestClient) -> str:
    return client.cookies.get("lr_csrf") or ""


# The password each account was created with, by id. `_token_for` needs it to sign in as the account
# and mint its own token, because #822 closed the hand-out path: no surface mints as another account,
# admins included. Recorded here rather than passed to `_token_for` so the callers keep reading as
# "create a user, then mint its token" instead of threading a password through eleven of them.
_PASSWORDS: dict[int, str] = {}


def _create_user(username: str, password: str) -> int:
    with TestClient(app) as admin:
        _login_as_admin(admin)
        created = admin.post(
            "/admin/api/v1/users", json={"username": username, "password": password}
        )
        assert created.status_code in (200, 201), created.text
        uid = created.json()["id"]
        _PASSWORDS[uid] = password
        return uid


def _patch(user_id: int, payload: dict, *, password: str = ADMIN_PASS) -> dict:
    """`PATCH /users/{id}` as the bootstrap admin, returning the response body."""
    with TestClient(app) as admin:
        _login(admin, ADMIN_USER, password)
        r = admin.patch(f"/admin/api/v1/users/{user_id}", json=payload)
        assert r.status_code == 200, r.text
        if isinstance(payload.get("password"), str):
            # `_token_for` signs in as the account, so the registry has to follow a password change
            # rather than keep the one the account was created with.
            _PASSWORDS[user_id] = payload["password"]
        return r.json()


def _me_id(client: TestClient) -> int:
    return client.get("/admin/api/v1/me").json()["id"]


def _raw_key(user_id: int) -> str:
    """A client key belonging to `user_id`, created directly so its owner is not the admin."""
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


def _key_error(raw: str) -> dict:
    with TestClient(app) as c:
        return c.get("/v1/models", headers={"Authorization": f"Bearer {raw}"}).json()["error"]


def _token_for(user_id: int) -> str:
    """Mint an admin API token for the account behind `user_id`, **by that account itself**.

    #822 closed the hand-out path this helper used to take: no surface mints a token as another
    account, the bootstrap admin included, so the admin signing in and passing `user_id` is now a 403.
    The account signs in on its own session and mints for itself (`POST /admin/api/v1/tokens` with no
    `user_id`), which is the same route `test_account_disable_gate.py` and `test_account_self_delete.py`
    were updated to, and the token still authenticates as that account — which is what every test here
    reads back.
    """
    username = _username_of(user_id)
    password = _PASSWORDS.get(user_id)
    assert password is not None, f"no password recorded for user {user_id}"
    with TestClient(app) as c:
        _login(c, username, password)
        created = c.post(
            "/admin/api/v1/tokens", json={"name": f"t-{uuid.uuid4().hex[:6]}"}
        )
        assert created.status_code == 201, created.text
        return created.json()["token"]


def _username_of(user_id: int) -> str:
    async def _go() -> str:
        async with get_session_factory()() as session:
            row = (await session.exec(select(User).where(User.id == user_id))).first()
            assert row is not None, f"no user {user_id}"
            return row.username

    return asyncio.run(_go())


def _token_status(token: str) -> int:
    with TestClient(app) as c:
        return c.get("/admin/api/v1/me", headers={"Authorization": f"Bearer {token}"}).status_code


def _token_detail(token: str) -> str:
    with TestClient(app) as c:
        r = c.get("/admin/api/v1/me", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 401
        return r.json()["detail"]


def _stamp(user_id: int, column: str) -> datetime | None:
    async def _go() -> datetime | None:
        factory = get_session_factory()
        async with factory() as session:
            user = await session.get(User, user_id)
            assert user is not None
            return getattr(user, column)

    return asyncio.run(_go())


def _keys_of(user_id: int) -> list[ClientKey]:
    async def _go() -> list[ClientKey]:
        factory = get_session_factory()
        async with factory() as session:
            return list((await session.exec(
                select(ClientKey).where(ClientKey.user_id == user_id)
            )).all())

    return asyncio.run(_go())


def _token_row(token: str) -> AdminApiToken:
    async def _go() -> AdminApiToken:
        factory = get_session_factory()
        async with factory() as session:
            row = (await session.exec(
                select(AdminApiToken).where(AdminApiToken.token_hash == sha256_hex(token))
            )).first()
            assert row is not None
            return row

    return asyncio.run(_go())


def _expire_token(token: str) -> None:
    """Backdate a token's expiry (#60) so it is already dead before a revocation stamp."""
    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            row = (await session.exec(
                select(AdminApiToken).where(AdminApiToken.token_hash == sha256_hex(token))
            )).first()
            assert row is not None
            row.expires_at = utcnow() - timedelta(days=1)
            session.add(row)
            await session.commit()

    asyncio.run(_go())


def _revoke_key(key_id: int) -> None:
    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            row = await session.get(ClientKey, key_id)
            assert row is not None
            row.revoked_at = utcnow()
            session.add(row)
            await session.commit()

    asyncio.run(_go())


def _edit_rows(user_id: int) -> list[AccountEdit]:
    async def _go() -> list[AccountEdit]:
        factory = get_session_factory()
        async with factory() as session:
            return list((await session.exec(
                select(AccountEdit).where(AccountEdit.user_id == user_id)
                .order_by(AccountEdit.at.desc(), AccountEdit.id.desc())
            )).all())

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


# --------------------------------------------------------------------------- the opt-in switch
def test_unticked_leaves_tokens_and_keys_working():
    """The default, which is the whole point of the ticket: password hygiene must not break clients.

    Without this assertion the feature could ship as unconditional revocation and every test that only
    checks the ticked path would still pass.
    """
    uname = f"unticked-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "hygiene-pass-1")
    key = _raw_key(uid)
    token = _token_for(uid)

    body = _patch(uid, {"password": "hygiene-pass-2"})

    assert body["tokens_invalidated"] is None and body["keys_invalidated"] is None
    assert _stamp(uid, "credentials_invalidated_at") is None
    assert _key_status(key) == 200, "an unticked reset stopped an inference client's key"
    assert _token_status(token) == 200, "an unticked reset stopped an agent's admin token"
    assert _edit_rows(uid) == [], "an unticked reset recorded a revocation"


def test_ticked_retires_every_credential_issued_before_the_change():
    """The headline: ticked stops a pre-existing token and key, and says how many of each."""
    uname = f"ticked-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "leak-pass-1")
    key = _raw_key(uid)
    token = _token_for(uid)

    body = _patch(uid, {"password": "leak-pass-2", "require_reauthentication": True})

    assert body["tokens_invalidated"] == 1 and body["keys_invalidated"] == 1
    assert _stamp(uid, "credentials_invalidated_at") is not None
    assert _key_status(key) == 401, "a ticked reset left a pre-change client key working"
    assert _token_status(token) == 401, "a ticked reset left a pre-change admin token working"


def test_the_refused_token_says_what_to_do_and_the_refused_key_stays_generic():
    """A caller holding a token that once worked needs the mint route, not a mystery.

    The key's answer must stay the generic one: a door that announces "this key was revoked" to
    whoever presents it is a revocation oracle for guesses that land on a real hash.
    """
    uname = f"detail-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "detail-pass-1")
    key = _raw_key(uid)
    token = _token_for(uid)
    _patch(uid, {"password": "detail-pass-2", "require_reauthentication": True})

    assert "/admin/api/v1/tokens" in _token_detail(token)

    error = _key_error(key)
    assert error["code"] == "invalid_api_key"
    assert "revoked" not in error["message"].lower()
    assert "invalidated" not in error["message"].lower()


def test_a_credential_minted_after_the_change_works():
    """The stamp is a cut-off, not a freeze: re-minting is the recovery the refusal points at."""
    uname = f"remint-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "remint-pass-1")
    _patch(uid, {"password": "remint-pass-2", "require_reauthentication": True})

    assert _token_status(_token_for(uid)) == 200
    assert _key_status(_raw_key(uid)) == 200


def test_nothing_is_deleted_the_rows_survive_for_statistics():
    """#168's reason for keeping revoked keys: the credential stops, its history does not."""
    uname = f"survive-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "survive-pass-1")
    _raw_key(uid)
    _patch(uid, {"password": "survive-pass-2", "require_reauthentication": True})

    rows = _keys_of(uid)
    assert len(rows) == 1, "a retired key was deleted"
    assert rows[0].revoked_at is None, "the revocation reused `revoked_at`, which means something else"
    with TestClient(app) as admin:
        _login_as_admin(admin)
        listed = admin.get("/admin/api/v1/keys").json()
        assert [k for k in listed if k["id"] == rows[0].id], "a retired key vanished from the list"


def test_the_key_cache_is_evicted_so_the_acting_worker_stops_at_once():
    """A key resolves through a ≤60 s cache (#168's pattern): a ticked box must not keep serving it.

    #449 changed the shape of the eviction, not this promise: the path drops *this account's* cached
    principals instead of discarding the cache, so the acting worker still stops on the next call while
    another account's cached key keeps the database read it already paid for.
    `tests/test_key_cache_scope.py` is the witness for the other half.

    The key is used first so it is definitely cached, then the reset happens, then it is used again in
    the same process — with the flush the refusal is immediate rather than up to a minute later.
    """
    uname = f"cache-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "cache-pass-1")
    key = _raw_key(uid)
    assert _key_status(key) == 200  # populates the process-local cache

    _patch(uid, {"password": "cache-pass-2", "require_reauthentication": True})

    assert _key_status(key) == 401, "the acting worker kept a retired key for up to 60 seconds"


def test_the_counts_ignore_credentials_that_were_already_dead():
    """A revoked key and an expired token are refused by their own rules, so they are not revoked now.

    Overstating the numbers makes an operator believe the tick did more than it did.
    """
    uname = f"counts-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "counts-pass-1")
    dead_token = _token_for(uid)
    _expire_token(dead_token)
    key = _raw_key(uid)
    _revoke_key(_keys_of(uid)[0].id)

    body = _patch(uid, {"password": "counts-pass-2", "require_reauthentication": True})
    assert body["tokens_invalidated"] == 0 and body["keys_invalidated"] == 0, (
        "the counts included credentials the tick did not stop"
    )
    assert _token_status(dead_token) == 401  # expired, as it already was (#60)
    assert _key_status(key) == 401  # revoked, as it already was (#168)


def test_a_refused_token_is_not_stamped_as_used():
    """Refusing a retired token must not record a `last_used_at`: no request ever authenticated."""
    uname = f"lastused-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "lastused-pass-1")
    token = _token_for(uid)
    before = _token_row(token).last_used_at
    _patch(uid, {"password": "lastused-pass-2", "require_reauthentication": True})

    assert _token_status(token) == 401
    assert _token_row(token).last_used_at == before


def test_resetting_your_own_password_retires_your_own_token_too():
    """Ticked means *all* bearer credentials, including the caller's, and the refusal says why.

    The caller's session cookie is unaffected by the stamp — #276 signs it out for its own reason —
    so this is the only additional thing that changes for the caller. The password is restored after,
    because the bootstrap admin is the fixture every other test in this file signs in with.
    """
    with TestClient(app) as admin:
        _login_as_admin(admin)
        token = admin.post("/admin/api/v1/tokens", json={"name": "own-288"}).json()["token"]
        assert _token_status(token) == 200
        uid = _me_id(admin)

        r = admin.patch(f"/admin/api/v1/users/{uid}", json={
            "password": "own-reset-288", "require_reauthentication": True,
        })
        assert r.status_code == 200
        assert r.json()["tokens_invalidated"] >= 1
        assert _token_status(token) == 401, "the tick left the caller's own token alive"
        assert "/admin/api/v1/tokens" in _token_detail(token)
        assert _edit_rows(uid) == [], "a self-inflicted revocation named an actor to nobody"

    _patch(uid, {"password": ADMIN_PASS}, password="own-reset-288")


def test_a_failed_change_writes_neither_hash_nor_stamp():
    """The wrong current password must leave the account exactly as it was, in both halves."""
    uname = f"failed-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "right-pass-1")
    key = _raw_key(uid)

    with TestClient(app) as c:
        _login(c, uname, "right-pass-1")
        r = c.post("/profile/password", data={
            "current_password": "wrong-pass", "new_password": "new-pass-123",
            "confirm_password": "new-pass-123", "require_reauthentication": "on",
            "csrf_token": _csrf(c),
        }, follow_redirects=False)
        assert r.status_code == 422

    assert _stamp(uid, "credentials_invalidated_at") is None
    assert _stamp(uid, "sessions_invalidated_at") is None
    assert _key_status(key) == 200
    with TestClient(app) as c:
        _login(c, uname, "right-pass-1")  # the old password still works


def test_require_reauthentication_without_a_password_is_refused():
    """A caller that asked for reauthentication must not get a 200 that revoked nothing."""
    uid = _create_user(f"flagonly-{uuid.uuid4().hex[:8]}", "flag-pass-1")
    with TestClient(app) as admin:
        _login_as_admin(admin)
        r = admin.patch(f"/admin/api/v1/users/{uid}", json={"require_reauthentication": True})
        assert r.status_code == 422
        assert "password" in r.json()["detail"]
    assert _stamp(uid, "credentials_invalidated_at") is None


# --------------------------------------------------------------------------- browsers die either way
def test_the_browser_half_is_unconditional_whether_or_not_the_box_is_ticked():
    """#276 and #288 are independent: the tick adds credentials, it never weakens the session half.

    Without this, `require_reauthentication` could be read as "choose what a password change revokes".
    """
    for ticked in (False, True):
        uname = f"browser-{ticked}-{uuid.uuid4().hex[:8]}"
        uid = _create_user(uname, "browser-pass-1")
        with TestClient(app) as other:
            _login(other, uname, "browser-pass-1")
            copied = other.cookies.get("lr_session")

        payload = {"password": "browser-pass-2"}
        if ticked:
            payload["require_reauthentication"] = True
        _patch(uid, payload)

        assert _stamp(uid, "sessions_invalidated_at") is not None, (
            f"the browser half stopped working when ticked={ticked}"
        )
        with TestClient(app) as replayed:
            replayed.cookies.set("lr_session", copied, path="/")
            assert replayed.get("/admin/api/v1/me").status_code == 401, (
                f"a pre-change cookie survived, ticked={ticked}"
            )


def test_the_profile_checkbox_is_off_by_default_and_reports_what_it_stopped():
    """The form a user actually clicks: unchecked stops nothing extra, ticked reports the counts."""
    uname = f"profile-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "profile-pass-1")
    key = _raw_key(uid)

    with TestClient(app) as c:
        _login(c, uname, "profile-pass-1")
        page = c.get("/profile").text
        assert "Require all clients to log in again" in page
        assert 'name="require_reauthentication"' in page
        assert "checked" not in page.split('name="require_reauthentication"')[1][:120], (
            "the box ships ticked"
        )

        r = c.post("/profile/password", data={
            "current_password": "profile-pass-1", "new_password": "profile-pass-2",
            "confirm_password": "profile-pass-2", "csrf_token": _csrf(c),
        }, follow_redirects=False)
        assert r.status_code == 303
        assert "Invalidated" not in c.get("/profile").text  # the flash must not claim a revocation
        assert _stamp(uid, "credentials_invalidated_at") is None
        assert _key_status(key) == 200

    with TestClient(app) as c:
        _login(c, uname, "profile-pass-2")
        r = c.post("/profile/password", data={
            "current_password": "profile-pass-2", "new_password": "profile-pass-3",
            "confirm_password": "profile-pass-3", "require_reauthentication": "on",
            "csrf_token": _csrf(c),
        }, follow_redirects=False)
        assert r.status_code == 303
        flash = c.get("/profile").text  # signed out, so this lands on the sign-in page
        assert "Invalidated 1 client key" in flash
        assert "60 seconds" in flash  # the cache window, so a client still working is explained
        assert _key_status(key) == 401


# --------------------------------------------------------------------------- somebody else's account
def test_a_foreign_revocation_is_recorded_and_announced_with_the_counts(notify_bus):
    """#243's answer D applied to an account: stopping another account's scripts is an act with
    somebody else's blast radius, so it names the actor, stores the fact, and notifies the owner."""
    uname = f"foreign-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "foreign-pass-1")
    _raw_key(uid)
    token = _token_for(uid)

    body = _patch(uid, {"password": "foreign-pass-2", "require_reauthentication": True})
    assert body["tokens_invalidated"] == 1 and body["keys_invalidated"] == 1
    notify_bus.drain()

    events = [e for e in notify_bus.events if isinstance(e, CredentialsInvalidatedByAdmin)]
    assert len(events) == 1, "a foreign revocation notified nobody"
    event = events[0]
    assert event.username == uname
    assert event.actor_name == ADMIN_USER
    assert event.payload()["tokens"] == 1 and event.payload()["keys"] == 1
    assert "1 admin token" in event.headline() and ADMIN_USER in event.headline()

    rows = _edit_rows(uid)
    assert len(rows) == 1 and rows[0].actor_name == ADMIN_USER
    assert "1 admin API token(s)" in rows[0].changes_json
    assert "1 client key(s)" in rows[0].changes_json
    assert sha256_hex(token) not in rows[0].changes_json  # no credential material on a history row
    assert "sk-lr-" not in rows[0].changes_json


def test_an_unticked_reset_of_another_account_notifies_nothing(notify_bus):
    """A reset that stops only browsers is not an act with a blast radius (#276's rule), so #243's
    announcement must not fire — otherwise every routine reset spams an owner."""
    uname = f"quiet-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "quiet-pass-1")
    _raw_key(uid)

    _patch(uid, {"password": "quiet-pass-2"})
    notify_bus.drain()

    assert [e for e in notify_bus.events if isinstance(e, CredentialsInvalidatedByAdmin)] == []
    assert _edit_rows(uid) == []


def test_the_history_route_lists_revocations_newest_first_and_is_empty_normally():
    """`GET /users/{id}/edits`: the act has to be readable after the fact, and absence is the norm."""
    uname = f"history-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "history-pass-1")

    with TestClient(app) as admin:
        _login_as_admin(admin)
        empty = admin.get(f"/admin/api/v1/users/{uid}/edits")
        assert empty.status_code == 200 and empty.json() == []

    _patch(uid, {"password": "history-pass-2", "require_reauthentication": True})
    _raw_key(uid)
    _patch(uid, {"password": "history-pass-3", "require_reauthentication": True})

    with TestClient(app) as admin:
        _login_as_admin(admin)
        rows = admin.get(f"/admin/api/v1/users/{uid}/edits").json()
        assert len(rows) == 2, "a revocation was missing from the history"
        assert rows[0]["at"] >= rows[1]["at"], "not newest first"
        assert rows[0]["actor_name"] == ADMIN_USER
        assert rows[0]["changes"] == [
            "invalidated 0 admin API token(s) and 1 client key(s) issued before the reset"
        ]
        assert rows[1]["changes"] == [
            "invalidated 0 admin API token(s) and 0 client key(s) issued before the reset"
        ]
        assert not any(k.startswith("sk-lr-") or len(k) == 64 for k in rows[0]["changes"])

    with TestClient(app) as c:  # an ordinary account cannot read another's history
        _login(c, uname, "history-pass-3")
        assert c.get(f"/admin/api/v1/users/{uid}/edits").status_code == 403


def test_a_hand_edited_history_row_stays_readable():
    """`changes_json` is read defensively: a row nobody wrote with JSON must not break the history."""
    uname = f"hand-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "hand-pass-1")
    _patch(uid, {"password": "hand-pass-2", "require_reauthentication": True})

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            row = (await session.exec(
                select(AccountEdit).where(AccountEdit.user_id == uid)
            )).first()
            assert row is not None
            row.changes_json = "not json at all"
            session.add(row)
            await session.commit()

    asyncio.run(_go())
    with TestClient(app) as admin:
        _login_as_admin(admin)
        rows = admin.get(f"/admin/api/v1/users/{uid}/edits").json()
        assert rows[0]["changes"] == ["not json at all"]


# --------------------------------------------------------------------------- what the pages say
def test_the_users_page_marks_an_account_whose_credentials_were_revoked():
    """The act that stops other people's programs is visible where the account is managed."""
    uname = f"badge-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "badge-pass-1")

    def _row_of(page: str) -> str:
        """The table row for this account — other accounts on the page may already be revoked."""
        rows = [r for r in page.split("<tr>") if f"/users/{uid}/toggle-active" in r]
        assert len(rows) == 1, f"expected exactly one row for user {uid}"
        return rows[0]

    with TestClient(app) as admin:
        _login_as_admin(admin)
        assert "credentials revoked" not in _row_of(admin.get("/users").text)

    _patch(uid, {"password": "badge-pass-2", "require_reauthentication": True})

    with TestClient(app) as admin:
        _login_as_admin(admin)
        row = _row_of(admin.get("/users").text)
        assert "credentials revoked" in row
        assert ADMIN_USER in row  # the tooltip names who did it
        assert f"/users/{uid}/toggle-active" in row  # the row is still there, just annotated


def test_the_revoked_account_reads_it_on_the_profile_page_after_signing_in():
    """The sign-out lands the owner on the profile page; the notification may have gone nowhere."""
    uname = f"notice-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "notice-pass-1")
    _raw_key(uid)

    with TestClient(app) as c:
        _login(c, uname, "notice-pass-1")
        assert "invalidated this account's" not in c.get("/profile").text

    _patch(uid, {"password": "notice-pass-2", "require_reauthentication": True})

    with TestClient(app) as c:
        _login(c, uname, "notice-pass-2")
        page = c.get("/profile").text
        assert "invalidated this account's" in page
        assert ADMIN_USER in page
        assert "POST /admin/api/v1/tokens" in page  # tells them what to re-mint


def test_an_unticked_reset_leaves_the_profile_page_quiet():
    """A reset that only signs browsers out must not read as a revocation on the owner's page."""
    uname = f"plain-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "plain-pass-1")
    _patch(uid, {"password": "plain-pass-2"})
    with TestClient(app) as c:
        _login(c, uname, "plain-pass-2")
        assert "invalidated this account's" not in c.get("/profile").text


# --------------------------------------------------------------------------- the migration
def test_the_model_adds_the_column_and_the_history_table():
    """The stamp is nullable and un-defaulted; the history table is additive."""
    column = SQLModel.metadata.tables["user"].columns["credentials_invalidated_at"]
    assert column.nullable is True
    assert column.default is None and column.server_default is None

    edit = SQLModel.metadata.tables["accountedit"]
    assert {"user_id", "actor_id", "actor_name", "changes_json", "at"} <= set(edit.columns.keys())
    assert edit.columns["changes_json"].nullable is False


def test_the_ticket_adds_no_setting():
    """The option belongs to the one form that changes a password, not to the settings surface — so
    the field-count signposts (`docs/deployment.md`, `docs/admin-api.md`) must not move in this commit.
    """
    settings = get_settings()
    assert not hasattr(settings, "require_reauthentication")
    assert not hasattr(settings, "credentials_invalidated")


def test_the_revision_extends_the_chain_without_forking_it():
    revisions = {}
    for path in Path(VERSIONS_DIR).glob("*.py"):
        source = path.read_text()
        revision = re.search(r"^revision(?:: str)? = ['\"](.+?)['\"]", source, re.M)
        down = re.search(r"^down_revision(?:: [^=]+)? = ['\"](.+?)['\"]", source, re.M)
        assert revision is not None, f"{path.name} declares no revision"
        revisions[revision.group(1)] = down.group(1) if down else None

    assert revisions[MIGRATION_REVISION] == PREVIOUS_HEAD
    referenced = set(revisions.values())
    heads = [r for r in revisions if r not in referenced]
    assert len(heads) == 1, f"expected one head, found {heads}"


def test_a_database_written_before_the_upgrade_gets_no_revocation(tmp_path):
    """Round-trip on the migration's own body: an existing `user` table and no history table.

    Nothing may be revoked by the upgrade, so every existing account must read back as no cut-off and
    the new table must start empty; the stamped value must round-trip, and downgrade must remove both.
    """
    spec = importlib.util.spec_from_file_location(
        "credential_revocation_migration", os.path.join(VERSIONS_DIR, MIGRATION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'accounts.db'}"))
    legacy = Table(
        "user", MetaData(),
        Column("id", Integer, primary_key=True),
        Column("username", String, nullable=False),
        Column("password_hash", String, nullable=False),
        Column("sessions_invalidated_at", DateTime),
    )
    with engine.begin() as conn:
        conn.execute(CreateTable(legacy))
        conn.execute(legacy.insert().values(
            id=1, username="someone", password_hash="h", sessions_invalidated_at=None
        ))

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()

    with engine.connect() as conn:
        assert "credentials_invalidated_at" in [
            c["name"] for c in inspect(conn).get_columns("user")
        ]
        assert conn.execute(sa.text(
            "SELECT credentials_invalidated_at FROM user WHERE id = 1"
        )).scalar() is None, "the upgrade revoked an existing account's credentials"

        assert "accountedit" in inspect(conn).get_table_names()
        assert conn.execute(sa.text("SELECT count(*) FROM accountedit")).scalar() == 0

        when = utcnow().replace(microsecond=0)
        stamp = when.isoformat(sep=" ")
        conn.execute(sa.text(
            "UPDATE user SET credentials_invalidated_at = :ts WHERE id = 1"
        ), {"ts": stamp})
        conn.execute(sa.text(
            "INSERT INTO accountedit (user_id, actor_id, actor_name, changes_json, at)"
            " VALUES (1, 1, 'admin', '[]', :ts)"
        ), {"ts": stamp})
        conn.commit()
        assert conn.execute(sa.text(
            "SELECT credentials_invalidated_at FROM user WHERE id = 1"
        )).scalar() == stamp

        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        conn.commit()
        assert "credentials_invalidated_at" not in [
            c["name"] for c in inspect(conn).get_columns("user")
        ]
        assert "accountedit" not in inspect(conn).get_table_names()


# --------------------------------------------------------------------------- what the docs promise
def test_the_cache_window_the_docs_promise_is_the_codes_number():
    """`docs/security.md` promises ≤60 s for *other* workers, so the number is pinned on both sides.

    The acting worker refuses immediately because the change path flushes the cache; every other
    worker of a multi-worker deployment is bounded by this TTL. If the TTL grew without the sentence
    being widened, the guide would be promising a window the code no longer keeps (#168's rule).
    """
    assert _CACHE_TTL == 60.0
    security = (Path(__file__).resolve().parents[1] / "docs" / "security.md").read_text()
    section = security.split(
        "### Retiring tokens and inference keys too — only on request (#288)"
    )[1].split("### ")[0]
    prose = " ".join(section.split())  # the guide is wrapped, so compare it unwrapped
    assert "60-second cache" in prose
    assert "Other workers of a multi-worker deployment stay bounded by that TTL" in prose

    template = (
        Path(__file__).resolve().parents[1]
        / "packages" / "router" / "src" / "buncha_ai" / "templates" / "profile.html"
    ).read_text()
    assert "up to 60 seconds" in template  # the hint says the same thing to the person ticking it


def test_the_documented_rules_match_the_code():
    """`docs/security.md` §2, `docs/admin-api.md` and `docs/api.md` state these rules to operators."""
    root = Path(__file__).resolve().parents[1]
    security = (root / "docs" / "security.md").read_text()
    section = security.split(
        "### Retiring tokens and inference keys too — only on request (#288)"
    )[1]
    assert "credentials_invalidated_at" in section
    assert "Require all clients to log in again" in section
    assert "auth/deps.py" in section and "auth/keys.py" in section
    assert "evict_user_keys" in section  # #449: the eviction names the account, not the whole cache
    assert "accountedit" in section
    assert "GET /admin/api/v1/users/{id}/edits" in section
    assert "BUNCHA_AI_SESSION_EPOCH" in section  # the deliberate absence of a boot-time equivalent

    admin_api = (root / "docs" / "admin-api.md").read_text()
    rest = admin_api.split("- **`require_reauthentication`")[1]
    users_section = rest.split("### Invite codes")[0]
    assert "422" in users_section and "tokens_invalidated" in users_section
    assert "keys_invalidated" in users_section
    assert "60 s TTL" in users_section  # the multi-worker caveat, stated where the route is
    assert "No credential material is ever reported" in users_section

    api = (root / "docs" / "api.md").read_text()
    assert "#288" in api.split("invalid_api_key")[1][:400]
