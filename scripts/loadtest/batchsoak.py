"""Batch-affinity soak (#93, #98): sticky-model phases for single-model-mode fleets.

Plain `soak` randomizes every pick; on a server flagged single-model-mode (#98) a request for a
new model defers behind the drain of the served model, so randomized steady traffic spends the
run queueing behind model churn (and 503s once the deferral queue fills). This mode mirrors how
such engines want to be driven, and measures the gate paths deliberately:

- `--concurrency` steady workers, each sticky on ONE advertised model for
  `--sticky-min..--sticky-max` requests (batch affinity), then switching — every switch
  exercises the deferral + drain path instead of randomizing it away.
- `--pool-phase` (#363) makes the phase **shared** rather than per-worker: the whole pool — or, with
  `--fair-server`, each lane — serves ONE model at a time and moves together when the phase ends. That
  is the shape a `single_model_mode` engine actually batches, and the only shape on which such a fleet
  can reach the 10–60 req/min band: the default offers N workers' worth of N different models at every
  instant, so the machine swaps on nearly every admission and measures gate CHURN (#333's subject)
  rather than throughput (#312/#321's).
- `--phase-seconds N` (#363) ends a phase on the clock instead of on a request count, in either shape.
  A request budget cannot end when throughput is the thing being measured — the 2026-11-05 run asked
  for 30..60 requests per worker, served ~23 in 1 200 s, so no phase ever ended and the report printed
  `model_switches=0` while the ledger recorded 99 model transitions. 0 (the default) keeps the
  request-count form, so existing `--seed` runs (#250) stay comparable.
- a sequential warm-up sweep (`--no-warmup` skips it) loads every pool model once before the
  timed run starts: a freshly (re)booted LM Studio / oMLX refuses connections while it
  cold-loads, and that churn must not pollute the soak's steady-state stats.
- every `--burst-every` seconds a burst of `--burst-k` concurrent requests on distinct models
  collides with whatever is being served: queue caps (503 queue_full / 504 queue_timeout) are
  the intended signal, reported as queue events.
- `--per-server-concurrency N` / `--fair-server` (#200) replaces the shared worker pool with one
  **lane per server**, each with the same N workers, so offered load tracks servers instead of the
  number of ids each server happens to advertise (10 ids on one host vs 2 on another used to mean
  5:1 offered load). A lane offers only its own server's ids; virtual profiles are spread round-robin
  across lanes. Reports add per-lane requests/latency/faults next to the #93 attribution rows, and
  each lane's offered load as a multiple of its own `max_concurrent`.
- `--lane-pin qualified|bare` (#200) sets the id form inside lanes. `qualified` (default) keeps the
  advertised `<server>/<model>` id, which is what actually holds a lane to its server, so a
  `--bare-pct` alongside it is ignored and reported as such; `bare` applies `--bare-pct` inside the
  lanes too, making placement the router's choice and a lane's numbers the load it *offered* only.

- per-server attribution (#93): with `--admin-token` the tool samples the read-only admin
  analytics snapshot (`GET /admin/api/v1/analytics/live`) at every checkpoint and reports each
  server's active/queued/serving_model, counting `queue_episodes` — checkpoints where any
  server was queueing — and `engine_model_changes` (#363): changes of `serving_model` between
  checkpoints, i.e. the machine's side of the churn the client's `model_switches` may deny.
  Without the token the run is client-side only.
- a quiet drain (`--quiet`) stops issuing before the deadline and waits for in-flight requests
  to land (`--drain-grace` bounds the wait): a cancelled client request still burns engine time
  behind the router, so a clean soak drains rather than severs. `drain_abandoned=0` is what a
  healthy run must show.
- outage hardening shared with `soak` (#94): per-model cool-off streaks (a worker is forced off
  a cooling model immediately) and the fail-fast attempt cap. A dead engine stays reported data.
- `--stream-pct N` (#126) mixes transports per request: ~N% of chat requests ride the SSE path and
  the rest take JSON (embeddings are never eligible — they have no SSE form), so stream and
  non-stream fault/failover behaviour collide in ONE run under the same queue/pin dynamics. The
  report splits latency, TTFB, and error attribution per transport.
- `--bare-pct N` (#200) mixes model-id forms per request: ~N% address the model bare
  (`qwen3.5-2b`, resolved across every authorized server hosting it, then a uniquely-named profile)
  and the rest use the advertised `<server>/<model>` id, so both resolution paths collide in the same
  queue/pin dynamics and the report splits every number per form. The warm-up sweep always uses the
  advertised id — its job is loading a model on the server that serves it, and a bare id may land on
  a different server.

The pool is every model the key advertises — **chat and embeddings both** (#113): an
embedding-flagged model rides the same sticky-phase machinery on its own route
(`POST /v1/embeddings` with a two-item list `input`, i.e. batch semantics), so an embedding model
shares its server's batch sequence instead of being excluded from the soak. Virtual profiles stay
in — cool-off retires any whose servers die mid-run. Picks are weighted by the size hint in the
model id (`--no-weight` for uniform): small models x3, mid x2, >=20B x1 — heavier models serve and
drain slower and would otherwise soak over-serve them.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import random
import re
import sys
import time
from dataclasses import dataclass
from typing import Any

import httpx

from .client import ModelSpec, Outcome, RouterClient, percentile
from .commands import (
    IdFormMix,
    Stats,
    TransportMix,
    TransportStats,
    _header,
    _seed_note,
    _select,
    cool_window,
)

WARM_PROMPT = "warm"

# Size-hint tiers parsed from the model id ("0.8b" x3, "9b" x2, "35b" x1). A heuristic like the
# embedding-id regex in client.py: the advertised list carries no size/capability metadata.
_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)b\b", re.IGNORECASE)


def size_weight(model_id: str) -> int:
    """Pick weight from the largest size hint in the id: <=3B → 3, >=20B → 1, else 2.

    No numeric hint (short names, virtual-profile ids) → 2 (mid share).
    """
    sizes = [float(x) for x in _SIZE_RE.findall(model_id)]
    if not sizes:
        return 2
    largest = max(sizes)
    if largest >= 20.0:
        return 1
    if largest <= 3.0:
        return 3
    return 2


class LiveSampler:
    """Read-only per-server snapshot from the admin analytics API (opt-in via --admin-token).

    The load tool otherwise never touches the admin surface; per-server attribution — active /
    queued / serving_model, the live view of the #98 model gate — only exists there.
    """

    def __init__(self, base_url: str, admin_token: str, *, verify: bool = True, timeout: float = 15.0) -> None:
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {admin_token}"},
            timeout=timeout,
            verify=verify,
        )

    async def snapshot(self) -> list[dict]:
        resp = await self._http.get("/admin/api/v1/analytics/live")
        resp.raise_for_status()
        rows = resp.json()
        if not isinstance(rows, list):
            return []
        return [r for r in rows if isinstance(r, dict) and not r.get("deleted")]

    async def aclose(self) -> None:
        await self._http.aclose()


@dataclass(frozen=True)
class Lane:
    """One server's slice of a fairness run (#200): the ids that lane is allowed to offer."""

    server: str
    targets: list[ModelSpec]


