"""#94: soak outage hardening + direct --out file output.

A soak must (a) reach its --duration even when a model wedges or a worker crashes,
(b) record the outage (stall-guard trips, cool-offs, worker errors) in the final
summary, and (c) write checkpoints straight to disk via --out (flush per write) so a
reclaimed console can never lose the report.
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import time

_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts.loadtest.client import ModelSpec, Outcome  # noqa: E402
from scripts.loadtest.commands import cmd_soak  # noqa: E402
from scripts.loadtest.run import _build_parser, _Tee  # noqa: E402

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


# --------------------------------------------------------------------------- --out
def test_out_parser_flag():
    args = _build_parser().parse_args(["soak", "--out", "/tmp/opencode/soak_report.txt", "--api-key", "k"])
    assert args.out == "/tmp/opencode/soak_report.txt"
    assert args.failfast_after == 8 and args.failfast_timeout == 15.0
    assert args.cool_off == 60.0 and args.cool_off_after == 3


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
