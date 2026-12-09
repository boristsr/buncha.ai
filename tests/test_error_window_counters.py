"""#627: the rolling window's `(ok, bad)` counts are kept, not recounted, and stay honest.

`ServerRuntime.window_counts()` used to answer a two-integer question by scanning `outcomes`, which
holds `_ERROR_WINDOW_S` seconds of completions — an hour of one server's traffic, thousands of tuples
on a busy box — and `scoring.py` calls `error_rate_1h()` for **every candidate on every request**.
#530 F2 measured that scan at 5.98 % of GIL self time, the largest router-code leaf in its profile,
and named it as the mechanism behind the shape #395 and #447 both saw: throughput *falling* as
offered load rises, because a busier window is a longer window for every later request to scan.

The fix is a running pair of counters, decremented as `_trim` pops. That trades a scan for an
invariant, and these tests are arranged around the invariant rather than the speed:

* the counters match a fresh scan after each of the three things that mutate the window — an append,
  a trim that drops both verdicts, and a boot-time `restore_error_window` whose span is partly
  outside an hour (#491's re-seed);
* **the scan is gone, asserted by counting iterations rather than by timing.** A wall-clock assertion
  is a flaky test with a number in it; "`window_counts()` iterated the window zero times" says the
  same thing and cannot wobble on a loaded machine;
* a mutation made outside the class is **detected**. `outcomes` is a public field, read directly by
  three other test files, and the way a running counter breaks is not a crash but a ratio that
  quietly stops describing the window it claims to measure — feeding the score that decides where
  traffic goes. So a disagreement resyncs from a scan and logs, rather than being absorbed.

`error_rate_1h()`'s own meaning is untouched, and the existing guard that the ratio and the counts
cannot disagree (`tests/test_error_window_persistence.py`) stays the authority for that pair.
"""
from __future__ import annotations

import types
from collections import deque

import pytest
from structlog.testing import capture_logs

from buncha_ai.routing import metrics as metrics_mod
from buncha_ai.routing.metrics import ServerRuntime

ERROR_WINDOW_S = metrics_mod._ERROR_WINDOW_S


class _Clock:
    """A monotonic clock the test advances, swapped in for the module's `time`.

    `metrics.py` calls `time.monotonic()`, so replacing the attribute on the module gives these tests
    an hour of aging in a microsecond. The real `time` module is not touched: monkeypatch restores the
    module attribute, and nothing else in the process can see the fake.
    """

    def __init__(self, start: float = 10_000.0) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def sleep(self, _s: float) -> None:  # pragma: no cover - nothing here sleeps
        raise AssertionError("the metrics window must not sleep on a test clock")


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    c = _Clock()
    # Only `monotonic` is stood in for; anything else `metrics.py` reached for on `time` would raise
    # here rather than quietly read the real clock, which is the difference between a fake test and
    # a test that passes on a name it never asked for.
    monkeypatch.setattr(metrics_mod, "time", types.SimpleNamespace(monotonic=c.monotonic))
    return c