@dataclass
class _BatchPhase:
    """A model shared by every worker of one unit (#363): the pool, or one fairness lane.

    Per-worker stickiness offers N models at once, so a `single_model_mode` server (#98, #255) swaps on
    nearly every admission — 2026-11-05 measured 99 transitions between served rows while the report
    said `model_switches=0`, at ~5 req/min on a two-slot machine. A shared phase is the batch shape
    those engines want: one model resident, the gate open, every slot with work.

    The budget is the unit's *steady* request count (`--sticky-min..--sticky-max`) unless
    `--phase-seconds` asks for a clock-driven phase — a request budget cannot end when throughput is
    what is being measured, and bursts deliberately do not consume it. `pending_book` carries #148's
    rule into the shared shape: a phase change is counted as a switch only once a request has actually
    landed on the new model, so a phase ending at the quiet edge books nothing phantom.
    """

    model: ModelSpec | None
    budget: int
    deadline: float | None
    issued: int = 0
    pending_book: bool = False


def _phase_note(pool_phase: bool, lane_mode: bool, phase_seconds: float,
                sticky_min: int, sticky_max: int) -> str:
    """The header's phase-shape line (#363): who holds a model, for how long, and what that measures.

    A report read against the ledger needs to say which of the two shapes ran — the same flags produce
    a churn measurement or a throughput measurement depending on this flag alone.
    """
    unit = "each fairness lane" if lane_mode else "the whole pool"
    shape = (f"{unit} serves ONE model at a time and moves together (--pool-phase, #363): batch-shaped "
             "load, the shape a single-model fleet can reach 10 req/min on" if pool_phase else
             "each worker sticks on its own model, so a single-model server is offered one model per "
             "worker and swaps on nearly every admission — this run measures gate churn (#333's "
             "subject), not throughput; pass --pool-phase for the batch shape (#363)")
    budget = (f"{phase_seconds:.0f}s (clock-driven, --phase-seconds)" if phase_seconds > 0
              else f"{sticky_min}..{sticky_max} requests")
    return f"{shape}; the phase lasts {budget}"


def build_lanes(models: list[ModelSpec]) -> list[Lane]:
    """One lane per server, so offered load stops tracking the advertised id count (#200).

    `GET /v1/models` advertises `<server>/<engine-id>`, and `owned_by` is the server name for a
    concrete model but the account name for a virtual profile (`profile`, the `created: 0` sentinel),
    so only the first identifies a lane. Concrete models lane by their own server; a profile is
    served by whichever of its member servers the router picks rather than by one lane's server, so it
    is spread round-robin and its offered load is attributed to the lane that ISSUED it — the honest
    reading of a request whose placement the router decides.
    """
    concrete = [m for m in models if not m.profile and m.owned_by]
    profiles = [m for m in models if m.profile]
    servers = sorted({m.owned_by for m in concrete})
    if not servers:
        return []
    by_server: dict[str, list[ModelSpec]] = {s: [m for m in concrete if m.owned_by == s] for s in servers}
    for i, spec in enumerate(profiles):
        by_server[servers[i % len(servers)]].append(spec)
    return [Lane(server=s, targets=by_server[s]) for s in servers]


def _burst_targets(units: list[tuple[Lane | None, list[ModelSpec]]], k: int,
                   rng: random.Random) -> list[tuple[ModelSpec, Lane | None]]:
    """A burst spread evenly across the fairness lanes, on distinct models (#200).

    Sampling the whole pool at random would concentrate the burst on the server with the most ids —
    the exact skew fairness mode exists to remove — so a collision meant to test every lane's queue
    would land on one server instead. Round-robin over lanes, and a lane out of distinct models is
    skipped rather than shrinking the burst.
    """
    live = [u for u in units if u[1]]
    out: list[tuple[ModelSpec, Lane | None]] = []
    picked: set[str] = set()
    for i in range(k):
        lane, lane_pool = live[i % len(live)]
        fresh = [spec for spec in lane_pool if spec.id not in picked]
        if not fresh:
            continue
        spec = rng.choice(fresh)
        picked.add(spec.id)
        out.append((spec, lane))
    return out


