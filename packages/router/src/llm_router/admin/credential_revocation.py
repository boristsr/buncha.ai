"""The opt-in bearer half of a password change (#288).

#276 made a password change evict the account's browser sessions, which is safe to do on every
change: a cookie belongs to the account holding it. An admin API token and a client key are not that
account's own browser — they are credentials handed out to scripts, agents, and inference clients,
and stopping them on routine password hygiene breaks working clients without warning. So the bearer
half is opt-in: a checkbox at the moment of the change, off by default, ticked when the reason for
the change is a suspected leak.

One stamp on the account (`user.credentials_invalidated_at`) is the whole mechanism: a token or key
whose `created_at` is at or before it is refused at its resolution point (`auth/deps.py`,
`auth/keys.py`). Nothing is deleted, which is #168's reason for keeping revoked keys — per-key
statistics and `RequestLog.key_id` attribution survive the credential that stopped.

When the act is an administrator resetting *somebody else's* password it has the blast radius of
revoking a tunnel token, so it follows #243's answer D: a durable `accountedit` row naming the actor
and counting what stopped, plus a notification to the owner. A self-inflicted change records nothing,
because there is nobody to tell.
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from sqlalchemy import func, or_
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.keys import clear_key_cache
from ..logging_config import get_logger
from ..models import AccountEdit, AdminApiToken, ClientKey, User, utcnow
from ..notify import CredentialsInvalidatedByAdmin, emit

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

    `clear_key_cache()` is what makes the change immediate on the acting worker: client keys resolve
    through a 60-second cache (`auth/keys.py`), so without the flush a ticked box would keep serving
    an inference client until its entry aged out. Other workers of a multi-worker deployment stay
    bounded by that TTL, the same note #168 keeps honest for the disable path. The admin-token half
    needs no flush: `auth/deps.py` reads that table on every request.
    """
    stamp = utcnow()
    user.credentials_invalidated_at = stamp
    db.add(user)
    await db.commit()

    tokens, keys = await count_retired_credentials(db, user.id, stamp)
    clear_key_cache()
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
    row = AccountEdit(
        user_id=user.id,
        actor_id=actor.id,
        actor_name=actor.username,
        changes_json=json.dumps(changes),
    )
    db.add(row)
    await db.commit()
    log.warning(
        "admin_revoked_foreign_credentials",
        user_id=user.id,
        username=user.username,
        actor_id=actor.id,
        actor_name=actor.username,
        tokens=tokens,
        keys=keys,
    )
    emit(
        CredentialsInvalidatedByAdmin(
            username=user.username, actor_name=actor.username, tokens=tokens, keys=keys
        )
    )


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
    }


async def revocation_history(db: AsyncSession, user_id: int, limit: int = 50) -> list[dict[str, Any]]:
    """The recorded credential revocations for one account, newest first (#288)."""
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
    """The most recent recorded revocation per account, for the pages (one query, no N+1)."""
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
