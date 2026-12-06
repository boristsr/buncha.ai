"""Traffic-spike detector (#110): the source of the ``traffic_spike`` catalog event.

On every bus tick (``notify_check_interval_s``) it counts RequestLog rows in the
trailing ``notify_spike_window_s`` window and compares against a baseline — the mean of
the per-minute rates of the previous windows held in this process (last 15 windows). A
spike fires when the current rate clears **both** an absolute floor
(``notify_spike_min_rpm``, so quiet instances don't alert on "3× nothing") and a relative
factor over the baseline (``notify_spike_factor``); ``notify_spike_cooldown_s`` then
suppresses repeats, so a sustained surge notifies once, not every tick.

Everything the comparisons use is a **rate**, not a raw window count (#235): a count over
a 300 s window divided by five is what ``notify_spike_min_rpm`` and the event's
``baseline_rpm`` both claim to be. The raw count still travels in the event as
``requests``, because that is the number the message quotes and it is truthful beside
``window_s``. The factor comparison is unaffected — both sides are on the same scale
either way — so only the absolute floor and the reported baseline change, and they change
from wrong-by-the-window-length to right.

Normalising happens where the window is appended to the history, not only where it is
compared: the baseline deque is held in memory across runtime edits of
``notify_spike_window_s``, so raw counts carried over from a 300 s window would be
averaged and then read as a 60 s baseline. Rates in the deque make the history immune to
a window change mid-run.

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

_BASELINE_WINDOWS = 15  # trailing per-minute rates kept in memory for the baseline
_SECONDS_PER_MINUTE = 60.0  # the scale every comparison below is expressed in (#235)


class TrafficSpikeDetector:
    def __init__(self, manager: NotificationManager) -> None:
        self._manager = manager
        self._history: deque[float] = deque(maxlen=_BASELINE_WINDOWS)  # rates, not counts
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

        # A count over the window is not a rate until the window length divides it out (#235).
        # Comparing the raw count against `notify_spike_min_rpm` made a 300 s window five times
        # more permissive than the setting's name promises, and put a per-window number in an
        # event field called `baseline_rpm`. At the default 60 s window the division is a
        # no-op, so only instances that deliberately widened the window change behaviour.
        # A window of 0 counts nothing anyway; answering rate 0 keeps the tick from raising.
        rate = current * _SECONDS_PER_MINUTE / window if window > 0 else 0.0

        baseline = sum(self._history) / len(self._history) if self._history else 0.0
        cooled = self._last_emit is None or (now - self._last_emit).total_seconds() >= settings.notify_spike_cooldown_s
        if (
            self._history  # a surge needs at least one earlier window to compare against
            and cooled
            and rate >= settings.notify_spike_min_rpm
            and rate >= settings.notify_spike_factor * max(baseline, 1.0)
        ):
            self._manager.emit(TrafficSpike(
                window_s=window,
                requests=int(current),  # the raw window count, truthful beside window_s
                baseline_rpm=round(baseline, 1),  # now genuinely per minute
                factor=settings.notify_spike_factor,
            ))
            self._last_emit = now
        self._history.append(rate)