def _offered_load_line(lanes: list[Lane], workers_per_lane: int, rows: list[dict]) -> str:
    """Each lane's offered load as a multiple of its server's own capacity (#200).

    Equal workers per server is what the mode guarantees; whether that is the same LOAD for each
    server depends on `max_concurrent`, which only the admin analytics snapshot reports — so a
    server with capacity 1 and one with capacity 8 both get N workers, and the ratio is what tells
    the operator which of them is actually saturated rather than which one the tool loaded hardest.
    """
    caps = {str(row.get("name")): row.get("max_concurrent") for row in rows}
    parts = []
    for lane in lanes:
        cap = caps.get(lane.server)
        if cap == 0:
            # #697: 0 is the machine saying it puts no ceiling on itself, not a missing number —
            # the ratio this line exists to print has no answer, and dividing by it would crash.
            parts.append(f"{lane.server}={workers_per_lane} worker(s)/no limit set by the router")
            continue
        if not cap:
            parts.append(f"{lane.server}={workers_per_lane} worker(s)/capacity unknown")
            continue
        parts.append(f"{lane.server}={workers_per_lane}/{cap}={workers_per_lane / float(cap):.2f}x")
    return "offered_load per server (workers / max_concurrent): " + "  ".join(parts)


def _server_line(rows: list[dict]) -> str:
    parts = []
    for row in rows:
        serving = row.get("serving_model") or "-"
        # #333: the router's own swap figures for this machine, beside the model it is serving. The
        # client-side `model_switches` counter below is a different measurement — see README.
        swap = f" swaps={row.get('swaps_in_window', 0)} refused={row.get('swap_refusals', 0)}" if (
            row.get("swaps_in_window") or row.get("swap_refusals")
        ) else ""
        parts.append(
            f"{row.get('name', '?')}: active={row.get('active', '?')} queued={row.get('queued', 0)} "
            f"serving={serving} single_model={str(row.get('single_model_mode', '?')).lower()}{swap}"
        )
    return " | ".join(parts)


