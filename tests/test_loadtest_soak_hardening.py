"""#94 + #134: soak outage hardening, fault bucketing, escalating cool-off, direct --out output.

A soak must (a) reach its --duration even when a model wedges or a worker crashes,
(b) record the outage (stall-guard trips, cool-offs, worker errors) in the final
summary, and (c) write checkpoints straight to disk via --out (flush per write) so a
reclaimed console can never lose the report.

#134 (run B2 evidence) adds the failure-cause ledger — every failure lands in exactly one
fault bucket (availability refusal / engine fault / client-side abort) so "fleet full" is
never blurred with "router broken" — an escalating cool-off ladder (a model that stays dead
gets progressively longer windows up to a cap instead of a flat re-probe cadence), and
fail-fast caps set above the router's 60s queue timeout so a legitimate queue drain is not
mis-tallied as a transport stall.
"""
from __future__ import annotations

import asyncio
import pathlib
import re
import sys
import time

_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import pytest  # noqa: E402
from scripts.loadtest.client import ModelSpec, Outcome, fault_bucket  # noqa: E402
from scripts.loadtest.commands import cmd_soak, cool_window  # noqa: E402
from scripts.loadtest.run import _build_parser, _Tee  # noqa: E402

# Long set (#354): 6.7 s measured — the tests wait on real router timers and stub-engine latency.
pytestmark = pytest.mark.slow

DEAD = ModelSpec(id="stub.dead-model")
LIVE = ModelSpec(id="stub.live-model")


class _StubClient:
    def __init__(self, models: list[ModelSpec]) -> None:
        self._models = models

    async def list_models(self) -> list[ModelSpec]:
        return list(self._models)

    async def send(self, spec: ModelSpec, *, prompt: str, stream: bool = False) -> Outcome:
        raise NotImplementedError


class _StallingClient(_StubClient):
    """`dead` behaves like a wedged engine: it sleeps far past any guard; `live` answers."""

    async def send(self, spec: ModelSpec, *, prompt: str, stream: bool = False) -> Outcome:
        if "dead" in spec.id:
            await asyncio.sleep(0.5)
            return Outcome(spec.id, "/v1/chat/completions", False, 504, error="engine_gone")
        return Outcome(spec.id, "/v1/chat/completions", True, 200, 5)


class _CrashingClient(_StubClient):
    async def send(self, spec: ModelSpec, *, prompt: str, stream: bool = False) -> Outcome:
        raise RuntimeError("simulated client bug")


def _out(capsys) -> str:
    return capsys.readouterr().out


# --------------------------------------------------------------------------- resilience
async def test_soak_reaches_duration_despite_wedged_model(capsys):
    """One worker, one always-wedging model: the guard caps every attempt, the cool-off fires,
    and the run still lands on its final summary instead of stalling on the wedge."""
    client = _StallingClient([DEAD])
    start = time.monotonic()
    rc = await cmd_soak(
        client, duration=1.2, concurrency=1, prompt="x", stream=False,
        report_interval=10.0,  # no intermediate checkpoints; the final report is the contract
        delay=0.0, failfast_after=1, failfast_timeout=0.1, cool_off=10.0, cool_off_after=2,
    )
    elapsed = time.monotonic() - start
    out = _out(capsys)
    assert rc == 0
    # Never blocked by the 0.5s x2 route-flip wedges: the run ends near its duration.
    assert elapsed < 2.5, f"soak stalled past its duration: {elapsed:.2f}s"
    assert "soak final summary" in out
    # The outage is REPORTED data: guarded stalls + the cool-off checkpoint.
    assert "stall_guard_timeout" in out
    assert "[cool-off] stub.dead-model" in out
    assert "stall_guard_trips=0" not in out  # at least one trip was counted


async def test_soak_survives_worker_crash_and_still_reports(capsys):
    """A worker-level exception must be recorded and the soak must continue to the deadline."""
    client = _CrashingClient([DEAD])
    rc = await cmd_soak(
        client, duration=0.4, concurrency=1, prompt="x", stream=False,
        report_interval=10.0, delay=0.0, failfast_after=2, failfast_timeout=0.1,
        cool_off=0.0,  # disabled: proves the cool-off path can be switched off safely
    )
    out = _out(capsys)
    assert rc == 0
    assert "worker_error:RuntimeError" in out
    assert "soak final summary" in out
    assert "requests=0" not in out  # failures were recorded, not swallowed


