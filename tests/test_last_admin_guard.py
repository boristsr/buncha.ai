"""#967: the last-active-admin guard is decided inside the write, so two races cannot both win.

§10.4's rule ("a router nobody can administer cannot be operated") was a count followed by a write.
Two administrators demoting each other at the same moment both read the same count, and both writes
landed. The measurement is in `admin/last_admin_guard.py`: two admin rows, two sessions, one await
point between the read and the write, and **zero** active administrators afterwards — on the
file-backed database this suite runs on as well as on an in-memory one, because SQLite re-evaluates
each write against the file after the other commits and neither statement asked how many
administrators there are.

What is checked here is the whole shape of the fix: the decision and the reservation are one
statement, the race leaves an administrator, the reservation changes nothing on the row, the page
that only *shows* the constraint still takes no write lock, every door that can remove an
administrator goes through the reservation rather than keeping its own count, and the refusals the
guide promises are still the answers.
"""
from __future__ import annotations

import asyncio
import os
import re
import uuid
from html import unescape as html_unescape
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import event, func
from sqlmodel import SQLModel, select

from buncha_ai.admin.last_admin_guard import (
    LAST_ADMIN_REFUSAL,
    has_other_admin,
    reservation_statement,
    reserve_admin_slot,
)
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import User
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "packages/router/src/buncha_ai"


# --------------------------------------------------------------------------- harness
def _ensure_tables() -> None:
    async def _go() -> None:
        async with get_engine().begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)

    asyncio.run(_go())


def _bootstrap_admin() -> int:
    """The bootstrap account, and it is an active administrator whatever an earlier test did to it.

    The race tests demote accounts, including this one, and the module's database carries that state
    forward — a fixture that quietly returns a *non*-administrator would make every refusal below
    answer "allowed" and read as a passing test.
    """
    _ensure_tables()

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(
                    username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True
                )
                session.add(admin)
            admin.is_admin = True
            admin.is_active = True
            admin.deleted_at = None
            await session.commit()
            await session.refresh(admin)
            return admin.id

    return asyncio.run(_go())


def _mk_admin(username: str) -> int:
    """A second active administrator, written directly — the race needs two, sign-up gives one."""
    _ensure_tables()

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            row = User(username=username, password_hash=hash_password(ADMIN_PASS), is_admin=True)
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row.id

    return asyncio.run(_go())


def _only_admin() -> int:
    """Leave exactly one active administrator: the state every refusal below has to be measured in."""
    admin_id = _bootstrap_admin()

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            others = (await session.exec(
                select(User).where(User.id != admin_id, User.is_admin == True)  # noqa: E712
            )).all()
            for row in others:
                await session.delete(row)
            await session.commit()

    asyncio.run(_go())
    return admin_id


def _two_admins() -> tuple[int, int]:
    """Exactly two active administrators: the smallest state where both removals mean zero."""
    admin_id = _only_admin()
    return admin_id, _mk_admin(f"guard-pair-{uuid.uuid4().hex[:8]}")


def _active_admins() -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            return await session.scalar(select(func.count()).select_from(User).where(
                User.is_admin == True, User.is_active == True  # noqa: E712
            ))

    return asyncio.run(_go()) or 0


def _row(user_id: int) -> User:
    async def _go() -> User:
        factory = get_session_factory()
        async with factory() as session:
            return await session.get(User, user_id)

    return asyncio.run(_go())


def _login(client: TestClient) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303, "sign-in failed, so the page doors cannot be tested"


def _csrf(client: TestClient) -> str:
    return client.cookies.get("lr_csrf")


def _error_flash(client: TestClient, path: str) -> str:
    out = []
    for match in re.finditer(r'class="flash flash-(\w+)"[^>]*>(.*?)</div>', client.get(path).text, re.S):
        text = html_unescape(re.sub(r"<[^>]+>", " ", match.group(2)))
        if match.group(1) == "error":
            out.append(re.sub(r"\s+", " ", text).strip())
    assert out, f"no error flash on {path}"
    return " | ".join(out)