async def cmd_batchsoak(
    client: RouterClient, *, duration: float, concurrency: int, prompt: str, stream: bool,
    report_interval: float, delay: float, jitter: float, sticky_min: int, sticky_max: int,
    max_tokens: int, warm_up: bool, burst_every: float, burst_k: int, quiet: float,
    drain_grace: float, weighted: bool, model_filter: str | None,
    cool_off: float = 60.0, cool_off_after: int = 3, cool_off_max: float = 900.0,
    failfast_after: int = 8, failfast_timeout: float = 70.0,
    sampler: object | None = None, json_file: Any | None = None,
    stream_pct: float | None = None, bare_pct: float | None = None,
    retry_after_max: float = 30.0, per_server_concurrency: int = 0, lane_pin: str = "qualified",
    seed: int | None = None, pool_phase: bool = False, phase_seconds: float = 0.0,
) -> int:
    try:
        models = _select(await client.list_models(), model_filter)
    except Exception as exc:  # router unreachable / bad key: a clean error beats a traceback
        print(f"model enumeration failed (router unreachable or client key rejected?): {exc}")
        return 1
    pool_models = list(models)  # #113: chat AND embeddings — each pick runs on its own route
    if not pool_models:
        print("no models advertised for this key")
        return 1
    embed_n = sum(1 for m in pool_models if m.embedding)

    # #200: fairness mode replaces the shared pool with one lane per server, N workers each. The
    # default (0) keeps the single shared pool, so every existing run script is unchanged.
    lanes = build_lanes(pool_models) if per_server_concurrency > 0 else []
    if per_server_concurrency > 0 and not lanes:
        print("per-server fairness needs at least one concrete model: this key's surface is virtual "
              "profiles only, so there is no server to build a lane from")
        return 1
    workers_per_lane = per_server_concurrency if lanes else concurrency
    workers_total = workers_per_lane * len(lanes) if lanes else concurrency

    rng = random.Random(seed)
    # #126: per-request transport choice; pct None → the legacy all-or-nothing `stream` flag.
    mix = TransportMix(stream_pct if stream_pct is not None else (100.0 if stream else 0.0), rng)
    # #200: inside fairness lanes the bare form cannot pin a lane's server (a bare id may be served by
    # any authorized server hosting it), so lanes keep the advertised id unless the run asks to
    # measure the router's own placement instead.
    pin_bare = bool(lanes) and lane_pin == "bare"
    forms = IdFormMix(bare_pct or 0.0, rng, enabled=not lanes or pin_bare)
    if lanes and not pin_bare and (bare_pct or 0.0) > 0:
        print(f"  [lane-pin] --bare-pct {bare_pct:.0f}% ignored: fairness lanes pin their own server's "
              "ids with the qualified form, and a bare id may be served by another server hosting it. "
              "Pass --lane-pin bare to mix forms inside lanes (placement becomes the router's choice).")
        sys.stdout.flush()
    _header(
        f"Batch-affinity soak — {len(pool_models)} model(s) "
        f"({len(pool_models) - embed_n} chat, {embed_n} embedding), {workers_total} sticky worker(s)"
        f"{f' in {len(lanes)} fairness lane(s)' if lanes else ''}, {duration:.0f}s",
        ["batch affinity on single-model-mode servers (sticky model phases, #98)",
         # #363: the same flags measure two different things depending on this flag alone, so the
         # header says which one this run is — a report a reader will reconcile against the ledger.
         ("shared batch phase (#363): one resident model per unit, so the model gate stays open and "
          "every slot has work — the shape a single-model fleet can reach 10 req/min on" if pool_phase
          else "per-worker stickiness (#93's shape): N workers offer N models at once, so a "
               "single-model server swaps on nearly every admission and this run measures gate churn "
               "(#333's subject), not throughput (#312/#321's) — pass --pool-phase for batch shape"),
         "model-gate deferral + drain (every phase switch is a collision)",
         "queue caps under periodic bursts (503 queue_full / 504 queue_timeout = intended signal)",
         "connection stability over a long run (keep-alive, latency/error drift)",
         "outage hardening (#94, #134): escalating cool-off + fail-fast (failfast cap above the router's "
         "60s queue timeout), the run always reaches --duration, faults land in availability/engine/"
         "transport buckets",
         (f"Retry-After deferral (#182): a refusal hinting <= {retry_after_max:.0f}s is waited out and "
          "re-issued once; only the final outcome books cool-off/stats (--retry-after-max 0 restores "
          "the book-every-refusal client)" if retry_after_max > 0 else
          "Retry-After deferral disabled (--retry-after-max 0): every refusal books immediately"),
         "embeddings in the soak mix: embedding picks drive POST /v1/embeddings with a list input "
         "and validated vector payloads (#113)",
         # #200: claimed only when the run sends the unqualified form. Cool-off and the sticky phase
         # key the advertised model, so an outage retires both forms of a dead engine together.
         (f"bare model-id resolution ({forms.pct:.0f}% of requests): multi-server candidate scoring, "
          "profile-by-bare-name, engine ids containing a slash — and the shared-embedding id, which "
          "has more than one candidate server" if forms.pct > 0
          else "namespaced model-id resolution only (advertised ids)"),
         "per-server attribution via opt-in admin analytics sampling (queue_episodes)",
         # #200: claimed only in fairness mode, where offered load is a per-server quantity.
         ("per-server offered-load fairness: one lane per server with an equal worker count, so the "
          "server advertising the most ids no longer receives the most load") if lanes else
         "offered load follows the shared worker pool across the whole surface (the id-count skew "
          "this mode exists to remove; pass --fair-server for per-server fairness)"],
        [_seed_note(seed),  # #250: the number another run needs to draw the same picks
         "warm-up: one sequential request per model before the timed phase (skipped with --no-warmup)",
         _phase_note(pool_phase, bool(lanes), phase_seconds, sticky_min, sticky_max),
         f"burst of {burst_k} concurrent requests on distinct models every {burst_every:.0f}s "
         "(0 disables), colliding with whatever is served"
         # #363: in a shared phase a burst is by construction a foreign grab, so it ends the resident
         # model; a run measuring throughput must not fire them, a run measuring admission under
         # collision should keep them and read the queue events rather than the throughput.
         + ("" if burst_every <= 0 else
            "; with --pool-phase every burst grabs a foreign model and ends the phase, so measure "
            "throughput with --burst-every 0 and keep bursts for the queue-caps measurement (#363)"
            if pool_phase else ""),
         f"quiet drain: issuing stops {quiet:.0f}s before the deadline; in-flight requests land "
         f"(grace {drain_grace:.0f}s) instead of being cancelled",
         "model picks are size-weighted by id hint" + (" (uniform with --no-weight)" if weighted else ""),
         "admin analytics sampled at every checkpoint: queue_episodes + engine_model_changes (#363)"
         if sampler is not None
         else "admin analytics NOT sampled (pass --admin-token for per-server attribution — and for "
              "engine_model_changes, the machine's own model transitions, which no client counter can "
              "report)",
         mix.note(),  # #126: --stream-pct splits the run across transports per request
         forms.note(),  # #200: --bare-pct splits the run across id forms per request
         # #200: which id form holds a lane — the reading of every per-lane number depends on it.
         ("lane-pin 'bare': lanes mix id forms, so a lane's placement is the router's choice and its "
          "numbers are offered load only" if pin_bare
          else "lane-pin 'qualified': fairness lanes send only the `<server>/<model>` id, which is what "
               "actually holds a lane to its server" if lanes
          else "no lanes: the id form follows --bare-pct across the shared pool"),
         (f"fairness lanes: {len(lanes)} server(s) x {workers_per_lane} worker(s) = {workers_total} "
          "workers; a lane offers only its own server's ids, and bursts are spread one target per "
          "lane" + (f" ({sum(1 for m in pool_models if m.profile)} virtual profile(s) spread "
                     "round-robin across lanes)" if any(m.profile for m in pool_models) else "")
          if lanes else f"single shared pool of {concurrency} worker(s) over all {len(pool_models)} id(s)")
    ])

    # ---------------------------------------------------------------- warm-up sweep
    if warm_up:
        warm_start = time.monotonic()
        warmed, failed = 0, 0
        print(f"  warm-up sweep over {len(pool_models)} model(s)…")
        sys.stdout.flush()
        # Advertised ids only: warming is about loading a model on the server that serves it, and a
        # bare id (#200) may resolve to a different server hosting the same engine id.
        for spec in pool_models:
            ok = False
            for attempt in (1, 2):
                start = time.perf_counter()
                outcome = await client.send(spec, prompt=WARM_PROMPT, stream=False)
                ms = int((time.perf_counter() - start) * 1000)
                if outcome.ok:
                    ok = True
                    break
                if attempt == 1:  # a cold-load hiccup is worth one retry after a short pause
                    print(f"    [warm-retry] {spec.id} status={outcome.status_code} {outcome.error or ''} ({ms}ms)")
                    sys.stdout.flush()
                    await asyncio.sleep(min(15.0, cool_off) if cool_off > 0 else 15.0)
            if ok:
                warmed += 1
            else:
                failed += 1
                print(f"    [warm-fail] {spec.id} — keeping it in the pool; cool-off will retire it if it stays dead")
            sys.stdout.flush()
        print(f"  warm-up done: {warmed}/{len(pool_models)} ok ({failed} failed) in {time.monotonic() - warm_start:.1f}s")
        sys.stdout.flush()

    def lane_pool_of(targets: list[ModelSpec]) -> list[ModelSpec]:
        return [spec for spec in targets for _ in range(size_weight(spec.id) if weighted else 1)] or list(targets)

    # A worker gets the pool of ITS lane (#200); fairness off means one unit covering the whole
    # surface, which is the pre-#200 shared pool.
    units: list[tuple[Lane | None, list[ModelSpec]]] = (
        [(lane, lane_pool_of(lane.targets)) for lane in lanes]
        if lanes else [(None, lane_pool_of(pool_models))]
    )
    lane_stats: dict[str, TransportStats] = {lane.server: TransportStats() for lane in lanes}
    stats = Stats()
    by_model: dict[str, int] = {}
    switches = 0
    # #363: the machine's OWN model transitions, sampled from the analytics rows at each checkpoint.
    # `switches` counts what this run's workers switched to; under per-worker stickiness N workers
    # offer N models, so a report could read `switches=0` while the ledger held a swap per admission
    # (2026-11-05: 99 transitions between served rows against a report claiming zero). Sampling every
    # `--report_interval` makes this a lower bound, which is why it rides beside the client counter
    # rather than replacing it.
    engine_model_changes = 0
    last_serving: dict[str, str | None] = {}
    queue_episodes = 0
    stall_guard_trips = 0
    cool_off_events = 0
    # #182: Retry-After deferrals taken, and how many of them turned into successes.
    retry_after_waits = 0
    retry_after_recovered = 0
    inflight = 0
    drain_abandoned = 0
    snap_rows: list[dict] = []

    timed_start = time.monotonic()
    issue_deadline = timed_start + max(0.0, duration - quiet)
    deadline = timed_start + duration
    quiet_event = asyncio.Event()
    idle_event = asyncio.Event()
    idle_event.set()  # nothing in flight yet

    def elapsed() -> float:
        return time.monotonic() - timed_start

    # Cool-off bookkeeping shared with cmd_soak (#94, #134): a model failing cool_off_after in a row
    # is skipped from picks — for an *escalating* window (cool_off doubling per step, capped at
    # cool_off_max) so a persistently dead model stops being re-offered on a flat cadence; when
    # everything cools, picks continue anyway.
    model_fails: dict[str, int] = {}
    cool_steps: dict[str, int] = {}
    cool_until: dict[str, float] = {}

    def book_model(spec: ModelSpec, outcome: Outcome) -> None:
        nonlocal cool_off_events
        if not cool_off or cool_off_after <= 0:
            return
        if outcome.ok:
            model_fails[spec.id] = 0
            cool_steps[spec.id] = 0  # #134: a success ends the outage — restart the escalation ladder
            return
        model_fails[spec.id] = model_fails.get(spec.id, 0) + 1
        if model_fails[spec.id] >= cool_off_after:
            cool_steps[spec.id] = cool_steps.get(spec.id, 0) + 1
            window = cool_window(cool_off, cool_steps[spec.id], cool_off_max)
            cool_until[spec.id] = time.monotonic() + window
            model_fails[spec.id] = 0
            cool_off_events += 1
            print(f"  [cool-off] {spec.id} for {window:.1f}s after {cool_off_after} consecutive failures "
                  f"(escalation {cool_steps[spec.id]}, cap {cool_off_max:.0f}s)")
            sys.stdout.flush()

    def pick(pool_list: list[ModelSpec], avoid: str | None = None) -> ModelSpec | None:
        now = time.monotonic()
        live = [s for s in pool_list if cool_until.get(s.id, 0.0) <= now
                and (avoid is None or s.id != avoid)]
        if not live:
            if avoid is not None:
                live = [s for s in pool_list if s.id != avoid]  # avoid one but every model is cooling: still switch
            if not live:
                return None  # single-model surface: nothing to switch to
        return rng.choice(live)

    def new_phase(pool_list: list[ModelSpec]) -> _BatchPhase:
        """The first shared phase of one unit (#363); `model` is None on a single-model-less surface."""
        return _BatchPhase(
            model=pick(pool_list),
            budget=rng.randint(sticky_min, sticky_max),
            deadline=time.monotonic() + phase_seconds if phase_seconds > 0 else None,
        )

    def phase_over(phase: _BatchPhase) -> bool:
        """A clock-driven phase ignores its request budget (#363).

        A run measuring throughput is by definition a run whose requests take a long time, so a
        request-count budget never fires: 2026-11-05 asked for 30..60 requests per phase and served ~23
        per worker in 1 200 s, so no phase ended. The clock form keeps the phase length meaningful at
        any throughput; the request form stays the default so existing seeded runs are unchanged.
        """
        if phase.deadline is not None:
            return time.monotonic() >= phase.deadline
        return phase.issued >= phase.budget

    def advance_phase(pool_list: list[ModelSpec], phase: _BatchPhase) -> bool:
        """Move the shared phase to a fresh model; False when the unit has nowhere else to go.

        `pick` excludes the current model and anything cooling, and falls back to cooled models when
        everything is cooling (the same rule the per-worker path uses), so False means a one-model
        surface — a phase cannot move on a machine with only one model to serve.
        """
        nxt = pick(pool_list, avoid=phase.model.id if phase.model is not None else None)
        if nxt is None:
            return False
        phase.model = nxt
        phase.issued = 0
        phase.budget = rng.randint(sticky_min, sticky_max)
        phase.deadline = time.monotonic() + phase_seconds if phase_seconds > 0 else None
        phase.pending_book = True  # #148: the switch books when a request lands on the new model
        return True

    def steady_phase_over(since: int, sticky: int, clock_end: float | None) -> bool:
        """The per-worker phase end (#363): the clock form replaces the request budget, not both."""
        if clock_end is not None:
            return time.monotonic() >= clock_end
        return since >= sticky

    def request_body(spec: ModelSpec) -> dict:
        if spec.embedding:
            # #113: a two-item list input — embeddings batch their inputs in one request, which is
            # exactly the batch-affinity behavior this mode exists to soak.
            return {"model": spec.id, "input": [prompt, prompt]}
        return {"model": spec.id, "messages": [{"role": "user", "content": prompt}], "max_tokens": max_tokens}

    async def _attempt(spec: ModelSpec, feature: str, use_stream: bool, fail_fast: bool) -> Outcome:
        """One wire attempt; the stall guard bounds it when fail-fast mode is engaged."""
        nonlocal stall_guard_trips
        probe = client.send_feature(spec, feature=feature, body=request_body(spec), stream=use_stream)
        try:
            if fail_fast:
                return await asyncio.wait_for(probe, timeout=failfast_timeout)
            return await probe
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            stall_guard_trips += 1
            return Outcome(spec.id, f"batch ({feature})", False,
                           error=f"stall_guard_timeout({failfast_timeout:.0f}s)", streamed=use_stream,
                           bare=spec.bare)
        except Exception as exc:  # a broken request path must never end the soak
            return Outcome(spec.id, f"batch ({feature})", False,
                           error=f"worker_error:{exc.__class__.__name__}", streamed=use_stream,
                           bare=spec.bare)

    async def run_request(base: ModelSpec, feature: str, lane: Lane | None = None) -> Outcome:
        """Issue one request for `base` (the advertised pool entry) in this request's id form.

        The form is chosen per request, not per sticky phase (#200): the phase is the batch-affinity
        unit for the engine, while a bare id is a resolution-path variable — so the request may be
        served by any authorized server hosting the id, which is what the run wants to measure.
        Inside fairness lanes the form stays qualified unless `--lane-pin bare` asked for the router's
        own placement: a bare id hands the lane's load to whichever server wins the id, the leak in
        `proxy/eligibility.py:146` that made run B13's lanes unequal.
        Cool-off books `base`, never the wire form: both forms are the same engine, so an outage must
        retire them together. `by_model` books the WIRE id, which is what the router records as
        `model_requested` (#93 reconciliation).
        """
        nonlocal inflight, retry_after_waits, retry_after_recovered
        spec = forms.apply(base)  # #200: what this request actually puts on the wire
        inflight += 1
        idle_event.clear()
        try:
            fail_fast = stats.consecutive_failures >= failfast_after
            use_stream = mix.pick(spec)  # #126: this request's transport (embeddings never eligible)
            outcome = await _attempt(spec, feature, use_stream, fail_fast)
            # #182: the router's admission refusals carry a Retry-After telling the client when the
            # candidate becomes re-checkable. A refusal hinting within the cap is a scheduled
            # deferral, not a verdict: sleep the hint (plus jitter, so a refused cohort does not
            # retry in lockstep) and re-issue the SAME request once. Only the FINAL outcome books
            # cool-off/stats — a deferral the client honored must not advance the outage ladder nor
            # double-count `requests`. The wait never ends past the issue deadline, so a retry is
            # never issued into the quiet drain.
            if (retry_after_max > 0 and not outcome.ok and outcome.retry_after_s is not None
                    and 0 < outcome.retry_after_s <= retry_after_max):
                sleep_s = outcome.retry_after_s + rng.uniform(0.0, min(1.0, outcome.retry_after_s))
                if not quiet_event.is_set() and time.monotonic() + sleep_s <= issue_deadline:
                    retry_after_waits += 1
                    print(f"    [retry-after] {spec.id} status={outcome.status_code} {outcome.error or ''} "
                          f"hint={outcome.retry_after_s:.1f}s -> waiting {sleep_s:.1f}s, retrying once")
                    sys.stdout.flush()
                    await asyncio.sleep(sleep_s)
                    outcome = await _attempt(spec, feature, use_stream, fail_fast)
                    if outcome.ok:
                        retry_after_recovered += 1
            book_model(base, outcome)  # #200: cool-off keys the advertised model, not the id form
            stats.record(outcome)
            if lane is not None:  # #200: the lane that issued the request, not the server that served it
                lane_stats[lane.server].record(outcome)
            by_model[spec.id] = by_model.get(spec.id, 0) + 1  # wire id, as the ledger records it
            return outcome
        finally:
            inflight -= 1
            if inflight == 0:
                idle_event.set()  # last in-flight request landed — the drain can stop waiting

    async def worker(unit: tuple[Lane | None, list[ModelSpec]], phase: _BatchPhase | None) -> None:
        # A counted switch is one the worker actually issued on (#148): the re-selection used
        # to bump `model_switches` immediately, so a final phase switch arriving right at the
        # quiet/deadline edge was counted for a phantom phase no request ever hit. The report
        # then desynced from the request trace that attribution reconciliations count against
        # (#94/#134) and made `switches == runs - 1` timing-dependent.
        nonlocal switches
        lane, lane_pool = unit
        if phase is not None:
            # #363: the unit's model is SHARED — every worker of the pool (or of one fairness lane)
            # issues on whatever the phase currently holds, and the phase moves ONCE rather than each
            # worker on its own budget. That is what keeps a single-model server on one resident model
            # instead of offering it a foreign grab per admission. Cool-off moves the phase off a
            # dying model exactly as it forces a per-worker switch (#94).
            while not quiet_event.is_set() and time.monotonic() < issue_deadline:
                if phase.model is None:
                    return  # nothing to serve in this unit
                cooling = cool_until.get(phase.model.id, 0.0) > time.monotonic()
                if (phase_over(phase) or cooling) and not advance_phase(lane_pool, phase):
                    # Nowhere else to serve: a one-model surface IS the batch shape, so keep the
                    # phase open rather than ending this unit's traffic — a per-worker worker on
                    # the same surface keeps issuing, because its re-pick returns None.
                    phase.issued = 0
                    phase.deadline = None
                if phase.pending_book:
                    switches += 1  # the new phase's first request really lands on the new model
                    phase.pending_book = False
                await run_request(phase.model, "steady", lane)
                phase.issued += 1
                if delay > 0 or jitter > 0:
                    await asyncio.sleep(rng.uniform(delay, delay + max(0.0, jitter)))
            return

        spec = pick(lane_pool)
        if spec is None:
            return
        since, sticky = 0, rng.randint(sticky_min, sticky_max)
        clock_end = time.monotonic() + phase_seconds if phase_seconds > 0 else None
        switched = False
        while not quiet_event.is_set() and time.monotonic() < issue_deadline:
            if switched:
                switches += 1  # the new phase's first request really lands on the new model
                switched = False
            await run_request(spec, "steady", lane)
            since += 1
            cooling = cool_until.get(spec.id, 0.0) > time.monotonic()
            if steady_phase_over(since, sticky, clock_end) or cooling:
                nxt = pick(lane_pool, avoid=spec.id)
                if nxt is not None:
                    spec, since, sticky = nxt, 0, rng.randint(sticky_min, sticky_max)
                    clock_end = time.monotonic() + phase_seconds if phase_seconds > 0 else None
                    switched = True
            if delay > 0 or jitter > 0:
                await asyncio.sleep(rng.uniform(delay, delay + max(0.0, jitter)))

    async def burst_loop() -> None:
        if burst_every <= 0:
            return
        next_at = timed_start + burst_every
        while not quiet_event.is_set():
            now = time.monotonic()
            if next_at >= issue_deadline:
                return  # the next burst would fall inside the quiet drain
            await asyncio.sleep(max(0.0, next_at - now))
            if quiet_event.is_set() or time.monotonic() >= issue_deadline:
                return
            next_at += burst_every  # advance the schedule before firing, or bursts stack back-to-back
            if lanes:  # #200: one target per lane, so a collision tests every lane's queue at once
                targets = _burst_targets(units, burst_k, rng)
            else:
                targets = [(spec, None) for spec in rng.sample(pool_models, min(burst_k, len(pool_models)))]
            await asyncio.gather(*(run_request(spec, "burst", lane) for spec, lane in targets))

    def json_line() -> None:
        if json_file is None:
            return
        line = {
            "t": round(elapsed(), 1), "sent": stats.total, "ok": stats.ok,
            "by_status": {str(k): v for k, v in stats.status_hist.items()},
            "by_model": dict(by_model),
            # #126: per-transport split — sent/ok, status+error histograms, latency, stream TTFB.
            "transport": {name: stats.buckets[name].summary() for name in ("json", "stream")},
            # #200: the same view split by id form (bare vs the advertised namespaced id).
            "forms": {name: stats.forms[name].summary() for name in ("bare", "qualified")},
            # #200: per fairness lane — the per-server offered load, readable next to the #93 rows.
            **({"lanes": {name: lane_stats[name].summary() for name in sorted(lane_stats)}}
               if lane_stats else {}),
            "lat_ms_p50": percentile(list(stats.lat_window), 50),
            "lat_ms_p95": percentile(list(stats.lat_window), 95),
            "lat_ms_p99": percentile(list(stats.lat_window), 99),
            "model_switches": switches, "queue_episodes": queue_episodes,
            # #363: the machine's own transitions (0 without --admin-token, exactly like `servers`),
            # and the phase shape this run ran in — that shape decides what every other number here
            # means (batch-shaped throughput vs per-worker churn), and a JSONL report has to be able
            # to say which one it is.
            "engine_model_changes": engine_model_changes,
            "phase": {"shared": pool_phase, "seconds": phase_seconds,
                      "request_budget": [sticky_min, sticky_max]},
            "cool_off_events": cool_off_events, "stall_guard_trips": stall_guard_trips,
            # #182: deferrals taken per Retry-After hints, and how many re-issues succeeded.
            "retry_after_waits": retry_after_waits, "retry_after_recovered": retry_after_recovered,
            # #134: fault-bucket ledger per checkpoint (availability / engine / transport / …)
            "by_fault": dict(stats.fault_hist),
            "servers": {
                str(row.get("name", "?")): {
                    "active": row.get("active"), "queued": row.get("queued"),
                    "serving": row.get("serving_model"), "single_model": row.get("single_model_mode"),
                    # #333: the router's counters, so a run can be read against the ledger's
                    # `model_swap_cooldown` rows instead of only against `model_switches`.
                    "swaps_in_window": row.get("swaps_in_window"),
                    "swap_refusals": row.get("swap_refusals"),
                }
                for row in snap_rows
            },
        }
        json_file.write(json.dumps(line) + "\n")
        json_file.flush()

    async def reporter() -> None:
        nonlocal queue_episodes, snap_rows, engine_model_changes
        prev_total = 0
        while not quiet_event.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(report_interval)
            if sampler is not None:
                try:
                    rows = await sampler.snapshot()  # type: ignore[union-attr]
                    # Consumer-side guarantee: deleted servers never enter attribution, whatever
                    # sampler implementation produced the rows.
                    snap_rows = [row for row in rows if not row.get("deleted")]
                    if any((row.get("queued") or 0) > 0 for row in snap_rows):
                        queue_episodes += 1
                    # #363: a server whose served model differs from the last checkpoint swapped in
                    # between them — the machine's side of the churn, which the client's `switches`
                    # can deny while the ledger records a transition per admission. First sighting of
                    # a server only seeds the baseline; sampling every --report_interval makes the
                    # count a LOWER bound on the transitions the ledger holds.
                    for row in snap_rows:
                        name = str(row.get("name", "?"))
                        serving = row.get("serving_model")
                        if name in last_serving and serving != last_serving[name]:
                            engine_model_changes += 1
                        last_serving[name] = serving
                except Exception as exc:  # an admin blip must not kill the soak's client-side half
                    print(f"  [attribution blip] {exc.__class__.__name__}: {str(exc)[:100]}")
            window = list(stats.lat_window)
            done = stats.total - prev_total
            prev_total = stats.total
            rate = 100.0 * stats.ok / stats.total if stats.total else 0.0
            cooling = sum(1 for until in cool_until.values() if until > time.monotonic())
            # #363: printed only when the snapshot is sampled — an unsampled run would read the
            # absence of server-side churn as a measured zero.
            engine_note = f" engine_model_changes={engine_model_changes:>3}" if sampler is not None else ""
            print(
                f"  [batchsoak t={elapsed():>6.0f}s reqs={stats.total:>6}] success_rate={rate:.1f}% "
                f"recent_reqs={done:>4} p50={percentile(window, 50):.0f}ms p95={percentile(window, 95):.0f}ms "
                f"switches={switches:>3}{engine_note} queue_episodes={queue_episodes:>3} "
                f"cooling={cooling:>2} "
                f"stall_guard={stall_guard_trips:>3} "
                f"fault_avail={stats.fault_hist.get('availability', 0):>4} "
                f"fault_engine={stats.fault_hist.get('engine', 0):>3} "
                f"fault_abort={stats.fault_hist.get('transport', 0):>3}"
            )
            if mix.mixed:  # #126: per-transport counts ride every checkpoint
                j, s = stats.buckets["json"], stats.buckets["stream"]
                print(f"  [transport] json={j.total}(ok {j.ok}) stream={s.total}(ok {s.ok})")
            if forms.mixed:  # #200: per-id-form counts ride every checkpoint
                b, q = stats.forms["bare"], stats.forms["qualified"]
                print(f"  [id-form] bare={b.total}(ok {b.ok}) namespaced={q.total}(ok {q.ok})")
            if lane_stats:  # #200: offered load per lane rides every checkpoint
                print("  [lanes] " + " | ".join(
                    f"{name}={st.total}(ok {st.ok}) p50={percentile(list(st.lat_window), 50):.0f}ms "
                    f"faults={sum(st.fault_hist.values())}" for name, st in sorted(lane_stats.items())))
            if snap_rows:
                print(f"  [servers] {_server_line(snap_rows)}")
            sys.stdout.flush()
            json_line()

    # #363: with --pool-phase each unit gets ONE phase object shared by its workers (a lane's phase is
    # independent of another lane's, so fairness still holds per server). Without the flag the units get
    # None and keep the pre-#363 per-worker shape — including its --seed draw sequence (#250).
    phases: list[_BatchPhase | None] = (
        [new_phase(lane_pool) for _, lane_pool in units] if pool_phase else [None] * len(units)
    )
    tasks = [asyncio.create_task(worker(unit, phases[i]))
             for i, unit in enumerate(units) for _ in range(workers_per_lane)]
    tasks.append(asyncio.create_task(burst_loop()))
    tasks.append(asyncio.create_task(reporter()))
    try:
        await asyncio.sleep(max(0.0, issue_deadline - time.monotonic()))
    except KeyboardInterrupt:
        print("\n(batchsoak interrupted — draining, then summarizing)")
    finally:
        quiet_event.set()
        # Quiet drain: in-flight requests land on their own; only hung ones are cut after the grace.
        try:
            while inflight > 0 and time.monotonic() < deadline + drain_grace:
                with contextlib.suppress(TimeoutError):
                    remaining = deadline + drain_grace - time.monotonic()
                    await asyncio.wait_for(idle_event.wait(), timeout=min(1.0, remaining))
        except KeyboardInterrupt:
            print("\n(drain interrupted — abandoning in-flight requests)")
        drain_abandoned = inflight
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if sampler is not None:
            # #200: one last snapshot if no checkpoint ever ran (`--report-interval` >= `--duration`
            # on a short run) — otherwise the offered-load ratio and the final attribution row have
            # nothing to read and every lane prints "capacity unknown" despite --admin-token.
            if not snap_rows:
                with contextlib.suppress(Exception):
                    snap_rows = [row for row in await sampler.snapshot()  # type: ignore[union-attr]
                                 if not row.get("deleted")]
            with contextlib.suppress(Exception):
                await sampler.aclose()  # type: ignore[attr-defined, union-attr]
        if json_file is not None:
            json_line()  # final cumulative state; the opener (run.py main) owns the handle

    print("\n--- batchsoak final summary ---")
    # #363: the tail of a report is what gets quoted, and the same numbers mean opposite things under
    # the two phase shapes, so the summary restates which shape ran.
    print(_phase_note(pool_phase, bool(lanes), phase_seconds, sticky_min, sticky_max))
    for line in stats.summary_lines():
        print(line)
    for line in stats.transport_lines():  # #126: per-transport split (mixed runs only)
        print(line)
    for line in stats.form_lines():  # #200: per-id-form split (mixed runs only)
        print(line)
    if lane_stats:  # #200: per-lane requests/latency/faults — the fairness view of the run
        print(f"fairness lanes: {len(lanes)} server(s) x {workers_per_lane} worker(s) = "
              f"{workers_total} workers, ids per lane: "
              + ", ".join(f"{lane.server}={len(lane.targets)}" for lane in lanes))
        for name in sorted(lane_stats):
            print(f"  {lane_stats[name].line(name)}")
        print(f"  {_offered_load_line(lanes, workers_per_lane, snap_rows)}")
    print(
        f"queue_events(503+504)={stats.queue_events()}  duration={duration:.0f}s  "
        f"workers={workers_total}{f' ({len(lanes)} lane(s) x {workers_per_lane})' if lanes else ''}  "
        f"model_switches={switches}  by_model={_fmt_counter(by_model)}"
    )
    print(
        f"cool_off_events={cool_off_events}  stall_guard_trips={stall_guard_trips}  "
        f"drain_abandoned={drain_abandoned}"
    )
    print(
        f"retry_after_waits={retry_after_waits}  retry_after_recovered={retry_after_recovered}  "
        f"(deferrals honored per Retry-After hints <= {retry_after_max:.0f}s; recovered = retried-then-served)"
    )
    if sampler is not None:
        print(
            f"engine_model_changes={engine_model_changes}  (changes of serving_model between checkpoints, "
            f"#363: the machine's own transitions, sampled every {report_interval:.0f}s so this is a "
            "LOWER bound — unlike model_switches, which is only this client's intent. #333's "
            "swaps_in_window / swap_refusals on the [servers] line are the router's counters)"
        )
        print(
            f"queue_episodes={queue_episodes}  (checkpoints with a server queueing: the #98 deferral path "
            "was active under this load)"
        )
        if snap_rows:
            print(f"  [servers final] {_server_line(snap_rows)}")
    return 0


def _fmt_counter(counter: dict[str, int]) -> str:
    if not counter:
        return "none"
    return ", ".join(f"{key}={val}" for key, val in sorted(counter.items(), key=lambda kv: -kv[1]))
