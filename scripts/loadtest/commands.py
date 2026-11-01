"""Load-test commands: sequential probe, random probe, concurrency stress, long soak (#92, #93).

Each command prints a **semi-structured report**: a header naming the feature/route it exercised and
what it actually did, then a summary (success rate, status/error histograms, latency percentiles,
connection-reconnect and consecutive-failure counters). Shared by `run.py`.
"""
from __future__ import annotations

import asyncio
import random
import sys
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Any

from .client import (
    ModelSpec,
    Outcome,
    RouterClient,
    bare_spec,
    fault_bucket,
    is_route_shape_failure,
    percentile,
    qualified_spec,
)

CHAT_PROMPT = "Reply with exactly one word."


def _select(models: list[ModelSpec], model_filter: str | None) -> list[ModelSpec]:
    """Keep models whose public id or owning server contains ``model_filter`` (case-insensitive).

    Lets a run target one server or one family (e.g. ``--filter 0.8b`` or ``--filter apoc``) without
    cold-loading an entire model library on a real host.
    """
    if not model_filter:
        return models
    needle = model_filter.lower()
    return [m for m in models if needle in m.id.lower() or needle in m.owned_by.lower()]


def cool_window(base: float, step: int, cap: float) -> float:
    """#134: the escalating cool-off window — the base doubles with each escalation step, capped.

    A flat cool-off re-offers a dead model on a fixed cadence (run B2: a dead 2080ti host was
    re-probed 5,503 times in 4 h on flat 60 s windows while it degraded the fleet for every other
    model). Escalating windows back the probe rate off geometrically while the model stays dead,
    and the ladder resets on that model's next success, so recovery is still noticed quickly.
    """
    return min(base * (2 ** (step - 1)), cap)


@dataclass
class TransportStats:
    """Per-bucket counters (#126, reused by #200): the same view Stats keeps globally, split by one
    per-request dimension — the transport each request rode (JSON POST vs SSE stream), or the id form
    it sent (bare vs namespaced) — so a mixed run attributes latency, TTFB, and faults per bucket
    instead of blending them into one average."""

    total: int = 0
    ok: int = 0
    status_hist: Counter[int] = field(default_factory=Counter)
    error_hist: Counter[str] = field(default_factory=Counter)
    # #134: failures per fault bucket (availability / engine / transport / request / other), per transport.
    fault_hist: Counter[str] = field(default_factory=Counter)
    lat_window: deque[int] = field(default_factory=lambda: deque(maxlen=2000))
    ttfb_window: deque[int] = field(default_factory=lambda: deque(maxlen=2000))

    def record(self, outcome: Outcome) -> None:
        self.total += 1
        self.status_hist[outcome.status_code] += 1
        if outcome.ok:
            self.ok += 1
            if outcome.latency_ms:
                self.lat_window.append(outcome.latency_ms)
            if outcome.ttfb_ms is not None:
                self.ttfb_window.append(outcome.ttfb_ms)
        else:
            self.error_hist[outcome.error or "unknown"] += 1
            self.fault_hist[fault_bucket(outcome)] += 1

    def summary(self) -> dict[str, Any]:
        """The same numbers in JSON form (batchsoak `--json-out` transport split)."""
        out: dict[str, Any] = {
            "sent": self.total, "ok": self.ok,
            "by_status": dict(self.status_hist), "by_error": dict(self.error_hist),
            "by_fault": dict(self.fault_hist),  # #134: availability/engine/transport split
            "lat_ms_p50": percentile(list(self.lat_window), 50), "lat_ms_p95": percentile(list(self.lat_window), 95),
        }
        if self.ttfb_window:
            out["ttfb_ms_p50"] = percentile(list(self.ttfb_window), 50)
            out["ttfb_ms_p95"] = percentile(list(self.ttfb_window), 95)
        return out

    def line(self, name: str) -> str:
        rate = 100.0 * self.ok / self.total if self.total else 0.0
        parts = [
            f"[{name}] requests={self.total} ok={self.ok} rate={rate:.1f}%",
            "status: " + _hist(self.status_hist),
            "errors: " + (_hist(self.error_hist) if self.error_hist else "none"),
        ]
        if self.fault_hist:  # #134: per-transport fault buckets ride the split lines too
            parts.append("faults: " + _hist(self.fault_hist))
        parts.append(
            f"latency_ms p50={percentile(list(self.lat_window), 50):.0f} "
            f"p95={percentile(list(self.lat_window), 95):.0f}",
        )
        if self.ttfb_window:
            parts.append(
                f"ttfb_ms p50={percentile(list(self.ttfb_window), 50):.0f} "
                f"p95={percentile(list(self.ttfb_window), 95):.0f}"
            )
        return "  ".join(parts)


