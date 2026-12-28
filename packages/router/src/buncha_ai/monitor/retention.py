"""Retention (§9): prune `RequestLog` and `ServerMetrics` older than the configured
window, and expired `ResponseState` and `ConnectionPin` rows, on a background cadence so the
analytics tables stay bounded.

#716 added the roll-up that runs **before** the request rows go: their daily sums are folded into
`RequestDayStats` in the same transaction as their deletion, so an operator who keeps 30 days of raw
rows still has every day the router has served. The fold is additive, because the cutoff moves
continuously and a day's rows can be folded by several runs before the day is gone.

#293 added the deletion vault to the same loop rather than giving it its own scheduler: one cadence
owns every retention rule, so a row's age is decided in one place and the report shows all six tables
together. #1023 added `pending_signup` expiry to the same pass, so a squatted username has a deadline. The vault's own module supplies the rule (`pii_vault.purge_expired`), because the vault has a
condition the other tables do not — a held row is not purged however old it is — and its cutoff clamps
to the 90-day ceiling rather than trusting the setting alone.

Two of the five rules key on an expiry column rather than an age — `response_state` and, since #401,
`connection_pin`. Those rows stop meaning something at a timestamp, so that timestamp is what decides
them: an age-based rule would prune a long-`pin_ttl_s` pin while memory was still honouring it.

#1176 added a third rule of that shape for `workernode`: a worker registry row ages on the heartbeat
its own process stamps, not on a retention window, because the row stops meaning "a worker is serving"
as soon as that heartbeat goes stale and a ghost row would be counted as a worker by everything that
divides a budget by the live worker count.
"""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

from sqlalchemy import and_, case, delete, func, or_
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlmodel import select

from ..admin.pii_vault import purge_expired as purge_vault_rows
from ..config import get_settings
from ..coordination import NODE_STALE_S
from ..db import get_engine, get_session_factory
from ..logging_config import get_logger
from ..models import (
    ConnectionPin,
    PendingSignup,
    RequestDayStats,
    RequestLog,
    ResponseState,
    ServerMetrics,
    WorkerNode,
    utcnow,
)


