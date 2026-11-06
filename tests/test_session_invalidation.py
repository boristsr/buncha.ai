"""#276: a password change revokes the browser sessions issued before it.

Changing a password used to change only the hash, so the step an operator or a locked-out user takes
to evict someone holding a copied cookie did nothing: the cookie's payload is `{uid, ep}`, its
signature is still valid, and the epoch is router-wide — bumping it to evict one attacker signs every
other operator out. The narrower lever is `user.sessions_invalidated_at`, stamped on both password
paths (and on reactivation, which would otherwise revive the cookie that motivated the deactivation)
and compared in `auth/deps.py` against the cookie's own issue stamp.

Covers: the migration and its round-trip, the two paths refusing an old cookie, a fresh sign-in
surviving the change, the precision that makes that possible, another account being untouched,
deactivation and reactivation, the epoch lever still working on top of it, the credentials a password
change deliberately does *not* retire (#288's opt-in checkbox), the login-time rehash that must not
stamp, and the docs that state the rules.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import cast

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner
from pwdlib.hashers.argon2 import Argon2Hasher
from sqlalchemy import Column, Integer, MetaData, String, Table, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateTable
from sqlmodel import SQLModel

from llm_router.auth.serializers import session_serializer
from llm_router.auth.session_epoch import bump_session_epoch, current_epoch
from llm_router.auth.sessions import SESSION_COOKIE, create_session_token, read_session_cookie
from llm_router.db import get_session_factory
from llm_router.main import app
from llm_router.models import ClientKey, KeyPriority, User, utcnow
from llm_router.security import sha256_hex

# Long set (#354): 5.3 s measured — each test pays real argon2 hashing for accounts and sign-ins.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
VERSIONS_DIR = os.path.abspath(
    os.path.join(__file__, "..", "..", "packages", "router", "alembic", "versions")
)
MIGRATION_FILE = "f9b4d6e0a2c3_user_sessions_invalidated_at.py"
MIGRATION_REVISION = "f9b4d6e0a2c3"
PREVIOUS_HEAD = "f8a2c5d9b3e1"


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
    return client.cookies.get("lr_csrf")


def _signed_in(client: TestClient) -> bool:
    """Whether this client's cookie still resolves to an account."""
    return client.get("/admin/api/v1/me").status_code == 200


def _copied_cookie(client: TestClient) -> str:
    """The session cookie a browser holds — the thing an attacker would have copied."""
    return client.cookies.get(SESSION_COOKIE)


def _replay(client: TestClient, cookie: str) -> None:
    """Send a cookie captured from another browser, as that other browser would."""
    client.cookies.set(SESSION_COOKIE, cookie, path="/")


def _flash(client: TestClient, path: str) -> str:
    """The page a 303 lands on: the flash message is rendered there, not on the redirect."""
    return client.get(path).text


def _flash_text(client: TestClient, path: str) -> str:
    """The flash element alone, not the whole page.

    The Users page carries unrelated prose — the invite card says expired codes stay listed — so a
    page-wide `in .text` matches whatever the page happens to discuss. The account-state messages are
    about a session expiring, so the assertion has to read the message and not the neighbourhood.
    """
    html = client.get(path).text
    marker = '<div class="flash flash-'
    start = html.rindex(marker)  # last: the account-state banner renders before the flash
    end = html.index("</div>", start)
    return html[start + len(marker):end]


def _create_user(username: str, password: str) -> int:
    with TestClient(app) as admin:
        _login_as_admin(admin)
        created = admin.post(
            "/admin/api/v1/users", json={"username": username, "password": password}
        )
        assert created.status_code in (200, 201), created.text
        return created.json()["id"]


def _patch_user(user_id: int, payload: dict) -> None:
    with TestClient(app) as admin:
        _login_as_admin(admin)
        r = admin.patch(f"/admin/api/v1/users/{user_id}", json=payload)
        assert r.status_code == 200, r.text


def _stamp(user_id: int) -> datetime | None:
    """The stored cut-off (#276), read straight from the row."""

    async def _go() -> datetime | None:
        factory = get_session_factory()
        async with factory() as session:
            user = await session.get(User, user_id)
            assert user is not None
            return user.sessions_invalidated_at

    return asyncio.run(_go())


def _set_hash(user_id: int, password_hash: str) -> None:
    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            user = await session.get(User, user_id)
            assert user is not None
            user.password_hash = password_hash
            session.add(user)
            await session.commit()

    asyncio.run(_go())


