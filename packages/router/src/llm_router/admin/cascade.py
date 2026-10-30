"""Soft-deletion and account-lifecycle helpers (§16.8).

Deleting an entity must never destroy analytics history. Servers, users, and (since
#168 gap 2) virtual profiles are tombstoned — ``deleted_at`` stamped, secrets wiped,
status deactivated — rather than removed, and client keys are revoked rather than
deleted. Because the parent rows survive, ``RequestLog`` and ``ServerMetrics`` keep
their server / key / user attribution, and the §9 foreign keys (declared without ON
DELETE cascade, with ``PRAGMA foreign_keys=ON``) are never orphaned.

Tombstoned rows are excluded from routing, health, and discovery loops and shown
badged in the admin UI. There is no permanent-purge path in v1.

The same module owns the #142 account-disable cascade: deactivating a user disables their
live servers ("no user, no server"), and no path may re-enable a server while its owner's
account is inactive — both are enforced here so every admin surface shares one implementation.
"""
from __future__ import annotations

import secrets

from sqlalchemy import delete
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.keys import clear_key_cache
from ..models import (
    ClientKey,
    ConnectionPin,
    ProfileUser,
    ResponseState,
    Server,
    ServerModel,
    ServerStatus,
    ServerUser,
    User,
    VirtualProfile,
    utcnow,
)
from ..proxy.route_gaps import GAP_FORGOT_RESET, route_gaps
from ..security import hash_password
from ..tunnel.registry import registry


async def tombstone_server(db: AsyncSession, server_id: int) -> None:
    """Deactivate + anonymize a server; keep it and its ServerMetrics for history.

    Wipes the connection secrets and dial target (tunnel token, upstream API key,
    engine URL) but keeps the friendly name so the tombstone stays recognizable in
    analytics. Operational rows (discovered models, share grants, pins, sticky
    response-state) are dropped; stats (ServerMetrics, RequestLog) are preserved.

    Tombstoning is a *disappearance* event (#124 vocabulary): the live tunnel socket
    is closed here too (#168 gap 1), shared by the user-delete and server-delete paths.
    The endpoint's disconnect cleanup (registry unregister, ``fail_all``, scheduler
    ``fail_server``, pin invalidation, offline badge) then does the rest — queued and
    in-flight tunnel requests fail instead of lingering, and the agent's reconnect is
    refused because the token hash and the live row are gone.
    """
    server = await db.get(Server, server_id)
    if server is None or server.deleted_at is not None:
        return
    server.deleted_at = utcnow()
    server.status = ServerStatus.offline
    server.tunnel_token_hash = None
    server.engine_api_key_enc = None
    server.engine_url = ""
    db.add(server)

    for model in (ServerModel, ServerUser, ConnectionPin, ResponseState):
        await db.exec(delete(model).where(model.server_id == server_id))

    # #233: a server that no longer exists keeps no routing memory, whatever the gap table holds.
    # #234 Part 2 names why: a deletion, not an engine re-fingerprint.
    route_gaps.forget(server_id, reason=GAP_FORGOT_RESET)

    conn = registry.get(server_id)
    if conn is not None:
        await conn.close(1000, "server deleted")


async def tombstone_profile(db: AsyncSession, profile_id: int) -> None:
    """Deactivate a virtual profile; keep the row and name for analytics (#168 gap 2).

    Mirrors ``tombstone_server`` semantics: stamp ``deleted_at`` — which excludes the pool
    from routing resolution (via ``profile_is_accessible``), from the REST/SSR lists, and
    from its ``(owner_id, name)`` slot — and wipe its ``ProfileUser`` grant rows. There are
    no secrets to wipe: the entries stay on the row so the tombstone stays recognizable in
    the admin UI, exactly as a server keeps its friendly name.
    """
    profile = await db.get(VirtualProfile, profile_id)
    if profile is None or profile.deleted_at is not None:
        return
    profile.deleted_at = utcnow()
    db.add(profile)
    await db.exec(delete(ProfileUser).where(ProfileUser.profile_id == profile_id))