async def roll_up_requests(session, cutoff: datetime) -> tuple[int, int]:
    """Fold the request rows older than `cutoff` into `RequestDayStats`.

    Returns `(raw rows folded, summary rows written)`. Called by `prune_expired` before the delete and
    in the same transaction, which is what keeps the two halves from parting: a run that folded and then
    failed to delete would double-count those rows on the next pass, and a run that deleted without
    folding would lose them.

    Additive rather than replace, because the cutoff slides by the hour while a day is 24 hours wide. A
    day straddling the cutoff is folded in pieces across several runs, and each piece has to land on top
    of the one before. The sums are stored with their own contributing counts for the same reason — a
    mean re-averaged over partial days would be wrong in a way nothing downstream could detect.
    """
    day = func.date(RequestLog.ts)
    server = func.coalesce(RequestLog.server_id, 0)
    model = func.coalesce(RequestLog.model_resolved, RequestLog.model_requested)
    grouped = (
        await session.exec(
            select(
                day.label("day"),
                server.label("server_id"),
                model.label("model"),
                func.count().label("requests"),
                func.sum(case((RequestLog.status < 400, 1), else_=0)).label("succeeded"),
                func.sum(case((and_(RequestLog.status >= 400, RequestLog.status < 500), 1),
                              else_=0)).label("client_error"),
                func.sum(case((RequestLog.status >= 500, 1), else_=0)).label("server_error"),
                func.sum(case((RequestLog.streamed.is_(True), 1), else_=0)).label("streamed"),
                func.coalesce(func.sum(RequestLog.prompt_tokens), 0).label("prompt_tokens"),
                func.coalesce(func.sum(RequestLog.completion_tokens), 0).label("completion_tokens"),
                func.coalesce(func.sum(RequestLog.cached_tokens), 0).label("cached_tokens"),
                func.coalesce(func.sum(RequestLog.latency_ms), 0).label("latency_ms_sum"),
                func.count(RequestLog.latency_ms).label("latency_ms_count"),
                func.coalesce(func.sum(RequestLog.ttft_ms), 0).label("ttft_ms_sum"),
                func.count(RequestLog.ttft_ms).label("ttft_ms_count"),
                func.coalesce(func.sum(RequestLog.queue_wait_ms), 0).label("queue_wait_ms_sum"),
                func.count(RequestLog.queue_wait_ms).label("queue_wait_ms_count"),
                # #532's Q1 ruling split the residency wait into one column per ask, and this rollup has
                # always meant "seconds this fleet spent holding", so it sums both: a moved request pays
                # twice, and rolling up only the first term would under-report its day by every hold the
                # fleet award re-priced. The count is rows where *either* ask imposed a wait — one term
                # being NULL is "that box was never asked", not a row that owed nothing.
                func.coalesce(func.sum(func.coalesce(RequestLog.residency_wait_ms, 0)
                                       + func.coalesce(RequestLog.residency_reask_wait_ms, 0)),
                              0).label("residency_wait_ms_sum"),
                func.sum(case((or_(RequestLog.residency_wait_ms.isnot(None),
                                   RequestLog.residency_reask_wait_ms.isnot(None)), 1),
                              else_=0)).label("residency_wait_ms_count"),
                func.coalesce(func.sum(RequestLog.residency_saved_ms), 0).label("residency_saved_ms_sum"),
                func.coalesce(func.sum(RequestLog.warm_gate_ms), 0).label("warm_gate_ms_sum"),
                func.count(RequestLog.warm_gate_ms).label("warm_gate_ms_count"),
            ).where(RequestLog.ts < cutoff).group_by(day, server, model)
        )
    ).all()

    raw_rows = 0
    for g in grouped:
        # A SQLite `date()` returns a string; a backend that returns a real date object needs the same
        # fixed-width text the column stores, or the grouping key would not match the next run's.
        day_key = g.day if isinstance(g.day, str) else date.fromisoformat(str(g.day)).isoformat()
        existing = (
            await session.exec(
                select(RequestDayStats).where(
                    RequestDayStats.day == day_key,
                    RequestDayStats.server_id == g.server_id,
                    RequestDayStats.model == g.model,
                )
            )
        ).first()
        if existing is None:
            existing = RequestDayStats(day=day_key, server_id=g.server_id, model=g.model)
        existing.requests += int(g.requests or 0)
        existing.succeeded += int(g.succeeded or 0)
        existing.client_error += int(g.client_error or 0)
        existing.server_error += int(g.server_error or 0)
        existing.streamed += int(g.streamed or 0)
        existing.prompt_tokens += int(g.prompt_tokens or 0)
        existing.completion_tokens += int(g.completion_tokens or 0)
        existing.cached_tokens += int(g.cached_tokens or 0)
        existing.latency_ms_sum += int(g.latency_ms_sum or 0)
        existing.latency_ms_count += int(g.latency_ms_count or 0)
        existing.ttft_ms_sum += int(g.ttft_ms_sum or 0)
        existing.ttft_ms_count += int(g.ttft_ms_count or 0)
        existing.queue_wait_ms_sum += int(g.queue_wait_ms_sum or 0)
        existing.queue_wait_ms_count += int(g.queue_wait_ms_count or 0)
        existing.residency_wait_ms_sum += int(g.residency_wait_ms_sum or 0)
        existing.residency_wait_ms_count += int(g.residency_wait_ms_count or 0)
        existing.residency_saved_ms_sum += int(g.residency_saved_ms_sum or 0)
        existing.warm_gate_ms_sum += int(g.warm_gate_ms_sum or 0)
        existing.warm_gate_ms_count += int(g.warm_gate_ms_count or 0)
        existing.updated_at = utcnow()
        session.add(existing)
        raw_rows += int(g.requests or 0)
    return raw_rows, len(grouped)


