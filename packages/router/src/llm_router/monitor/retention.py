"""Retention (§9): prune `RequestLog` and `ServerMetrics` older than the configured
window, and expired `ResponseState` and `ConnectionPin` rows, on a background cadence so the
analytics tables stay bounded.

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
from datetime import timedelta

from sqlalchemy import delete

from ..admin.pii_vault import purge_expired as purge_vault_rows
from ..config import get_settings
from ..db import get_session_factory
from ..logging_config import get_logger
from ..models import ConnectionPin, RequestLog, ResponseState, ServerMetrics, utcnow


async def prune_expired() -> dict[str, int]:
    """Delete aged RequestLog / ServerMetrics, expired ResponseState and ConnectionPin, and vault rows.

    Returns the number of rows removed per table. The vault count is what makes "the purge ran and
    removed N identities" visible to an operator who is checking that the retention promise was kept
    (#293's acceptance: the count appears in the retention report).
    """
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
