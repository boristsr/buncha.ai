"""Safe deletion helpers.

The §9 schema declares foreign keys without ON DELETE cascade (and SQLite runs with
``PRAGMA foreign_keys=ON``), so removing a server or user must clear its dependents
explicitly. Request logs are preserved (their server/key references are nulled) so
analytics history survives a server being torn down.
"""
from __future__ import annotations

from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..models import (
    AdminApiToken,
    ClientKey,
    ConnectionPin,
    InviteCode,
    RequestLog,
    ResponseState,
    Server,
    ServerMetrics,
    ServerModel,
    ServerUser,
    User,
)


async def delete_server_cascade(db: AsyncSession, server_id: int) -> None:
    """Remove a server and every row that references it; keep RequestLog (null the ref)."""
    await db.exec(update(RequestLog).where(RequestLog.server_id == server_id).values(server_id=None))
    for model in (ServerModel, ServerUser, ConnectionPin, ServerMetrics, ResponseState):
        await db.exec(delete(model).where(model.server_id == server_id))
    server = await db.get(Server, server_id)
    if server is not None:
        await db.delete(server)


async def delete_user_cascade(db: AsyncSession, user_id: int) -> None:
    """Remove a user plus their servers, keys, tokens, and invite codes (cascade-safe)."""
    # 1) Owned servers (and their dependents) first.
    for server in (await db.exec(select(Server).where(Server.owner_id == user_id))).all():
        await delete_server_cascade(db, server.id)

    # 2) Client keys: null log/response refs, drop pins, then the key rows.
    for key in (await db.exec(select(ClientKey).where(ClientKey.user_id == user_id))).all():
        await db.exec(update(RequestLog).where(RequestLog.key_id == key.id).values(key_id=None))
        await db.exec(update(ResponseState).where(ResponseState.key_id == key.id).values(key_id=None))
        await db.exec(delete(ConnectionPin).where(ConnectionPin.key_id == key.id))
        await db.exec(delete(ClientKey).where(ClientKey.id == key.id))

    # 2b) The user's own request history: null the user ref so analytics survive.
    await db.exec(update(RequestLog).where(RequestLog.user_id == user_id).values(user_id=None))

    # 3) Admin API tokens.
    await db.exec(delete(AdminApiToken).where(AdminApiToken.user_id == user_id))

    # 4) Invite codes: null "used_by" refs, delete codes this user created.
    await db.exec(update(InviteCode).where(InviteCode.used_by == user_id).values(used_by=None))
    await db.exec(delete(InviteCode).where(InviteCode.created_by == user_id))

    # 5) Grants on other users' servers.
    await db.exec(delete(ServerUser).where(ServerUser.user_id == user_id))

    user = await db.get(User, user_id)
    if user is not None:
        await db.delete(user)
