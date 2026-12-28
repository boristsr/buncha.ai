"""The shared stamp that says a settings write happened in another worker (#1176 stage 2).

#985 §1 named this bound: *a saved setting or credential takes effect only in the worker that handled
the write; others keep stale values until restart.* Every write door in `settings_runtime` moves this
process's cached `Settings` instance and nothing else, and #529's `bump_runtime_revision()` — the
counter that retires an outbound client built from an old timeout — is per-process too. With two
workers, an engine credential, a timeout, a queue ceiling and a log level saved on one of them were
true in one process and not in the other, with no ceiling on how long that lasted. This module gives
that lag a ceiling.

**The mechanism, which is #839's.** A write to `setting` bumps `settingsepoch` **inside its own
transaction**, so the bump becomes visible to every other worker at the same instant the write does and
never before, and a transaction that rolls back takes its bump with it. Every worker compares that row
with the value it last applied and re-reads the document from the rows when they differ
(`settings_runtime.reload_runtime_settings_from_rows`). One row, read by N workers, no notification
between them: the bound is flat in worker count.

**Why a tick, when #839 reads on the hot path.** Applying settings is an act, not a cache miss. It moves
the logging stack (#781), retires outbound clients (#529), re-checks #277's private-engine guard and
re-runs #208's pair rule, so it cannot happen inside a request that only wanted one number off the
epoch. The cost of a tick is one read of one indexed row per worker per interval — the same cadence the
worker heartbeat already pays (`worker_lease.HEARTBEAT_INTERVAL_S`) — and what it buys is
"`SETTINGS_RELOAD_INTERVAL_S` at most" instead of "until that worker restarts".

**What the writer does not pay.** The process that made the write already applied it through its own
door, so it adopts the bump it published at the commit that made it visible and its own tick finds
nothing to reload. A mismatch on a tick therefore always means some *other* worker wrote, which is what
makes the reload cheap enough to run unconditionally.

**Not leader-guarded.** This is per-process state, the same shape as the request-log writer:
`coordination.py` says why a lease in front of it would be wrong — a worker that stands by cannot apply
settings to its own process, and a settings reload belongs to the process that has to obey them.

**A missing row is read as "trust nothing"**, the direction #839 chose for `cacheepoch`: a tick reloads
until the next boot or `alembic upgrade head` recreates the row. Slower than the normal path, and never
a worker quietly deciding that nothing has changed because a stamp is not there to be asked.
"""
from __future__ import annotations

import asyncio
from typing import Any

import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.orm import Session as SyncSession
from sqlalchemy.orm.attributes import get_history

from .db import get_session_factory
from .logging_config import get_logger
from .models import SettingEpoch
from .settings_runtime import reload_runtime_settings_from_rows

log = get_logger("settings_epoch")

#: How often a worker asks whether another worker has written settings. Two seconds, because that is
#: the tick this process already keeps running for its own registry heartbeat, so the reload adds a
#: query and not a second wake-up pattern to every worker.
SETTINGS_RELOAD_INTERVAL_S = 2.0

#: The only table whose writes mean "the settings object somewhere needs re-reading". The epoch row
#: itself is not in it: seeding it must not announce a change, and #860's deletion of withdrawn rows
#: belongs to boot, where the value has already been read and reported.
_SETTINGS_TABLE = "setting"
_SINGLETON_ID = 1

# Per-session markers, not module flags: two write transactions can be open on this event loop at
# once, and a global would let an unrelated commit publish this one's bump (#839's reasoning).
_BUMP_NOTED = "settings_epoch_bump_noted"
_BUMP_VALUE = "settings_epoch_value"

# What *this* process has applied, and what it last saw in the shared row. None means "has not looked",
# which is answered by a reload rather than by treating it as 0.
_applied_epoch: int | None = None
_row_missing = False
_bumps = 0
_checks = 0
_reloads = 0
_registered = False


def _table_of(obj: Any) -> str | None:
    return getattr(obj, "__tablename__", None)


_COLUMN_NAMES: dict[str, tuple[str, ...]] = {}


def _column_names(obj: Any) -> tuple[str, ...]:
    """The column names of this class, cached per class: a flush can carry a whole fleet's rows."""
    name = type(obj).__name__
    keys = _COLUMN_NAMES.get(name)
    if keys is None:
        table = getattr(obj, "__table__", None)
        keys = tuple(table.columns.keys()) if table is not None else ()
        _COLUMN_NAMES[name] = keys
    return keys


