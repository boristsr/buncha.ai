"""#141: sharing on servers the actor does not own is the owner's prerogative.

Object ownership is owner-or-admin, but an admin's power over someone else's server is
operational/safety only: they may NARROW sharing — tighten `share_scope` (`all` →
`specific` → `owner`) or drop grantees — and never create or widen it. "Widening" means any
user gaining server visibility they lacked before: the scope becoming `all`, or grant rows
becoming live (or activated from dormant rows) for a user outside the previous audience.
Owner edits are unconstrained. Shared by the REST, SSR, and bulk-config-import paths; ties
into the least-privilege review (#105/#107).
"""
from __future__ import annotations

from collections.abc import Iterable

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..models import Server, ServerUser, ShareScope

# One error string reused by every surface: REST 403 detail, SSR flash, import log reason.
WIDEN_DETAIL = "Admins may not widen sharing on a server they do not own (they may narrow it)."


async def sharing_widen_check(
    db: AsyncSession,
    server: Server,
    actor_id: int,
    new_scope: ShareScope | None,
    new_user_ids: Iterable[int] | None,
) -> str | None:
    """Return an error message when a non-owner actor would widen a server's audience.

    `None` means the change is allowed: an owner edit, a no-op, or a narrowing (a tighter
    scope, or grantees who could already see the server). `new_scope=None` /
    `new_user_ids=None` mean "leave that field unchanged" (REST PATCH semantics); the SSR
    settings form always submits both fields, a bulk config import entry only the scope.
    """
    if server.owner_id == actor_id:
        return None
    old_scope = server.share_scope
    scope_after = new_scope if new_scope is not None else old_scope

    if scope_after == ShareScope.all:
        # `all` grants every user: legal only when everyone could already see the server.
        return None if old_scope == ShareScope.all else WIDEN_DETAIL
    if scope_after == ShareScope.owner:
        # Grants are dormant under `owner`: nobody gains visibility.
        return None

    # Effective scope is `specific`: compare the non-owner audiences before and after.
    grant_rows = (await db.exec(select(ServerUser).where(ServerUser.server_id == server.id))).all()
    grants = {row.user_id for row in grant_rows}
    live_ids = set(new_user_ids) if new_user_ids is not None else grants
    audience_after = {uid for uid in live_ids if uid != server.owner_id}
    if old_scope == ShareScope.all:
        return None  # every user had access: any specific set is a narrowing
    audience_before = {uid for uid in grants if uid != server.owner_id} if old_scope == ShareScope.specific else set()
    if audience_after <= audience_before:
        return None
    return WIDEN_DETAIL
