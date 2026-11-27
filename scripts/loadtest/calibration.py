"""Measured per-machine timings for ``sim_engine`` (#411).

``sim_engine`` (#370) answers a routing question on a shape it was written by hand: a fixed latency, a
prefill that scales with prompt size by an authored factor, a swap cost that is a constant. That is the
right shape for *reproducibility* — a constant is a thing a seed reproduces — and the wrong one for a
*tuning* question, because the number that decides the answer is the one we made up. #381's lease ceiling
and #355's chain yield both end at that wall, and the maintainer's rule for both is the same:

    "Ideally our simulated fleet starts taking numbers from a real fleet for prefill speed, generation
    speed and model swap timing."

This module reads those three numbers out of a running router's own ledger, through the same admin API an
operator uses, and writes them to a JSON sidecar `sim_engine` can load. Nothing here runs in the router;
it is a reader, not an instrument, and its whole job is to turn rows that already exist into a fleet a
simulation can copy.

The three quantities, and why each one is read the way it is
------------------------------------------------------------
| Quantity | Read from | Why that predicate |
|---|---|---|
| **Swap / load** | `warm_gate_ms` on served rows where it is **non-zero** | #211's column is the gate's own load window: NULL means no gate ran, 0 means the model was already resident. A median over zeros would report a free swap on a machine that has never loaded anything — so `monitor/analytics.median_warm_gate_ms` (#334) filters the same way, and calibration has to agree with it or the two numbers would price one fact differently. p50 **and** p90: a lease ceiling has to survive the slow load, not the average one. |
| **Generation speed** | `decode_ms` against `completion_tokens` | `decode_ms` is the first-token→last-token window (`monitor/analytics._derived`), which is generation and nothing else. It only exists on a stream that reported usage, so a row without it leaves the rate unmeasured rather than charging the whole request to generation. The completion-token floor is #216's (`SPEED_MIN_TEXT_TOKENS`): a probe reply of one token measures scheduling, not a 26 B model's decode throughput. |
| **Prefill cost** | `prefill_ms` against **uncached** tokens | The cost a hand-over actually pays is rebuilding what the discarded cache held, so the denominator is the tokens the engine did *not* hit. `prefill_ms` is TTFT; the router measures it separately from queue wait, so a warm row's small number is a real warm number and would understate a cold replay. |

A quantity with no rows is **None**, never a zero (#66). The sidecar carries the sample counts beside the
figures so a reader can see the difference between "this box loads in 4.2 s" and "this box has never been
seen loading", and `sim_engine` refuses to quietly fall back: it names the constant it used instead.

Run it against a live router and point `sim_engine` at what it writes::

    python -m scripts.loadtest.calibration --base-url https://router.example \\
        --token-file secure_content/your-admin-token --window 7d --out calibration.json
    python -m scripts.loadtest.sim_engine --fleet fleet.toml   # [[engine]] calibration = "calibration.json"
"""
from __future__ import annotations

import argparse
import asyncio
import json
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# The route's own ceiling (`limit` is `le=500`), and the shortest time slice worth asking for: below
# this, a slice that still truncates means more than 500 rows landed in it, and the honest answer is
# that this window is too hot to read in one pass. Same discipline as `scripts/queue_guard.py`, which
# halves truncated slices rather than trusting the newest 500 rows as the whole hour.
_API_LIMIT = 500
_API_MIN_SLICE_S = 30

# #216's floor, imported nowhere so this reader and the speed board can drift apart by accident — the
# value is restated here and `tests/test_loadtest_calibration.py` pins that they agree.
_MIN_TEXT_TOKENS = 8

CALIBRATION_SCHEMA = 1

# The admin pages take a window as `7d` / `36h` / `45m`; the same vocabulary here keeps a caller
# typing the number they already see on the dashboard.
_WINDOW_UNITS = {"d": "days", "h": "hours", "m": "minutes"}


