"""Retention (§9): prune `RequestLog` and `ServerMetrics` older than the configured
window, and expired `ResponseState` rows, on a background cadence so the analytics
tables stay bounded."""
from __future__ import annotations

import asyncio
from datetime import timedelta

from sqlalchemy import delete

from ..config import get_settings
from ..db import get_session_factory
from ..logging_config import get_logger
from ..models import RequestLog, ResponseState, ServerMetrics, utcnow


async def prune_expired() -> dict[str, int]:
    """Delete aged RequestLog / ServerMetrics and expired ResponseState rows.

    Returns the number of rows removed per table."""
    settings = get_settings()
    now = utcnow()
    cutoff = now - timedelta(days=settings.request_log_retention_days)

    counts: dict[str, int] = {}
    factory = get_session_factory()
    async with factory() as session:
        for name, stmt in (
            ("request_log", delete(RequestLog).where(RequestLog.ts < cutoff)),
            ("server_metrics", delete(ServerMetrics).where(ServerMetrics.ts < cutoff)),
            ("response_state", delete(ResponseState).where(ResponseState.expires_at < now)),
        ):
            result = await session.exec(stmt)
            counts[name] = int(result.rowcount or 0)
        await session.commit()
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
