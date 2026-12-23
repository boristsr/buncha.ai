"""In-memory per-server metrics with EWMA (§6.3, §11).

Kept in memory for the hot path (scoring reads these directly, never the DB);
snapshotted to `ServerMetrics` every 60 s by a background loop for the dashboard — and read back
from that same table at boot, so a deploy does not throw away the ranking the process paid to
measure (SPEC-S1, #490).

The same per-server record also holds the **engine trip** (#556): the consecutive-failure run and the
deadline it opened, which dispatch reads to hard-exclude a failing machine (#1111, amending #556's
rank-last rule). It lives here because
this is where every completion is already recorded, and the trip must see exactly the outcomes the error
window sees — including the `count=False` ones it must not see. Unlike the EWMAs it is **not**
snapshotted: its clock is monotonic, and a restart is a fresh chance to try a machine, not a memory of
the last process's judgement.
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

# --- engine trip (#556 option A, the half the health cycle cannot see) --------------------------------
# Consecutive counted engine-side failures that take the machine out of dispatch. Three because a single
# failure is a normal event on a working fleet — a dropped stream, one 502 under memory pressure — and
# exiling a healthy machine on one of those is worse than the outage being fixed. Three in a row with no
# success between is the shape #556 measured: 150 transport failures, each ~0.1 s, each followed within
# a tenth of a second by another under the same key. #1111 amends #556 so this hold is a hard dispatch
# exclusion, sole candidate included; a successful probe also clears it.
_TRIP_FAILURES = 3
# How long a trip holds the machine out of dispatch. Module constants rather than settings, like `_ERROR_WINDOW_S`
# and `_SCORE_MAX_AGE_S` above: this is a heuristic with no measured optimum yet, and a settings key
# implies an operator who knows which way to turn it. The first hold is short so a machine that recovered
# is re-probed by real traffic quickly; each trip that opens *after* one has expired doubles the hold up to
# the cap, so a machine that keeps failing costs one probe per period rather than a probe per request —
# the burst #556 measured (30 failures within 0.1 s of each other) is what an unbounded re-rank would
# re-create. The cap matches #32's `backoff_max_s` default (5 min) by intention, not by import: the two
# windows bound the same thing, how long the router will go without asking again.
_TRIP_HOLD_S = 30.0
_TRIP_HOLD_MAX_S = 300.0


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

    # --- engine trip (#556) ----------------------------------------------------------------------------
    # Consecutive counted failures, and the deadline until which this machine is excluded from
    # dispatch by #1111's hard trip rule. These are *not* a second copy of the error window above seen another way:
    # `outcomes` answers "how much of the last hour failed", which is a rate with a denominator and no
    # memory of order, and an hour with 3 failures in 100 000 requests is a healthy machine. The streak
    # and the deadline answer the question the ordering asks — is this machine currently failing in a run
    # — and neither can be derived from the rate cheaply: walking `outcomes` from the tail on every
    # candidate on every request is the scan shape #627 measured at 5.98 % of GIL self time. A streak
    # costs one integer comparison, and its invariant is the trivial one: reset by a counted success, so
    # it can only count failures with no success between them.
    # `trip_cycles` counts *trips that opened*, not failures, which is what keeps the doubling honest
    # under concurrency: a storm of failures while a trip is already open must not escalate the hold once
    # per request, or one burst reaches the cap in seven failures for a machine that may have a fault in
    # one component. Only a trip opening after its own deadline has passed escalates the next hold.
    fail_streak: int = 0
    trip_until: float | None = None
    trip_cycles: int = 0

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

        A counted outcome also feeds the engine trip (#556/#1111): three counted failures in a row take the
        machine out of dispatch, and a counted success clears it. So the same `count=False` that keeps
        a client's 4xx out of the error rate keeps it out of the trip too — one call site, one decision
        about what counts as the machine's fault.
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
            self.clear_trip(reason="success")
        else:
            self.bad_count += 1
            self.fail_streak += 1
            self._trip(now)
        self._trim(now)

    def _trip(self, now: float) -> None:
        """Open or leave open the engine trip this failure belongs to (#556).

        Called for a counted failure only — §7's fault: a transport error, an upstream 5xx, a stream that
        died. An upstream 4xx is recorded with `count=False` and never reaches here, because a client's
        bad payload is not the machine being unreachable, and tripping on it would let one caller's typo
        move traffic off a healthy host for five minutes. Under #1111's amendment the open trip excludes
        the machine from dispatch; the deadline still expires it so the first request after expiry is the
        re-test, and a successful probe clears it through `clear_trip`.
        """
        if self.fail_streak < _TRIP_FAILURES:
            return
        if self.trip_until is not None and self.trip_until > now:
            # Already tripped. Extending the deadline per failure would make the hold a function of how
            # much traffic a broken machine attracts, which is not a measurement of the machine.
            return
        self.trip_cycles += 1
        hold = min(_TRIP_HOLD_MAX_S, _TRIP_HOLD_S * 2 ** (self.trip_cycles - 1))
        self.trip_until = now + hold
        # Info, and only here: this is the router deciding to stop putting a machine first, on evidence
        # the health cycle did not produce. An engine that answers every probe and fails every request is
        # silent in every other instrument, and #556's hour of 150 failures was exactly that.
        get_logger("metrics").info(
            "engine_tripped",
            server_id=self.server_id,
            fail_streak=self.fail_streak,
            trip_cycles=self.trip_cycles,
            hold_s=round(hold, 1),
        )

    def clear_trip(self, *, reason: str = "success", reset_streak: bool = True) -> bool:
        """Clear an open trip; returns whether one was open (#1111).

        A counted service success (`reset_streak=True`, the default) also clears any unopened failure
        streak, because consecutive failures require a success between them. A successful discovery
        probe uses `reset_streak=False`: it clears an open trip but not a streak that never became one,
        since a machine can answer `GET /v1/models` and still fail its inference requests (#556). The
        log is edge-triggered: only a machine that had an open trip earns a recovery line (#672).
        """
        had_trip = self.trip_until is not None
        if not had_trip:
            if reset_streak:
                self.fail_streak = 0
            return False
        cycles = self.trip_cycles
        self.fail_streak = 0
        self.trip_until = None
        self.trip_cycles = 0
        get_logger("metrics").info(
            "engine_trip_cleared", server_id=self.server_id, trip_cycles=cycles, reason=reason,
        )
        return True

    def trip_remaining_s(self) -> float:
        """Seconds left in an open trip, or 0.0 when none is open."""
        if self.trip_until is None:
            return 0.0
        return max(0.0, self.trip_until - time.monotonic())

    def engine_tripped(self) -> bool:
        """Is this machine excluded from dispatch by its own failure run right now (#1111)?

        Reads the deadline, not the streak: an expired trip is a machine nobody has retried since, and
        the next request's dispatch *is* its re-test. A successful health/discovery probe also clears
        the trip, so a machine that recovers between requests is not held out for the rest of the window.
        """
        return self.trip_remaining_s() > 0.0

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
