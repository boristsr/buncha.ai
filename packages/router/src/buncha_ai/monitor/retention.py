"""Retention (§9): prune `RequestLog` and `ServerMetrics` older than the configured
window, and expired `ResponseState` and `ConnectionPin` rows, on a background cadence so the
analytics tables stay bounded.

#716 added the roll-up that runs **before** the request rows go: their daily sums are folded into
`RequestDayStats` in the same transaction as their deletion, so an operator who keeps 30 days of raw
rows still has every day the router has served. The fold is additive, because the cutoff moves
continuously and a day's rows can be folded by several runs before the day is gone.

#293 added the deletion vault to the same loop rather than giving it its own scheduler: one cadence
owns every retention rule, so a row's age is decided in one place and the report shows all five tables
together. The vault's own module supplies the rule (`pii_vault.purge_expired`), because the vault has a
condition the other tables do not — a held row is not purged however old it is — and its cutoff clamps
to the 90-day ceiling rather than trusting the setting alone.

Two of the five rules key on an expiry column rather than an age — `response_state` and, since #401,
`connection_pin`. Those rows stop meaning something at a timestamp, so that timestamp is what decides
them: an age-based rule would prune a long-`pin_ttl_s` pin while memory was still honouring it.
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta

from sqlalchemy import and_, case, delete, func
from sqlmodel import select

from ..admin.pii_vault import purge_expired as purge_vault_rows
from ..config import get_settings
from ..db import get_session_factory
from ..logging_config import get_logger
from ..models import (
    ConnectionPin,
    RequestDayStats,
    RequestLog,
    ResponseState,
    ServerMetrics,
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
                func.coalesce(func.sum(RequestLog.residency_wait_ms), 0).label("residency_wait_ms_sum"),
                func.count(RequestLog.residency_wait_ms).label("residency_wait_ms_count"),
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
    """Delete aged RequestLog / ServerMetrics, expired ResponseState and ConnectionPin, and vault rows.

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
        ):
            result = await session.exec(stmt)
            counts[name] = int(result.rowcount or 0)
        await session.commit()
        counts["deletion_vault"] = await purge_vault_rows(session, now=now)
    return counts


async def retention_loop() -> None:
    """Background cadence: prune every `retention_interval_s` (§9)."""
    settings = get_settings()
    log = get_logger("retention")
    while True:
        await asyncio.sleep(settings.retention_interval_s)
        try:
            counts = await prune_expired()
            if any(counts.values()):
                log.info("retention_pruned", **counts)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("retention_loop_error", error=str(exc))