def _wrote(obj: Any) -> bool:
    """Did this flush actually change a value on this row?

    Same question #630's hook asks, and for the same reason: `get_history` is what SQLAlchemy consults
    before issuing an UPDATE, so a field assigned its own value — which every settings door can do when
    a document restates a key (#372) — issues no statement and must not move the epoch. A bump for a
    write that changed nothing would make N workers reload settings for no difference.
    """
    if obj.__dict__.get("_sa_instance_state") is None:
        return False
    return any(get_history(obj, key).has_changes() for key in _column_names(obj))


def _after_flush(session: SyncSession, _flush_context: Any) -> None:
    """Say what a flush changed to `setting`, from the rows it changed.

    `after_flush` is the one point that sees every ORM write in the process without each of the six
    settings write doors having to remember to announce itself: the three document doors, the two
    per-key doors, #860's withdrawn-row delete, and #247's credential re-encryption, which rewrites
    `Setting.value_json` for engine keys and is genuinely a settings change another worker has to pick
    up.
    """
    changed = False
    for obj in session.new:
        if _table_of(obj) == _SETTINGS_TABLE:
            changed = True
            break
    if not changed:
        for obj in session.deleted:
            if _table_of(obj) == _SETTINGS_TABLE:
                changed = True
                break
    if not changed:
        for obj in session.dirty:
            if _table_of(obj) == _SETTINGS_TABLE and _wrote(obj):
                changed = True
                break
    if changed:
        _note_write(session)


def _after_commit(session: SyncSession) -> None:
    """Publish the bump, and adopt it so this worker's own tick finds nothing to reload.

    The write doors above have already moved this process's live settings object, so adopting the value
    this transaction wrote is the difference between "every Save costs one reload here" and "a mismatch
    always means another worker wrote".
    """
    global _applied_epoch, _row_missing, _bumps
    session.info.pop(_BUMP_NOTED, None)
    published = session.info.pop(_BUMP_VALUE, None)
    if published is not None:
        _bumps += 1
        _applied_epoch = int(published)
        _row_missing = False


def _after_rollback(session: SyncSession) -> None:
    """Nothing was published, so the bump this transaction had queued was never made.

    The value read back at the UPDATE belonged to a row state that no longer exists; adopting it would
    move this process's belief to a number the row does not hold, and the other workers would never see
    the write this transaction did not make. Same rule as #839's `_after_rollback`.
    """
    session.info.pop(_BUMP_NOTED, None)
    session.info.pop(_BUMP_VALUE, None)


def _do_orm_execute(state: Any) -> None:
    """ORM bulk `update()`/`delete()` statements bypass the flush entirely.

    Not narrowed to the rows a statement matches, for #839's reason: guessing wrong in the conservative
    direction costs one reload of a settings object that already holds the right values, and guessing
    wrong the other way keeps a security knob live in a worker whose rows say it is off.
    """
    if not (state.is_update or state.is_delete):
        return
    table = getattr(state.statement, "table", None)
    if getattr(table, "name", None) != _SETTINGS_TABLE:
        return
    _note_write(state.session)


def _note_write(session: SyncSession) -> None:
    """A write that changes what this instance's settings hold has begun in this session."""
    if session.info.get(_BUMP_NOTED):
        return
    session.info[_BUMP_NOTED] = True
    _bump_shared_row(session)


def _bump_shared_row(session: SyncSession) -> None:
    """Tell the other workers about this write, inside this same transaction (#839's shape).

    Once per transaction: the reader compares values rather than counting writes, so a document that
    moves four settings keys in one commit still only has to move the number off what another worker
    remembers. One `UPDATE` on the session's own connection rather than an ORM object, because this runs
    inside `after_flush` where loading objects is what the flush machinery mishandles, and because a
    bump issued after the commit would leave a window where another worker reads an unchanged epoch and
    answers from rows that have just become false.

    A vanished row is reported and remembered, never raised: an exception in a flush hook would fail an
    operator's perfectly good settings write, and the tick reads a missing row as "trust nothing".
    """
    global _row_missing
    conn = session.connection()
    result = conn.execute(
        sa.text("UPDATE settingsepoch SET epoch = epoch + 1, updated_at = CURRENT_TIMESTAMP "
                "WHERE id = :singleton"),
        {"singleton": _SINGLETON_ID},
    )
    if result.rowcount == 0:
        if not _row_missing:
            log.warning(
                "settings_epoch_row_missing",
                note="this settings write cannot be seen by another worker; every worker will reload "
                     "on its own tick until the row exists again — run alembic upgrade head or restart",
            )
        _row_missing = True
        return
    # Read the value back inside the same transaction — this session reads its own write — and hand it
    # to `after_commit`, where it becomes the truth for every connection. SQLite has one writer, so
    # nothing can move the row between this UPDATE and that commit.
    session.info[_BUMP_VALUE] = conn.execute(
        sa.text("SELECT epoch FROM settingsepoch WHERE id = :singleton"),
        {"singleton": _SINGLETON_ID},
    ).scalar_one()