class TransportMix:
    """Per-request transport choice (#126): ``pct``% of eligible requests ride the SSE path, the rest JSON.

    Embedding-flagged specs are never eligible — embeddings have no SSE form (#113) — so the mix splits
    exactly the chat-style requests, where stream-vs-JSON failover semantics differ. At 0 or 100 the mix
    consumes no randomness, so a pure default or `--stream` run behaves like before.
    """

    def __init__(self, pct: float, rng: random.Random) -> None:
        self.pct = max(0.0, min(100.0, float(pct)))
        self._rng = rng

    @property
    def mixed(self) -> bool:
        return 0.0 < self.pct < 100.0

    def pick(self, spec: ModelSpec | None = None) -> bool:
        if spec is not None and spec.embedding:
            return False
        if self.pct >= 100.0:
            return True
        if self.pct <= 0.0:
            return False
        return self._rng.random() * 100.0 < self.pct

    def note(self) -> str:
        if self.mixed:
            return (f"transport mix: {self.pct:.0f}% of eligible requests ride the SSE path, the rest the "
                    "JSON path (embeddings are never eligible — they have no SSE form)")
        if self.pct >= 100.0:
            return "transport: every eligible request rides the SSE path (--stream)"
        return "transport: every request takes the JSON path"


class IdFormMix:
    """Per-request id-form choice (#200): ``pct``% of requests address the model **bare**.

    The router resolves far more than `GET /v1/models` advertises: a bare id matches concrete
    candidates on every authorized server (so an id hosted by two servers is a multi-candidate
    routing decision), then a uniquely-named virtual profile, and a prefix that is neither a server
    nor a profile owner is read as an engine id containing a slash. Nothing in the tool sent that
    form before, so one row of ~50,000 in the ledger exercised it.

    Unlike transports, **embeddings are eligible** — a bare embedding id resolves like any other, and
    that is precisely the shared-embedding case the router's multi-candidate path cares about. At 0
    (the default) no request is rewritten, so every existing run script behaves exactly as before.

    `enabled=False` forces the advertised form whatever `pct` says: batchsoak's fairness lanes use
    that to pin their server's ids (a bare id may be served by any authorized server hosting it, so
    rewriting one hands the lane's load elsewhere), and print that they ignored `--bare-pct` instead
    of silently dropping it.
    """

    def __init__(self, pct: float, rng: random.Random, *, enabled: bool = True) -> None:
        self.pct = max(0.0, min(100.0, float(pct))) if enabled else 0.0
        self._rng = rng

    @property
    def mixed(self) -> bool:
        return 0.0 < self.pct < 100.0

    def pick(self) -> bool:
        """True when this request should be rewritten to its bare id."""
        if self.pct >= 100.0:
            return True
        if self.pct <= 0.0:
            return False
        return self._rng.random() * 100.0 < self.pct

    def apply(self, spec: ModelSpec) -> ModelSpec:
        """This request's spec: bare-form rewritten per `pick()`, otherwise the advertised one.

        The returned spec is what goes on the wire, so its id is what the outcome reports and what
        the router records as `model_requested` — the reconciliation key with the requestlog.
        """
        return bare_spec(spec) if self.pick() else qualified_spec(spec)

    def note(self) -> str:
        if self.mixed:
            return (f"id-form mix: {self.pct:.0f}% of requests address the model bare (unqualified), "
                    "the rest by their advertised `<server>/<model>` or `<user>/<profile>` id; the "
                    "report splits every number per form, and a bare id may be served by any "
                    "authorized server hosting it")
        if self.pct >= 100.0:
            return "id form: every request is sent bare (unqualified)"
        return "id form: every request uses the advertised namespaced id"