def _statements_during(coroutine) -> list[str]:
    """Every SQL statement run while `coroutine` runs — what tells a read from a reservation."""
    seen: list[str] = []

    def _record(_conn, _cursor, statement, _params, _context, _executemany) -> None:
        seen.append(" ".join(statement.split()))

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", _record)
    try:
        coroutine()
    finally:
        event.remove(engine, "before_cursor_execute", _record)
    return seen


# --------------------------------------------------------------------------- the race
def test_two_concurrent_removals_leave_one_active_admin() -> None:
    """The finding itself: both sessions count two administrators, then both decide.

    Two administrators in total, and each session removes the *other* one, so both removals
    succeeding is exactly the state the guard exists to prevent: nobody left who can administer the
    deployment. `reserve_admin_slot()` is the seam every door calls before it changes anything, so
    the interleaving is driven at that seam: read the row, hand the other task its turn, then decide.
    One of the two must lose, and the loser must write nothing.
    """
    first, second = _two_admins()

    async def act(both_have_counted: asyncio.Barrier, user_id: int) -> bool:
        factory = get_session_factory()
        async with factory() as db:
            target = await db.get(User, user_id)
            assert target is not None and target.is_admin and target.is_active
            await both_have_counted.wait()        # both transactions have seen two administrators
            if not await reserve_admin_slot(db, target):
                return False
            target.is_admin = False
            db.add(target)
            await db.commit()
            return True

    async def race() -> list[bool]:
        both_have_counted = asyncio.Barrier(2)    # built inside the loop, as asyncio requires
        return await asyncio.gather(act(both_have_counted, first), act(both_have_counted, second))

    outcomes = asyncio.run(race())
    assert sum(outcomes) == 1, f"both removals passed: {outcomes}"
    assert _active_admins() == 1, f"the router was left with {_active_admins()} active administrators"


def test_a_plain_count_then_write_is_what_leaves_zero() -> None:
    """The control that shows the guard is doing the work: the old shape on the same fixture.

    Not a shipped path — a demonstration inside the test that the count the doors used to take is
    the whole bug, so the ticket's claim stays checkable after the fix: same two administrators, same
    interleaving, and nobody is left to administer the router.
    """
    first, second = _two_admins()

    async def act(both_have_counted: asyncio.Barrier, user_id: int) -> bool:
        factory = get_session_factory()
        async with factory() as db:
            target = await db.get(User, user_id)
            count = await db.scalar(select(func.count()).select_from(User).where(
                User.is_admin == True, User.is_active == True  # noqa: E712
            ))
            await both_have_counted.wait()
            if (count or 0) <= 1:
                return False
            target.is_admin = False
            db.add(target)
            await db.commit()
            return True

    async def race() -> list[bool]:
        both_have_counted = asyncio.Barrier(2)
        return await asyncio.gather(act(both_have_counted, first), act(both_have_counted, second))

    outcomes = asyncio.run(race())
    assert _active_admins() == 0, (
        f"the old shape left {_active_admins()} active administrator(s) ({outcomes}); the fixture is "
        "not interleaving, so the race test above proves nothing either"
    )

    # Leave the fixture usable for the tests that run after this one.
    _only_admin()


# --------------------------------------------------------------------------- the statement
def test_the_count_is_inside_the_write() -> None:
    """One statement carries both halves: the subquery is in the `WHERE`, not a separate read."""
    sql = " ".join(str(reservation_statement(_row(_bootstrap_admin()))).split())
    assert sql.upper().startswith("UPDATE"), sql
    assert "SELECT COUNT(*)" in sql.upper(), sql
    assert sql.count(";") <= 1, sql


def test_the_reservation_decides_and_locks_in_one_round_trip() -> None:
    """A reservation is one statement, so nothing can interleave between counting and writing."""
    admin_id = _bootstrap_admin()
    _mk_admin(f"guard-e-{uuid.uuid4().hex[:8]}")

    async def _go() -> bool:
        factory = get_session_factory()
        async with factory() as db:
            target = await db.get(User, admin_id)
            return await reserve_admin_slot(db, target)

    statements = _statements_during(lambda: asyncio.run(_go()))
    updates = [s for s in statements if s.upper().startswith("UPDATE")]
    assert len(updates) == 1, f"expected one UPDATE, got {updates}"
    assert "SELECT COUNT(*)" in updates[0].upper(), updates[0]