@dataclass(frozen=True)
class MeasuredModel:
    """What one machine's own traffic says about one model.

    Every figure is None when the window held nothing that measures it. That is the load-bearing detail:
    a zero swap would make a machine whose ledger never recorded a load look like the fastest box in the
    fleet, and a lease ceiling priced off it would hold a model in place for the wrong reason.
    """

    machine: str
    model: str
    samples: int = 0
    swap_ms_p50: float | None = None
    swap_ms_p90: float | None = None
    swap_samples: int = 0
    decode_ms_per_token_p50: float | None = None
    decode_ms_per_token_p90: float | None = None
    decode_samples: int = 0
    prefill_ms_per_1k_p50: float | None = None
    prefill_ms_per_1k_p90: float | None = None
    prefill_samples: int = 0

    def swap_ms(self, percentile: str) -> float | None:
        """The measured load window at the named percentile, or None when nothing measured it.

        `p90` exists because #381's ceiling is a bound a lease has to survive, and the mean load is not
        that bound; `p50` is the default because a simulation whose every cold request paid the 90th
        percentile is a pessimism machine, not a fleet.
        """
        if percentile == "p90":
            return self.swap_ms_p90
        if percentile == "p50":
            return self.swap_ms_p50
        raise ValueError(f"unknown swap percentile {percentile!r} (expected p50 or p90)")

    def report(self) -> str:
        """One line naming every figure this machine measured, or the absence that stands in for it."""
        parts = [f"{self.machine}/{self.model} n={self.samples}"]
        for label, value, count in (
            ("swap", self.swap_ms_p50, self.swap_samples),
            ("decode", self.decode_ms_per_token_p50, self.decode_samples),
            ("prefill", self.prefill_ms_per_1k_p50, self.prefill_samples),
        ):
            parts.append(f"{label}={_fmt(value)}ms (n={count})" if value is not None
                         else f"{label}=UNMEASURED")
        return " ".join(parts)


def _fmt(value: float | None) -> str:
    return f"{value:.0f}" if value is not None and value >= 10 else (
        f"{value:.1f}" if value is not None else "-")


def percentile(values: list[float], q: float) -> float | None:
    """Exact nearest-rank quantile — the same rule `monitor/analytics._distribution` uses.

    SQLite has no percentile function and the router reads one by OFFSET at
    `round(q * (n - 1))`; a calibrated simulation that interpolated instead would report a number no
    real row ever paid, and the whole point is that its numbers *are* rows.
    """
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def summarise(rows: list[dict[str, Any]]) -> dict[str, dict[str, MeasuredModel]]:
    """Group raw ledger rows into ``{machine: {model: MeasuredModel}}``.

    Rows are the admin route's own JSON. Router-side estimate rows (`router_work`) are dropped: they
    carry no engine time, so a swap priced from one would be priced from the router's arithmetic. Rows
    that are not a served turn are dropped for the same reason — a refused request paid no load window.
    """
    grouped: dict[tuple[str, str], dict[str, list[float]]] = defaultdict(
        lambda: {"swap": [], "decode": [], "prefill": [], "all": []})
    for row in rows:
        if int(row.get("status") or 0) >= 400 or row.get("router_work"):
            continue
        machine, model = row.get("server_name"), row.get("model_resolved")
        if not machine or not model:
            continue
        bucket = grouped[(machine, model)]
        bucket["all"].append(1.0)

        gate = row.get("warm_gate_ms")
        if gate is not None and int(gate) > 0:
            bucket["swap"].append(float(gate))

        decode, ctok = row.get("decode_ms"), row.get("completion_tokens")
        if decode is not None and int(decode) > 0 and ctok is not None and int(ctok) >= _MIN_TEXT_TOKENS:
            bucket["decode"].append(int(decode) / int(ctok))

        prefill, uncached = row.get("prefill_ms"), row.get("uncached_tokens")
        if prefill is not None and int(prefill) > 0 and uncached is not None and int(uncached) > 0:
            bucket["prefill"].append(int(prefill) / int(uncached) * 1000.0)

    out: dict[str, dict[str, MeasuredModel]] = defaultdict(dict)
    for (machine, model), bucket in grouped.items():
        out[machine][model] = MeasuredModel(
            machine=machine, model=model, samples=len(bucket["all"]),
            swap_ms_p50=percentile(bucket["swap"], 0.5),
            swap_ms_p90=percentile(bucket["swap"], 0.9),
            swap_samples=len(bucket["swap"]),
            decode_ms_per_token_p50=percentile(bucket["decode"], 0.5),
            decode_ms_per_token_p90=percentile(bucket["decode"], 0.9),
            decode_samples=len(bucket["decode"]),
            prefill_ms_per_1k_p50=percentile(bucket["prefill"], 0.5),
            prefill_ms_per_1k_p90=percentile(bucket["prefill"], 0.9),
            prefill_samples=len(bucket["prefill"]),
        )
    return {machine: dict(models) for machine, models in out.items()}