@dataclass
class Stats:
    """Aggregate outcome counters + a rolling latency window for percentiles."""

    total: int = 0
    ok: int = 0
    status_hist: Counter[int] = field(default_factory=Counter)
    error_hist: Counter[str] = field(default_factory=Counter)
    # #134: every failure lands in exactly one fault bucket (availability / engine / transport /
    # request / other) — the client-side ledger that reconciles against #133 requestlog refusal rows.
    fault_hist: Counter[str] = field(default_factory=Counter)
    lat_window: deque[int] = field(default_factory=lambda: deque(maxlen=2000))
    lat_sum: int = 0
    lat_count: int = 0
    lat_min: int | None = None
    lat_max: int | None = None
    transport_errors: int = 0
    consecutive_failures: int = 0
    max_consecutive_failures: int = 0
    # #126: JSON-vs-SSE split, filled for every run (every Outcome carries its transport); reported
    # only when both buckets actually saw traffic, so single-transport reports stay as they were.
    buckets: dict[str, TransportStats] = field(
        default_factory=lambda: {"json": TransportStats(), "stream": TransportStats()}
    )
    # #200: the same view split by id form — bare (unqualified) vs the advertised namespaced id.
    # Reported only when a run genuinely mixed forms, so namespaced-only runs report as before.
    forms: dict[str, TransportStats] = field(
        default_factory=lambda: {"qualified": TransportStats(), "bare": TransportStats()}
    )

    def record(self, outcome: Outcome) -> None:
        self.total += 1
        self.status_hist[outcome.status_code] += 1
        (self.buckets["stream"] if outcome.streamed else self.buckets["json"]).record(outcome)
        (self.forms["bare"] if outcome.bare else self.forms["qualified"]).record(outcome)
        if outcome.status_code == 0:
            self.transport_errors += 1
        if outcome.ok:
            self.ok += 1
            self.consecutive_failures = 0
            if outcome.latency_ms:
                self.lat_window.append(outcome.latency_ms)
                self.lat_sum += outcome.latency_ms
                self.lat_count += 1
                self.lat_min = outcome.latency_ms if self.lat_min is None else min(self.lat_min, outcome.latency_ms)
                self.lat_max = outcome.latency_ms if self.lat_max is None else max(self.lat_max, outcome.latency_ms)
        else:
            self.consecutive_failures += 1
            self.max_consecutive_failures = max(self.max_consecutive_failures, self.consecutive_failures)
            self.error_hist[outcome.error or "unknown"] += 1
            self.fault_hist[fault_bucket(outcome)] += 1

    def summary_lines(self) -> list[str]:
        rate = (100.0 * self.ok / self.total) if self.total else 0.0
        mean = (self.lat_sum / self.lat_count) if self.lat_count else 0.0
        return [
            f"requests={self.total}  success={self.ok}  failed={self.total - self.ok}  success_rate={rate:.1f}%",
            "status: " + _hist(self.status_hist),
            "errors: " + (_hist(self.error_hist) if self.error_hist else "none"),
            (
                f"latency_ms: mean={mean:.0f} min={self.lat_min or 0} p50={percentile(list(self.lat_window), 50):.0f} "
                f"p95={percentile(list(self.lat_window), 95):.0f} p99={percentile(list(self.lat_window), 99):.0f} "
                f"max={self.lat_max or 0}"
            ),
            f"reconnects(transport): {self.transport_errors}  max_consecutive_failures: {self.max_consecutive_failures}",
            self.status_breakdown_line(),
            self.fault_breakdown_line(),
        ]

    def queue_events(self) -> int:
        # Router signals a full/queued slot with 503 (cold/full) or a queue-timeout with 504.
        return self.status_hist.get(503, 0) + self.status_hist.get(504, 0)

    def status_breakdown_line(self) -> str:
        """Split failures so a run separates probe-side 4xx from router/engine 5xx faults.

        A 4xx (400/409) here is a *request-shape / probe* signal — the single chat-vs-embedding guess is
        wrong for that model or the engine rejects the body shape — not a router fault. 5xx (500/502/503/504)
        are the router/upstream errors the soak and stress are actually meant to measure.
        """
        client_4xx = sum(v for k, v in self.status_hist.items() if 400 <= k < 500)
        server_5xx = sum(v for k, v in self.status_hist.items() if 500 <= k < 600)
        transport = self.status_hist.get(0, 0)
        return f"attribution: 4xx_probe_or_request={client_4xx}  5xx_upstream={server_5xx}  transport={transport}"

    def fault_breakdown_line(self) -> str:
        """#134: failures classified by *what actually failed*, in ledger-comparable buckets.

        status_breakdown_line counts HTTP status families; this counts causes, because run B2 showed
        a capacity outage (503 queue_full/model_warming/server_offline, 504 queue_timeout — the router
        refusing for load reasons) tallied as one blob with engine faults (500/502) and client-side
        aborts (stall guards, dropped transports), blurring "fleet full" with "router broken".
        The availability bucket is the client-side twin of the #133 requestlog refusal rows.
        """
        parts = "  ".join(f"{name}={self.fault_hist.get(name, 0)}"
                          for name in ("availability", "engine", "transport"))
        for extra in ("request", "other"):
            if self.fault_hist.get(extra):
                parts += f"  {extra}={self.fault_hist[extra]}"
        return "fault buckets: " + parts

    def transport_lines(self) -> list[str]:
        """#126: the per-transport split — only printed when a run genuinely mixed transports."""
        j, s = self.buckets["json"], self.buckets["stream"]
        if not j.total or not s.total:
            return []
        pct = 100.0 * s.total / self.total
        return [
            f"transport mix: {s.total}/{self.total} requests rode the SSE path ({pct:.1f}%)",
            j.line("json"),
            s.line("stream"),
        ]

    def form_lines(self) -> list[str]:
        """#200: the bare-vs-namespaced split — only printed when a run genuinely mixed id forms.

        Both forms of every id stay in the report, split the way #126 splits transports, because the
        two forms exercise different resolution paths: a bare id is scored across every authorized
        server hosting it (and falls back to a profile / an engine id containing a slash), so a
        failure or a latency outlier in the bare bucket is a resolution finding, not an engine one.
        """
        b, q = self.forms["bare"], self.forms["qualified"]
        if not b.total or not q.total:
            return []
        pct = 100.0 * b.total / self.total
        return [
            f"id-form mix: {b.total}/{self.total} requests were sent bare (unqualified) ({pct:.1f}%)",
            b.line("bare"),
            q.line("namespaced"),
        ]


