"""The browser-session epoch (#247): one integer that invalidates every signed-in browser at once.

Rotating `session_secret` already kills every session — the cookies stop verifying. But a
deployment that rotates the secret the *safe* way (keep the old value accepted, restart, re-encrypt
stored engine keys) keeps a secret this process can still sign with, so old cookies would go on
working, and an operator who has lost the old secret has no way to force a sign-out at all. The
epoch is that lever: it rides in every session cookie, and bumping it makes every cookie the
process can still verify read as invalid.

Why not just bump the secret instead: the epoch is also the way to sign everyone out *without*
touching a credential — after a leaked admin password, or after restoring an old database. And
`Setting` rows are not an option, because `reset_runtime_settings()` deletes them all.

Two ways to change it: the admin action (`POST /settings/session-epoch` on the Settings page and
`POST /admin/api/v1/session-epoch`), and `LLM_ROUTER_SESSION_EPOCH` at startup, which is what makes
a secret rotation done in one step (new secret + new epoch value in the environment, restart) sign
everyone out even though nothing else refuses the old cookies.
"""
from __future__ import annotations

from sqlmodel.ext.asyncio.session import AsyncSession

from ..logging_config import get_logger
from ..models import SessionEpoch, utcnow

log = get_logger("session_epoch")

# The row's primary key: this table has exactly one row, always.
SINGLETON_ID = 1


async def current_epoch(db: AsyncSession) -> int:
    """The epoch a request must present. Missing row means 0 — the pre-#247 value."""
    row = await db.get(SessionEpoch, SINGLETON_ID)
    return row.epoch if row is not None else 0


async def bump_session_epoch(db: AsyncSession) -> int:
    """Increment the epoch and return the new value: every existing session cookie is now dead.

    Commit is explicit and immediate, like #183's bookkeeping write: on a file-backed SQLite
    deployment there is one writer slot, and this route is reached through `get_current_user`,
    whose session stays open until the handler returns. Committing here releases the slot before
    the caller redirects, rather than leaving a second writer to collide with it.
    """
    row = await db.get(SessionEpoch, SINGLETON_ID)
    if row is None:
        row = SessionEpoch(id=SINGLETON_ID, epoch=0)
    row.epoch += 1
    row.updated_at = utcnow()
    db.add(row)
    await db.commit()
    log.warning("session_epoch_bumped", epoch=row.epoch)
    return row.epoch


async def ensure_session_epoch(db: AsyncSession, force: str | None) -> int:
    """Load the epoch at startup, honouring `LLM_ROUTER_SESSION_EPOCH` (#247).

    With `force` set and different from the value last applied, the boot signs everyone out — that
    is how a one-step secret rotation (new secret *and* new epoch value in the environment) kills
    cookies that are still signed by a key this process accepts. Restarting with an unchanged
    environment is a no-op, so the variable can stay in the file; any change to it takes effect on
    the next boot. Never set, nothing happens beyond creating the row.
    """
    row = await db.get(SessionEpoch, SINGLETON_ID)
    stored = row if row is not None else SessionEpoch(id=SINGLETON_ID, epoch=0)
    if force is not None and force != stored.env_value:
        stored.epoch += 1
        stored.env_value = force
        stored.updated_at = utcnow()
        log.warning(
            "session_epoch_forced", epoch=stored.epoch,
            note="every browser session is now invalid; client keys, admin tokens and "
                 "tunnel agents are unaffected",
        )
    db.add(stored)  # first boot creates the row, forced or not
    await db.commit()
    return stored.epoch