async def owner_account_active(db: AsyncSession, owner_id: int) -> bool:
    """#142 revisit: "no user, no server" — a server is only enableable while its owner's
    account is live. A disabled (or tombstoned) owner's servers must stay disabled: otherwise
    whoever triggered the disable could keep running the account's fleet while the owner is
    locked out of their own administration. Re-enabling a server requires reactivating its
    owner first. Callers must enforce this on every path that sets ``Server.enabled = True``.
    """
    owner = await db.get(User, owner_id)
    return owner is not None and owner.is_active and owner.deleted_at is None


async def disable_owner_servers(db: AsyncSession, owner_id: int) -> int:
    """#142 revisit: deactivating an account disables every live server it owns — the same
    manual ``enabled = False`` switch as the per-server disable (#33), so routing stops
    immediately (eligibility gates on ``enabled``) while tunnels and in-flight streams drain
    exactly like a server-level disable (#124: drain, not cut). Tombstoned servers are left
    alone (already out of routing). Does not commit; runs inside the caller's transaction
    alongside the ``is_active`` flip. Servers are NOT auto-restored on reactivation — an
    explicit per-server enable is deliberate, and only possible once the owner is active.
    Returns how many servers were flipped.
    """
    servers = (
        await db.exec(
            select(Server).where(Server.owner_id == owner_id, Server.deleted_at.is_(None))
        )
    ).all()
    flipped = 0
    for server in servers:
        if server.enabled:
            server.enabled = False
            db.add(server)
            flipped += 1
    return flipped


async def deactivate_user(db: AsyncSession, user_id: int) -> None:
    """Deactivate + anonymize a user; revoke their keys, tombstone their servers/profiles.

    The account row survives (so ``RequestLog.user_id`` stays attributed) but is made
    unusable: a unique tombstone username, no email, an unverifiable password hash,
    and ``is_admin``/``is_active`` cleared. Their client keys are revoked (kept, so
    per-key stats survive), their servers are tombstoned (kept, so per-server stats
    survive), and their virtual profiles are tombstoned with grant rows wiped (#168
    gap 2). Admin API tokens are left in place but become inert — the auth layer
    rejects any credential for an inactive user.
    """
    user = await db.get(User, user_id)
    if user is None or user.deleted_at is not None:
        return
    now = utcnow()
    user.username = f"deleted-{user.id}-{secrets.token_hex(4)}"
    user.email = None
    # A well-formed but unknown hash: verify_password can never succeed, and
    # needs_rehash never sees a malformed value.
    user.password_hash = hash_password(secrets.token_urlsafe(24))
    user.is_admin = False
    user.is_active = False
    user.deleted_at = now
    db.add(user)

    # Revoke (do not delete) their client keys so RequestLog.key_id stays attributed.
    keys = (
        await db.exec(
            select(ClientKey).where(
                ClientKey.user_id == user_id, ClientKey.revoked_at.is_(None)
            )
        )
    ).all()
    for key in keys:
        key.revoked_at = now
        db.add(key)
    if keys:
        clear_key_cache()

    # Tombstone (do not delete) their servers so ServerMetrics + request history survive.
    for server in (
        await db.exec(
            select(Server).where(Server.owner_id == user_id, Server.deleted_at.is_(None))
        )
    ).all():
        await tombstone_server(db, server.id)

    # Tombstone (do not delete) their virtual profiles; their grant rows are wiped too.
    for profile in (
        await db.exec(
            select(VirtualProfile).where(
                VirtualProfile.owner_id == user_id, VirtualProfile.deleted_at.is_(None)
            )
        )
    ).all():
        await tombstone_profile(db, profile.id)

    # A deactivated user keeps no access grants on other users' servers or profiles.
    await db.exec(delete(ServerUser).where(ServerUser.user_id == user_id))
    await db.exec(delete(ProfileUser).where(ProfileUser.user_id == user_id))