def _client_key(user_id: int) -> str:
    raw = "sk-lr-" + uuid.uuid4().hex

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            session.add(ClientKey(
                user_id=user_id, name=f"k-{uuid.uuid4().hex[:8]}",
                key_hash=sha256_hex(raw), key_prefix="sk-lr-test",
                priority=KeyPriority.medium, privacy_mode=False,
            ))
            await session.commit()

    asyncio.run(_go())
    return raw


def _key_works(raw: str) -> bool:
    with TestClient(app) as c:
        return c.get(
            "/v1/models", headers={"Authorization": f"Bearer {raw}"}
        ).status_code == 200


def _epoch() -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            return await current_epoch(session)

    return asyncio.run(_go())


# --------------------------------------------------------------------------- the two password paths
def test_a_password_change_refuses_every_browser_signed_in_before_it():
    """The headline: rotating the credential is the eviction step, and before this it evicted nobody.

    A browser signed in *before* the change keeps a valid signature and a current epoch, so only the
    issue stamp can refuse it — which is exactly what an operator rotating a password to throw an
    attacker expects to happen.
    """
    uname = f"pw276-{uuid.uuid4().hex[:8]}"
    before, after = "before-pass-123", "after-pass-456"
    uid = _create_user(uname, before)

    with TestClient(app) as other:
        _login(other, uname, before)
        assert _signed_in(other)
        copied = _copied_cookie(other)

    with TestClient(app) as own:
        _login(own, uname, before)
        r = own.post(
            "/profile/password",
            data={"current_password": before, "new_password": after,
                  "confirm_password": after, "csrf_token": _csrf(own)},
            follow_redirects=False,
        )
        assert r.status_code == 303
        assert "Sign in again" in _flash(own, "/profile")  # the page says the browser is dead
        # The browser that made the change is signed out too, and stops sending its dead cookie.
        assert _signed_in(own) is False
        assert _copied_cookie(own) is None
        assert _stamp(uid) is not None

    with TestClient(app) as attacker:
        _replay(attacker, copied)
        assert _signed_in(attacker) is False, "a cookie copied before the change still works"

    with TestClient(app) as fresh:
        _login(fresh, uname, after)
        assert _signed_in(fresh)


def test_an_admin_reset_refuses_the_accounts_browsers():
    """`PATCH /users/{id}` with `password` is the path an administrator uses when they suspect a
    takeover of somebody else's account, so it evicts the same way. The admin's own session is not
    affected — the cut-off belongs to the account whose password changed."""
    uname = f"pw276-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "initial-pass-123")

    with TestClient(app) as victim:
        _login(victim, uname, "initial-pass-123")
        copied = _copied_cookie(victim)

    with TestClient(app) as admin:
        _login_as_admin(admin)
        own_cookie = _copied_cookie(admin)
        r = admin.patch(f"/admin/api/v1/users/{uid}", json={"password": "reset-pass-999"})
        assert r.status_code == 200
        assert _signed_in(admin), "an admin resetting someone else's password lost their own session"
        assert _copied_cookie(admin) == own_cookie
        assert _stamp(uid) is not None

    with TestClient(app) as replayed:
        _replay(replayed, copied)
        assert _signed_in(replayed) is False

    with TestClient(app) as after_reset:
        _login(after_reset, uname, "reset-pass-999")
        assert _signed_in(after_reset)


def test_a_password_change_leaves_other_accounts_signed_in():
    """The cut-off is per account. Signing everybody out is the epoch's job (#247), and making a
    password change router-wide is what #276's narrower lever exists to avoid."""
    victim = f"victim-{uuid.uuid4().hex[:8]}"
    bystander = f"bystander-{uuid.uuid4().hex[:8]}"
    victim_id = _create_user(victim, "victim-pass-123")
    bystander_id = _create_user(bystander, "bystander-pass-123")

    with TestClient(app) as other:
        _login(other, bystander, "bystander-pass-123")
        copied = _copied_cookie(other)

    _patch_user(victim_id, {"password": "victim-pass-456"})

    with TestClient(app) as replayed:
        _replay(replayed, copied)
        assert _signed_in(replayed), "an unrelated account was signed out by someone's change"
    assert _stamp(bystander_id) is None


def test_a_password_change_does_not_retire_bearer_credentials():
    """The decided scope: this ticket is the browser half. Client keys and admin tokens are not tied
    to a password, and retiring credentials the account handed to other people is #288's opt-in
    checkbox — so a password change leaves them working until that checkbox says otherwise."""
    uname = f"bearer-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "bearer-pass-123")
    raw = _client_key(uid)

    with TestClient(app) as admin:
        _login_as_admin(admin)
        token = admin.post("/admin/api/v1/tokens", json={"name": "t276"}).json()["token"]
        assert admin.get(
            "/admin/api/v1/me", headers={"Authorization": f"Bearer {token}"}
        ).status_code == 200

    _patch_user(uid, {"password": "bearer-pass-456"})

    assert _key_works(raw), "a password change revoked a client key — that is #288's opt-in, not #276"
    with TestClient(app) as c:
        assert c.get(
            "/admin/api/v1/me", headers={"Authorization": f"Bearer {token}"}
        ).status_code == 200


