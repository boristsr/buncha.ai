"""Soft-deletion and account-lifecycle helpers (§16.8).

Deleting an entity must never destroy analytics history. Servers, users, and (since
#168 gap 2) virtual profiles are tombstoned — ``deleted_at`` stamped, secrets wiped,
status deactivated — rather than removed, and client keys are revoked rather than
deleted. Because the parent rows survive, ``RequestLog`` and ``ServerMetrics`` keep
their server / key / user attribution, and the §9 foreign keys (declared without ON
DELETE cascade, with ``PRAGMA foreign_keys=ON``) are never orphaned.

Tombstoned rows are excluded from routing, health, and discovery loops and shown
badged in the admin UI. There is no permanent-purge path in v1.

The same module owns the enable guard for #142's "no user, no server": no path may put a server back
into rotation while its owner's account is inactive. The *routing* half of that rule is a gate on
live account state (`proxy.eligibility.inactive_owner_ids`), not a write to the fleet — #292 removed
the cascade that used to flip ``enabled`` on every server, because a blanket write cannot be undone
selectively and #194 says re-enabling a machine is its owner's decision.
"""
from __future__ import annotations

import secrets

from sqlalchemy import delete
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.account_state import account_may_route
from ..models import (
    ClientKey,
    ConnectionPin,
    ProfileUser,
    ResponseState,
    RouteVerdict,
    Server,
    ServerModel,
    ServerStatus,
    ServerUser,
    User,
    VirtualProfile,
    utcnow,
)
from ..proxy.route_gaps import GAP_FORGOT_RESET, route_gaps
from ..security import hash_password_async
from ..tunnel.registry import registry


async def tombstone_server(db: AsyncSession, server_id: int) -> None:
    """Deactivate + anonymize a server; keep it and its ServerMetrics for history.

    Wipes the connection secrets and dial target (tunnel token, upstream API key,
    engine URL) but keeps the friendly name so the tombstone stays recognizable in
    analytics. Operational rows (discovered models, share grants, pins, sticky
    response-state) are dropped; stats (ServerMetrics, RequestLog) are preserved.

    Tombstoning is a *disappearance* event (#406's vocabulary for the switch is a *cut*, and this is
    the harder thing): the live tunnel socket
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

    for model in (ServerModel, ServerUser, ConnectionPin, ResponseState, RouteVerdict):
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
    """#142 revisit, refined by #292: a server is only enableable while its owner's account is live.

    Whoever suspended an account must not be able to keep that account's fleet running while the
    owner is locked out of their own administration, so enabling a server requires an active owner
    first — on every path that sets ``Server.enabled = True``: the REST ``PATCH`` and the REST
    enable/disable pair (`admin/servers.py`), and the panel's toggle (`admin/web.py`). Bulk config
    import never reaches this: it does not write ``enabled`` at all. Routing no longer needs this
    per row: it consults the owner's state once per request as a gate
    (`proxy.eligibility.inactive_owner_ids`), which is why #292 removed the cascade write that used
    to sit beside it.

    One predicate for both shapes (#292's rule against two definitions of "live account"): the same
    ``account_may_route`` the bulk gate and the write gates use.
    """
    return account_may_route(await db.get(User, owner_id))


async def deactivate_user(db: AsyncSession, user_id: int) -> None:
    """Deactivate + anonymize a user; revoke their keys, tombstone their servers/profiles.

    The account row survives (so ``RequestLog.user_id`` stays attributed) but is made
    unusable: a unique tombstone username, no email, an unverifiable password hash,
    and ``is_admin``/``is_active`` cleared. Their client keys are revoked (kept, so
    per-key stats survive), their servers are tombstoned (kept, so per-server stats
    survive), and their virtual profiles are tombstoned with grant rows wiped (#168
    gap 2). Admin API tokens are left in place but become inert.

    #292 is why the tombstone clears ``deleted_at`` and not just ``is_active``: a *suspended*
    account now keeps signing in and keeping its admin tokens working, so only ``deleted_at`` means
    "credential-inert". Every auth check therefore reads both facts (``auth/account_state``), and an
    anonymized row is refused even if some later path set ``is_active`` back.
    """
    user = await db.get(User, user_id)
    if user is None or user.deleted_at is not None:
        return
    now = utcnow()
    user.username = f"deleted-{user.id}-{secrets.token_hex(4)}"
    user.email = None
    # A well-formed but unknown hash: verify_password can never succeed, and
    # needs_rehash never sees a malformed value.
    user.password_hash = await hash_password_async(secrets.token_urlsafe(24))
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
    # Neither cache is flushed here, for one reason (#395, #959): this function does not commit — its
    # caller does (`account_lifecycle.delete_account`) — and a flush inside an open transaction lands
    # while the tombstone is still invisible to the next reader. The key cache was the half #395's
    # comment noticed without fixing: evicting here dropped the account's cached principals, then the
    # work still to come (an argon2 hash for the tombstone's unusable password, ~49 ms on a worker
    # thread #398, then every server and pool tombstoned and the grant rows deleted, each an await)
    # left a window in which a `/v1` request resolved the still-unrevoked key and cached it again for
    # the full 60 s TTL — an erased account still routing after its erasure committed. Both flushes
    # belong after that commit: `evict_user_keys` beside the #292 rule it protects (a tombstone makes
    # keys, tokens and sessions inert), and `clear_owner_gate_cache` beside the #292 fact that an
    # account which is gone parks its servers.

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