async def prune_expired() -> dict[str, int]:
    """Delete aged RequestLog / ServerMetrics, expired ResponseState and ConnectionPin, vault rows,
    and worker registry rows whose process stopped heartbeating.

    Returns the number of rows removed per table. The vault count is what makes "the purge ran and
    removed N identities" visible to an operator who is checking that the retention promise was kept
    (#293's acceptance: the count appears in the retention report).

    The request rows are folded into `RequestDayStats` before they go (#716), in this same transaction,
    so `request_day_rows` says how much raw history the day's summaries just absorbed.
    """
    settings = get_settings()
    now = utcnow()
    cutoff = now - timedelta(days=settings.request_log_retention_days)

    counts: dict[str, int] = {}
    factory = get_session_factory()
    async with factory() as session:
        raw_rows, summary_rows = await roll_up_requests(session, cutoff)
        counts["request_day_rows"] = raw_rows
        counts["request_day_stats"] = summary_rows
        for name, stmt in (
            ("request_log", delete(RequestLog).where(RequestLog.ts < cutoff)),
            ("server_metrics", delete(ServerMetrics).where(ServerMetrics.ts < cutoff)),
            ("response_state", delete(ResponseState).where(ResponseState.expires_at < now)),
            # #401: the other expiry-column table, absent from this list since pins were added. The
            # live instance measured 457 of 462 `connection_pin` rows already expired, the oldest 25
            # days gone. Nothing was wrong — routing reads the in-memory table, and `load` skips an
            # expired row at startup — so this is hygiene, not a routing fix. What the rows cost is a
            # startup read of rows nothing honours, an upsert target for a pair that will never be
            # pinned again, and above all an ambiguous number: #394 exists to make the pin table
            # inspectable, and `select count(*)` answering 462 where 5 pairs are live is the exact
            # ambiguity that route was written to clear. Keyed on `expires_at` like the row above, so
            # a long `pin_ttl_s` is never pruned while memory is still honouring it; a row whose
            # memory twin is still live is re-written by the next `set`, and memory wins either way.
            ("connection_pin", delete(ConnectionPin).where(ConnectionPin.expires_at < now)),
            # #1176: the worker registry. A process killed without a shutdown leaves its row, and
            # everything that divides a per-worker budget by the live worker count would read a ghost
            # as a worker. The row ages out on the clock its own heartbeat was stamped against, which
            # is why this rule keys on `heartbeat_at` and not on `started_at`.
            ("worker_node", delete(WorkerNode).where(
                WorkerNode.heartbeat_at < now - timedelta(seconds=NODE_STALE_S)
            )),
        ):
            result = await session.exec(stmt)
            counts[name] = int(result.rowcount or 0)
        pending_days = int(settings.pending_signup_expiry_days)
        if pending_days > 0:
            pending_cutoff = now - timedelta(days=pending_days)
            pending_result = await session.exec(
                delete(PendingSignup).where(PendingSignup.requested_at < pending_cutoff)
            )
            counts["pending_signup"] = int(pending_result.rowcount or 0)
        else:
            counts["pending_signup"] = 0
        await session.commit()
        counts["deletion_vault"] = await purge_vault_rows(session, now=now)
    return counts


# What a rewrite has to be worth before it runs. `VACUUM` copies the whole database into a new file, so
# the pages SQLite has freed but not returned have to outweigh that copy: at least
# `_VACUUM_MIN_FREE_BYTES`, and at least `_VACUUM_MIN_FREE_FRACTION` of the file. A 40 MB database
# holding 1 MB of free pages is not worth rewriting on a schedule; a 200 MB one holding 60 MB is. Both
# are measured rather than one, because a large free list in a huge file can be a rounding error, and a
# small file can be nearly all free space.
_VACUUM_MIN_FREE_BYTES = 8 * 1024 * 1024
_VACUUM_MIN_FREE_FRACTION = 0.2
# The `-wal` file is the other thing that grows, and so the other half of "the tables are never
# optimised": a busy week leaves it large even when the database inside it is small. Its size costs a
# `stat()`, which is why the loop may ask on every pass; the rewrite below never does.
_WAL_TRUNCATE_MIN_BYTES = 8 * 1024 * 1024


def _sqlite_file_for(url: str) -> Path | None:
    """The file a database URL writes, or None when it writes none.

    `make_url` rather than string surgery, because `sqlite+aiosqlite:////var/lib/buncha/buncha_ai.db`
    has **four** slashes - three from the scheme plus the leading slash of the absolute path - and
    splitting on `://` leaves a doubled slash that names the right file to the kernel and a wrong one to
    anyone reading a log line. An in-memory database names `:memory:`, a URI-mode one names a `file:`
    string, and a non-SQLite URL is §2.3's swap point; all are None, so the job declines over a storage
    layout it does not own instead of failing over it.
    """
    try:
        dburl = make_url(url)
    except Exception:  # a URL this release cannot parse is not a file this release may rewrite
        return None
    if not dburl.drivername.startswith("sqlite"):
        return None
    name = dburl.database or ""
    if not name or name == ":memory:" or name.startswith("file:"):
        return None
    return Path(name)


def _database_file() -> Path | None:
    """The SQLite file this router writes (None for a database that has no file)."""
    return _sqlite_file_for(get_settings().database_url)