# --------------------------------------------------------------------------- the issue stamp
def test_a_sign_in_immediately_after_the_change_is_not_refused():
    """The false-positive this could easily create: a new session minted milliseconds after the cut-off.

    Itsdangerous stamps whole seconds, so comparing against the signature timestamp would make a
    sign-in landing in the same second look exactly as old as the cut-off and refuse it. The payload
    carries its own float `iat` for exactly this reason, so no sleep is needed between the change and
    the sign-in that follows it.
    """
    uname = f"same-second-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "second-pass-123")

    _patch_user(uid, {"password": "second-pass-456"})
    stamp = _stamp(uid)
    assert stamp is not None

    with TestClient(app) as c:
        _login(c, uname, "second-pass-456")  # no delay at all
        assert _signed_in(c)
        resolved = asyncio.run(read_session_cookie(_copied_cookie(c), _epoch()))
        assert resolved is not None
        _, issued_at = resolved
        assert issued_at > stamp


def test_the_payload_stamp_is_finer_than_the_signature_stamp():
    """Why `iat` cannot be replaced by itsdangerous's timestamp: two cookies minted in one second are
    indistinguishable to the signer, and a cut-off that cannot tell them apart refuses a session it
    should accept."""
    epoch = _epoch()
    signer = cast(TimestampSigner, session_serializer().make_signer())

    for _ in range(10):  # mint until a pair lands inside the same signature second
        a = create_session_token(7, epoch)
        b = create_session_token(7, epoch)
        _, signed_a = signer.unsign(a, return_timestamp=True)
        _, signed_b = signer.unsign(b, return_timestamp=True)
        if signed_a == signed_b:
            break
    else:
        raise AssertionError("could not mint two cookies within one second")

    assert signed_a.microsecond == 0  # whole seconds, by design
    resolved_a = asyncio.run(read_session_cookie(a, epoch))
    resolved_b = asyncio.run(read_session_cookie(b, epoch))
    assert resolved_a is not None and resolved_b is not None  # both are usable cookies
    assert resolved_a[1] != resolved_b[1]


def test_a_cookie_minted_before_the_stamp_exists_still_works_and_dies_after_a_change():
    """A cookie from before #276 carries no `iat`, so it falls back to its signature timestamp.

    Refusing those outright would sign every browser out on the upgrade, which the ticket has no
    reason to do; and once the account does rotate a password, the fallback still puts the old cookie
    behind the cut-off — coarsely, but in the safe direction.
    """
    uname = f"legacy-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "legacy-pass-123")
    legacy = session_serializer().dumps({"uid": uid, "ep": _epoch()})  # pre-#276 payload

    assert asyncio.run(read_session_cookie(legacy, _epoch())) is not None
    with TestClient(app) as c:
        _replay(c, legacy)
        assert _signed_in(c), "the upgrade signed out sessions it had no reason to sign out"

    _patch_user(uid, {"password": "legacy-pass-456"})
    stamp = _stamp(uid)
    assert stamp is not None
    assert stamp.microsecond != 0  # the second-granular fallback is strictly older than the stamp
    # The reader cannot know the account rotated a password — that comparison is deps.py's, and it
    # still refuses the pre-change cookie.
    assert asyncio.run(read_session_cookie(legacy, _epoch())) is not None
    with TestClient(app) as after_change:
        _replay(after_change, legacy)
        assert _signed_in(after_change) is False, "the account's old cookie survived its password change"


