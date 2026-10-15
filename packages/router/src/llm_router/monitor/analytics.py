"""Analytics queries backing the dashboard and analytics pages (§11).

Read-only aggregates over `RequestLog` plus live in-memory scheduler/metrics state.
Scoping: admins see everything; other users see only their own requests and servers.
Time bucketing is done in Python over a bounded window so it does not depend on the
SQLite datetime storage format.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime

from sqlalchemy import case, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..models import RequestLog, Server
from ..routing.metrics import metrics_registry
from ..routing.scheduler import scheduler_registry


def _window(conds: list, since: datetime, user_id: int | None) -> list:
    conds.append(RequestLog.ts >= since)
    if user_id is not None:
        conds.append(RequestLog.user_id == user_id)
    return conds


async def summary(db: AsyncSession, *, since: datetime, user_id: int | None = None) -> dict:
    """Totals, error rate, and average latency/TTFT over the window."""
    conds = _window([], since, user_id)
    total = await db.scalar(select(func.count()).select_from(RequestLog).where(*conds)) or 0
    errors = await db.scalar(
        select(func.count()).select_from(RequestLog).where(*conds, RequestLog.status >= 400)
    ) or 0
    avg_lat = await db.scalar(select(func.avg(RequestLog.latency_ms)).where(*conds))
    avg_ttft = await db.scalar(select(func.avg(RequestLog.ttft_ms)).where(*conds))
    in_tok = await db.scalar(select(func.coalesce(func.sum(RequestLog.prompt_tokens), 0)).where(*conds)) or 0
    out_tok = await db.scalar(select(func.coalesce(func.sum(RequestLog.completion_tokens), 0)).where(*conds)) or 0
    return {
        "total": int(total),
        "errors": int(errors),
        "error_rate": (errors / total) if total else 0.0,
        "avg_latency_ms": round(avg_lat, 1) if avg_lat is not None else None,
        "avg_ttft_ms": round(avg_ttft, 1) if avg_ttft is not None else None,
        "prompt_tokens": int(in_tok),
        "completion_tokens": int(out_tok),
    }


async def usage_over_time(
    db: AsyncSession, *, since: datetime, user_id: int | None = None, bucket_hours: int = 1
) -> list[dict]:
    """Request and error counts bucketed by hour over the window (for a bar chart)."""
    conds = _window([], since, user_id)
    rows = (await db.exec(select(RequestLog.ts, RequestLog.status).where(*conds))).all()
    buckets: dict[datetime, dict[str, int]] = defaultdict(lambda: {"count": 0, "errors": 0})
    for ts, status in rows:
        key = ts.replace(minute=0, second=0, microsecond=0)
        if bucket_hours > 1:
            key = key.replace(hour=(key.hour // bucket_hours) * bucket_hours)
        buckets[key]["count"] += 1
        if status >= 400:
            buckets[key]["errors"] += 1
    return [{"bucket": k, "count": v["count"], "errors": v["errors"]} for k, v in sorted(buckets.items())]


async def usage_by_server(
    db: AsyncSession, *, since: datetime, user_id: int | None = None, limit: int = 20
) -> list[dict]:
    conds = _window([], since, user_id)
    err = case((RequestLog.status >= 400, 1), else_=0)
    rows = (
        await db.exec(
            select(
                RequestLog.server_id,
                func.count(),
                func.sum(err),
                func.avg(RequestLog.latency_ms),
            )
            .where(*conds)
            .group_by(RequestLog.server_id)
            .order_by(func.count().desc())
            .limit(limit)
        )
    ).all()
    return [
        {
            "server_id": sid,
            "count": int(cnt),
            "errors": int(errs or 0),
            "avg_latency_ms": round(avg, 1) if avg is not None else None,
        }
        for sid, cnt, errs, avg in rows
    ]


async def usage_by_model(
    db: AsyncSession, *, since: datetime, user_id: int | None = None, limit: int = 20
) -> list[dict]:
    conds = _window([], since, user_id)
    rows = (
        await db.exec(
            select(RequestLog.model_requested, func.count())
            .where(*conds)
            .group_by(RequestLog.model_requested)
            .order_by(func.count().desc())
            .limit(limit)
        )
    ).all()
    return [{"model": model, "count": int(cnt)} for model, cnt in rows]


async def recent_activity(db: AsyncSession, *, user_id: int | None = None, limit: int = 25) -> list[RequestLog]:
    stmt = select(RequestLog).order_by(RequestLog.id.desc()).limit(limit)
    if user_id is not None:
        stmt = stmt.where(RequestLog.user_id == user_id)
    return list((await db.exec(stmt)).all())


async def server_status(db: AsyncSession, *, user_id: int | None, is_admin: bool) -> list[dict]:
    """Live per-server view: DB status + in-memory active/queued + EWMA metrics."""
    stmt = select(Server).where(Server.deleted_at.is_(None)).order_by(Server.id)
    if not is_admin:
        stmt = stmt.where(Server.owner_id == user_id)
    servers = (await db.exec(stmt)).all()

    out: list[dict] = []
    for s in servers:
        sched = scheduler_registry.peek(s.id)
        m = metrics_registry.peek(s.id)
        out.append({
            "id": s.id,
            "name": s.name,
            "connect_mode": s.connect_mode.value,
            "status": s.status.value,
            "node_type": s.node_type.value,
            "max_concurrent": s.max_concurrent,
            "active": sched.active if sched else 0,
            "queued": sched.queued if sched else 0,
            "ewma_ttfb_ms": round(m.ewma_ttfb_ms, 1) if m and m.ewma_ttfb_ms is not None else None,
            "ewma_latency_ms": round(m.ewma_latency_ms, 1) if m and m.ewma_latency_ms is not None else None,
            "ewma_tps": round(m.ewma_tps, 1) if m and m.ewma_tps is not None else None,
            "error_rate_1h": round(m.error_rate_1h(), 3) if m else 0.0,
        })
    return out
