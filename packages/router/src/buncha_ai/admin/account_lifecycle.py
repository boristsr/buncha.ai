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

#294 added the other end of the lifecycle: `delete_account`, which erases an account — its own or
another's — through #168's cascade. A suspension stops work and is reversible; an erasure is neither,
so it gets its own entry point, its own audit kind, and an announcement written after the anonymizing
so it cannot quote the identity the erasure removed. The same reason applies to the actor's name on a
self-delete: it is recorded as `self`, because the account that acted has no name left to print.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.keys import evict_user_keys
from ..models import (
    ACCOUNT_EDIT_KIND_DELETED,
    ACCOUNT_EDIT_KIND_DISABLED,
    ACCOUNT_EDIT_KIND_ENABLED,
    EDIT_SOURCE_CASCADE,
    ClientKey,
    Server,
    ServerUser,
    ShareScope,
    User,
    VirtualProfile,
    utcnow,
)
from ..notify import AccountDeleted, AccountDisabled, AccountEnabled
from ..proxy.eligibility import clear_owner_gate_cache  # #395: the parked-owner set's ≤60 s window
from .cascade import deactivate_user
from .credential_revocation import record_account_act
from .pii_vault import capture
from .server_authority import record_edit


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

    - `evict_user_keys(target.id)` on a suspension, so the account's inference keys stop on this worker
      instead of aging out (#168 gap 4 — other workers stay bounded by the ≤60 s lookup TTL, §13). Only
      this account's cached principals are dropped: an administrator acting on one account has no reason to
      make every other caller re-read its keys (#449).
      A reactivation needs no eviction: a refused key is never cached, so the next lookup is already
      honest.
    - `clear_owner_gate_cache()` on **both** directions (#395). The parked-owner set the routing
      gate consults is cached on the same ≤60 s window, and unlike a key it stores the negative
      fact — the ids that are parked — so an entry left standing after a reactivation would keep
      this account's whole fleet out of routing for a minute after an administrator said it may
      serve again. Same reason a stale entry after a suspension would keep it serving.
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
        evict_user_keys(target.id)
    clear_owner_gate_cache()  # #395: both directions, see the docstring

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


# One sentence for both surfaces that can erase an account (#294): the password re-check failed, or no
# password was sent at all. Keeping them identical is deliberate — a caller that gets a different
# answer for "you sent nothing" than for "you sent the wrong thing" has learned something about the
# account, and this is the one place where the account is being asked to prove it owns itself.
SELF_DELETE_REFUSAL = (
    "The password does not match this account, so the account was not deleted. "
    "Erasing an account needs its password, not only its credential."
)


@dataclass(frozen=True)
class AccountDeletion:
    """What one erasure removed, for the caller's message and the durable record (#294).

    Like `AccountStateChange`, the counts are taken **before** the cascade, because afterwards the
    account's own rows say `deleted` and its username is a tombstone marker: a sentence built after
    the fact would report nothing about machines that were there a moment earlier.

    `self_service` decides who is being addressed. An account that erased itself is reading a
    sentence about its own vanished machines and has to be told the session is over; an administrator
    is reading a sentence about somebody else's fleet, and the part they need is whose routes stopped.
    """

    self_service: bool
    actor_name: str
    keys: int
    servers: int
    profiles: int
    shared_servers: list[str]

    def message(self) -> str:
        """Plain wording for the surface that performed the act.

        Both versions say the three things an erasure has to admit: the credentials are gone, the
        rows are tombstones rather than gone, and history is kept. Neither euphemises the
        irreversibility, and neither names an account — the one this is about has just been erased,
        and an administrator's copy says "account", not the username the cascade rewrote.
        """
        if self.self_service:
            return (
                f"Your account is deleted. Your {self.keys} client key(s) are revoked, your "
                f"{self.servers} server(s) and {self.profiles} virtual profile(s) are tombstoned, and "
                "request history is kept. This cannot be undone, and this browser is signed out."
            )
        shared = (
            f", {len(self.shared_servers)} of them shared with other accounts"
            if self.shared_servers
            else ""
        )
        return (
            f"Account deleted — {self.servers} server(s) and {self.profiles} virtual profile(s) "
            f"tombstoned{shared}, {self.keys} client key(s) revoked. Request history is kept, and the "
            "account cannot be restored."
        )


async def _profiles(db: AsyncSession, user_id: int) -> int:
    """Live virtual profiles this account owns; tombstoned ones already left routing (#168 gap 2)."""
    return int(
        await db.scalar(
            select(func.count())
            .select_from(VirtualProfile)
            .where(VirtualProfile.owner_id == user_id, VirtualProfile.deleted_at.is_(None))
        )
        or 0
    )


async def delete_account(db: AsyncSession, target: User, actor: User) -> AccountDeletion:
    """Erase an account — its own or another's — and record that it happened (#294).

    One function backs all three entry points (`DELETE /users/{id}`, the panel's row delete, and the
    self-service routes on the Profile page and `POST /users/me/delete`). #108's rule is that a
    feature is reachable through the documented interface, and #168's rule is that there is exactly
    one cascade; if each surface anonymized on its own, one of them would be the version that forgets
    to revoke a key, close a socket or flush the cache.

    `deactivate_user` runs unchanged — the username becomes a tombstone marker, the email and password
    go, keys are revoked rather than deleted, servers and profiles are tombstoned rather than deleted,
    grant rows are dropped, and the live tunnel sockets close (#168 gap 1). What this adds on top is
    the vault row (#293), then the audit row and the notification, both **after** the cascade so
    neither can copy an identity the erasure removed:

    - `pii_vault.capture` runs **before** the cascade, because it is copying the identity the cascade
      destroys. It is the one write point for all three erasure surfaces, and it is absent from
      #292's disable path on purpose — a suspension keeps its account readable.

    - the `accountedit` row names the actor as `self` when the account erased itself, which is the
      only honest answer for an act whose actor no longer has a name worth printing. The account row
      is still what explains the erasure to the people left routing against nothing, because it names
      the servers that were shared and says the account is gone; the per-server rows (#299) say the
      same thing about one machine, to whoever opens that machine's trail.
    - `account_deleted` names the servers that were shared, never the account. A grantee can act on
      "these hosts are gone"; a username on a notification channel is a copy of what was just erased.

    Guards belong to the caller: the last-active-admin refusal and the already-deleted refusal are
    stated differently by a REST status and a page flash, and a self-delete has to re-check the
    password before anything here runs. The caller's own session is its business too — this writes to
    the database, not to a cookie.
    """
    keys, servers, shared = await _fleet(db, target.id or -1)
    profiles = await _profiles(db, target.id or -1)
    self_service = actor.id == target.id

    # #293: copy the identity the cascade is about to destroy, **before** it is destroyed. Written on
    # this session so the vault row and the erasure commit together — a deletion that could not keep
    # its vault row should not half-happen, and a vault row for an account nobody erased is worse than
    # no vault row. Nothing else in the router has this job: the page, the REST route and the
    # self-service route all come through here, which is #168's single-cascade rule, so one write point
    # covers all three surfaces. #292's *disable* does not come here, and correctly gains no row — a
    # suspension keeps the account manageable, so its identity is still readable in its own row.
    await capture(db, target)

    erased_id = target.id or -1
    await deactivate_user(db, erased_id)
    await db.commit()
    # Both cache flushes belong after this commit, not inside the cascade — see the note in
    # `cascade.deactivate_user`. The tombstone has to be what a reader can see before either cache
    # forgets it, or the next request repopulates it with the account still live: for the parked-owner
    # set that costs a minute of routing (#395), and for the principal cache it costs a minute of a
    # deleted account's keys still authenticating (#959). Naming only this account's principals keeps
    # every other tenant's cached read (#449).
    evict_user_keys(erased_id)
    clear_owner_gate_cache()

    # One trail row per machine the cascade tombstoned (#299). Deleting one server through its own
    # route already leaves this row on that server; deleting its owner did not, so a tombstoned
    # server's history claimed nobody had touched it at the moment something had removed its engine
    # secrets, its models and its routes. `record_edit` writes nothing when the actor owns the
    # server, so an account erasing itself records no per-server history — #294's rule that a
    # self-act has nobody to tell, and the account row below says what happened instead.
    # `announce=False`: the act is announced once, account-wide, by `account_deleted`.
    for srv in servers:
        await record_edit(
            db, srv, actor, [],
            source=EDIT_SOURCE_CASCADE,
            action=(
                "tombstoned when its account was deleted: its engine secrets are wiped, "
                "its model rows are gone, and it routes no more"
            ),
            announce=False,
        )

    facts = AccountDeletion(
        self_service=self_service,
        actor_name="self" if self_service else actor.username,
        keys=keys,
        servers=len(servers),
        profiles=profiles,
        shared_servers=shared,
    )
    # Plain sentences for whoever reads the row later (#243 D's shape), naming servers rather than
    # anybody: the erased account's own name is gone, and a grantee's question is which hosts went.
    changes = [
        f"erased this account: {len(servers)} server(s) and {profiles} virtual profile(s) tombstoned, "
        f"{keys} client key(s) revoked"
    ]
    if shared:
        names = ", ".join(f"'{name}'" for name in shared)
        changes.append(f"removed shared route(s) {names}")
    await record_account_act(
        db, target, actor,
        kind=ACCOUNT_EDIT_KIND_DELETED,
        actor_name=facts.actor_name,
        changes=changes,
        event=AccountDeleted(
            actor_name=facts.actor_name,
            self_service=self_service,
            servers=len(servers),
            keys=keys,
            profiles=profiles,
            shared_servers=shared,
        ),
        log_name="account_deleted",
        keys=keys,
        servers=len(servers),
        profiles=profiles,
        shared=len(shared),
        self_service=self_service,
    )
    return facts