# --------------------------------------------------------------------------- deactivation, epoch, rehash
def test_a_suspension_keeps_the_browsers_and_the_lift_expires_what_they_signed_in_during_it():
    """#292's posture on browsers, which is the mirror of #276's.

    A suspension is a suspension, not a lockout: a suspended account keeps its signed-in browsers,
    because the browser is how it reaches the Servers, Keys and Profile pages it needs to reduce its
    own exposure with. The cookie was never the credential that produces work — the client key is, and
    that does refuse (#142) — so keeping the session costs the router nothing while it buys the account
    its recourse.

    The stamp belongs on the *lift* instead: a session may have been opened during the suspension, and
    reactivating the account while that cookie stays valid would put load back on a fleet without
    anybody signing in again after the state changed. So the lift stamps `sessions_invalidated_at`, and
    the cookie from before the suspension is refused afterwards — which is what this test's original
    shape was reaching for (#276's asymmetry, kept on the direction where it is honest).
    """
    uname = f"toggle-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "toggle-pass-123")
    raw = _client_key(uid)

    with TestClient(app) as c:
        _login(c, uname, "toggle-pass-123")
        copied = _copied_cookie(c)
    assert _key_works(raw)

    _patch_user(uid, {"is_active": False})
    with TestClient(app) as c:
        _replay(c, copied)
        assert _signed_in(c), "a suspension signed the account out of the door it exists to keep (#292)"
        assert "Your account is deactivated" in c.get("/servers").text
    assert not _key_works(raw), "a deactivated account's client key still worked (#142)"
    assert _stamp(uid) is None, "the suspension has nothing to stamp — it keeps the session it has"

    _patch_user(uid, {"is_active": True})
    assert _stamp(uid) is not None, "reactivation left a session opened during the suspension alive"
    assert _key_works(raw), "reactivation should let the account's keys authenticate again"
    with TestClient(app) as c:
        _replay(c, copied)
        assert _signed_in(c) is False, "the cookie from before the suspension carried on past the lift"

    # The Users page's own toggle is the other path to the same stamp, and says which half happened:
    # nothing was written on the way down, browsers expire on the way back up. The assertions read the
    # flash element rather than the page, because the Users page also talks about expired invites.
    with TestClient(app) as admin:
        _login_as_admin(admin)
        r = admin.post(f"/users/{uid}/toggle-active", data={"csrf_token": _csrf(admin)},
                       follow_redirects=False)
        assert r.status_code == 303
        down = _flash_text(admin, "/users")
        assert "Account deactivated" in down
        assert "Nothing was written to their servers" in down
        assert "expired" not in down, "the way down signs nobody out (#292)"
        r = admin.post(f"/users/{uid}/toggle-active", data={"csrf_token": _csrf(admin)},
                       follow_redirects=False)
        assert r.status_code == 303
        up = _flash_text(admin, "/users")
        assert "Account reactivated" in up
        assert "Any browser session signed in during the suspension is expired" in up

    with TestClient(app) as c:
        _login(c, uname, "toggle-pass-123")
        assert _signed_in(c), "a sign-in after reactivation is a new session and must work"


def test_bumping_the_epoch_still_refuses_a_cookie_issued_after_a_password_change():
    """The two levers compose: the account's cut-off is narrower than the router-wide sign-out, and
    raising the epoch (Settings page, `POST /session-epoch`) must still refuse what the change kept."""
    uname = f"epoch-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "epoch-pass-123")
    _patch_user(uid, {"password": "epoch-pass-456"})

    with TestClient(app) as c:
        _login(c, uname, "epoch-pass-456")
        copied = _copied_cookie(c)
        assert _signed_in(c)

    async def _bump() -> None:
        factory = get_session_factory()
        async with factory() as session:
            await bump_session_epoch(session)

    asyncio.run(_bump())
    with TestClient(app) as replayed:
        _replay(replayed, copied)
        assert _signed_in(replayed) is False, "the epoch lever stopped working on top of the cut-off"


def test_a_login_time_rehash_does_not_sign_the_other_browsers_out():
    """`needs_rehash` re-hashes the *same* password when the stored hash predates a parameter change.
    Stamping there would evict the account's other browsers for a bookkeeping upgrade the user never
    asked for, so the login path must not touch the cut-off."""
    uname = f"rehash-{uuid.uuid4().hex[:8]}"
    uid = _create_user(uname, "rehash-pass-123")

    with TestClient(app) as other:
        _login(other, uname, "rehash-pass-123")
        copied = _copied_cookie(other)

    # A hash made with weaker parameters: the next successful sign-in refreshes it.
    _set_hash(uid, Argon2Hasher(time_cost=1, memory_cost=1024, parallelism=1).hash("rehash-pass-123"))
    with TestClient(app) as c:
        _login(c, uname, "rehash-pass-123")
        assert _signed_in(c)

    assert _stamp(uid) is None, "a hash-parameter refresh signed the account's browsers out"
    with TestClient(app) as replayed:
        _replay(replayed, copied)
        assert _signed_in(replayed), "the rehash evicted a browser that had done nothing wrong"


# --------------------------------------------------------------------------- the column and its migration
def test_the_column_is_nullable_with_no_default():
    """An account that has never rotated a password has no cut-off, and nothing is backfilled: a
    default of `now` would sign every browser out the moment the migration runs."""
    column = SQLModel.metadata.tables["user"].columns["sessions_invalidated_at"]
    assert column.nullable is True
    assert column.default is None and column.server_default is None


