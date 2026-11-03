"""The deletion vault (#293): the identity an erasure destroys, encrypted, bounded, admin-only.

#292 settled deletion as "anonymize in place, keep the rows" — a tombstone username, no email, an
unverifiable hash — and that is the right privacy rule with one hole: an abuse investigation opened the
day after an account is gone has nothing to investigate. The username, the email and the source
addresses that account's traffic arrived from are unreadable, and no later query can recover them.
This module copies exactly that identity, once, at the moment of deletion, into `DeletionVault`, and
gives it a lifetime.

Three rules hold it together, and each is here rather than in the caller so no surface can forget one:

* **Its own secret.** `LLM_ROUTER_PII_SECRET` encrypts vault rows under `security.encrypt_secret`, with
  the producing key id stored beside the ciphertext (#247's envelope). It is deliberately *not*
  `engine_secret`: vault rows are personal data, and coupling them to a credential-rotation drain would
  mean an engine-key rotation quietly moves PII onto a key that drain does not re-encrypt. With no
  secret configured there is no vault — the erasure anonymizes immediately, as #292 did, and says so in
  the log. Losing the investigation trail is the safe failure; storing PII in plaintext is not.
* **A ceiling, not a knob.** `deleted_account_pii_retention_days` defaults to 30 and cannot be raised
  past `PII_RETENTION_CEILING_DAYS`; `config.pii_retention_days` is the single read of that number, and
  it clamps, so an environment value above the ceiling cannot make the purge wait longer either. `0`
  turns the vault off.
* **A hold is per subject.** Keeping one account's identity past the window must not mean raising the
  retention period for every account on the router, so `hold` carries a reason and the acting admin's
  username, and the purge skips held rows. Clearing it returns the row to the ordinary clock.

Reads are the sensitive part, so they are narrow: one route decrypts, for an admin, and every such read
logs `pii_vault_read` with the actor, the subject and the caller's stated reason, and increments
`read_count` so "who looked at this, how often" is answerable from the row itself. Nothing here renders
into a listing or an export — the Users page keeps showing the anonymized projection, and
`admin/config_io.py` never sees this table.

A row that cannot be decrypted is reported, never guessed at: `VaultUnreadable` carries the key id the
ciphertext names and the remedy, which is the same shape #247 uses for an unreadable engine credential.
That is what makes a restore under a different `LLM_ROUTER_PII_SECRET` fail closed — no plaintext, no
crash, and a message that says which key is missing.
"""
from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from sqlalchemy import func
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..config import PII_RETENTION_CEILING_DAYS, get_settings, pii_retention_days
from ..logging_config import get_logger
from ..models import ClientKey, DeletionVault, RequestLog, Server, User, VirtualProfile, utcnow
from ..security import InvalidToken, decrypt_secret, encrypt_secret, key_id

log = get_logger("pii_vault")

# How many source addresses one vault row keeps. An investigation wants "where did this account come
# from", which is a handful of addresses, not an address history; the bound also caps what a single
# decrypted row puts in front of whoever reads it.
MAX_ADDRESSES = 20


class VaultUnreadable(Exception):
    """A vault row cannot be decrypted with the secret this process has (#293).

    Carries the key id the ciphertext names, because that is the operator's whole question — "which
    secret was this written under?" — and it is public information, not a secret. The payload is never
    part of it: a failed read returns nothing but the diagnosis.
    """

    def __init__(self, key_ref: str, current_key: str) -> None:
        self.key_ref = key_ref
        self.current_key = current_key
        super().__init__(
            f"the vault row was encrypted under key {key_ref}, which this router's "
            f"LLM_ROUTER_PII_SECRET ({current_key}) does not match"
        )

    @property
    def remedy(self) -> str:
        """What to do, in one sentence, for the operator who has to act on it."""
        return (
            "Set LLM_ROUTER_PII_SECRET back to the value that was in force when this account was "
            "deleted and restart, or accept that this row is unrecoverable — a purge deletes it at "
            "the end of the retention window, and nothing else can read it."
        )


def vault_enabled(settings: Any | None = None) -> bool:
    """Whether an erasure should write a vault row (#293).

    Two independent switches have to agree: the window must be above zero and the secret must exist.
    Either one off means no row is written and erasure is #292's immediate, unrecoverable anonymize —
    which is the documented default, not a degraded mode.
    """
    settings = settings or get_settings()
    return pii_retention_days(settings) > 0 and bool(settings.pii_secret)


