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

What the throttle is worth is counted here rather than in the ledger (#718): a suppressed
alert is a notification that was *not* sent, so there is no row to query and the process is
the only place that fact survives. `spike_cooldown_stats()` reports it, answers ``None``
when no detector has run in this process, and a restart resets the counts along with the
throttle's own state — which the cooldown report states as `scope: process` rather than
passing a quiet window off as evidence that the value is right.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func
from sqlmodel import select

from ..config import get_settings
from ..db import get_session_factory
from ..logging_config import get_logger
from ..models import RequestLog, utcnow
from .events import TrafficSpike
from .manager import NotificationManager

log = get_logger("notify")

_BASELINE_WINDOWS = 15  # trailing per-minute rates kept in memory for the baseline
_SECONDS_PER_MINUTE = 60.0  # the scale every comparison below is expressed in (#235)

_active: TrafficSpikeDetector | None = None


class TrafficSpikeDetector:
    def __init__(self, manager: NotificationManager) -> None:
        self._manager = manager
        self._history: deque[float] = deque(maxlen=_BASELINE_WINDOWS)  # rates, not counts
        self._last_emit: datetime | None = None
        # #718's instrument for `notify_spike_cooldown_s`. Nothing in the ledger records a suppressed
        # alert — a notification that was not sent is invisible to a query — so the count of what the
        # window prevented lives here, in the process, and a restart erases it with `_last_emit`.
        self._started_at = utcnow()
        self.ticks = 0
        self.alerts_fired = 0
        self.alerts_suppressed = 0
        _register_active_detector(self)

    def cooldown_stats(self) -> dict[str, Any]:
        """What the spike window has done in this process since it started (#718).

        `alerts_suppressed` is the figure the setting's length is chosen from: it counts ticks where
        the surge was real and only the cooldown stood between it and another alert. `hold_remaining_s`
        is what is being held back right now, and `since` says how long this process has been counting
        — a number that spans a restart is that restart's share, not the period's.
        """
        settings = get_settings()
        remaining = None
        if self._last_emit is not None:
            left = settings.notify_spike_cooldown_s - (utcnow() - self._last_emit).total_seconds()
            remaining = round(max(0.0, left), 1)
        return {
            "since": self._started_at.isoformat(),
            "ticks": self.ticks,
            "alerts_fired": self.alerts_fired,
            "alerts_suppressed": self.alerts_suppressed,
            "hold_remaining_s": remaining,
        }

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
        # The surge and the throttle are decided apart (#718). They were one condition before, so a
        # tick that the window suppressed left no trace and the question "what is this throttle worth"
        # was unanswerable. Splitting them changes nothing about what is emitted: the event still
        # fires only when the surge is real and the window has run out.
        surge = bool(
            self._history  # a surge needs at least one earlier window to compare against
            and rate >= settings.notify_spike_min_rpm
            and rate >= settings.notify_spike_factor * max(baseline, 1.0)
        )
        cooled = (self._last_emit is None
                  or (now - self._last_emit).total_seconds() >= settings.notify_spike_cooldown_s)
        if surge and cooled:
            self._manager.emit(TrafficSpike(
                window_s=window,
                requests=int(current),  # the raw window count, truthful beside window_s
                baseline_rpm=round(baseline, 1),  # now genuinely per minute
                factor=settings.notify_spike_factor,
            ))
            self._last_emit = now
            self.alerts_fired += 1
        elif surge:
            self.alerts_suppressed += 1
            log.info("notify_spike_suppressed",
                     since_alert_s=round((now - self._last_emit).total_seconds(), 1),
                     cooldown_s=settings.notify_spike_cooldown_s,
                     rate_rpm=round(rate, 1), baseline_rpm=round(baseline, 1))
        self.ticks += 1
        self._history.append(rate)


def _register_active_detector(detector: TrafficSpikeDetector) -> None:
    """Remember the detector this process constructed — the bus loop constructs exactly one."""
    global _active
    _active = detector


def spike_cooldown_stats() -> dict[str, Any] | None:
    """What `notify_spike_cooldown_s` has done in this process, or ``None`` if nothing has.

    ``None`` is a state rather than a zero: notifications switched off, or a bus loop that never
    started, means this window was never consulted. Reporting zeroes for that would let an operator
    read "the window suppressed nothing" out of a detector that is not running (#66).
    """
    return _active.cooldown_stats() if _active is not None else None