def test_the_revision_chains_onto_the_previous_head():
    """This revision extends the chain rather than forking it, so an existing deployment upgrades with
    one `alembic upgrade head` instead of alembic refusing to pick a branch.

    The parent is named; the head is not — `test_warm_gate_ledger.py` already pins the head by name,
    and naming it twice means two files to update on the next migration.
    """
    revisions = {}
    for path in Path(VERSIONS_DIR).glob("*.py"):
        source = path.read_text()
        revision = re.search(r"^revision(?:: str)? = ['\"](.+?)['\"]", source, re.M)
        down = re.search(r"^down_revision(?:: [^=]+)? = ['\"](.+?)['\"]", source, re.M)
        assert revision is not None, f"{path.name} declares no revision"
        revisions[revision.group(1)] = down.group(1) if down else None

    assert revisions[MIGRATION_REVISION] == PREVIOUS_HEAD, "the revision is not chained onto the head"
    referenced = set(revisions.values())
    heads = [r for r in revisions if r not in referenced]
    assert len(heads) == 1, f"expected one head, found {heads}"


def test_a_database_written_before_the_column_upgrades_to_a_null_cut_off(tmp_path):
    """Round-trip on the migration's own operation: a `user` table without the column.

    `batch_alter_table` is what SQLite needs to add a column at all, so this exercises the migration
    body rather than an ALTER. An existing account must read back as *no cut-off* — adding the column
    must not sign anyone out — and the stamped value must round-trip.
    """
    spec = importlib.util.spec_from_file_location(
        "sessions_invalidated_migration", os.path.join(VERSIONS_DIR, MIGRATION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'users.db'}"))
    legacy = Table(
        "user", MetaData(),
        Column("id", Integer, primary_key=True),
        Column("username", String, nullable=False),
        Column("password_hash", String, nullable=False),
        Column("is_active", Integer, nullable=False),
    )
    with engine.begin() as conn:
        conn.execute(CreateTable(legacy))
        conn.execute(legacy.insert().values(
            id=1, username="someone", password_hash="h", is_active=1
        ))

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()

    with engine.connect() as conn:
        column = [c for c in inspect(conn).get_columns("user")
                  if c["name"] == "sessions_invalidated_at"]
        assert column and column[0]["nullable"] is True, "the column is missing or NOT NULL"
        assert conn.execute(sa.text(
            "SELECT sessions_invalidated_at FROM user WHERE id = 1"
        )).scalar() is None, "an account that never rotated a password got a cut-off"

        when = utcnow().replace(microsecond=0)
        conn.execute(sa.text(
            "UPDATE user SET sessions_invalidated_at = :ts WHERE id = 1"
        ), {"ts": when.isoformat(sep=" ")})
        conn.commit()
        assert conn.execute(sa.text(
            "SELECT sessions_invalidated_at FROM user WHERE id = 1"
        )).scalar() is not None

        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        conn.commit()
        assert [c for c in inspect(conn).get_columns("user")
                if c["name"] == "sessions_invalidated_at"] == []


# --------------------------------------------------------------------------- the column, and the docs
def test_the_column_is_nullable_and_an_account_starts_without_a_cut_off():
    """Nothing is deleted and nothing is backfilled: an account that has never rotated a password has
    no stamp, and therefore no old cookie to refuse — which is today's behaviour."""
    assert _stamp(_create_user(f"fresh-{uuid.uuid4().hex[:8]}", "fresh-pass-123")) is None


def test_the_documented_rules_match_the_code():
    """`docs/security.md` states these rules to operators, including the deliberate non-stamp and the
    credentials a password change leaves alone (#288). Keep the prose true."""
    doc = (Path(__file__).resolve().parents[1] / "docs" / "security.md").read_text()
    section = doc.split("### A password change signs out that account's browsers (#276)")[1]
    assert "sessions_invalidated_at" in section
    assert "POST /profile/password" in section
    assert "PATCH /admin/api/v1/users/{id}" in section
    # #292 split this into two sentences: a suspension no longer signs the account out, because the
    # account keeps its own pages, and it is the *lift* that stamps instead.
    assert "Deactivating an account does **not** stamp it" in section
    assert "does stamp, for the mirror-image reason" in section
    assert "needs_rehash" in section
    assert "#288" in section
    assert "`iat`" in section
    # The credential table lists what the cookie payload carries, so a reader looking for the epoch
    # finds the cut-off next to it.
    cookie_row = next(line for line in doc.splitlines() if line.startswith("| Session cookie"))
    assert "session epoch (#247)" in cookie_row and "issue stamp (#276)" in cookie_row