@asynccontextmanager
async def _autocommit():
    """A connection SQLite will let run `VACUUM` and `wal_checkpoint` on.

    Both refuse to run inside a transaction, and SQLAlchemy opens one implicitly on the first statement,
    so the isolation level has to be set before anything is executed rather than the statement wrapped.
    A separate connection from the pool is deliberate: the session-scoped ones the retention job is
    handed are already inside a transaction by the time it has committed its deletes.
    """
    conn = await get_engine().connect()
    try:
        yield await conn.execution_options(isolation_level="AUTOCOMMIT")
    finally:
        await conn.close()


async def _wal_checkpoint_truncate(conn) -> tuple[int, int, int]:
    """Fold the write-ahead log into the main file; returns `(busy, pages_in_log, pages_written)`."""
    busy, log_pages, moved = (await conn.exec_driver_sql(
        "PRAGMA wal_checkpoint(TRUNCATE)")).one()
    return int(busy or 0), int(log_pages or 0), int(moved or 0)


def _compact_is_due(last_compact: float, now: float, interval_s: float) -> bool:
    """Whether the rewrite's own clock has run out (#716).

    `0` means the operator turned the schedule off, and the on-demand route is then the only way to
    reach a rewrite. Split out from the loop because the loop's clock is `time.monotonic()` and a test
    should be able to ask the question without owning a clock.
    """
    if interval_s <= 0:
        return False
    return (now - last_compact) >= interval_s


async def compact_database() -> dict:
    """Rewrite the database file so deleted rows actually return their space (#716).

    Deleting is not shrinking: `DELETE` returns pages to SQLite's free list and the file keeps the size
    of its busiest week, which is how a router that prunes 30 days of traffic every hour ends up holding
    a file its operator cannot explain. `VACUUM` is the rewrite that puts the bytes back.

    Returns what happened **including the cases where nothing happened**, because "nothing to do", "not
    now", and "could not do it" are three different answers an operator needs in a log line.

    Three gates, all of them about what the rewrite costs rather than about caution:

    * **Nothing may be waiting or running.** `VACUUM` takes an exclusive lock at the end, and a request
      whose ledger-row write lands on that lock waits out `busy_timeout` (5 s) and then fails. The job
      would be trading disk space for somebody's answer, so it declines while the queue or the slots are
      non-empty; the next pass, or the on-demand route, tries again.
    * **The log must fold.** The checkpoint is also what makes the measurement honest - see the comment
      below - and it cannot truncate while another connection holds a read transaction.
    * **The freed space must be worth a copy** (`_VACUUM_MIN_FREE_*`).

    The rewrite never changes a row. It is slow on a large file, so an operator running it by hand does
    it out of hours; `db_vacuum_interval_s` is the same job on a schedule.
    """
    from ..routing.scheduler import scheduler_registry  # deferred: `main` starts this loop before the
    # routing package is otherwise needed, and importing it at module scope would make
    # `monitor.retention` part of the routing import graph to read two counters.

    path = _database_file()
    if path is None:
        return {"ran": False, "reason": "not_a_sqlite_file"}

    waiting = scheduler_registry.global_queued()
    running = scheduler_registry.global_active()
    if waiting or running:
        return {"ran": False, "reason": "traffic_in_flight",
                "queued": waiting, "active": running}

    async with _autocommit() as conn:
        # Fold the log in **before measuring**. `page_count` counts the pages the database can see,
        # which includes frames still sitting in the `-wal` file, while `freelist_count` and the file
        # on disk know only about the main file. Measuring before the checkpoint is how this job could
        # read a free list that is not on disk, or a 4 KB file that is really 300 MB.
        busy, log_pages, moved = await _wal_checkpoint_truncate(conn)
        if busy:
            return {"ran": False, "reason": "readers_open",
                    "wal_pages_pending": log_pages, "wal_pages_moved": moved}

        page_size = int((await conn.exec_driver_sql("PRAGMA page_size")).scalar() or 0)
        pages = int((await conn.exec_driver_sql("PRAGMA page_count")).scalar() or 0)
        free_pages = int((await conn.exec_driver_sql("PRAGMA freelist_count")).scalar() or 0)
        freed = free_pages * page_size
        database_bytes = pages * page_size
        if freed < _VACUUM_MIN_FREE_BYTES or freed < database_bytes * _VACUUM_MIN_FREE_FRACTION:
            return {"ran": False, "reason": "nothing_worth_reclaiming",
                    "free_bytes": freed, "database_bytes": database_bytes}

        before = path.stat().st_size
        try:
            await conn.exec_driver_sql("VACUUM")
        except OperationalError as exc:
            # SQLite refuses to vacuum a database another connection is still using. The file is
            # untouched - the refusal is what the lock is for - so this is a "not now", and the
            # message is the part an operator needs in order to act on it.
            return {"ran": False, "reason": "sqlite_refused", "error": str(exc)[:200]}

        # **Fold again, or the rewrite is invisible.** Measured on this router's own SQLite: in WAL mode
        # `VACUUM` leaves the main file at its old size and puts the rebuilt, shorter database in the
        # log - page_count drops from 4730 to 3 while the file on disk stays 19 MB. The bytes only
        # return to the filesystem at the next checkpoint that manages to truncate the log. Skipping
        # this is how a compaction can report 19 MB reclaimed while `ls` still shows 19 MB.
        busy_after, pending_after, moved_after = await _wal_checkpoint_truncate(conn)
        after = path.stat().st_size

    return {"ran": True, "bytes_before": before, "bytes_after": after,
            "reclaimed_bytes": max(0, before - after), "free_pages_before": free_pages,
            # The rewrite is committed either way; this says whether the file has shrunk *yet*. A
            # reader that appeared between the two checkpoints means the bytes come back on whichever
            # checkpoint next manages to truncate the log.
            "reclaim_pending": bool(busy_after),
            "wal_pages_pending": pending_after, "wal_pages_moved": moved_after}