async def test_soak_unreachable_router_reports_cleanly(capsys):
    class _Unreachable(_StubClient):
        async def list_models(self) -> list[ModelSpec]:
            raise ConnectionError("router is down")

    rc = await cmd_soak(
        _Unreachable([DEAD]), duration=0.5, concurrency=1, prompt="x", stream=False,
        report_interval=10.0, delay=0.0,
    )
    assert rc == 1
    assert "model enumeration failed" in _out(capsys)


async def test_soak_keeps_measuring_healthy_fleet_while_one_model_wedges(capsys):
    """--filter semantics still hold: successes keep the streak disarmed between wedges,
    and the final summary shows both successes and guarded stalls."""
    client = _StallingClient([DEAD, LIVE])
    rc = await cmd_soak(
        client, duration=1.5, concurrency=2, prompt="x", stream=False,
        report_interval=10.0, delay=0.05, failfast_after=1, failfast_timeout=0.2,
        cool_off=0.3, cool_off_after=2,
    )
    out = _out(capsys)
    assert rc == 0
    lines = [line for line in out.splitlines() if line.startswith("requests=")]
    assert lines, out
    total_line = lines[0]
    total = int(dict(kv.split("=") for kv in total_line.split())["requests"])
    ok = int(dict(kv.split("=") for kv in total_line.split())["success"])
    assert total >= 3 and ok >= 1, total_line


# --------------------------------------------------- #134 fault buckets + cool-off escalation
def test_fault_bucket_classifies_by_cause():
    """Pure classifier: failure *cause* wins over raw status family, and the `|first_route=…`
    decomposition suffix from #133-style reporting is stripped before lookup."""
    assert fault_bucket(Outcome("m", "e", True, 200, 10)) == "ok"
    # Availability: router admission/capacity refusals — the client-side twins of the #133
    # requestlog refusal rows (run B4a: 177k queue_full/model_warming rows).
    for err in ("queue_full", "queue_timeout", "model_warming|first_route=http_503", "server_offline",
                "model_unavailable", "sticky_target_unavailable"):
        assert fault_bucket(Outcome("m", "e", False, 503, error=err)) == "availability", err
    assert fault_bucket(Outcome("m", "e", False, 504, error="queue_timeout")) == "availability"
    # Engine: faults the router reports about an engine it actually dispatched to — the class
    # wins over the 503 status, because a failed dispatch chain also answers 503.
    assert fault_bucket(Outcome("m", "e", False, 502, error="engine_error")) == "engine"
    assert fault_bucket(Outcome("m", "e", False, 503, error="engine_error")) == "engine"
    assert fault_bucket(Outcome("m", "e", False, 502, error="http_502")) == "engine"  # stream-path engine fault
    # Transport: the client never saw a complete HTTP answer — stall guards, aborted reads, crashes.
    assert fault_bucket(Outcome("m", "e", False, error="stall_guard_timeout(70s)")) == "transport"
    assert fault_bucket(Outcome("m", "e", False, error="stream_stall_timeout(30.0s)")) == "transport"
    assert fault_bucket(Outcome("m", "e", False, 0, error="transport_error:ReadTimeout")) == "transport"
    assert fault_bucket(Outcome("m", "e", False, 200, error="stream_error:RemoteProtocolError")) == "transport"
    # Stream-path refusals carry no JSON envelope, only http_503/http_504 — those are admissions.
    assert fault_bucket(Outcome("m", "e", False, 503, error="http_503")) == "availability"
    assert fault_bucket(Outcome("m", "e", False, 504, error="http_504")) == "availability"
    # Probe-shape failures are neither capacity loss nor router faults.
    assert fault_bucket(Outcome("m", "e", False, 400, error="bad_request")) == "request"
    assert fault_bucket(Outcome("m", "e", False, 404, error="model_not_found")) == "request"


