"""What an administrator's act on another account costs, and how it is recorded.

Two acts live here because they need the same machinery:

- **Retiring an account's bearer credentials** (#288), the opt-in half of a password change.
  #276 made a password change evict the account's browser sessions, which is safe to do on every
  change: a cookie belongs to the account holding it. An admin API token and a client key are not
  that account's own browser — they are credentials handed out to scripts, agents, and inference
  clients, and stopping them on routine password hygiene breaks working clients without warning. So
  the bearer half is opt-in: a checkbox at the moment of the change, off by default, ticked when the
  reason for the change is a suspected leak. One stamp on the account
  (`user.credentials_invalidated_at`) is the whole mechanism: a token or key whose `created_at` is at
  or before it is refused at its resolution point (`auth/deps.py`, `auth/keys.py`). Nothing is
  deleted, which is #168's reason for keeping revoked keys — per-key statistics and `RequestLog.key_id`
  attribution survive the credential that stopped.
- **Suspension and its lift** (#292), which stops an account's whole fleet. That act arrives from
  `admin/account_lifecycle.py`, which counts the fleet and calls `record_account_act` below.

Both follow #243's answer D when the act is on *somebody else's* account: a durable `accountedit` row
naming the actor and counting what stopped, plus a notification to the owner. A self-inflicted change
records nothing, because there is nobody to tell. `kind` on the row says which act it was, so a page
can word a revocation and a suspension differently (#66's rule: a row that never recorded its kind
stays "not recorded" rather than being guessed at).
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from sqlalchemy import func, or_
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.keys import evict_user_keys
from ..logging_config import get_logger
from ..models import (
    ACCOUNT_EDIT_KIND_REVOCATION,
    AccountEdit,
    AdminApiToken,
    ClientKey,
    User,
    account_edit_kind_label,
    utcnow,
)
from ..notify import CredentialsInvalidatedByAdmin, NotifyEvent, emit

log = get_logger("credential_revocation")


async def count_retired_credentials(
    db: AsyncSession, user_id: int, stamp: datetime
) -> tuple[int, int]:
    """How many live credentials the stamp retires: (admin API tokens, client keys).

    Whoever ticked the box gets these numbers back — the difference between "I did the right thing"
    and "did it do anything at all". What was already dead is not counted: a revoked key is refused by
    its own `revoked_at`, and a token past `expires_at` is refused by #60. An account with nothing
    live therefore answers `0, 0` instead of overstating the act.
    """
    tokens = await db.scalar(
        select(func.count())
        .select_from(AdminApiToken)
        .where(
            AdminApiToken.user_id == user_id,
            AdminApiToken.created_at <= stamp,
            or_(AdminApiToken.expires_at.is_(None), AdminApiToken.expires_at > stamp),
        )
    )
    keys = await db.scalar(
        select(func.count())
        .select_from(ClientKey)
        .where(
            ClientKey.user_id == user_id,
            ClientKey.created_at <= stamp,
            ClientKey.revoked_at.is_(None),
        )
    )
    return int(tokens or 0), int(keys or 0)


async def invalidate_credentials(
    db: AsyncSession, user: User, *, actor: User | None = None
) -> tuple[int, int]:
    """Stamp the bearer cut-off and report what it retires (#288).

    Callers write the new password hash in the same flow — this is the second half of a password
    change, not a standalone revocation — and pass `actor` when an administrator is acting, so a
    foreign revocation can be recorded and announced.

    `evict_user_keys()` is what makes the change immediate on the acting worker: client keys resolve
    through a 60-second cache (`auth/keys.py`), so without the eviction a ticked box would keep serving
    an inference client until its entry aged out. It names this account's cached principals rather than
    discarding the whole cache — a password change is a self-service act, and a flush here is a way for
    any account to make every other caller re-read its keys (#449). Other workers of a multi-worker
    deployment stay bounded by that TTL, the same note #168 keeps honest for the disable path. The
    admin-token half needs no eviction: `auth/deps.py` reads that table on every request.
    """
    stamp = utcnow()
    user.credentials_invalidated_at = stamp
    db.add(user)
    await db.commit()

    tokens, keys = await count_retired_credentials(db, user.id, stamp)
    evict_user_keys(user.id)
    log.info(
        "credentials_invalidated",
        user_id=user.id,
        username=user.username,
        actor_id=actor.id if actor is not None else None,
        actor_name=actor.username if actor is not None else None,
        tokens=tokens,
        keys=keys,
    )
    if actor is not None and actor.id != user.id:
        await record_revocation(db, user, actor, tokens, keys)
    return tokens, keys


async def record_revocation(
    db: AsyncSession, user: User, actor: User, tokens: int, keys: int
) -> None:
    """Record an administrator's foreign revocation and announce it (#243 D, applied to an account).

    The actor's username is copied into the row rather than joined: an account renamed or deleted
    later must not rewrite history. Nothing here is credential material — the counts are what the
    owner needs, and a key prefix or hash on a notification row would only be a leak. The
    notification is fire-and-forget (`emit` never raises): an owner with notifications switched off
    still gets the durable row, and a broken bus must not fail the admin's write.
    """
    changes = [
        f"invalidated {tokens} admin API token(s) and {keys} client key(s) issued before the reset"
    ]
    await record_account_act(
        db, user, actor,
        kind=ACCOUNT_EDIT_KIND_REVOCATION,
        changes=changes,
        event=CredentialsInvalidatedByAdmin(
            username=user.username, actor_name=actor.username, tokens=tokens, keys=keys
        ),
        log_name="admin_revoked_foreign_credentials",
        tokens=tokens,
        keys=keys,
    )


async def record_account_act(
    db: AsyncSession,
    user: User,
    actor: User,
    *,
    kind: str,
    changes: list[str],
    event: NotifyEvent,
    log_name: str,
    actor_name: str | None = None,
    **log_fields: object,
) -> None:
    """One act on an account that changed what it could do: record it, then announce it.

    The single writer of every `accountedit` row, so the rules that make the trail trustworthy hold
    for each act (#288's revocation, #292's suspension and lift, #294's erasure): the actor's username
    is **copied** rather than joined, so an account renamed or deleted later cannot rewrite history;
    `kind` says which act the row is, and stays NULL only on rows written before the router
    distinguished them; and nothing in the row or the notification is credential material — the counts
    are what the owner needs, and a key prefix or hash on a notification channel would only be a leak.

    `actor_name` overrides the copied username for the one act where copying it would undo the act
    itself (#294): an account deleting itself is erased by the cascade, so its own name in its own
    history row is identity the erasure just removed. Every other act passes nothing and gets the
    actor's real username, because "who did this to me" is the question the row exists to answer.

    The notification is fire-and-forget (`emit` never raises): an owner with notifications switched
    off still gets the durable row, and a broken bus must not fail the admin's write.
    """
    name = actor_name if actor_name is not None else actor.username
    row = AccountEdit(
        user_id=user.id,
        actor_id=actor.id,
        actor_name=name,
        changes_json=json.dumps(changes),
        kind=kind,
    )
    db.add(row)
    await db.commit()
    log.warning(
        log_name,
        user_id=user.id,
        username=user.username,
        actor_id=actor.id,
        actor_name=name,
        kind=kind,
        **log_fields,
    )
    emit(event)


def _row_out(row: AccountEdit) -> dict[str, Any]:
    try:
        changes = json.loads(row.changes_json or "[]")
    except json.JSONDecodeError:  # a hand-edited row must not make the history unreadable
        changes = [row.changes_json]
    return {
        "id": row.id,
        "actor_name": row.actor_name,
        "at": row.at,
        "changes": [str(c) for c in changes],
        # #292: which act this row is, and the wording for it. A NULL kind is carried through as the
        # "not recorded" sentence rather than guessed at, because the templates use it to choose how
        # to describe the event — and describing an unrecorded row as a suspension would put a fact in
        # somebody's history that nothing wrote down.
        "kind": row.kind,
        "kind_label": account_edit_kind_label(row.kind),
    }


async def revocation_history(db: AsyncSession, user_id: int, limit: int = 50) -> list[dict[str, Any]]:
    """The recorded administrator acts on one account, newest first (#288, widened by #292)."""
    rows = (
        await db.exec(
            select(AccountEdit)
            .where(AccountEdit.user_id == user_id)
            .order_by(AccountEdit.at.desc(), AccountEdit.id.desc())
            .limit(limit)
        )
    ).all()
    return [_row_out(row) for row in rows]


async def latest_revolutions(db: AsyncSession, user_ids: list[int]) -> dict[int, dict[str, Any]]:
    """The most recent recorded administrator act per account, for the pages (one query, no N+1)."""
    if not user_ids:
        return {}
    rows = (
        await db.exec(
            select(AccountEdit)
            .where(AccountEdit.user_id.in_(user_ids))
            .order_by(AccountEdit.at.desc(), AccountEdit.id.desc())
        )
    ).all()
    latest: dict[int, dict[str, Any]] = {}
    for row in rows:  # ordered newest-first, so the first row per account is the latest
        if row.user_id not in latest:
            latest[row.user_id] = _row_out(row)
    return latest