# --------------------------------------------------------------------------- the sidecar
def save(path: Path, sidecar: dict[str, Any]) -> None:
    path.write_text(json.dumps(sidecar, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def load(path: Path) -> dict[str, dict[str, MeasuredModel]]:
    """Read a sidecar back, and refuse one written by an older reader.

    A calibration file whose schema this reader does not know would silently mean *different numbers
    with the same names* — the failure mode #66 is about, and the reason the version is checked rather
    than trusted.
    """
    raw = json.loads(path.read_text(encoding="utf-8"))
    schema = raw.get("schema")
    if schema != CALIBRATION_SCHEMA:
        raise ValueError(f"{path}: calibration schema {schema!r}, this reader wants {CALIBRATION_SCHEMA}")
    machines = raw.get("machines") or {}
    return {
        machine: {model: MeasuredModel(**entry) for model, entry in models.items()}
        for machine, models in machines.items()
    }


def sidecar_doc(rows: list[dict[str, Any]], *, base_url: str, since: datetime, until: datetime) -> dict[str, Any]:
    start, end = since.astimezone(UTC).isoformat(), until.astimezone(UTC).isoformat()
    machines = summarise(rows)
    return {
        "schema": CALIBRATION_SCHEMA,
        "source": {"base_url": base_url.rstrip("/"), "window_start": start, "window_end": end,
                   "rows": len(rows)},
        "machines": {machine: {model: asdict(entry) for model, entry in models.items()}
                     for machine, models in machines.items()},
    }


# --------------------------------------------------------------------------- the reader
async def read_rows(base: str, token: str, since: datetime, until: datetime) -> list[dict[str, Any]]:
    """Page the admin request route over a window, halving any slice that truncates.

    The route answers newest-first and cuts at 500 rows, so "ask for a day" silently returns the last
    500 turns of it. Every number this module writes is a quantile, and a quantile of the newest 500
    rows is not a quantile of the day — so a full batch means the slice was too big, and it is split
    rather than accepted. Same shape as `queue_guard._read_api` (#480).
    """
    import httpx

    rows: dict[int, dict[str, Any]] = {}
    async with httpx.AsyncClient(timeout=60.0) as client:
        async def _fetch(lo: datetime, hi: datetime) -> None:
            if hi - lo < timedelta(seconds=_API_MIN_SLICE_S):
                return
            query = {"from": lo.astimezone(UTC).isoformat(), "to": hi.astimezone(UTC).isoformat(),
                     "limit": _API_LIMIT}
            r = await client.get(f"{base.rstrip('/')}/admin/api/v1/analytics/requests",
                                 params=query, headers={"Authorization": f"Bearer {token}"})
            r.raise_for_status()
            batch = r.json()
            if len(batch) >= _API_LIMIT:
                mid = lo + (hi - lo) / 2
                await _fetch(lo, mid)
                await _fetch(mid, hi)
                return
            for item in batch:
                rows[int(item["id"])] = item

        step = timedelta(hours=1)
        cursor = since
        while cursor < until:
            await _fetch(cursor, min(cursor + step, until))
            cursor += step
    return sorted(rows.values(), key=lambda item: int(item["id"]))


def parse_window(spec: str) -> timedelta:
    """``"7d"`` / ``"36h"`` / ``"45m"`` -> a duration, the same unit vocabulary the admin pages use."""
    value, unit = spec[:-1], spec[-1:]
    if not value.isdigit() or unit not in _WINDOW_UNITS:
        raise ValueError(f"window {spec!r}: expected a number with d, h or m")
    return timedelta(**{_WINDOW_UNITS[unit]: int(value)})


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Read a live router's measured swap, generation and prefill timings (#411)."
    )
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--token-file", help="file holding the admin bearer token (never printed)")
    ap.add_argument("--window", default="7d", help="how far back to read: 24h, 7d, 45m")
    ap.add_argument("--out", default="calibration.json")
    ap.add_argument("--server", action="append", default=[],
                    help="keep only these server names (repeatable). The route scopes by viewer, not "
                         "by server, so this is a local filter over the fleet window.")
    args = ap.parse_args()

    token = Path(args.token_file).read_text(encoding="utf-8").strip() if args.token_file else ""
    if not token:
        raise SystemExit("no admin token: pass --token-file")
    until = datetime.now(UTC)
    since = until - parse_window(args.window)

    rows = asyncio.run(read_rows(args.base_url, token, since, until))
    if args.server:
        wanted = set(args.server)
        rows = [r for r in rows if r.get("server_name") in wanted]
    doc = sidecar_doc(rows, base_url=args.base_url, since=since, until=until)
    save(Path(args.out), doc)

    machines = load(Path(args.out))
    print(f"#411 calibration: {len(rows)} rows over {args.window} from {args.base_url.rstrip('/')} "
          f"-> {args.out}", flush=True)
    for machine in sorted(machines):
        for model in sorted(machines[machine]):
            print(f"  {machines[machine][model].report()}", flush=True)
    unpriced = sum(1 for machine in machines.values() for m in machine.values() if m.swap_ms_p50 is None)
    if unpriced:
        # #411's own instruction: a model with no traffic has no measurement, and saying so is the
        # reader's job rather than the simulation's surprise.
        print(f"  {unpriced} pair(s) report swap=UNMEASURED: the window held no non-zero "
              f"warm_gate_ms row for them, so sim_engine will name its authored constant instead.",
              flush=True)


if __name__ == "__main__":
    main()