class _CountingDeque(deque):
    """A deque that reports every iteration — so "no scan" is a count, not a stopwatch."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.iterations = 0

    def __iter__(self):
        self.iterations += 1
        return super().__iter__()


def _fresh() -> tuple[ServerRuntime, _CountingDeque]:
    rt = ServerRuntime(server_id=1)
    rt.outcomes = _CountingDeque()  # type: ignore[assignment]
    return rt, rt.outcomes  # type: ignore[return-value]


def _scan(rt: ServerRuntime) -> tuple[int, int]:
    """The old implementation, kept here as the definition of truth."""
    bad = sum(1 for _, ok in rt.outcomes if not ok)
    return len(rt.outcomes) - bad, bad


def _raw(rt: ServerRuntime) -> tuple[int, int]:
    """The counters as they stand, **without** calling `window_counts()`.

    Load-bearing distinction. `window_counts()` reconciles the counters against the window when they
    disagree, so a test that asks it for the truth gets the truth even when the counters are broken —
    which is how this file's first draft passed with `_trim` popping without decrementing anything.
    Anything below that wants to catch a missing increment or decrement has to read the fields.
    """
    return rt.ok_count, rt.bad_count


def _honest(rt: ServerRuntime) -> tuple[int, int]:
    """`window_counts()`, plus the proof it did not have to repair itself to answer.

    Returns the counts and asserts three things at once: the desync scan never fired, so the running
    counters were already right; the fields still say what the method returned; and both agree with a
    fresh scan of the window. Without the first of these, every count assertion in this file is a test
    of the recovery path rather than of the counters — see `_raw`.
    """
    with capture_logs() as logs:
        counts = rt.window_counts()
    desynced = [e for e in logs if e["event"] == "error_window_counters_desynced"]
    assert not desynced, (
        f"the counters disagreed with the window and were silently repaired: {desynced[0]}"
    )
    assert counts == _raw(rt) == _scan(rt), (
        f"window_counts() returned {counts}, the counters say {_raw(rt)}, "
        f"a scan of the window says {_scan(rt)}"
    )
    return counts


# ------------------------------------------------------------------- the counters are the window


def test_the_counters_match_a_fresh_scan_after_mixed_verdicts(clock):
    """Every append moves exactly one counter, whatever order the verdicts arrive in."""
    rt, window = _fresh()
    for i, ok in enumerate([True, False, True, True, False, True]):
        clock.now += 1.0
        rt.update(ok=ok)
        assert (rt.ok_count + rt.bad_count) == len(window), f"length drifted at outcome {i}"
        assert _honest(rt) == _scan(rt), f"drift after outcome {i}"
    assert _honest(rt) == (4, 2)


def test_an_outcome_that_records_no_verdict_moves_nothing(clock):
    """`count=False` is a latency sample, not a verdict (§7) — the window must not grow for it."""
    rt, window = _fresh()
    clock.now += 1.0
    rt.update(ok=True)
    rt.update(latency_ms=42.0, ok=False, count=False)
    assert len(window) == 1
    assert _honest(rt) == (1, 0)
    assert rt.ewma_latency_ms == 42.0, "the latency was dropped along with the verdict"


def test_a_trim_decrements_the_verdict_it_pops(clock):
    """The pop side of the invariant, and the shape #530's scan punished.

    Both verdicts have to age out: a decrement written for successes only is invisible until a box
    has been failing for an hour, at which point it holds a bad score against it forever.
    """
    rt, window = _fresh()
    for _ in range(30):
        clock.now += 1.0
        rt.update(ok=True)
    for _ in range(20):
        clock.now += 1.0
        rt.update(ok=False)
    assert _honest(rt) == (30, 20)

    # Walk an hour and ten minutes forward, then append: `_trim` runs on the next completion, and
    # the whole hour's traffic goes at once.
    clock.now += ERROR_WINDOW_S + 600.0
    rt.update(ok=True)

    assert len(window) == 1, "the window did not age — this test would pass a broken counter"
    assert _honest(rt) == (1, 0)
    assert rt.error_rate_1h() == 0.0


def test_a_trim_that_only_partly_ages_keeps_the_matching_part(clock):
    """An hour of traffic aged by half an hour keeps roughly half of each verdict — exactly.

    The counter side of the same coin as the trim that empties the window: a decrement that popped one
    verdict and not the other would leave this ratio wrong rather than this count wrong, and a wrong
    ratio is what `scoring.py` spends `score_w_err` on.
    """
    rt, _ = _fresh()
    for i in range(200):
        clock.now += ERROR_WINDOW_S / 200  # the traffic arrives across a whole hour
        rt.update(ok=(i % 4 != 0))
    assert _honest(rt) == (150, 50)

    clock.now += ERROR_WINDOW_S / 2
    rt.update(ok=True)
    ok, bad = _honest(rt)
    assert ok + bad < 160, f"barely anything aged: {(ok, bad)}"
    assert 80 <= ok + bad <= 120, f"half the hour should leave about half the window: {(ok, bad)}"
    assert bad / (ok + bad) == pytest.approx(0.25, abs=0.05), (ok, bad)


def test_the_restored_window_counts_what_survived_the_trim(clock):
    """#491's boot re-seed builds the window by the thousand, and the counters ride along.

    `restore_error_window` places counts across the span they measured and lets `_trim` drop the part
    of that span already outside an hour. So this is the one path where the counters are built and
    popped in bulk, at boot, before any traffic — exactly where a counter that forgot the pop side
    would start a machine's life with a bad ratio it can never shed.
    """
    rt, _ = _fresh()
    restored = rt.restore_error_window(ok_1h=1_700, bad_1h=300, age_s=ERROR_WINDOW_S / 2)
    ok, bad = _honest(rt)

    assert restored == ok + bad == len(rt.outcomes) > 0
    assert restored < 2_000, "nothing was trimmed: the restored hour bought a free extra hour"
    assert bad / (ok + bad) == pytest.approx(0.15, abs=0.02), (ok, bad)
    assert rt.error_rate_1h() == pytest.approx(bad / (ok + bad))


# ------------------------------------------------------------------------------ the scan is gone


def test_window_counts_does_not_iterate_the_window(clock):
    """The cost property, asserted as a count of iterations.

    A timing assertion would be a stopwatch with a number in it, and would fail on a loaded CI box
    for the right reason. The property #627 is about is that the answer no longer walks the window,
    so the test counts walks: build a window the size of a busy box's hour, read it as scoring does
    (once per candidate per request), and require zero iterations.
    """
    rt, window = _fresh()
    for i in range(50_000):
        rt.update(ok=(i % 10 != 0))
    assert len(window) == 50_000
    window.iterations = 0  # ignore the construction, which legitimately scans

    for _ in range(200):  # 200 requests x one candidate, the hot path's shape
        assert rt.window_counts() == (45_000, 5_000)
        assert rt.error_rate_1h() == pytest.approx(0.1)

    assert window.iterations == 0, (
        f"window_counts() iterated the {len(window)}-outcome window {window.iterations} times: "
        "the O(window) scan is back, and scoring calls it once per candidate per request"
    )


def test_a_read_does_not_move_the_counters(clock):
    """Reading the window is not a measurement of it: two reads must agree exactly."""
    rt, _ = _fresh()
    clock.now += 1.0
    rt.update(ok=False)
    assert rt.window_counts() == rt.window_counts() == (0, 1)
    assert rt.error_rate_1h() == 1.0


# ------------------------------------------------------------------- and when they disagree, say so


def test_a_mutation_made_outside_the_class_is_detected_and_reported(clock):
    """The failure mode of a running counter is silence, so the check has to be loud.

    `outcomes` is a public field. Today only `metrics.py` appends to it; three other test files read
    it directly, and a future restore path or rig could as easily write it. If that happened and the
    counters were merely wrong, the router would rank traffic on a ratio that describes a window that
    does not exist, with nothing anywhere saying so. So: the answer is the truth, and the log says the
    counters were not.
    """
    rt, window = _fresh()
    clock.now += 1.0
    rt.update(ok=True)
    rt.update(ok=True)

    window.append((clock.now, False))  # a direct write: the counters cannot see it
    with capture_logs() as logs:
        counts = rt.window_counts()

    assert counts == _scan(rt) == (2, 1), (
        f"the desync check returned {counts}; the truth of this window is (2, 1)"
    )
    warnings = [e for e in logs if e["event"] == "error_window_counters_desynced"]
    assert len(warnings) == 1, [e["event"] for e in logs]
    assert warnings[0]["server_id"] == 1
    # The line names what it found, not just that it found something: this is the log that has to
    # explain a ranking nobody can reproduce.
    assert warnings[0]["outcomes"] == 3
    assert warnings[0]["ok"] + warnings[0]["bad"] == 2, "it reported the counters before the fix"

    # And the correction holds: the next read is consistent without another warning.
    with capture_logs() as after:
        assert rt.window_counts() == (2, 1)
    assert not [e for e in after if e["event"] == "error_window_counters_desynced"]


def test_an_empty_window_that_lost_everything_reports_nothing(clock):
    """Zero outcomes is zero of both, not a stale count from earlier in the hour."""
    rt, window = _fresh()
    rt.update(ok=False)
    rt.update(ok=False)
    clock.now += ERROR_WINDOW_S + 1.0

    # The trim rides on the next read as well as the next completion, and this is the read-only case:
    # a box that goes quiet still has to stop being accused of the hour it had. `_honest` is what makes
    # this the pop-side test rather than a test of the repair scan — it fails if the trim emptied the
    # window while the counters still carried the hour.
    assert _honest(rt) == (0, 0)
    assert len(window) == 0
    assert rt.error_rate_1h() == 0.0, "an empty window is neutral, not perfect (#66)"


def test_the_module_still_owns_the_window_length(clock):
    """Guard on the fixture itself: if `_ERROR_WINDOW_S` ever changes, this file means something else."""
    assert ERROR_WINDOW_S == 3600.0, (
        "#627's numbers describe an hour of traffic. If the window moved, re-derive the cost claim "
        "in tests/test_error_window_counters.py rather than editing this assert."
    )
    assert isinstance(ServerRuntime(server_id=0).outcomes, deque), (
        "the window is no longer a deque, so `_trim` no longer pops from one end and the running "
        "counters have a new mutation to be wrong about; re-read #627 before trusting this file")
