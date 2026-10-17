"""Active-scoped name uniqueness (§6.5).

Server names and usernames must be unique among *active* entries: a new or renamed entry
cannot reuse the name of one that is still live. Tombstoned rows keep their friendly name
for analytics but are excluded here, so a name becomes reusable once every copy of it has
been deleted. Disabled-but-not-deleted accounts still reserve their username.

Enforced at the application layer (web forms + REST API) rather than a hard DB index, so
existing tombstoned duplicates (which legitimately share a name with an active row) do not
violate it.
"""
from __future__ import annotations

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..models import Server, User


async def active_server_name_taken(
    db: AsyncSession, name: str, *, exclude_id: int | None = None
) -> bool:
    """True when an active (non-tombstoned) server already uses ``name``.

    Global across all owners: the ``server/model`` namespace prefix must be unambiguous for
    any key's authorized server set. ``exclude_id`` lets a rename ignore the row itself.
    """
    stmt = select(Server.id).where(Server.name == name, Server.deleted_at.is_(None))
    if exclude_id is not None:
        stmt = stmt.where(Server.id != exclude_id)
    return (await db.exec(stmt)).first() is not None


async def username_taken(
    db: AsyncSession, username: str, *, exclude_id: int | None = None
) -> bool:
    """True when a live account (active or disabled, not tombstoned) already uses ``username``.

    Tombstoned users are renamed on delete, so they never match; the ``deleted_at`` filter
    makes the active-scope explicit and future-proof.
    """
    stmt = select(User.id).where(User.username == username, User.deleted_at.is_(None))
    if exclude_id is not None:
        stmt = stmt.where(User.id != exclude_id)
    return (await db.exec(stmt)).first() is not None


async def email_taken(
    db: AsyncSession, email: str, *, exclude_id: int | None = None
) -> bool:
    """True when a live account already registered ``email`` (active-scoped, mirrors username).

    Empty/None emails are never considered taken — many accounts legitimately have no email.
    Tombstoned accounts are excluded, so a deleted account frees its email for reuse.
    """
    if not email:
        return False
    stmt = select(User.id).where(User.email == email, User.deleted_at.is_(None))
    if exclude_id is not None:
        stmt = stmt.where(User.id != exclude_id)
    return (await db.exec(stmt)).first() is not None