def _hist(counter: Counter) -> str:
    if not counter:
        return "none"
    return ", ".join(f"{key}={val}" for key, val in counter.most_common())


def _seed_note(seed: int | None) -> str:
    """The header sentence that makes one report comparable with another (#250).

    A soak judges a change — a routing tweak, a queue depth, a new server. If the two runs drew
    different pick sequences, their reports differ for reasons that have nothing to do with the change,
    so the sequence has to be nameable: the number here is exactly what `--seed` takes. An unseeded run
    says so in the same place, because a report that does not mention a seed reads like a reproducible
    one and is not.
    """
    if seed is None:
        return "seed: none — this run's pick sequence will not repeat (pass --seed N to fix it)"
    return f"seed: {seed} — re-run the same command with --seed {seed} for the same pick sequence"


def _header(title: str, features: list[str], did: list[str]) -> None:
    print(f"\n=== {title} ===")
    print("FEATURE(S) EXERCISED:")
    for f in features:
        print(f"  - {f}")
    print("WHAT THIS RUN DID:")
    for d in did:
        print(f"  - {d}")


def _col(text: str, width: int, *, right: bool = False) -> str:
    s = text if len(text) <= width else text[: width - 1] + "…"
    return s.rjust(width) if right else s.ljust(width)


async def cmd_list(client: RouterClient, *, model_filter: str | None = None) -> int:
    models = _select(await client.list_models(), model_filter)
    chat = sum(1 for m in models if not m.embedding)
    embed = len(models) - chat
    if model_filter:
        print(f"filter={model_filter!r}")
    print(f"{len(models)} advertised model(s): {chat} chat, {embed} embedding")
    for m in models:
        route = "embeddings" if m.embedding else "chat"
        print(f"  {_col(m.id, 52)}  server={m.owned_by:<16} route={route}")
    return 0