async def collect_identity(db: AsyncSession, user: User) -> dict[str, Any]:
    """What the erasure is about to destroy, gathered while it still exists.

    Identity and address only. The counts are what make a row useful to read ("this account had nine
    keys and two servers, all shared"), and the addresses are the investigation half — but no request
    content, because `RequestLog` stores none (#293's rule that a vault row says who, not what).
    """
    user_id = user.id or -1
    addresses = await db.exec(
        select(RequestLog.client_ip, func.max(RequestLog.ts).label("last_seen"))
        .where(RequestLog.user_id == user_id, RequestLog.client_ip.is_not(None))
        .group_by(RequestLog.client_ip)
        .order_by(func.max(RequestLog.ts).desc())
        .limit(MAX_ADDRESSES)
    )
    key_labels = (
        await db.exec(
            select(ClientKey.name)
            .where(ClientKey.user_id == user_id)
            .order_by(ClientKey.name)
        )
    ).all()
    servers = int(
        await db.scalar(
            select(func.count()).select_from(Server).where(
                Server.owner_id == user_id, Server.deleted_at.is_(None)
            )
        )
        or 0
    )
    profiles = int(
        await db.scalar(
            select(func.count()).select_from(VirtualProfile).where(
                VirtualProfile.owner_id == user_id, VirtualProfile.deleted_at.is_(None)
            )
        )
        or 0
    )
    return {
        "username": user.username,
        "email": user.email,
        "addresses": [ip for ip, _last in addresses.all() if ip],
        "key_labels": list(key_labels),
        "counts": {
            "servers": servers,
            "profiles": profiles,
            "keys": len(key_labels),
            "requests": int(
                await db.scalar(
                    select(func.count()).select_from(RequestLog).where(RequestLog.user_id == user_id)
                )
                or 0
            ),
        },
    }


async def capture(db: AsyncSession, target: User) -> DeletionVault | None:
    """Write the vault row for an account that is about to be erased (#293).

    Called by `account_lifecycle.delete_account` **before** `deactivate_user`, which is the act that
    destroys this data — a row written afterwards would copy a tombstone. The caller commits, so the
    row lands in the same transaction as the cascade it records: an erasure whose vault write failed
    should not half-happen either.

    Returns None when the vault is off, and logs that fact, so a deletion is explainable afterwards:
    an operator who wonders "can I still find out who this was" needs the log to say the vault was
    disabled at that moment rather than silently holding nothing.
    """
    settings = get_settings()
    if not vault_enabled(settings):
        log.info(
            "pii_vault_skipped",
            user_id=target.id,
            retention_days=pii_retention_days(settings),
            reason="vault off" if pii_retention_days(settings) == 0 else "LLM_ROUTER_PII_SECRET unset",
        )
        return None
    payload = await collect_identity(db, target)
    secret = settings.pii_secret
    row = DeletionVault(
        user_id=target.id or -1,
        pii_enc=encrypt_secret(secret, json.dumps(payload)),
        key_ref=key_id(secret),
        created_at=utcnow(),
    )
    db.add(row)
    # The row's existence is a fact worth having in the log; its contents are not, and are never
    # logged from here — the decrypting route is the only place they surface, and it logs its own read.
    log.info("pii_vault_written", user_id=target.id, key_ref=row.key_ref,
             retention_days=pii_retention_days(settings))
    return row


async def get_row(db: AsyncSession, user_id: int) -> DeletionVault | None:
    """The newest vault row for a subject, or None when nothing was kept (#293).

    Newest rather than the only one: an account that was deleted, restored by a file restore
    (#287's runbook) and deleted again has two rows, and the one that answers "what was this account"
    is the most recent copy.
    """
    return await db.scalar(
        select(DeletionVault)
        .where(DeletionVault.user_id == user_id)
        .order_by(DeletionVault.created_at.desc())
        .limit(1)
    )


def expiry(row: DeletionVault, settings: Any | None = None) -> Any | None:
    """When a row is due to be purged, or None while it is held.

    `0` retention means "due immediately": a window switched off after rows were written purges them on
    the next run, which is what switching it off claims to do. A held row has no expiry, and the status
    route says so rather than showing a date that the purge will ignore.
    """
    if row.hold:
        return None
    settings = settings or get_settings()
    return row.created_at + timedelta(days=pii_retention_days(settings))


