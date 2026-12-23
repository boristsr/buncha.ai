"""The last-active-admin rule, decided inside the write (#967).

§10.4's lockout guard has always been a count followed by a write: read how many active
administrators exist, refuse if the caller is about to remove the only one, otherwise apply the
change. Two concurrent calls can read the same count before either commits, so two administrators
demoting each other can both pass. Measured on two admin rows and two sessions with an await point
between the read and the write (`/tmp/opencode/967probe.py`), the old pair answered
`['removed', 'removed']` and left **zero** active administrators — a deployment nobody can
administer — on both the in-memory database and a file-backed one in WAL mode. SQLite does not save
it: each transaction's write re-evaluates against the file after the other has committed, and
neither statement asks how many administrators there are.

The fix is to make the count part of the statement that writes. `reservation_statement()` builds one
UPDATE whose `WHERE` clause carries the count as a subquery, so SQLite decides "does an active
administrator survive this?" while it holds the write lock, and `reserve_admin_slot()` reads
`rowcount`: zero rows means this account is the last one, and the caller refuses. The same
measurement now answers `['removed', 'refused']` and leaves one administrator on both shapes.

The reservation writes the row's **own current value** on purpose: it exists to take the lock and
answer the count, not to change anything, so the door that reserves still performs its own mutation
(`is_admin = False`, `set_account_active`, the #168 deletion cascade) exactly as before. Holding the
write lock marginally earlier is not a new cost — every door that reserves was going to write in
this transaction anyway, and the two administrators involved are account edits, not the request path.

The two readers of the rule stay separate. `has_other_admin()` is the read-only form, which decides
whether the Profile page shows the erasure control (#294): a page render must not take the write
lock, so it keeps the plain count. `reserve_admin_slot()` is the form a write goes through, and
`ensure_not_last_admin()` is its REST flavour, raising the `409` the guide documents.
"""
from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from sqlalchemy import Update, func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel.ext.asyncio.session import AsyncSession

from ..models import User

# The REST wording, unchanged since §10.4: the tests and `docs/authentication.md` quote it.
LAST_ADMIN_REFUSAL = "Cannot remove the last active admin"


def _active_admin_count() -> ColumnElement[int]:
    """How many accounts are administrators that can sign in (is_admin and is_active)."""
    return select(func.count()).select_from(User).where(
        User.is_admin == True, User.is_active == True  # noqa: E712
    ).scalar_subquery()


def _takes_an_admin_out(target: User) -> bool:
    """Whether acting on this account removes an administrator from the active count.

    Promoting an account, reactivating one, or touching a non-administrator cannot reduce the count,
    so those acts reserve nothing — and a page that only renders a control for them costs no write
    lock at all.
    """
    return bool(target.is_admin and target.is_active)


def reservation_statement(target: User) -> Update:
    """One statement that both counts and reserves: the guard is in its `WHERE` clause.

    `SET is_admin = <the value it already holds>` changes nothing; what it buys is the write lock,
    under which SQLite evaluates the subquery. `rowcount == 0` therefore means the count said "this
    is the only one" at the moment the lock was taken, which is the ordering a separate count could
    never promise. `synchronize_session=False` because the statement writes the value the loaded row
    already holds: there is nothing for the identity map to learn.
    """
    return (
        update(User)
        .where(User.id == target.id)
        .where(_active_admin_count() > 1)
        .values(is_admin=target.is_admin)
        .execution_options(synchronize_session=False)
    )


async def has_other_admin(db: AsyncSession, target: User) -> bool:
    """Read-only form of the rule, for a page that has to *show* the constraint (#294).

    Rendering the Profile page's erasure control must not take SQLite's write lock, so this keeps the
    plain count. It is a hint, not a decision: the write doors go through `reserve_admin_slot()`,
    which is the half that can refuse.
    """
    if not _takes_an_admin_out(target):
        return True
    return (await db.scalar(select(func.count()).select_from(User).where(
        User.is_admin == True, User.is_active == True  # noqa: E712
    )) or 0) > 1


async def reserve_admin_slot(db: AsyncSession, target: User) -> bool:
    """True when this act may proceed: an active administrator survives it, and the count is held.

    Decides and holds in one statement (#967). A caller that gets False must refuse and write nothing;
    a caller that gets True holds the write lock for the rest of its transaction, so a concurrent
    act on another administrator cannot pass its own reservation until this one commits.

    A SQLite lock timeout is the same answer as the count refusing: it means another account change
    holds the writer slot (`busy_timeout`, §9), and the act is refused rather than surfacing as a
    `500` about the database. Anything else the driver raises is re-raised — a real storage failure
    must not read as "you are the last admin".
    """
    if not _takes_an_admin_out(target):
        return True
    try:
        # `exec()`, not `execute()`: SQLModel deprecates the latter on its sessions, and
        # `tests/test_invite_single_use_race.py` fails the suite on an offender while `ty` fails the
        # build on it (#1001). The `Result` it returns carries the same `rowcount`.
        result: Any = await db.exec(reservation_statement(target))
    except OperationalError as exc:
        text = str(exc).lower()
        if "locked" not in text and "busy" not in text:
            raise
        return False
    return bool(result.rowcount == 1)


async def ensure_not_last_admin(db: AsyncSession, target: User) -> None:
    """Refuse an action that would leave the system with no active admin (§10.4 lockout)."""
    if not await reserve_admin_slot(db, target):
        raise HTTPException(status_code=409, detail=LAST_ADMIN_REFUSAL)