async def cmd_probe(
    client: RouterClient, *, prompt: str, stream: bool, model_filter: str | None = None,
) -> int:
    models = _select(await client.list_models(), model_filter)
    if not models:
        print("no models advertised for this key")
        return 1
    _header(
        f"Sequential probe — exercising {len(models)} model(s)",
        ["model enumeration (GET /v1/models)", "chat completions route (POST /v1/chat/completions)",
         "embeddings route (POST /v1/embeddings) — vector payload validated (count x dimension), "
         "not just a 200", "routing to each model's home server"],
        [f"sent exactly 1 request to each of {len(models)} models, choosing chat vs embeddings per model",
         "a route-shape rejection is retried on the other route before the model is marked failed; an "
         "availability refusal is terminal (#214: re-offering load to a full server is not a probe)",
         "embeddings responses are checked structurally: empty data, ragged or non-numeric vectors, "
         "or a count that doesn't match the input all land as failures, not passes"],
    )
    stats = Stats()
    failures = 0
    for spec in models:
        outcome = await _probe_one(client, spec, prompt, stream)
        stats.record(outcome)
        if not outcome.ok:
            failures += 1
        if outcome.embeddings:  # #113: embeddings runs report their validated vector shape
            result = f"vec={outcome.embeddings}x{outcome.embed_dim}"
        elif outcome.completion_tokens:
            result = f"tok={outcome.prompt_tokens}/{outcome.completion_tokens}"
        else:
            result = "—"
        print(
            f"  {_col(outcome.model_id, 46)} {_col(outcome.endpoint, 24)} "
            f"{_col(str(outcome.status_code), 4, right=True)} {outcome.latency_ms:>6}ms  "
            f"{_col(result, 15)}  {outcome.error or ''}"
        )
    print("\n--- probe summary ---")
    for line in stats.summary_lines():
        print(line)
    return 0 if failures == 0 else 2


async def _probe_one(client: RouterClient, spec: ModelSpec, prompt: str, stream: bool) -> Outcome:
    primary = await client.send(spec, prompt=prompt, stream=stream)
    if primary.ok:
        return primary
    # #214: the flip is a misclassification guard, not a retry. It fires only when the first route
    # rejected the payload's *shape* — the case the unadvertised capability flags make unavoidable.
    # An availability refusal is terminal: re-issuing it doubles the offered load on the server that
    # just refused, invents a request-shape fault when the flipped route answers 400, and records the
    # flip's transport instead of the one the run sent (#126's split, #133's row-for-row rule).
    if not is_route_shape_failure(primary):
        return primary
    # Retried on the opposite route before giving up (the /v1/models list carries no capability flags).
    # The id form survives the flip (#200): re-qualifying a bare request would silently test the
    # other resolution path instead of the one this run chose.
    flipped = ModelSpec(id=spec.id, owned_by=spec.owned_by, embedding=not spec.embedding, bare=spec.bare)
    second = await client.send(flipped, prompt=prompt, stream=stream)
    if not second.ok and primary.error:  # both routes failed: name the primary one too (#113) —
        second.error = f"{second.error or 'unknown'}|first_route={primary.error}"  # e.g. a structurally
    return second  # bad embeddings payload must not hide behind the flip's 4xx


async def cmd_random(
    client: RouterClient, *, iterations: int, prompt: str, stream: bool, report_every: int,
    model_filter: str | None = None, seed: int | None = None,
) -> int:
    models = _select(await client.list_models(), model_filter)
    if not models:
        print("no models advertised for this key")
        return 1
    _header(
        "Random probe — random models, random route",
        ["random model selection across the advertised surface", "chat + embeddings routes",
         "routing / model-id resolution for namespaced ids"],
        [_seed_note(seed),
         f"{iterations} iterations, each picks a uniformly random advertised model and sends one request"],
    )
    stats = Stats()
    rng = random.Random(seed)
    for i in range(iterations):
        spec = rng.choice(models)
        outcome = await client.send(spec, prompt=prompt, stream=stream)
        stats.record(outcome)
        if (i + 1) % report_every == 0:
            rate = 100.0 * stats.ok / stats.total
            print(f"  [{i + 1}/{iterations}] success_rate={rate:.1f}% last={outcome.model_id} "
                  f"status={outcome.status_code} {outcome.latency_ms}ms")
    print("\n--- random summary ---")
    for line in stats.summary_lines():
        print(line)
    return 0


