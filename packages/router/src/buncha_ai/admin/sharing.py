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

from ..models import Server, ServerUser, ShareScope, User
from ..share_windows import has_no_schedule, narrowing_ok

# One error string reused by every surface: REST 403 detail, SSR flash, import log reason.
WIDEN_DETAIL = "Admins may not widen sharing on a server they do not own (they may narrow it)."


async def sharing_widen_check(
    db: AsyncSession,
    server: Server,
    actor_id: int,
    new_scope: ShareScope | None,
    new_user_ids: Iterable[int] | None,
    new_windows: str | None = None,
) -> str | None:
    """Return an error message when a non-owner actor would widen a server's audience.

    `None` means the change is allowed: an owner edit, a no-op, or a narrowing (a tighter
    scope, or grantees who could already see the server). `new_scope=None` /
    `new_user_ids=None` mean "leave that field unchanged" (REST PATCH semantics); the SSR
    settings form always submits both fields, a bulk config import entry only the scope.

    `new_windows` is #693's schedule in its stored JSON form, and `None` likewise means "not being
    touched". Ruling 24662 ¶2 puts it under the same #141 rule with a minute-level test — a proposed
    schedule is a narrowing only when every minute it shares was already shared — so an admin may cut
    an hour off someone's window and may not add one, and `share_windows.narrowing_ok` is the one place
    that question is answered (it reads a window list into minutes first, which is what makes a set of
    overlapping windows judge correctly). The same ruling's parenthetical makes a **first** window on a
    server that has no schedule a widening as well, so only the owner ever draws one; that is the one
    case where the gate and the admission door read `[]` differently, and `has_no_schedule` is how the
    refusal says which of the two the caller hit.
    """
    if server.owner_id == actor_id:
        return None
    if new_windows is not None and not narrowing_ok(server.share_windows_json, new_windows):
        if has_no_schedule(server.share_windows_json):
            # The one refusal whose cause is not the arithmetic: nothing was shared before, so the
            # proposed windows are the first ones, and ruling 24662 ¶2 gives that act to the owner.
            return (f"{WIDEN_DETAIL} This edit: the server has no sharing schedule, and only its owner "
                    "can draw a first window on it.")
        return f"{WIDEN_DETAIL} This edit: the sharing schedule would share minutes it did not share before."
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


# #26: the ladder above, projected onto a row whose whole audience *is* its scope. A virtual
# profile's `specific` audience lives in grant rows, which a config entry never carries, so the
# scope alone decides whether a write can add a viewer — and a document is an artifact people
# replay, so replaying an old one must not hand a narrowed pool back to everybody.
_SCOPE_RANK = {ShareScope.owner: 0, ShareScope.specific: 1, ShareScope.all: 2}


def scope_narrowing_ok(old_scope: ShareScope, new_scope: ShareScope) -> bool:
    """True when moving a pool from `old_scope` to `new_scope` cannot add an audience.

    `all` reaches every account, `specific` reaches its grantees, `owner` reaches nobody else, so
    going down the ladder is always safe and going up is #141's refusal. Equal scopes are allowed:
    a re-import of the same document is a no-op, not a change worth refusing.
    """
    return _SCOPE_RANK[new_scope] <= _SCOPE_RANK[old_scope]


# #168 gap 3: a grant may only name a live, active account. The SSR picker presents only
# shareable candidates (`_shareable_users`), but REST callers can submit any id: an unknown
# one hits the FK constraint as a 500, and tombstoned or deactivated accounts would land as
# ghost grants — rows that resolve to nobody and can only be re-narrowed by an admin.
async def validate_share_targets(db: AsyncSession, user_ids: Iterable[int]) -> str | None:
    """Return a 422-ready error when share targets name unknown, tombstoned, or inactive users.

    `None` means every id is an existing, active account. Callers must run this BEFORE
    replacing grant rows, so a rejected edit leaves the previous grants untouched.
    """
    ids = set(user_ids)
    if not ids:
        return None
    rows = (await db.exec(select(User).where(User.id.in_(ids)))).all()
    live = {u.id for u in rows if u.deleted_at is None and u.is_active}
    bad = sorted(ids - live)
    if bad:
        listed = ", ".join(str(uid) for uid in bad)
        return f"Share grants must name existing, active accounts (unknown, deleted, or disabled: {listed})."
    return None
