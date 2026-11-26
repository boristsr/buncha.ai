"""In-memory per-server metrics with EWMA (§6.3, §11).

Kept in memory for the hot path (scoring reads these directly, never the DB);
snapshotted to `ServerMetrics` every 60 s by a background loop for the dashboard — and read back
from that same table at boot, so a deploy does not throw away the ranking the process paid to
measure (SPEC-S1, #490).
"""
from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import and_, func
from sqlmodel import select

from ..db import get_session_factory
from ..logging_config import get_logger
from ..models import Server, ServerMetrics, utcnow

_ALPHA = 0.2
_ERROR_WINDOW_S = 3600.0

# How old a persisted EWMA may be and still be believed at boot (SPEC-S1, #490). The snapshot loop
# writes a row every interval whether or not traffic does, so a row older than this means the router
# has not measured this machine for that long — and a box nobody has watched for a day has probably
# changed (its model set, its neighbours on the GPU, its hardware). Restoring such a score would be
# ranking on a stale fact with no way to tell it was stale, so the score is dropped instead and the
# machine starts cold, which is what #66's neutral 0.5 is for.
_SCORE_MAX_AGE_S = 24 * 3600.0


@dataclass
class ServerRuntime:
    server_id: int
    ewma_ttfb_ms: float | None = None
    ewma_latency_ms: float | None = None
    ewma_tps: float | None = None
    outcomes: deque[tuple[float, bool]] = field(default_factory=deque)

    @staticmethod
    def _ewma(cur: float | None, sample: float) -> float:
        if cur is None:
            return float(sample)
        return _ALPHA * float(sample) + (1.0 - _ALPHA) * cur

    def update(
        self,
        *,
        latency_ms: float | None = None,
        ttfb_ms: float | None = None,
        tps: float | None = None,
        ok: bool = True,
        count: bool = True,
    ) -> None:
        """Record one completion. Latency samples are always folded into the EWMA;
        ``count=False`` records the latency without a success/failure verdict, so a
        response that says nothing about the server's health (an upstream 4xx rejection)
        neither rewards nor penalizes it (§7).
        """
        if latency_ms is not None:
            self.ewma_latency_ms = self._ewma(self.ewma_latency_ms, latency_ms)
        if ttfb_ms is not None:
            self.ewma_ttfb_ms = self._ewma(self.ewma_ttfb_ms, ttfb_ms)
        if tps is not None:
            self.ewma_tps = self._ewma(self.ewma_tps, tps)
        if not count:
            return
        now = time.monotonic()
        self.outcomes.append((now, ok))
        self._trim(now)

    def _trim(self, now: float) -> None:
        cutoff = now - _ERROR_WINDOW_S
        while self.outcomes and self.outcomes[0][0] < cutoff:
            self.outcomes.popleft()

    def error_rate_1h(self) -> float:
        self._trim(time.monotonic())
        if not self.outcomes:
            return 0.0
        bad = sum(1 for _, ok in self.outcomes if not ok)
        return bad / len(self.outcomes)


class MetricsRegistry:
    def __init__(self) -> None:
        self._by_server: dict[int, ServerRuntime] = {}

    def get(self, server_id: int) -> ServerRuntime:
        rt = self._by_server.get(server_id)
        if rt is None:
            rt = ServerRuntime(server_id)
            self._by_server[server_id] = rt
        return rt

    def peek(self, server_id: int) -> ServerRuntime | None:
        return self._by_server.get(server_id)

    def all(self) -> list[ServerRuntime]:
        return list(self._by_server.values())

    def drop(self, server_id: int) -> None:
        self._by_server.pop(server_id, None)

    def clear(self) -> None:
        self._by_server.clear()


metrics_registry = MetricsRegistry()


async def load_scores_from_db() -> int:
    """Seed the registry from the last persisted score of each server (SPEC-S1, #490).

    `snapshot_to_db` has always written these rows, for the dashboard; this is the read-back that
    makes the ranking survive a restart. Scoring reads the registry and never the table, so without
    this every deploy starts blind: `scoring.py` finds no entry, its min-max normaliser sees nothing
    measured and hands every candidate the neutral 0.5, and the first requests after a boot pay for
    rediscovering what the process already knew. #386 ruling 5 ruled that discard a defect.

    Only the three EWMA columns come back. `error_rate_1h` is a ratio over a rolling window of
    individual outcomes, and one row cannot reconstruct that window — inventing outcomes would be
    publishing a measurement that was never taken. The window stays cold after a restart; persisting
    it needs columns of its own.

    Returns the number of servers seeded, so the boot line says whether there was anything to load.
    """
    factory = get_session_factory()
    async with factory() as session:
        # Newest row per server. `server_metrics.server_id` is indexed, so the group-by is cheap
        # against a table retention keeps bounded (30 days of snapshots by default).
        newest = (
            select(ServerMetrics.server_id, func.max(ServerMetrics.ts).label("ts"))
            .group_by(ServerMetrics.server_id)
            .subquery()
        )
        rows = (await session.exec(
            select(ServerMetrics)
            .join(newest, and_(ServerMetrics.server_id == newest.c.server_id,
                               ServerMetrics.ts == newest.c.ts))
            .join(Server, Server.id == ServerMetrics.server_id)
            .where(Server.deleted_at.is_(None),
                   ServerMetrics.ts >= utcnow() - timedelta(seconds=_SCORE_MAX_AGE_S),
                   # A row written before this server row existed cannot describe it: SQLite reuses a
                   # freed id when the highest row was deleted, and a score inherited that way would
                   # rank a new machine by the last one that wore its number.
                   ServerMetrics.ts >= Server.created_at)
        )).all()

    seeded = 0
    for row in rows:
        # A snapshot of a machine that had nothing measured yet carries three nulls; restoring them
        # is a no-op, and skipping keeps the boot line's count honest.
        if row.ewma_latency_ms is None and row.ewma_ttfb_ms is None and row.ewma_tps is None:
            continue
        rt = metrics_registry.get(row.server_id)
        rt.ewma_latency_ms = row.ewma_latency_ms
        rt.ewma_ttfb_ms = row.ewma_ttfb_ms
        rt.ewma_tps = row.ewma_tps
        seeded += 1
    return seeded


async def snapshot_to_db() -> None:
    """Persist one metrics row per server (called by the snapshot loop, and once at shutdown).

    The interval write is what the dashboard reads; the shutdown write is what keeps a deploy from
    losing the last interval of measurement, and pairs with `flush_pins()` (#396) for the same
    reason — the tail of a process's life should still reach the table.
    """
    from .scheduler import scheduler_registry  # lazy: avoid an import cycle

    factory = get_session_factory()
    async with factory() as session:
        for rt in metrics_registry.all():
            sched = scheduler_registry.peek(rt.server_id)
            session.add(ServerMetrics(
                server_id=rt.server_id,
                ewma_ttfb_ms=rt.ewma_ttfb_ms,
                ewma_latency_ms=rt.ewma_latency_ms,
                ewma_tps=rt.ewma_tps,
                error_rate_1h=rt.error_rate_1h(),
                active=sched.active if sched else 0,
                queued=sched.queued if sched else 0,
            ))
        await session.commit()


async def metrics_snapshot_loop(interval_s: float) -> None:
    log = get_logger("metrics")
    while True:
        await asyncio.sleep(interval_s)
        try:
            await snapshot_to_db()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("metrics_snapshot_failed", error=str(exc))