async def cmd_stress(
    client: RouterClient, *, requests: int, concurrency: int, prompt: str, stream: bool,
    model_filter: str | None = None, stream_pct: float | None = None, bare_pct: float | None = None,
    seed: int | None = None,
) -> int:
    models = _select(await client.list_models(), model_filter)
    if not models:
        print("no models advertised for this key")
        return 1
    rng = random.Random(seed)
    mix = TransportMix(stream_pct if stream_pct is not None else (100.0 if stream else 0.0), rng)
    forms = IdFormMix(bare_pct or 0.0, rng)  # #200: --bare-pct sends the unqualified id form
    _header(
        "Concurrency stress — many in-flight requests across the model surface",
        ["priority queueing + slot acquisition (503 full / 504 queue-timeout)", "load balancing across servers",
         "failover before first byte", "client connection reuse / keep-alive at the concurrency limit",
         # #200: which resolution path the run actually exercised depends on the form it sent.
         (f"bare model-id resolution ({forms.pct:.0f}% of requests): a bare id matches every authorized "
          "server hosting it, then a uniquely-named virtual profile" if forms.pct > 0
          else "namespaced model-id resolution only (advertised ids)")],
        [_seed_note(seed),  # #250: the number another run needs to draw the same picks
         f"{requests} total requests dispatched as asyncio tasks, capped to {concurrency} concurrent in-flight "
         f"requests over a single shared {concurrency}-connection client (so keep-alive reuse is exercised); "
         "a route-shape rejection is retried on the alternate route, so throughput reflects engine "
         "behaviour rather than probe mismatches; an availability refusal is booked as-is and never "
         "re-offered, so the run measures the router's admission decisions and not its own retry loop (#214)",
         mix.note(),  # #126: --stream-pct runs attribute faults per transport
         forms.note(),  # #200: --bare-pct runs attribute faults per id form
    ])
    stats = Stats()
    lock = asyncio.Lock()

    async def one() -> None:
        spec = forms.apply(rng.choice(models))  # #200: this request's id form
        outcome = await _probe_one(client, spec, prompt, mix.pick(spec))
        async with lock:  # single-threaded loop, but keeps the record explicit
            stats.record(outcome)

    sem = asyncio.Semaphore(concurrency)

    async def gated() -> None:
        async with sem:
            await one()

    start = time.monotonic()
    await asyncio.gather(*(gated() for _ in range(requests)))
    elapsed = time.monotonic() - start
    print("\n--- stress summary ---")
    for line in stats.summary_lines():
        print(line)
    for line in stats.transport_lines():  # #126: per-transport split (mixed runs only)
        print(line)
    for line in stats.form_lines():  # #200: per-id-form split (mixed runs only)
        print(line)
    thr = stats.total / elapsed if elapsed > 0 else 0.0
    print(f"elapsed={elapsed:.1f}s  throughput={thr:.1f} req/s  concurrency={concurrency}  "
          f"queue_events(503+504)={stats.queue_events()}")
    return 0


