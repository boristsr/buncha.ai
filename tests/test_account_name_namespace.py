"""#958: the account half of the shared `<server>/<model>` — `<username>/<profile>` namespace.

A public model id is split on its first slash, so a server called `alice` and an account called
`alice` are the same prefix. `proxy/eligibility.py` resolves a prefix as a server first, which is why
#207 put both tables behind every **server** create and rename: `server_name_taken()` asks the server
table and the user table and returns which one collided.

The account paths never asked the server table. `username_taken()` was the whole check on all five
doors — `POST /signup`, `POST /admin/api/v1/users`, the Users page create form, and both approve
routes — so a stranger could sign up as `gpu1` while a live machine was called `gpu1`, and the
collision was settled at routing time rather than at the door that created it. That account could
never address its own profiles by name, and every list that shows both reads as one owner.

`account_name_taken()` is the mirror. It is on every create and approve path on both surfaces, and it
names which half collided, because the two need different fixes from the applicant (#452 ruled that
sign-up says which field collided rather than a flat "taken").

What is **not** fixed here, and is logged as its own ticket: uniqueness is still an application-level
check over byte-exact indexes, so two concurrent case variants can both commit. Login resolves a name
case-insensitively with `order_by(User.id)`, so the later row can never authenticate. A folded DB
constraint cannot be added without deciding what to do about case-variant rows that already exist on a
live deployment, which is a ruling rather than a change.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from buncha_ai.admin.name_checks import NAME_TAKEN_ACCOUNT, NAME_TAKEN_SERVER
from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import PendingSignup, User, utcnow

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"
PASSWORD = "pass-word-123"


@contextlib.contextmanager
def _settings(**values):
    """Temporarily set Settings fields, restoring them afterwards."""
    settings = get_settings()
    old = {key: getattr(settings, key) for key in values}
    for key, value in values.items():
        setattr(settings, key, value)
    try:
        yield
    finally:
        for key, value in old.items():
            setattr(settings, key, value)


# --------------------------------------------------------------------------- harness
def _login_admin(c: TestClient) -> None:
    c.get("/login")
    r = c.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": c.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303, f"sign-in failed for {ADMIN_USER}: {r.status_code}"


def _csrf(c: TestClient) -> str:
    c.get("/login")
    return c.cookies.get("lr_csrf") or ""


def _server(name: str) -> int:
    """A live direct server with this name, created through the REST surface."""
    with TestClient(app) as c:
        _login_admin(c)
        r = c.post("/admin/api/v1/servers",
                   json={"name": name, "connect_mode": "direct", "engine_url": DEAD_ENGINE})
        assert r.status_code == 201, r.text
        return r.json()["id"]


def _remove_server(server_id: int) -> None:
    """Tombstone it, which is what releases the name (#677: active-scoped uniqueness)."""
    with TestClient(app) as c:
        _login_admin(c)
        assert c.delete(f"/admin/api/v1/servers/{server_id}").status_code == 204


def _signup(c: TestClient, username: str) -> object:
    return c.post(
        "/signup",
        data={"username": username, "password": PASSWORD,
              "email": f"{username}@example.com", "code": "", "csrf_token": _csrf(c)},
        follow_redirects=False,
    )


async def _named_accounts(username: str) -> list[User]:
    async with get_session_factory()() as session:
        return (await session.exec(select(User).where(User.username == username))).all()


def _user_count(username: str) -> int:
    return len(asyncio.run(_named_accounts(username)))


def _pending(username: str) -> int:
    """An approval request as `POST /signup` writes one, so the approve doors have something to read."""
    async def _go() -> int:
        async with get_session_factory()() as session:
            row = PendingSignup(username=username, email=f"{username}@example.com",
                                password_hash="x")
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row.id

    return asyncio.run(_go())


def _drop_pending(pending_id: int) -> None:
    async def _go() -> None:
        async with get_session_factory()() as session:
            row = await session.get(PendingSignup, pending_id)
            if row is not None:
                await session.delete(row)
                await session.commit()

    asyncio.run(_go())


def _first_account(username: str) -> User | None:
    rows = asyncio.run(_named_accounts(username))
    return rows[0] if rows else None


def _drop_user(user_id: int) -> None:
    async def _go() -> None:
        async with get_session_factory()() as session:
            row = await session.get(User, user_id)
            if row is not None:
                await session.delete(row)
                await session.commit()

    asyncio.run(_go())


# --------------------------------------------------------------------------- the new refusal
def test_signup_refuses_a_name_that_a_live_server_owns():
    """#958 itself: the form checked only the user table, so a machine's name was free to take."""
    tag = uuid.uuid4().hex[:6]
    name = f"gpu-{tag}"
    server_id = _server(name)
    try:
        with TestClient(app) as c:
            r = _signup(c, name)
        assert r.status_code == 422, (
            "sign-up accepted a username that is a live server's name, so the two now share one "
            "<prefix>/ namespace and eligibility resolves that prefix as the server"
        )
        assert "belongs to a server" in r.text
        assert _user_count(name) == 0, "the refusal must not leave an account row behind"
    finally:
        _remove_server(server_id)


def test_signup_refuses_a_case_variant_of_a_server_name():
    """#677's folding applies to the new half too: `GPU-1` is `gpu-1`."""
    tag = uuid.uuid4().hex[:6]
    server_id = _server(f"fold-{tag}")
    try:
        with TestClient(app) as c:
            r = _signup(c, f"FOLD-{tag}")
        assert r.status_code == 422
        assert "belongs to a server" in r.text
    finally:
        _remove_server(server_id)


def test_the_admin_create_user_route_refuses_a_server_name():
    """The REST door, in the same words: `detail` is the sentence, not a generic 409."""
    tag = uuid.uuid4().hex[:6]
    name = f"api-{tag}"
    server_id = _server(name)
    try:
        with TestClient(app) as c:
            _login_admin(c)
            r = c.post("/admin/api/v1/users", json={"username": name, "password": PASSWORD})
        assert r.status_code == 409
        assert r.json()["detail"] == NAME_TAKEN_SERVER
        assert _user_count(name) == 0
    finally:
        _remove_server(server_id)


def test_the_users_page_create_form_refuses_a_server_name():
    """The panel's own create form, which is the third door that had the one-table check."""
    tag = uuid.uuid4().hex[:6]
    name = f"panel-{tag}"
    server_id = _server(name)
    try:
        with TestClient(app) as c:
            _login_admin(c)
            r = c.post("/users", data={"username": name, "password": PASSWORD,
                                       "email": "", "csrf_token": _csrf(c)},
                       follow_redirects=False)
            assert r.status_code == 303, r.text
            page = c.get("/users").text
        assert "belongs to a server" in page
        assert _user_count(name) == 0
    finally:
        _remove_server(server_id)


def test_approving_a_pending_request_whose_name_is_now_a_server_is_refused():
    """Both approve doors: an applicant who asked before the machine existed still cannot be approved.

    This is the window #207's own approve-side check exists for on the other half — a pending row is
    a name frozen at submission time, so the namespace can move underneath it.
    """
    tag = uuid.uuid4().hex[:6]
    name = f"pend-{tag}"
    pending_id = _pending(name)
    server_id = _server(name)
    try:
        with TestClient(app) as c:
            _login_admin(c)
            rest = c.post(f"/admin/api/v1/users/pending/{pending_id}/approve")
            assert rest.status_code == 409
            assert rest.json()["detail"] == NAME_TAKEN_SERVER
            page = c.post(f"/users/pending/{pending_id}/approve",
                          data={"csrf_token": _csrf(c)}, follow_redirects=False)
            assert page.status_code == 303, page.text
            assert "belongs to a server" in c.get("/users").text
        assert _user_count(name) == 0, "an approval refused for the namespace must not create the row"
        assert asyncio.run(_pending_survives(pending_id)) is True, (
            "a refused approval consumed the request, so the applicant is gone rather than queued"
        )
    finally:
        _remove_server(server_id)
        _drop_pending(pending_id)


async def _pending_survives(pending_id: int) -> bool:
    async with get_session_factory()() as session:
        return await session.get(PendingSignup, pending_id) is not None


# --------------------------------------------------------------------------- what must not change
def test_an_account_name_still_refuses_another_account():
    """The original rule, in the same sentence on both surfaces (#677, #452)."""
    tag = uuid.uuid4().hex[:6]
    name = f"dup-{tag}"
    with _settings(allow_public_signup=True, signup_auto_approve=True):
        with TestClient(app) as c:
            assert _signup(c, name).status_code == 303
            again = _signup(c, name)
            assert again.status_code == 422
            assert f"{NAME_TAKEN_ACCOUNT}." in again.text
            _login_admin(c)
            rest = c.post("/admin/api/v1/users", json={"username": name, "password": PASSWORD})
        assert rest.status_code == 409
        assert rest.json()["detail"] == NAME_TAKEN_ACCOUNT
    user = _first_account(name)
    assert user is not None
    _drop_user(user.id or -1)


def test_a_name_released_by_a_tombstone_is_free_for_an_account():
    """Active-scoped uniqueness is the whole rule: a deleted server no longer owns the prefix."""
    tag = uuid.uuid4().hex[:6]
    name = f"freed-{tag}"
    server_id = _server(name)
    _remove_server(server_id)
    with TestClient(app) as c:
        _login_admin(c)
        r = c.post("/admin/api/v1/users", json={"username": name, "password": PASSWORD})
        assert r.status_code == 201, r.text
    _drop_user(r.json()["id"])


def test_the_rule_still_cuts_the_other_way():
    """#207's mirror, pinned beside its new half so the two cannot drift apart."""
    tag = uuid.uuid4().hex[:6]
    name = f"owner-{tag}"
    with TestClient(app) as c:
        _login_admin(c)
        created = c.post("/admin/api/v1/users", json={"username": name, "password": PASSWORD})
        assert created.status_code == 201, created.text
        srv = c.post("/admin/api/v1/servers",
                     json={"name": name, "connect_mode": "direct", "engine_url": DEAD_ENGINE})
        assert srv.status_code == 409 and "username" in srv.json()["detail"]
    _drop_user(created.json()["id"])


def test_a_pending_name_that_is_another_account_still_refuses():
    """The approve doors keep the account half too, with the new shared wording."""
    tag = uuid.uuid4().hex[:6]
    name = f"clash-{tag}"
    with TestClient(app) as c:
        _login_admin(c)
        created = c.post("/admin/api/v1/users", json={"username": name, "password": PASSWORD})
        assert created.status_code == 201, created.text
    pending_id = _pending(name)
    try:
        with TestClient(app) as c:
            _login_admin(c)
            r = c.post(f"/admin/api/v1/users/pending/{pending_id}/approve")
        assert r.status_code == 409
        assert r.json()["detail"] == NAME_TAKEN_ACCOUNT
    finally:
        _drop_pending(pending_id)
        user = _first_account(name)
        assert user is not None
        _drop_user(user.id or -1)


# --------------------------------------------------------------------------- folded unique index (#1015)
def test_the_database_refuses_a_second_live_case_variant():
    """#1015: the folded partial unique index rejects `Alice` beside `alice` even without the check."""
    tag = uuid.uuid4().hex[:8]
    lower = f"folddb-{tag}"
    upper = f"Folddb-{tag}"

    async def _go() -> None:
        async with get_session_factory()() as session:
            session.add(User(username=lower, password_hash="x"))
            await session.commit()
            session.add(User(username=upper, password_hash="x"))
            with pytest.raises(IntegrityError):
                await session.commit()
            await session.rollback()

    asyncio.run(_go())
    assert _user_count(upper) == 0
    async def _clean() -> None:
        async with get_session_factory()() as session:
            for row in (await session.exec(select(User).where(User.username == lower))).all():
                await session.delete(row)
            await session.commit()

    asyncio.run(_clean())


def test_a_tombstoned_username_frees_the_folded_slot():
    """The partial predicate excludes deleted rows, so an old tombstone does not reserve the name."""
    tag = uuid.uuid4().hex[:8]
    old_name = f"tombfold-{tag}"
    new_name = f"TombFold-{tag}"

    async def _go() -> None:
        async with get_session_factory()() as session:
            session.add(User(username=old_name, password_hash="x", deleted_at=utcnow()))
            session.add(User(username=new_name, password_hash="x"))
            await session.commit()
            rows = (await session.exec(select(User).where(User.username.in_([old_name, new_name])))).all()
            assert len(rows) == 2
            for row in rows:
                await session.delete(row)
            await session.commit()

    asyncio.run(_go())


def test_a_case_variant_signup_still_gets_the_friendly_field_error():
    tag = uuid.uuid4().hex[:8]
    lower = f"friendly-{tag}"
    with _settings(allow_public_signup=True, signup_auto_approve=True):
        with TestClient(app) as c:
            assert _signup(c, lower).status_code == 303
            again = _signup(c, lower.upper())
            assert again.status_code == 422
            assert f"{NAME_TAKEN_ACCOUNT}." in again.text
    user = _first_account(lower)
    assert user is not None
    _drop_user(user.id or -1)


def test_a_case_variant_approved_concurrently_is_refused_not_a_500(monkeypatch):
    """#1015's review: the page's approve door committed with no `IntegrityError` catch.

    The folded index is the last word, and it can arrive after the door's own check — two approve
    clicks, or this process beside another worker. REST approve answers `409` with the taken sentence
    and admin create answers the field error; this door answered a 500 page, which is the same finding
    the ticket exists to close, one surface later. The check is blinded here to make the window
    explicit rather than racing it.
    """
    from buncha_ai.admin import web

    tag = uuid.uuid4().hex[:8]
    live = f"race-{tag}"
    pending_name = f"RACE-{tag}"

    async def _seed() -> None:
        async with get_session_factory()() as session:
            session.add(User(username=live, password_hash="x"))
            await session.commit()

    asyncio.run(_seed())
    pending_id = _pending(pending_name)

    async def _blind(db, username):
        return None  # what the door saw before the other variant committed

    monkeypatch.setattr(web, "account_name_taken", _blind)
    try:
        with TestClient(app) as c:
            _login_admin(c)
            r = c.post(f"/users/pending/{pending_id}/approve",
                       data={"csrf_token": _csrf(c)}, follow_redirects=False)
            assert r.status_code == 303, f"a case variant answered {r.status_code}: {r.text[:200]}"
            assert "That username is already taken." in c.get("/users").text
        assert _user_count(live) == 1, "the variant was approved beside the live account"
        assert _user_count(pending_name) == 0, "the refused approval still wrote its row"
        assert asyncio.run(_pending_survives(pending_id)) is True, (
            "the rollback consumed the request, so the applicant vanished rather than staying queued"
        )
    finally:
        _drop_pending(pending_id)
        user = _first_account(live)
        if user is not None:
            _drop_user(user.id or -1)


# --------------------------------------------------------------------------- the docs
def test_the_namespace_rule_is_written_down_where_an_operator_reads_it():
    """`docs/security.md` states the prefix namespace, so it has to say it checks both directions."""
    security = (Path(__file__).resolve().parents[1] / "docs" / "security.md").read_text(encoding="utf-8")
    assert "#958" in security
    assert "account_name_taken" in security
    assert "ix_user_username_fold_active" in security