async def optimise_database() -> dict:
    """`PRAGMA optimize` - the planner-statistics half, cheap enough for every pass (#716).

    This is the part of "optimise the tables" that never needs the exclusive lock: it updates the
    statistics for the indexes the traffic is actually using, which is what keeps the query planner's
    choices tracking a fleet whose shape changes week to week.
    """
    if _database_file() is None:
        return {"ran": False, "reason": "not_a_sqlite_file"}
    async with _autocommit() as conn:
        await conn.exec_driver_sql("PRAGMA optimize")
    return {"ran": True}


async def truncate_wal() -> dict:
    """Fold the write-ahead log back into the database when it has grown on its own (#716).

    A large `-wal` is not waste the way a free list is - SQLite reuses those frames - but it is disk
    the operator is paying for, and it is the first file they notice in `ls`. Declining while a reader
    holds the log open is correct rather than a failure: the next pass folds what it can.
    """
    path = _database_file()
    if path is None:
        return {"ran": False, "reason": "not_a_sqlite_file"}
    wal = path.with_name(path.name + "-wal")
    wal_bytes = wal.stat().st_size if wal.exists() else 0
    if wal_bytes < _WAL_TRUNCATE_MIN_BYTES:
        return {"ran": False, "reason": "wal_small", "wal_bytes": wal_bytes}
    async with _autocommit() as conn:
        busy, log_pages, moved = await _wal_checkpoint_truncate(conn)
    return {"ran": not busy, "reason": "readers_open" if busy else "truncated",
            "wal_bytes_before": wal_bytes, "wal_pages_pending": log_pages,
            "wal_pages_moved": moved}


async def retention_loop() -> None:
    """Background cadence: prune every `retention_interval_s`, and compact on its own (§9, #716).

    Three things happen on one cadence because they are one job: the prune (with the day's roll-up in
    front of it), `PRAGMA optimize` every pass, and the rewrite on `db_vacuum_interval_s`. The rewrite
    keeps its own clock rather than sharing the prune's because it is the expensive one and its interval
    is a storage decision the operator can set to zero without stopping the prune.
    """
    settings = get_settings()
    log = get_logger("retention")
    last_compact = time.monotonic()
    while True:
        await asyncio.sleep(settings.retention_interval_s)
        try:
            counts = await prune_expired()
            if any(counts.values()):
                log.info("retention_pruned", **counts)
            await optimise_database()
            wal = await truncate_wal()
            if wal.get("ran"):
                log.info("wal_truncated", **wal)
            if _compact_is_due(last_compact, time.monotonic(), settings.db_vacuum_interval_s):
                last_compact = time.monotonic()
                result = await compact_database()
                if result["ran"]:
                    log.info("database_compacted", **result)
                else:
                    log.info("database_compact_declined", **result)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("retention_loop_error", error=str(exc))