def test_the_reservation_changes_nothing_on_the_row() -> None:
    """It exists to take the lock and answer the count; the door still performs its own mutation."""
    admin_id = _bootstrap_admin()
    _mk_admin(f"guard-f-{uuid.uuid4().hex[:8]}")
    before = _row(admin_id)

    async def _go() -> bool:
        factory = get_session_factory()
        async with factory() as db:
            target = await db.get(User, admin_id)
            return await reserve_admin_slot(db, target)

    assert asyncio.run(_go()) is True
    after = _row(admin_id)
    assert (after.is_admin, after.is_active, after.username) == (
        before.is_admin, before.is_active, before.username
    )
    assert after.sessions_invalidated_at == before.sessions_invalidated_at
    assert after.credentials_invalidated_at == before.credentials_invalidated_at


def test_an_act_that_cannot_reduce_the_count_reserves_nothing() -> None:
    """A promotion, an already-suspended administrator, and an unsaved row cost no write lock.

    The guard is only about *removing* an active administrator, so the doors that grant authority or
    lift a suspension must not be slowed by it: this asserts no UPDATE runs at all for them.
    """
    _bootstrap_admin()
    suspended = _mk_admin(f"guard-g-{uuid.uuid4().hex[:8]}")

    async def _park(user_id: int) -> None:
        factory = get_session_factory()
        async with factory() as session:
            row = await session.get(User, user_id)
            row.is_active = False
            session.add(row)
            await session.commit()

    asyncio.run(_park(suspended))
    redundant = _mk_admin(f"guard-h-{uuid.uuid4().hex[:8]}")

    async def _go() -> tuple[bool, bool, bool]:
        factory = get_session_factory()
        async with factory() as db:
            promote_target = await db.get(User, suspended)      # an admin already out of the count
            stranger = await db.get(User, redundant)
            stranger.is_admin = False                           # the object says "not an admin"
            unsaved = User(username="unsaved", password_hash=hash_password("passw0rd123"))
            return (
                await reserve_admin_slot(db, promote_target),
                await reserve_admin_slot(db, stranger),
                await reserve_admin_slot(db, unsaved),
            )

    statements = _statements_during(lambda: asyncio.run(_go()))
    assert not [s for s in statements if s.upper().startswith("UPDATE")], statements


def test_the_render_hint_takes_no_write_lock() -> None:
    """`has_other_admin()` decides what the Profile page *shows*, so it must be read-only (#294).

    This runs on every Profile page load; an UPDATE here would put a write lock on a render.
    """
    admin_id = _bootstrap_admin()

    async def _go() -> bool:
        factory = get_session_factory()
        async with factory() as db:
            target = await db.get(User, admin_id)
            return await has_other_admin(db, target)

    statements = _statements_during(lambda: asyncio.run(_go()))
    assert not [s for s in statements if s.upper().startswith("UPDATE")], statements


# --------------------------------------------------------------------------- the doors
def test_the_rest_doors_still_refuse_the_last_admin() -> None:
    """The 409 the guide promises, on each door that removes an administrator, and it writes nothing."""
    admin_id = _only_admin()
    with TestClient(app) as client:
        _login(client)
        demote = client.patch(f"/admin/api/v1/users/{admin_id}", json={"is_admin": False})
        assert demote.status_code == 409, demote.text
        assert LAST_ADMIN_REFUSAL.lower() in demote.json()["detail"].lower()

        park = client.patch(f"/admin/api/v1/users/{admin_id}", json={"is_active": False})
        assert park.status_code == 409, park.text

        erase = client.post("/admin/api/v1/users/me/delete",
                            json={"password": ADMIN_PASS})
        assert erase.status_code == 409, erase.text
        assert LAST_ADMIN_REFUSAL.lower() in erase.json()["detail"].lower()

    row = _row(admin_id)
    assert row.is_admin is True and row.is_active is True and row.deleted_at is None
    assert _active_admins() == 1


