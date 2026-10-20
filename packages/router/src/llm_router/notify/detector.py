"""Traffic-spike detector (#110): the source of the ``traffic_spike`` catalog event.

On every bus tick (``notify_check_interval_s``) it counts RequestLog rows in the
trailing ``notify_spike_window_s`` window and compares against a baseline — the mean of
the previous window counts held in this process (last 15 windows). A spike fires when
the current count clears **both** an absolute floor (``notify_spike_min_rpm``, so quiet
instances don't alert on "3× nothing") and a relative factor over the baseline
(``notify_spike_factor``); ``notify_spike_cooldown_s`` then suppresses repeats, so a
sustained surge notifies once, not every tick.

RequestLog is written by the batched log queue (§9), so the newest requests can lag the
DB count by one flush interval — a deliberate cheapness trade: no second hot-path
counter is built just for notifications, and windows are ≥10 s.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta

from sqlalchemy import func
from sqlmodel import select

from ..config import get_settings
from ..db import get_session_factory
from ..models import RequestLog, utcnow
from .events import TrafficSpike
from .manager import NotificationManager

_BASELINE_WINDOWS = 15  # trailing window counts kept in memory for the baseline


class TrafficSpikeDetector:
    def __init__(self, manager: NotificationManager) -> None:
        self._manager = manager
        self._history: deque[float] = deque(maxlen=_BASELINE_WINDOWS)
        self._last_emit: datetime | None = None

    async def tick(self) -> None:
        settings = get_settings()
        if not settings.notify_spike_enabled:
            return
        now = utcnow()
        window = settings.notify_spike_window_s
        cutoff = now - timedelta(seconds=window)

        factory = get_session_factory()
        async with factory() as session:
            current = await session.scalar(
                select(func.count()).select_from(RequestLog).where(RequestLog.ts >= cutoff)
            ) or 0

        baseline = sum(self._history) / len(self._history) if self._history else 0.0
        cooled = self._last_emit is None or (now - self._last_emit).total_seconds() >= settings.notify_spike_cooldown_s
        if (
            self._history  # a surge needs at least one earlier window to compare against
            and cooled
            and current >= settings.notify_spike_min_rpm
            and current >= settings.notify_spike_factor * max(baseline, 1.0)
        ):
            self._manager.emit(TrafficSpike(
                window_s=window,
                requests=int(current),
                baseline_rpm=round(baseline, 1),
                factor=settings.notify_spike_factor,
            ))
            self._last_emit = now
        self._history.append(float(current))