def register_settings_write_hooks() -> None:
    """Watch every session in this process, whichever engine it uses.

    A class-level listener on the sync `Session` covers the ones the request path opens, the ones
    background tasks open, and the async ones (`sqlmodel`'s `AsyncSession` wraps a sync session).
    Idempotent, because startup and the test world both call it.
    """
    global _registered
    if _registered:
        return
    event.listen(SyncSession, "after_flush", _after_flush)
    event.listen(SyncSession, "after_commit", _after_commit)
    event.listen(SyncSession, "after_rollback", _after_rollback)
    event.listen(SyncSession, "do_orm_execute", _do_orm_execute)
    _registered = True


async def ensure_settings_epoch_row() -> int:
    """Create the singleton row if the database has none, and adopt its value for this worker.

    Startup calls this beside #247's and #839's epoch rows, after `load_runtime_settings()` has applied
    the rows: this process has now applied exactly what the table says, so adopting the epoch is what
    keeps its first tick quiet. Without the adoption every worker would pay one full reload at boot for
    values it had just loaded, and #277's guard pass with it.

    Returns the epoch the row holds. Created here as well as by the migration because a database built by
    `create_all` has the table and no row, and an absent row is read as "trust nothing" forever.
    """
    global _applied_epoch, _row_missing
    factory = get_session_factory()
    async with factory() as session:
        row = await session.get(SettingEpoch, _SINGLETON_ID)
        if row is None:
            session.add(SettingEpoch(id=_SINGLETON_ID, epoch=0))
            await session.commit()
            _applied_epoch = 0
            _row_missing = False
            return 0
        _applied_epoch = row.epoch
        _row_missing = False
        return row.epoch


async def reload_if_settings_moved() -> dict[str, Any] | None:
    """Reload this process's settings when the shared row has moved past what it applied.

    Returns what the reload moved, or `None` when this worker is already current. The belief is adopted
    only after the reload succeeds: a database fault mid-reload leaves the epoch unadopted, so the next
    tick tries again rather than recording that this process has the new values when it does not.
    """
    global _applied_epoch, _row_missing, _checks, _reloads
    factory = get_session_factory()
    async with factory() as session:
        row = await session.get(SettingEpoch, _SINGLETON_ID)
    epoch = None if row is None else row.epoch
    _checks += 1
    if epoch is None:
        if not _row_missing:
            log.warning(
                "settings_epoch_row_missing",
                note="no stamp to compare against, so every tick reloads the settings document until "
                     "the row exists again — run alembic upgrade head or restart",
            )
        _row_missing = True
        moved = await reload_runtime_settings_from_rows(reason="the settings epoch row is missing")
        _reloads += 1
        return moved
    _row_missing = False
    if _applied_epoch is not None and epoch == _applied_epoch:
        return None
    moved = await reload_runtime_settings_from_rows(reason="another worker's settings write")
    _applied_epoch = epoch
    _reloads += 1
    return moved


async def settings_reload_loop(interval_s: float = SETTINGS_RELOAD_INTERVAL_S) -> None:
    """Every worker's own tick: notice a settings write made in another process (#1176 stage 2).

    Started unguarded in the lifespan, beside the request-log writer, and cancelled with it. It does no
    fleet-wide act, so it is not duplicated work in the #985 §2 sense: N workers applying their own
    process's settings object is N processes obeying the same rows.

    A failure is logged and the loop continues. A worker that stopped reloading would be #985 §1's bug
    re-appearing quietly, which is worse than one warning per tick.
    """
    while True:
        await asyncio.sleep(interval_s)
        try:
            await reload_if_settings_moved()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # a transient DB fault must not stop this worker obeying settings
            log.warning("settings_reload_failed", error=type(exc).__name__)


def clear() -> None:
    """Forget this process's belief in the shared stamp. The test world calls it with the schema."""
    global _applied_epoch, _row_missing, _bumps, _checks, _reloads
    _applied_epoch = None
    _row_missing = False
    _bumps = 0
    _checks = 0
    _reloads = 0


def applied_epoch() -> int | None:
    """What this process has applied, or None before its first look. Reported by `/workers` (#1176)."""
    return _applied_epoch


def stats() -> dict[str, Any]:
    """This process's side of the settings stamp, for `/workers` and for debugging a stale worker."""
    return {
        "applied_epoch": _applied_epoch,
        "bumps_published": _bumps,
        "tick_checks": _checks,
        "reloads": _reloads,
        "epoch_row_missing": _row_missing,
        "interval_s": SETTINGS_RELOAD_INTERVAL_S,
    }