async def cmd_soak(
    client: RouterClient, *, duration: float, concurrency: int, prompt: str, stream: bool,
    report_interval: float, delay: float, model_filter: str | None = None,
    failfast_after: int = 8, failfast_timeout: float = 70.0,
    cool_off: float = 60.0, cool_off_after: int = 3, cool_off_max: float = 900.0,
    stream_pct: float | None = None, bare_pct: float | None = None, seed: int | None = None,
) -> int:
    try:
        models = _select(await client.list_models(), model_filter)
    except Exception as exc:  # router unreachable / bad key at start: a clean error beats a traceback
        print(f"model enumeration failed (router unreachable or client key rejected?): {exc}")
        return 1
    if not models:
        print("no models advertised for this key")
        return 1
    stats = Stats()
    rng = random.Random(seed)
    # #126: per-request transport choice; pct None → the legacy all-or-nothing `stream` flag.
    mix = TransportMix(stream_pct if stream_pct is not None else (100.0 if stream else 0.0), rng)
    forms = IdFormMix(bare_pct or 0.0, rng)  # #200: --bare-pct sends the unqualified id form
    _header(
        f"Soak — continuous load for {duration:.0f}s at concurrency {concurrency}",
        ["sustained connection stability / keep-alive", "queueing under continuous load",
         "routing + failover over time", "latency drift and error-rate drift",
         # #200: claimed only when the run sends the unqualified form. Cool-off keys the advertised
         # model, not the form, so an outage retires both forms of a dead engine together.
         (f"bare model-id resolution ({forms.pct:.0f}% of requests) — multi-server candidate scoring, "
          "profile-by-bare-name, and engine ids containing a slash" if forms.pct > 0
          else "namespaced model-id resolution only (advertised ids)"),
         "engine-outage resilience: the run reaches its duration even when part of the fleet dies"],
        [_seed_note(seed),  # #250: the number another run needs to draw the same picks
         f"{concurrency} concurrent workers send request-after-request on random models until the time limit",
         "each pick uses the chat/embeddings route-flip fallback, so a route-shape mismatch is retried "
         "and 4xx probe mismatches are separated from 5xx router faults in the final attribution; "
         "availability refusals are booked once and never re-offered (#214), so the run's refusal count "
         "reconciles row-for-row with the requestlog",
         f"print a stability summary every {report_interval:.0f}s, then a final cumulative summary",
         f"outage hardening (#94, #134): after {failfast_after} consecutive failures every attempt is "
         f"capped at {failfast_timeout:.0f}s — above the router's 60s queue timeout, so a legitimate queue "
         f"drain lands as data instead of being tallied as a transport stall; a model failing "
         f"{cool_off_after}x in a row is cooled off with an escalating window {cool_off:.0f}s -> x2 -> ... "
         f"capped at {cool_off_max:.0f}s (kept in the pick pool once the window passes so the outage keeps "
         f"being measured; the ladder resets on the model's next success). The final summary splits faults "
         f"into availability / engine / transport buckets. "
         "A dead engine is a REPORTED result — the soak always reaches --duration and prints the summary.",
         mix.note(),  # #126: --stream-pct runs attribute faults per transport
         forms.note(),  # #200: --bare-pct runs attribute faults per id form
    ])
    sem = asyncio.Semaphore(concurrency)
    deadline = time.monotonic() + duration
    stop = asyncio.Event()

    # Per-outage bookkeeping (#94): per-model failure streaks drive a cool-off window so a dead
    # model stops absorbing worker slots, while the guard bounds every attempt under a streak.
    # #134 adds the escalation ladder: each successive cool-off for the same model doubles the
    # window (capped), instead of re-offering a persistently dead model on a flat cadence.
    model_fails: Counter[str] = Counter()
    cool_steps: Counter[str] = Counter()
    cool_until: dict[str, float] = {}
    cool_off_events = 0
    stall_guard_trips = 0

    def pick_model() -> ModelSpec:
        now = time.monotonic()
        live = [m for m in models if cool_until.get(m.id, 0.0) <= now]
        # Every model cooling → pick anyway: the outage is data the report must keep measuring.
        return rng.choice(live or models)

    def book_model(spec: ModelSpec, outcome: Outcome) -> None:
        nonlocal cool_off_events
        if not cool_off or cool_off_after <= 0:
            return
        if outcome.ok:
            model_fails[spec.id] = 0
            cool_steps[spec.id] = 0  # #134: a success ends the outage — restart the escalation ladder
            return
        model_fails[spec.id] += 1
        if model_fails[spec.id] >= cool_off_after:
            cool_steps[spec.id] += 1
            window = cool_window(cool_off, cool_steps[spec.id], cool_off_max)
            cool_until[spec.id] = time.monotonic() + window
            model_fails[spec.id] = 0  # re-arm: a still-dead model re-enters cooldown next time
            cool_off_events += 1
            print(f"  [cool-off] {spec.id} for {window:.1f}s after {cool_off_after} consecutive failures "
                  f"(escalation {cool_steps[spec.id]}, cap {cool_off_max:.0f}s)")
            sys.stdout.flush()

    async def one_attempt(spec: ModelSpec, use_stream: bool) -> Outcome:
        # Fail-fast while a failure streak is active: cap the attempt so a wedged/dead engine
        # can only burn `failfast_timeout`, never the full per-request timeout per worker slot.
        fail_fast = stats.consecutive_failures >= failfast_after
        probe = _probe_one(client, spec, prompt, use_stream)
        if not fail_fast:
            return await probe
        return await asyncio.wait_for(probe, timeout=failfast_timeout)

    async def worker() -> None:
        nonlocal stall_guard_trips
        while not stop.is_set() and time.monotonic() < deadline:
            base = pick_model()  # the advertised model: cool-off tracks it, not the id form (#200)
            spec = forms.apply(base)  # #200: this request's id form — a bare id resolves cross-server
            use_stream = mix.pick(spec)  # #126: this request's transport — synthesized faults carry it too
            try:
                async with sem:
                    outcome = await one_attempt(spec, use_stream)
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                stall_guard_trips += 1
                outcome = Outcome(spec.id, "stall_guard", False,
                                  error=f"stall_guard_timeout({failfast_timeout:.0f}s)", streamed=use_stream,
                                  bare=spec.bare)
            except Exception as exc:  # a broken worker must never end the soak — record + continue
                outcome = Outcome(spec.id, "probe", False, error=f"worker_error:{exc.__class__.__name__}",
                                  streamed=use_stream, bare=spec.bare)
            book_model(base, outcome)
            stats.record(outcome)
            if delay:
                await asyncio.sleep(delay)

    async def reporter() -> None:
        prev_total = 0
        while not stop.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(report_interval)
            window = list(stats.lat_window)
            done = stats.total - prev_total
            prev_total = stats.total
            rate = 100.0 * stats.ok / stats.total if stats.total else 0.0
            cooling = sum(1 for until in cool_until.values() if until > time.monotonic())
            transport = (f" json={stats.buckets['json'].total} stream={stats.buckets['stream'].total}"
                         if mix.mixed else "")  # #126: per-transport counts in mixed checkpoint lines
            id_forms = (f" bare={stats.forms['bare'].total} namespaced={stats.forms['qualified'].total}"
                        if forms.mixed else "")  # #200: per-id-form counts in mixed checkpoint lines
            print(
                f"  [soak t={stats.total:>6} reqs] success_rate={rate:.1f}% "
                f"recent_reqs={done:>4} p50={percentile(window, 50):.0f}ms p95={percentile(window, 95):.0f}ms "
                f"streak_fail={stats.consecutive_failures:>3} reconnects={stats.transport_errors:>3} "
                f"cooling_off={cooling:>2} stall_guard={stall_guard_trips:>3} "
                f"fault_avail={stats.fault_hist.get('availability', 0):>4} "
                f"fault_engine={stats.fault_hist.get('engine', 0):>3} "
                f"fault_abort={stats.fault_hist.get('transport', 0):>3}{transport}{id_forms}"
            )
            # Flush so redirected progress lands on disk live: a soak is meant to report periodically,
            # and block-buffering (file redirection) would lose every checkpoint if the run is cut short.
            sys.stdout.flush()

    tasks = [asyncio.create_task(worker()) for _ in range(concurrency)]
    report_task = asyncio.create_task(reporter())
    try:
        await asyncio.sleep(max(0.0, deadline - time.monotonic()))
    except KeyboardInterrupt:
        print("\n(soak interrupted — summarizing)")
    finally:
        stop.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        report_task.cancel()
        await asyncio.gather(report_task, return_exceptions=True)

    print("\n--- soak final summary ---")
    for line in stats.summary_lines():
        print(line)
    for line in stats.transport_lines():  # #126: per-transport split (mixed runs only)
        print(line)
    for line in stats.form_lines():  # #200: per-id-form split (mixed runs only)
        print(line)
    print(f"queue_events(503+504)={stats.queue_events()}  duration={duration:.0f}s  concurrency={concurrency}")
    print(f"cool_off_events={cool_off_events}  stall_guard_trips={stall_guard_trips}")
    return 0