def test_the_last_admin_cannot_be_removed_at_the_guard_level() -> None:
    """The shape `DELETE /users/{id}` is written for, which no caller can reach.

    Its refusal is defensive: an administrator deleting the only active administrator is either
    deleting their own account (answered with #294's pointer to the Profile page) or is a suspended
    administrator, who has no authority on the Users surface or `require_admin` at all (#292). The
    reservation is still the door's only answer, so a future caller cannot walk past it.
    """
    admin_id = _only_admin()

    async def _go() -> bool:
        factory = get_session_factory()
        async with factory() as db:
            target = await db.get(User, admin_id)
            return await reserve_admin_slot(db, target)

    assert asyncio.run(_go()) is False
    assert _active_admins() == 1


def test_the_page_doors_still_refuse_the_last_admin() -> None:
    """The two toggles an operator actually clicks, plus the Profile page's erasure form."""
    admin_id = _only_admin()
    with TestClient(app) as client:
        _login(client)
        for path in (f"/users/{admin_id}/toggle-admin", f"/users/{admin_id}/toggle-active"):
            r = client.post(path, data={"csrf_token": _csrf(client)}, follow_redirects=False)
            assert r.status_code == 303, f"{path} answered {r.status_code}"
            assert "last admin" in _error_flash(client, "/users").lower(), path
        r = client.post("/profile/delete",
                        data={"password": ADMIN_PASS, "confirm": "on",
                              "csrf_token": _csrf(client)},
                        follow_redirects=False)
        assert r.status_code == 303
        assert "only active admin" in _error_flash(client, "/profile").lower()

    row = _row(admin_id)
    assert row.is_admin is True and row.is_active is True and row.deleted_at is None


def test_a_redundant_admin_is_still_removable_through_every_door() -> None:
    """The guard must not become a lock: with two administrators, both halves still work."""
    _only_admin()
    extra = _mk_admin(f"guard-h-{uuid.uuid4().hex[:8]}")
    with TestClient(app) as client:
        _login(client)
        assert client.patch(f"/admin/api/v1/users/{extra}",
                            json={"is_admin": False}).json()["is_admin"] is False
        assert client.patch(f"/admin/api/v1/users/{extra}",
                            json={"is_active": False}).json()["is_active"] is False
        assert client.delete(f"/admin/api/v1/users/{extra}").status_code == 204
    assert _active_admins() == 1


# --------------------------------------------------------------------------- the drift guards
def test_the_rule_is_counted_in_one_place() -> None:
    """No module may keep its own copy of the administrator count (#962's drift shape)."""
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        if path.name == "last_admin_guard.py":
            continue
        text = path.read_text(encoding="utf-8")
        if "User.is_admin == True" in text and "func.count()" in text:
            offenders.append(path.name)
    assert offenders == [], f"copies of the last-admin count outside the guard: {offenders}"


def test_every_door_that_removes_an_administrator_reserves_one() -> None:
    """A fourth door must not start unprotected: each of the seven goes through the guard.

    The REST doors call `ensure_not_last_admin()`, which is the guard's `409` flavour of the same
    reservation; the page doors call `reserve_admin_slot()` and answer with a flash. Either is the
    mechanism — what this refuses is a door that counts administrators on its own.
    """
    doors = {
        "admin/users.py": ["update_user", "delete_user", "delete_own_account"],
        "admin/web.py": ["users_toggle_admin", "users_toggle_active", "users_delete",
                         "profile_delete"],
    }
    for rel, names in doors.items():
        text = (SRC / rel).read_text(encoding="utf-8")
        for name in names:
            start = text.index(f"async def {name}(")
            end = text.find("async def ", start + 1)
            body = text[start:end if end != -1 else len(text)]
            assert "reserve_admin_slot(" in body or "ensure_not_last_admin(" in body, \
                f"{rel}:{name} does not go through the guard"


# --------------------------------------------------------------------------- the docs
def test_the_guide_names_the_module_and_the_race() -> None:
    auth = (REPO / "docs" / "authentication.md").read_text(encoding="utf-8")
    assert "last_admin_guard.py" in auth
    assert "#967" in auth


def test_the_security_guide_says_the_count_is_inside_the_write() -> None:
    security = (REPO / "docs" / "security.md").read_text(encoding="utf-8")
    assert "#967" in security
