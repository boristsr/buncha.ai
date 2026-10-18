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

from .client import ModelSpec, Outcome, RouterClient, percentile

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


@dataclass
class Stats:
    """Aggregate outcome counters + a rolling latency window for percentiles."""

    total: int = 0
    ok: int = 0
    status_hist: Counter[int] = field(default_factory=Counter)
    error_hist: Counter[str] = field(default_factory=Counter)
    lat_window: deque[int] = field(default_factory=lambda: deque(maxlen=2000))
    lat_sum: int = 0
    lat_count: int = 0
    lat_min: int | None = None
    lat_max: int | None = None
    transport_errors: int = 0
    consecutive_failures: int = 0
    max_consecutive_failures: int = 0

    def record(self, outcome: Outcome) -> None:
        self.total += 1
        self.status_hist[outcome.status_code] += 1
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


def _hist(counter: Counter) -> str:
    if not counter:
        return "none"
    return ", ".join(f"{key}={val}" for key, val in counter.most_common())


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
         "embeddings route (POST /v1/embeddings)", "routing to each model's home server"],
        [f"sent exactly 1 request to each of {len(models)} models, choosing chat vs embeddings per model",
         "a failing classified route is retried on the other route before it is marked failed"],
    )
    stats = Stats()
    failures = 0
    for spec in models:
        outcome = await _probe_one(client, spec, prompt, stream)
        stats.record(outcome)
        if not outcome.ok:
            failures += 1
        tokens = f"{outcome.prompt_tokens}/{outcome.completion_tokens}" if outcome.completion_tokens else "—"
        print(
            f"  {_col(outcome.model_id, 46)} {_col(outcome.endpoint, 24)} "
            f"{_col(str(outcome.status_code), 4, right=True)} {outcome.latency_ms:>6}ms  "
            f"tok={_col(tokens, 9)}  {outcome.error or ''}"
        )
    print("\n--- probe summary ---")
    for line in stats.summary_lines():
        print(line)
    return 0 if failures == 0 else 2


async def _probe_one(client: RouterClient, spec: ModelSpec, prompt: str, stream: bool) -> Outcome:
    primary = await client.send(spec, prompt=prompt, stream=stream)
    if primary.ok:
        return primary
    # Retried on the opposite route before giving up (the /v1/models list carries no capability flags).
    flipped = ModelSpec(id=spec.id, owned_by=spec.owned_by, embedding=not spec.embedding)
    return await client.send(flipped, prompt=prompt, stream=stream)


async def cmd_random(
    client: RouterClient, *, iterations: int, prompt: str, stream: bool, report_every: int,
    model_filter: str | None = None,
) -> int:
    models = _select(await client.list_models(), model_filter)
    if not models:
        print("no models advertised for this key")
        return 1
    _header(
        "Random probe — random models, random route",
        ["random model selection across the advertised surface", "chat + embeddings routes",
         "routing / model-id resolution for namespaced ids"],
        [f"{iterations} iterations, each picks a uniformly random advertised model and sends one request"],
    )
    stats = Stats()
    rng = random.Random()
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
    model_filter: str | None = None,
) -> int:
    models = _select(await client.list_models(), model_filter)
    if not models:
        print("no models advertised for this key")
        return 1
    _header(
        "Concurrency stress — many in-flight requests across the model surface",
        ["priority queueing + slot acquisition (503 full / 504 queue-timeout)", "load balancing across servers",
         "failover before first byte", "client connection reuse / keep-alive at the concurrency limit"],
        [f"{requests} total requests dispatched as asyncio tasks, capped to {concurrency} concurrent in-flight "
         f"requests over a single shared {concurrency}-connection client (so keep-alive reuse is exercised); "
         "a misclassified model is retried on the alternate route, so throughput reflects engine behaviour "
         "rather than probe mismatches"],
    )
    stats = Stats()
    rng = random.Random()
    lock = asyncio.Lock()

    async def one() -> None:
        spec = rng.choice(models)
        outcome = await _probe_one(client, spec, prompt, stream)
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
    thr = stats.total / elapsed if elapsed > 0 else 0.0
    print(f"elapsed={elapsed:.1f}s  throughput={thr:.1f} req/s  concurrency={concurrency}  "
          f"queue_events(503+504)={stats.queue_events()}")
    return 0


async def cmd_soak(
    client: RouterClient, *, duration: float, concurrency: int, prompt: str, stream: bool,
    report_interval: float, delay: float, model_filter: str | None = None,
) -> int:
    models = _select(await client.list_models(), model_filter)
    if not models:
        print("no models advertised for this key")
        return 1
    _header(
        f"Soak — continuous load for {duration:.0f}s at concurrency {concurrency}",
        ["sustained connection stability / keep-alive", "queueing under continuous load",
         "routing + failover over time", "latency drift and error-rate drift"],
        [f"{concurrency} concurrent workers send request-after-request on random models until the time limit",
         "each pick uses the chat/embeddings route-flip fallback, so a misclassified model is retried and "
         "4xx probe mismatches are separated from 5xx router faults in the final attribution",
         f"print a stability summary every {report_interval:.0f}s, then a final cumulative summary"],
    )
    stats = Stats()
    rng = random.Random()
    sem = asyncio.Semaphore(concurrency)
    deadline = time.monotonic() + duration
    stop = asyncio.Event()

    async def worker() -> None:
        while not stop.is_set() and time.monotonic() < deadline:
            spec = rng.choice(models)
            async with sem:
                outcome = await _probe_one(client, spec, prompt, stream)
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
            print(
                f"  [soak t={stats.total:>6} reqs] success_rate={rate:.1f}% "
                f"recent_reqs={done:>4} p50={percentile(window, 50):.0f}ms p95={percentile(window, 95):.0f}ms "
                f"streak_fail={stats.consecutive_failures:>3} reconnects={stats.transport_errors:>3}"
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
    print(f"queue_events(503+504)={stats.queue_events()}  duration={duration:.0f}s  concurrency={concurrency}")
    return 0
