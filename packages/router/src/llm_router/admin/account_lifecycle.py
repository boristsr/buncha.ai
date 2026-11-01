"""Changing an account's state, and what its owner learns about it (#292).

The maintainer's rule, from #168's review: a disabled account's engines stop, but the account must
not lose control of its own machines. Both halves are satisfied without touching the server rows:

- **Nothing is flipped on the fleet.** Routing consults the owner's live state
  (`proxy/eligibility.py`), so deactivating an account removes its servers from candidacy and
  reactivating it brings back exactly the servers its owner had enabled — while the ones they
  switched off stay off. `disable_owner_servers`, which used to write `enabled = False` on every
  server here, is gone for that reason: a write cannot be undone that selectively, and #194's rule
  is that re-enabling a machine belongs to its owner.
- **The act is announced.** A suspension has the blast radius of revoking a tunnel token, so it
  follows #243's answer D like #288's revocation does: a durable `accountedit` row naming the actor
  and counting what stopped, plus one notification to the affected owner (not one per grantee). An
  account acting on itself records nothing — there is nobody to tell.

One function, `set_account_active`, backs both admin surfaces (the REST `PATCH /users/{id}` and the
panel's `POST /users/{id}/toggle-active`). Two surfaces each flipping the flag on their own is how
one of them ends up not flushing the key cache, not announcing, or not stamping #276's session
cut-off.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.keys import clear_key_cache
from ..models import (
    ACCOUNT_EDIT_KIND_DISABLED,
    ACCOUNT_EDIT_KIND_ENABLED,
    ClientKey,
    Server,
    ServerUser,
    ShareScope,
    User,
    utcnow,
)
from ..notify import AccountDisabled, AccountEnabled
from .credential_revocation import record_account_act


@dataclass(frozen=True)
class AccountStateChange:
    """What one state flip moved, for the caller's message to the operator (#292).

    The counts are computed *before* the flip is described to anyone, so the sentence an operator
    reads is about the fleet they can still see rather than a guess at what the flag did.
    `shared_servers` names the machines that were shared beyond the account, because those stopped
    somebody else's routes as well and the operator needs to know whose.
    """

    active: bool
    keys: int
    servers: int
    routing_servers: int
    shared_servers: list[str]

    def message(self) -> str:
        """Plain wording for the panel — a routing exclusion, because nothing was written.

        The old sentence reported "N of their server(s) disabled", which was true only while a
        disable wrote `enabled = False` on each row (#142). Saying that now would claim a change to
        machines that did not happen and hide the fact that a reactivation undoes the exclusion by
        itself.
        """
        if self.active:
            return (
                f"Account reactivated — {self.routing_servers} of their server(s) route again and "
                f"{self.keys} client key(s) authenticate again. Servers their owner switched off "
                "stay off. Any browser session signed in during the suspension is expired."
            )
        shared = (
            f"; {len(self.shared_servers)} of those were shared with other accounts"
            if self.shared_servers
            else ""
        )
        return (
            f"Account deactivated — {self.routing_servers} of their server(s) are out of routing "
            f"and {self.keys} client key(s) refuse{shared}. Nothing was written to their servers, "
            "so reactivating the account brings back exactly what its owner had enabled."
        )


async def _fleet(db: AsyncSession, user_id: int) -> tuple[int, list[Server], list[str]]:
    """(live client keys, live owned servers, the names of those servers that were shared).

    A revoked key is not counted: it was already refusing, so it stopped nothing. A tombstoned
    server is not counted either — it was already out of routing (`deleted_at`), and reporting it as
    newly stopped would double-count the deletion. A server counts as shared when its scope is `all`
    or a `ServerUser` row names a grantee, which is the same two facts eligibility uses to decide
    candidacy (#292 names the grantee's loss because a grantee cannot fix it themselves).
    """
    keys = await db.scalar(
        select(func.count())
        .select_from(ClientKey)
        .where(ClientKey.user_id == user_id, ClientKey.revoked_at.is_(None))
    )
    servers = list(
        (
            await db.exec(
                select(Server).where(Server.owner_id == user_id, Server.deleted_at.is_(None))
            )
        ).all()
    )
    shared = [s.name for s in servers if s.share_scope == ShareScope.all]
    ids = [s.id for s in servers if s.id is not None]
    if ids:
        granted = (
            await db.exec(select(ServerUser.server_id).where(ServerUser.server_id.in_(ids)))
        ).all()
        # SQLModel's `exec` returns scalars for a single-column select (the same shape
        # `_model_counts` reads in `admin/servers.py`), so these rows are ids, not one-field tuples.
        named = {int(sid) for sid in granted}
        shared += [
            s.name for s in servers if s.id in named and s.share_scope != ShareScope.all
        ]
    return int(keys or 0), servers, sorted(shared)


async def set_account_active(
    db: AsyncSession, target: User, actor: User, *, active: bool
) -> AccountStateChange:
    """Flip an account's state on the caller's behalf; announce what it stopped or restored.

    The caller has already cleared the last-active-admin guard (`admin/users._ensure_not_last_admin`,
    the panel's `_has_other_admin`) and rejected a tombstoned target; this function does the flip and
    everything that follows from it, so both surfaces flush, stamp, record and notify identically.

    Three things happen besides the flag, and each belongs to a different ticket:

    - `clear_key_cache()` on a suspension, so the account's inference keys stop on this worker
      instead of aging out (#168 gap 4 — other workers stay bounded by the ≤60 s lookup TTL, §13).
      A reactivation needs no flush: a refused key is never cached, so the next lookup is already
      honest.
    - `sessions_invalidated_at` on a reactivation (#276). Since #292 a suspended account can sign in,
      so a session can be opened *during* the window; without the stamp it would carry on into the
      reactivated account with nobody having to sign in again after the state changed.
    - The record and notification, only when this is a foreign act (#243 D).
    """
    keys, servers, shared = await _fleet(db, target.id or -1)
    routing = [s for s in servers if s.enabled]

    target.is_active = active
    if active:
        target.sessions_invalidated_at = utcnow()
    db.add(target)
    await db.commit()
    if not active:
        clear_key_cache()

    announced = actor.id is not None and actor.id != target.id
    if announced:
        changes = [
            f"{'let' if active else 'stopped'} {len(routing)} server(s) and {keys} client key(s) "
            f"{'route again' if active else 'from routing'}"
        ]
        if shared:
            changes.append(
                f"{'restored' if active else 'removed'} the shared route(s) "
                + ", ".join(f"'{n}'" for n in shared)
            )
        await record_account_act(
            db, target, actor,
            kind=ACCOUNT_EDIT_KIND_ENABLED if active else ACCOUNT_EDIT_KIND_DISABLED,
            changes=changes,
            event=(
                AccountEnabled(
                    username=target.username, actor_name=actor.username,
                    keys=keys, servers=len(routing),
                )
                if active
                else AccountDisabled(
                    username=target.username, actor_name=actor.username,
                    keys=keys, servers=len(routing), shared_servers=shared,
                )
            ),
            log_name="account_state_changed_by_admin",
            active=active,
            keys=keys,
            servers=len(routing),
            shared=len(shared),
        )

    return AccountStateChange(
        active=active,
        keys=keys,
        servers=len(servers),
        routing_servers=len(routing),
        shared_servers=shared,
    )
