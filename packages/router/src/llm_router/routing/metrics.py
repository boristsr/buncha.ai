"""In-memory per-server metrics with EWMA (§6.3, §11).

Kept in memory for the hot path (scoring reads these directly, never the DB);
snapshotted to `ServerMetrics` every 60 s by a background loop for the dashboard.
"""
from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field

from ..db import get_session_factory
from ..logging_config import get_logger
from ..models import ServerMetrics

_ALPHA = 0.2
_ERROR_WINDOW_S = 3600.0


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


async def snapshot_to_db() -> None:
    """Persist one metrics row per server (called by the snapshot loop)."""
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
