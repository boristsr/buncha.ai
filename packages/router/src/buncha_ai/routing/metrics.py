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
    # Running `(ok, bad)` counts of `outcomes` (#627). `window_counts()` used to answer them by
    # scanning the whole deque: the window is an hour of completions, and `scoring.py` calls
    # `error_rate_1h()` for every candidate on every request, so #530 F2 measured the scan at 5.98 %
    # of GIL self time — the largest router-code leaf in its profile — and the mechanism behind
    # throughput *falling* as offered load rises (busier box, longer window, later requests scan
    # more). The scan is now only the recovery path below. These two fields are the same measurement
    # as `outcomes` seen two ways, so the invariant is `ok_count + bad_count == len(outcomes)`;
    # every mutation of the deque is required to move them, and `window_counts` checks them against
    # it anyway — see that method for what happens when they disagree.
    ok_count: int = 0
    bad_count: int = 0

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
        if ok:
            self.ok_count += 1
        else:
            self.bad_count += 1
        self._trim(now)

    def _trim(self, now: float) -> None:
        cutoff = now - _ERROR_WINDOW_S
        while self.outcomes and self.outcomes[0][0] < cutoff:
            _, ok = self.outcomes.popleft()
            if ok:
                self.ok_count -= 1
            else:
                self.bad_count -= 1

    def window_counts(self) -> tuple[int, int]:
        """`(ok, bad)` inside the rolling window — the measurement `error_rate_1h` is a ratio of.

        Both numbers travel together because the ratio alone cannot be re-derived later: it says
        "30 % failed" without saying whether that was 3 of 10 requests or 300 of 1000, and it says
        nothing about how much traffic has to arrive before the figure is superseded. Persisted as
        `ServerMetrics.ok_1h`/`bad_1h` (#491), so the window can be rebuilt after a restart.

        O(trimmed), not O(window) (#627): the counts are kept beside the deque and this only
        reconciles them against it. That check is the two integer comparisons the fix shape would
        otherwise leave unsaid — `outcomes` is a public field, read and in principle appendable
        outside this class, and the way a running counter breaks is not a crash but a ratio that
        quietly stops describing the window it claims to measure, feeding the score that decides
        where traffic goes. A disagreement resyncs by scanning and says so: a wrong ranking is worse
        than one late scan, and louder than a silent correction.
        """
        self._trim(time.monotonic())
        if self.ok_count + self.bad_count != len(self.outcomes):
            get_logger("metrics").warning(
                "error_window_counters_desynced",
                server_id=self.server_id,
                ok=self.ok_count,
                bad=self.bad_count,
                outcomes=len(self.outcomes),
            )
            bad = sum(1 for _, ok in self.outcomes if not ok)
            self.bad_count = bad
            self.ok_count = len(self.outcomes) - bad
        return self.ok_count, self.bad_count

    def error_rate_1h(self) -> float:
        ok, bad = self.window_counts()
        total = ok + bad
        if not total:
            return 0.0
        return bad / total

    def restore_error_window(self, *, ok_1h: int, bad_1h: int, age_s: float) -> int:
        """Rebuild the rolling window from persisted counts (#491, SPEC-S1).

        The window is keyed on `time.monotonic()`, which is process-relative: a stamp carried over
        from the previous process would be a number with no meaning here. So this stores the counts
        — the only part of the measurement that survives a restart honestly — and places them across
        the span the row measured, mapped into this process's clock:

            measured window   [ts - W, ts]        (wall time, W = _ERROR_WINDOW_S)
            this process      [now - age - W, now - age]

        Stamping them uniformly across that span is what keeps the decay right. The entries older
        than the live cutoff are dropped by `_trim`, which is the honest answer to "how much of that
        hour is still within an hour"; what is left ages out over the next `W - age` seconds at the
        rate it would have aged at had the process stayed up, rather than persisting a full extra
        hour as a freshly-taken measurement would. The two verdicts are interleaved rather than
        blocked so that whichever entries fall off the old end are a proportional sample of both —
        blocking them would let trimming skew the ratio it is meant to preserve.

        Returns the number of outcomes restored. An existing window is never overwritten: whatever
        this process has measured itself is better evidence than a snapshot of the last one.
        """
        total = ok_1h + bad_1h
        if total <= 0 or self.outcomes:
            return 0
        age = max(0.0, min(age_s, _ERROR_WINDOW_S))
        start = time.monotonic() - age - _ERROR_WINDOW_S
        step = _ERROR_WINDOW_S / total
        for i in range(total):
            # Bresenham over the bad count: spreads the failures evenly through the successes so any
            # prefix of the window is a proportional sample of both.
            is_bad = ((i + 1) * bad_1h) // total > (i * bad_1h) // total
            ok = not is_bad
            self.outcomes.append((start + (i + 0.5) * step, ok))
            # The running counts travel with the append (#627) — including here, where the window is
            # built by the thousand at boot. `_trim` below decrements the entries that fall off the
            # old end, which is what keeps the restored counts describing the survivors.
            if ok:
                self.ok_count += 1
            else:
                self.bad_count += 1
        self._trim(time.monotonic())
        return len(self.outcomes)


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

    The three EWMAs come back from their columns, and so does the 1 h error window — from the pair of
    counts written beside the ratio (#491). The ratio by itself could not rebuild a window: it is one
    number with no denominator, and inventing the outcomes behind it would be publishing a measurement
    that was never taken. A count pair can, because it says how many requests the router saw and how
    many failed, which is the whole measurement; only *when* they happened is lost, and the placement
    in `ServerRuntime.restore_error_window` keeps that from flattering the machine.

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
        # A snapshot of a machine that had nothing measured at all carries nulls everywhere; there is
        # nothing to restore and skipping keeps the boot line's count honest. A row with only an error
        # window is *not* skipped — a machine that was only ever failing has no latency EWMA but is
        # exactly the machine the error term exists to avoid.
        has_ewma = not (row.ewma_latency_ms is None and row.ewma_ttfb_ms is None and row.ewma_tps is None)
        counts = (row.ok_1h or 0) + (row.bad_1h or 0)
        if not has_ewma and not counts:
            continue
        rt = metrics_registry.get(row.server_id)
        if has_ewma:
            rt.ewma_latency_ms = row.ewma_latency_ms
            rt.ewma_ttfb_ms = row.ewma_ttfb_ms
            rt.ewma_tps = row.ewma_tps
        if counts:
            # How stale the row is decides how much of the window it rebuilt is still inside an hour
            # of now; `restore_error_window` trims the rest. `ServerMetrics.ts` is wall clock, which
            # is the only clock that survives the restart — the window's own stamps are monotonic and
            # deliberately not persisted.
            age_s = max(0.0, (utcnow() - row.ts).total_seconds())
            rt.restore_error_window(ok_1h=row.ok_1h or 0, bad_1h=row.bad_1h or 0, age_s=age_s)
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
            # One trim for both: the ratio is what the dashboard reads, the counts are what the next
            # process reads back (#491). Counting them separately would let the two disagree about
            # the same window, which is worse than either being wrong on its own.
            ok, bad = rt.window_counts()
            session.add(ServerMetrics(
                server_id=rt.server_id,
                ewma_ttfb_ms=rt.ewma_ttfb_ms,
                ewma_latency_ms=rt.ewma_latency_ms,
                ewma_tps=rt.ewma_tps,
                error_rate_1h=(bad / (ok + bad)) if (ok + bad) else 0.0,
                # NULL when the window held nothing: "no measurement" is not "zero of zero were
                # bad", and the read-back must be able to tell them apart (#66). `bad` is stored as
                # 0 when the window is non-empty and clean, which *is* a measurement.
                ok_1h=ok or None,
                bad_1h=bad if ok or bad else None,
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