def test_cool_window_escalates_up_to_cap():
    """#134 ladder: base doubles per escalation step, capped — a persistently dead model's probes
    back off geometrically instead of the flat cadence that hammered the 2080ti in run B2."""
    assert cool_window(60.0, 1, 900.0) == 60.0
    assert cool_window(60.0, 2, 900.0) == 120.0
    assert cool_window(60.0, 4, 900.0) == 480.0
    assert cool_window(60.0, 5, 900.0) == 900.0  # 60→120→240→480→960 capped at 900
    assert cool_window(60.0, 9, 900.0) == 900.0


async def test_cool_off_windows_escalate_while_model_stays_dead(capsys):
    """A model that never recovers: each successive cool-off window doubles (0.2 → 0.4 → 0.8 …)
    and the cap is never exceeded. The old flat window re-probed a dead host forever; this backs off."""
    client = _StallingClient([DEAD])
    rc = await cmd_soak(
        client, duration=2.0, concurrency=1, prompt="x", stream=False,
        report_interval=10.0, delay=0.0, failfast_after=1, failfast_timeout=0.05,
        cool_off=0.2, cool_off_after=1, cool_off_max=1.6,
    )
    out = _out(capsys)
    assert rc == 0
    events = re.findall(r"\[cool-off\] stub\.dead-model for (\d+\.\d+)s .*escalation (\d+),", out)
    assert len(events) >= 4, out
    windows = [float(w) for w, _ in events]
    steps = [int(s) for _, s in events]
    assert steps == list(range(1, len(steps) + 1)), events  # the ladder advances on every trigger
    assert windows[0] == 0.2 and windows[1] == 0.4 and windows[2] == 0.8, windows
    assert all(w <= 1.6 for w in windows) and max(windows) == 1.6, windows  # cap respected


async def test_soak_summary_splits_fault_buckets(capsys):
    """The final summary's ledger attributes every failure to exactly one bucket: the stub's 504
    refusals land in availability, its guarded stalls in transport — engine stays clean at 0.
    (duration > 1s because each uncapped attempt is two 0.5s route-flips before it books.)"""
    client = _StallingClient([DEAD])
    rc = await cmd_soak(
        client, duration=1.6, concurrency=1, prompt="x", stream=False,
        report_interval=10.0, delay=0.0, failfast_after=1, failfast_timeout=0.1,
        cool_off=10.0, cool_off_after=2,
    )
    out = _out(capsys)
    assert rc == 0
    m = re.search(r"fault buckets: availability=(\d+)  engine=(\d+)  transport=(\d+)", out)
    assert m, out
    avail, engine, abort = (int(g) for g in m.groups())
    assert avail >= 1 and abort >= 2, out  # refusal + stalls both reported
    assert engine == 0, out  # nothing in this run is an engine fault
    total_line = next(line for line in out.splitlines() if line.startswith("requests="))
    failed = int(dict(kv.split("=") for kv in total_line.split())["failed"])
    assert avail + engine + abort == failed  # ledger complete: no failure falls outside a bucket


# --------------------------------------------------------------------------- --out
def test_out_parser_flag():
    args = _build_parser().parse_args(["soak", "--out", "/tmp/opencode/soak_report.txt", "--api-key", "k"])
    assert args.out == "/tmp/opencode/soak_report.txt"
    assert args.failfast_after == 8
    assert args.failfast_timeout == 70.0  # #134: above the router's 60s queue timeout
    assert args.cool_off == 60.0 and args.cool_off_after == 3
    assert args.cool_off_max == 900.0  # #134: escalation cap
    assert args.stream_stall_timeout == 30.0  # #134: post-first-byte SSE guard
    b = _build_parser().parse_args(["batchsoak", "--api-key", "k"])
    assert b.failfast_timeout == 70.0 and b.cool_off_max == 900.0 and b.stream_stall_timeout == 30.0


def test_tee_writes_are_flushed_per_write(tmp_path):
    """A line is on disk immediately after write() — no close/exit dependency (#94 buffering loss)."""
    path = tmp_path / "report.txt"
    with open(path, "w", encoding="utf-8") as fh:
        tee = _Tee(sys.stdout, fh)
        tee.write("checkpoint line\n")
        with open(path, encoding="utf-8") as reader:
            assert reader.read() == "checkpoint line\n"  # visible before close
        tee.write("second line\n")
        with open(path, encoding="utf-8") as reader:
            assert reader.read().endswith("second line\n")
    assert path.read_text().count("line") == 2