def status(row: DeletionVault | None, settings: Any | None = None) -> dict[str, Any] | None:
    """What can be said about a vault row without the secret (#293).

    Existence, age, expiry, hold, read count, and the key id the ciphertext was written under. That is
    enough for an operator to answer "do I still have this account's identity, and who has looked at
    it", which is the question a page can ask without decrypting anything.
    """
    if row is None:
        return None
    settings = settings or get_settings()
    expires = expiry(row, settings)
    return {
        "user_id": row.user_id,
        "created_at": row.created_at,
        "expires_at": expires,
        "retention_days": pii_retention_days(settings),
        "ceiling_days": PII_RETENTION_CEILING_DAYS,
        "held": row.hold,
        "hold_reason": row.hold_reason,
        "hold_by": row.hold_by,
        "held_at": row.held_at,
        "read_count": row.read_count,
        "last_read_at": row.last_read_at,
        "key_ref": row.key_ref,
        "readable": row.key_ref == key_id(settings.pii_secret) if settings.pii_secret else False,
    }


async def read_identity(
    db: AsyncSession, user_id: int, actor: User, reason: str
) -> dict[str, Any]:
    """Decrypt a subject's row and record that this actor did so, with this reason (#293).

    Raises `VaultUnreadable` rather than returning a partial answer: a row written under a secret this
    process does not have must not become "no identity was kept", and must not surface as a bare
    `InvalidToken` in a 500 (the same lesson #247 learned from engine credentials). The row's
    `read_count` moves even when the decrypt fails — an attempt to read a subject's identity is a fact
    worth seeing, and a count that only advances on success would understate a brute-force pass.
    """
    row = await get_row(db, user_id)
    if row is None:
        raise KeyError(f"no vault row for user {user_id}")
    settings = get_settings()
    row.read_count += 1
    row.last_read_at = utcnow()
    db.add(row)
    try:
        payload = json.loads(decrypt_secret(settings.pii_secret, row.pii_enc))
    except InvalidToken as exc:
        await db.commit()
        log.warning(
            "pii_vault_unreadable", user_id=user_id, actor_id=actor.id,
            actor_name=actor.username, key_ref=row.key_ref,
        )
        raise VaultUnreadable(row.key_ref, key_id(settings.pii_secret)) from exc
    await db.commit()
    log.warning(
        "pii_vault_read",
        user_id=user_id,
        actor_id=actor.id,
        actor_name=actor.username,
        reason=reason,
        read_count=row.read_count,
        held=row.hold,
    )
    return {"identity": payload, "status": status(row, settings)}


async def set_hold(db: AsyncSession, user_id: int, actor: User, reason: str) -> DeletionVault:
    """Keep one subject's identity past the window, with the reason recorded (#293).

    The acting admin's username is copied rather than joined so a later rename or deletion cannot
    rewrite who asked for the hold. Setting it twice replaces the reason and stamps the time again,
    which is the honest reading of "the incident is still open".
    """
    row = await get_row(db, user_id)
    if row is None:
        raise KeyError(f"no vault row for user {user_id}")
    row.hold = True
    row.hold_reason = reason
    row.hold_by = actor.username
    row.held_at = utcnow()
    db.add(row)
    await db.commit()
    log.warning(
        "pii_vault_held", user_id=user_id, actor_id=actor.id, actor_name=actor.username,
        reason=reason, retention_days=pii_retention_days(),
    )
    return row


async def clear_hold(db: AsyncSession, user_id: int, actor: User) -> DeletionVault:
    """Put a held row back on the ordinary clock (#293)."""
    row = await get_row(db, user_id)
    if row is None:
        raise KeyError(f"no vault row for user {user_id}")
    row.hold = False
    row.hold_reason = None
    row.hold_by = None
    row.held_at = None
    db.add(row)
    await db.commit()
    log.warning(
        "pii_vault_hold_cleared", user_id=user_id, actor_id=actor.id, actor_name=actor.username,
        expires_at=str(expiry(row) or ""),
    )
    return row


async def purge_expired(db: AsyncSession, *, now: Any | None = None) -> int:
    """Delete vault rows past the window, skipping held ones, and report the count (#293).

    Runs inside `monitor.retention.prune_expired`, on the existing cadence, so the vault ages on the
    same clock as the request rows and one scheduler owns all the retention rules. Held rows are not
    touched whatever their age; everything else, including rows written under a secret this process no
    longer has, is deleted — an unreadable row is still personal data on disk, and purging it is the
    outcome the retention rule wants.
    """
    now = now or utcnow()
    days = pii_retention_days(get_settings())
    cutoff = now - timedelta(days=days)
    doomed = (
        await db.exec(
            select(DeletionVault).where(
                DeletionVault.hold == False,  # noqa: E712
                DeletionVault.created_at < cutoff,
            )
        )
    ).all()
    for row in doomed:
        await db.delete(row)
    if doomed:
        await db.commit()
        log.info("pii_vault_purged", rows=len(doomed), retention_days=days)
    return len(doomed)
