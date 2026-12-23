"""Routing blacklist self-service API (#691): list / add / remove one's own exclusions.

The blacklist is a caller-side opt-out, not a sharing grant: it narrows what *this account's*
requests may be routed through, and never widens who may serve whom. Every route here is
owner-only over the caller's own rows — an entry naming somebody else's list answers 404, the
same least-privilege shape the key and server routes use (#141's rule stated the other way:
nothing on this surface touches another account's state).

The evaluation lives in `proxy/eligibility.py::authorized_servers`, inside the share-scope
envelope and after the private-key confinement, per the ruling (ticket #691, comment 23293).

#1017 amended #691's target rule for servers: a server can be excluded only when the caller can see it
(`analytics.server_is_visible()` — own, `share_scope: all`, or a grant), so a missing id and an
invisible one answer the same `404` and the endpoint cannot be used to enumerate the fleet. The owner
half is unchanged: every username is public on the Leaderboard (#645), so an owner id is not a secret.
Entries written before the amendment still resolve their targets with #962's withholding rule.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.account_state import admin_authority_holds
from ..auth.deps import require_active_account, require_user
from ..db import session_scope
from ..models import Server, User, UserBlacklist
from ..monitor.analytics import server_is_visible
from ..schemas.admin import BlacklistCreate, BlacklistEntryOut
from .row_id import RowId

router = APIRouter(prefix="/admin/api/v1/blacklist", tags=["admin-blacklist"])


async def _entry_out(db: AsyncSession, row: UserBlacklist, viewer: User) -> BlacklistEntryOut:
    """One row with its target's name resolved **when the viewer may see that target** (#962).

    A server's name is its public-id prefix, and #206 withholds a foreign server's identity from an
    account that neither owns it nor holds a grant for it. An entry can be created by `server_id`
    alone, so resolving the name unconditionally turned the caller's own list into a read of somebody
    else's machine: `POST /blacklist {"server_id": 7}` then `GET /blacklist` answered with that
    server's name to a caller who could not see it anywhere else. `analytics.server_is_visible()` is
    the fleet rule's single-row form, so this door and the Servers and Analytics pages answer the
    visibility question the same way; a withheld name is `None`, never a guess, and the id is still
    returned because the entry needs to be readable and removable by something.

    An account's username is not withheld. The Leaderboard publishes usernames to every signed-in
    account by ruling (#645), so naming a fleet the caller excluded tells them nothing the roster
    they can already read does not.
    """
    server_name: str | None = None
    owner_name: str | None = None
    if row.server_id is not None:
        seen = await server_is_visible(
            db, row.server_id, user_id=viewer.id, is_admin=admin_authority_holds(viewer)
        )
        if seen:
            server = await db.get(Server, row.server_id)
            server_name = server.name if server is not None else None
    if row.owner_id is not None:
        owner = await db.get(User, row.owner_id)
        owner_name = owner.username if owner is not None else None
    return BlacklistEntryOut(
        id=row.id,
        kind="server" if row.server_id is not None else "owner",
        server_id=row.server_id,
        server_name=server_name,
        owner_id=row.owner_id,
        owner_name=owner_name,
    )


@router.get("", response_model=list[BlacklistEntryOut])
async def list_blacklist(
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[BlacklistEntryOut]:
    """The caller's own exclusions, oldest first. Only these — the list is the account's own."""
    rows = (
        await db.exec(
            select(UserBlacklist)
            .where(UserBlacklist.user_id == user.id)
            .order_by(UserBlacklist.id)
        )
    ).all()
    return [await _entry_out(db, row, user) for row in rows]


@router.post("", response_model=BlacklistEntryOut, status_code=201)
async def create_blacklist_entry(
    body: BlacklistCreate,
    user: User = Depends(require_active_account),
    db: AsyncSession = Depends(session_scope),
) -> BlacklistEntryOut:
    """Add one exclusion. Exactly one of `server_id` / `owner_id`; a duplicate answers 409.

    The target must exist and not be tombstoned, and a server target must be visible to the caller
    (#1017): an invisible server and a missing id both answer `404`, so ids cannot be walked to
    enumerate the fleet. Blacklisting *yourself* as an owner is refused — the ruling's ask is
    excluding another account's fleet, and a row excluding one's own servers wholesale would take
    the account's own traffic down with no one to tell it why. Blacklisting one of your own servers
    is allowed: an account that wants its own machine out of its own rotation has said so in as many
    words.
    """
    if (body.server_id is None) == (body.owner_id is None):
        raise HTTPException(
            status_code=422,
            detail="Exactly one of server_id or owner_id must be set — an entry excludes one "
                   "server or one account's whole fleet, never both and never neither.",
        )
    if body.owner_id is not None and body.owner_id == user.id:
        raise HTTPException(
            status_code=422,
            detail="An account cannot blacklist itself as an owner — the exclusion exists to keep "
                   "another account's servers out of this account's routing. To keep your own "
                   "servers out of your own rotation, blacklist them one by one.",
        )
    if body.server_id is not None:
        server = await db.get(Server, body.server_id)
        if server is None or server.deleted_at is not None or not await server_is_visible(
            db, server.id, user_id=user.id, is_admin=admin_authority_holds(user)
        ):
            raise HTTPException(status_code=404, detail="Server not found")
        existing = (
            await db.exec(
                select(UserBlacklist).where(
                    UserBlacklist.user_id == user.id,
                    UserBlacklist.server_id == body.server_id,
                )
            )
        ).first()
        if existing is not None:
            raise HTTPException(status_code=409, detail="That server is already blacklisted")
        row = UserBlacklist(user_id=user.id, server_id=body.server_id)
    else:
        owner = await db.get(User, body.owner_id)
        if owner is None or owner.deleted_at is not None:
            raise HTTPException(status_code=404, detail="User not found")
        existing = (
            await db.exec(
                select(UserBlacklist).where(
                    UserBlacklist.user_id == user.id,
                    UserBlacklist.owner_id == body.owner_id,
                )
            )
        ).first()
        if existing is not None:
            raise HTTPException(status_code=409, detail="That account is already blacklisted")
        row = UserBlacklist(user_id=user.id, owner_id=body.owner_id)
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return await _entry_out(db, row, user)


@router.delete("/{entry_id}", status_code=204)
async def remove_blacklist_entry(
    entry_id: RowId,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    """Remove one of the caller's own exclusions (204, no body).

    An entry that is not this account's answers 404, as does an unknown id — the list is private
    state, and one account cannot even see that another has an entry naming a given server.
    """
    row = await db.get(UserBlacklist, entry_id)
    if row is None or row.user_id != user.id:
        raise HTTPException(status_code=404, detail="Blacklist entry not found")
    await db.delete(row)
    await db.commit()
    return Response(status_code=204)
