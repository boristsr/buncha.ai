"""Single-feature load-test modes (#96): short/long context, image, tool-calling, parallel queue.

Design rule from the spec: **each request tests exactly ONE feature** — a long-context request
never carries tools or images, a tool-call request always uses the short prompt, an image request
carries only the image plus a one-line question — so a failure points at one capability instead of
a mix. Every feature runs on both transports (non-streaming JSON and SSE streaming) so the two
paths stay comparable, and a final comparison table lines the runs up side by side.

Unsupported features are recorded as **skips** (4xx request-shape), distinctly from router/engine
failures (5xx/transport), so a vision-less model never pollutes the failure histogram.
"""
from __future__ import annotations

import asyncio
import base64
import struct
import zlib
from collections import Counter
from dataclasses import dataclass, field

from .client import ModelSpec, Outcome, RouterClient, percentile
from .commands import Stats, _col, _header, _select

FEATURE_CHOICES = ["short", "long", "image", "tools", "queue"]

SHORT_PROMPT = "Reply with exactly one word."
IMAGE_PROMPT = "What single color is this image? Answer with exactly one word."
TOOLS_PROMPT = "Use the get_weather tool to look up the current weather in Paris. Call the tool now."

WEATHER_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Get the current weather for a city",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string", "description": "City name"}},
            "required": ["city"],
        },
    },
}

FEATURE_NOTES = {
    "short": "minimal one-word chat prompt — the chat-route baseline.",
    "long": "one very large text prompt filling the input context — long-input handling only.",
    "image": "one tiny PNG via the OpenAI image_url content part — the multimodal path only.",
    "tools": "an OpenAI tools schema + a prompt built to trigger it — a tool_calls response is the pass criterion.",
    "queue": "N simultaneous identical requests at ONE model — router admission/queueing (503/504) only.",
}

_FILLER_PROSE = ("the quick brown fox jumps over a lazy dog while sampling "
                 "context length with steady filler words")
_FILLER = _FILLER_PROSE.split()


def long_prompt(tokens: int) -> str:
    """A deterministic ~``tokens``-word prompt (one filler word ≈ one token for most engines)."""
    words = [_FILLER[i % len(_FILLER)] for i in range(max(1, tokens))]
    return " ".join(words) + ". End of context sample. Reply with exactly one word."


def _tiny_png_b64() -> str:
    """An 8x8 solid crimson PNG built from zlib+struct — a real (tiny) image, no external assets."""
    width = height = 8
    raw = b"".join(b"\x00" + b"\xc8\x28\x28" * width for _ in range(height))  # filter-0 rows, RGB

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
           + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    return base64.b64encode(png).decode()


IMAGE_B64 = _tiny_png_b64()


def feature_body(spec: ModelSpec, feature: str, context_tokens: int) -> dict:
    """The single-feature request body. Everything not related to the feature stays at baseline."""
    if feature == "image":
        content = [
            {"type": "text", "text": IMAGE_PROMPT},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{IMAGE_B64}"}},
        ]
        return {"model": spec.id, "messages": [{"role": "user", "content": content}], "max_tokens": 8}
    if feature == "tools":
        return {"model": spec.id, "messages": [{"role": "user", "content": TOOLS_PROMPT}],
                "tools": [WEATHER_TOOL], "max_tokens": 64}
    prompt = long_prompt(context_tokens) if feature == "long" else SHORT_PROMPT
    return {"model": spec.id, "messages": [{"role": "user", "content": prompt}], "max_tokens": 1}


@dataclass
class FeatureReport:
    """One feature × one transport: counters, exercised/missed/skipped tallies, abort signal."""

    feature: str
    stream: bool
    stats: Stats = field(default_factory=Stats)
    exercised: int = 0
    misses: Counter[str] = field(default_factory=Counter)
    skips: Counter[str] = field(default_factory=Counter)
    queue_events: int = 0
    abort: bool = False

    @property
    def transport(self) -> str:
        return "stream" if self.stream else "non-stream"

    @property
    def failed(self) -> int:
        """5xx + transport failures — 4xx are skips (unsupported), not faults.

        In queue mode 503/504 are the *intended* admission-control signal the section exists
        to measure, so they are counted in `queue_events`, not as failures.
        """
        server_5xx = sum(v for k, v in self.stats.status_hist.items() if 500 <= k < 600)
        if self.feature == "queue":
            server_5xx -= self.stats.queue_events()
        return server_5xx + self.stats.status_hist.get(0, 0)

    def classify(self, outcome: Outcome) -> str:
        if outcome.status_code == 401:
            self.abort = True
            return "AUTH 401 — client key rejected, stopping"
        if outcome.ok:
            if self.feature == "tools" and not outcome.tool_calls:
                self.misses["no_tool_call"] += 1
                return "answered WITHOUT a tool_calls response"
            self.exercised += 1
            return "tool_calls confirmed" if outcome.tool_calls else "ok"
        if 400 <= outcome.status_code < 500:
            self.skips[outcome.error or f"http_{outcome.status_code}"] += 1
            return f"skipped: engine rejects this feature ({outcome.status_code} {outcome.error or ''})"
        return f"FAILED: {outcome.status_code} {outcome.error or ''}"


def _body_note(feature: str, context_tokens: int) -> str:
    if feature == "long":
        return f"prompt ≈{context_tokens} tokens"
    if feature == "image":
        return "8x8 PNG data-URI + one-line question"
    if feature == "tools":
        return "get_weather schema + trigger prompt"
    if feature == "queue":
        return "N concurrent copies of the baseline prompt"
    return "one-word prompt"


async def _section_single(
    client: RouterClient, models: list[ModelSpec], feature: str, *, stream: bool, context_tokens: int,
) -> FeatureReport:
    rep = FeatureReport(feature, stream)
    _header(
        f"Feature: {feature} ({rep.transport}) — {len(models)} chat model(s)",
        [f"EXACTLY ONE FEATURE — {FEATURE_NOTES[feature]}",
         "nothing mixed in: other features stay at baseline for this section",
         f"transport: {'SSE streaming' if stream else 'non-streaming JSON'}"],
        [f"1 request per model ({_body_note(feature, context_tokens)})"],
    )
    for spec in models:
        body = feature_body(spec, feature, context_tokens)
        outcome = await client.send_feature(spec, feature=feature, body=body, stream=stream)
        rep.stats.record(outcome)
        note = rep.classify(outcome)
        tok = f"{outcome.prompt_tokens}/{outcome.completion_tokens}" if outcome.completion_tokens else "—"
        print(f"  {_col(outcome.model_id, 46)} {rep.transport:<10} {_col(str(outcome.status_code), 4, right=True)} "
              f"{outcome.latency_ms:>6}ms  tok={_col(tok, 9)}  {note}")
        if rep.abort:
            break
    return rep


async def _section_queue(
    client: RouterClient, models: list[ModelSpec], *, stream: bool, parallel: int,
) -> FeatureReport:
    """N simultaneous identical requests at ONE model: pure admission/queueing measurement."""
    rep = FeatureReport("queue", stream)
    _header(
        f"Feature: queue ({rep.transport}) — {len(models)} chat model(s), {parallel} concurrent each",
        [f"EXACTLY ONE FEATURE — {FEATURE_NOTES['queue']}",
         f"{parallel} simultaneous requests at the SAME model intentionally exceed max_concurrent "
         "so 503 (full) / 504 (queue-timeout) are the intended signal, not accidents"],
        ["models are loaded one at a time so queue counts are per-model, not smeared across the fleet"],
    )
    for spec in models:
        body = feature_body(spec, "queue", 0)
        outcomes = await asyncio.gather(
            *(client.send_feature(spec, feature="queue", body=body, stream=stream) for _ in range(parallel))
        )
        for outcome in outcomes:
            rep.stats.record(outcome)
        if any(o.status_code == 401 for o in outcomes):
            rep.abort = True
            print(f"  {_col(spec.id, 46)} {rep.transport:<10} AUTH 401 — client key rejected, stopping")
            break
        ok = sum(1 for o in outcomes if o.ok)
        c503 = sum(1 for o in outcomes if o.status_code == 503)
        c504 = sum(1 for o in outcomes if o.status_code == 504)
        c5xx = sum(1 for o in outcomes if 500 <= o.status_code < 600) - c503 - c504
        ctrans = sum(1 for o in outcomes if o.status_code == 0)
        lats = sorted(o.latency_ms for o in outcomes if o.ok)
        rep.queue_events += c503 + c504
        # Every request that got a router decision — served, queued-full, or queue-timed-out —
        # exercised the admission feature; only transport/5xx faults do not count.
        rep.exercised += ok + c503 + c504
        med = lats[len(lats) // 2] if lats else 0
        print(f"  {_col(spec.id, 46)} {rep.transport:<10} sent={parallel:>3} ok={ok:>3} "
              f"503={c503:>2} 504={c504:>2} 5xx={c5xx:>2} transport={ctrans:>2}  "
              f"lat_ms ok_min/med/max={min(lats) if lats else 0}/{med}/{max(lats) if lats else 0}")
    return rep


def _print_section_summary(rep: FeatureReport, *, context_tokens: int, parallel: int) -> None:
    print(f"\n--- {rep.feature} ({rep.transport}) summary ---")
    for line in rep.stats.summary_lines():
        print(line)
    extra = f"exercised={rep.exercised}/{rep.stats.total}  skipped_4xx(unsupported)={sum(rep.skips.values())}"
    if rep.misses:
        extra += f"  misses={dict(rep.misses)}"
    if rep.skips:
        extra += f"  skip_reasons={dict(rep.skips)}"
    if rep.feature == "queue":
        extra += f"  queue_events(503+504)={rep.queue_events}  parallel={parallel}"
    if rep.feature == "long":
        extra += f"  context_tokens≈{context_tokens}"
    print(extra)
    verdict = "PASS" if rep.failed == 0 else f"FAILURES: {rep.failed} (5xx/transport)"
    print(f"verdict: {verdict}")


async def cmd_features(
    client: RouterClient, *, features: list[str] | None, stream: bool, context_tokens: int,
    parallel: int, model_filter: str | None,
) -> int:
    """Run the single-feature matrix: every chosen feature on both transports, then compare."""
    try:
        models = _select(await client.list_models(), model_filter)
    except Exception as exc:  # unreachable router / rejected key: clean error beats a traceback
        print(f"model enumeration failed (router unreachable or client key rejected?): {exc}")
        return 1
    models = [m for m in models if not m.embedding]
    if not models:
        print("no chat models advertised for this key/filter (feature modes are chat-route)")
        return 1
    chosen = [f for f in FEATURE_CHOICES if features is None or f in features]
    modes = (True,) if stream else (False, True)
    print(f"features={chosen}  transports={'stream-only' if stream else 'non-stream + stream'}  "
          f"models={len(models)}  context_tokens≈{context_tokens}  queue_parallel={parallel}")

    reports: list[FeatureReport] = []
    for feature in FEATURE_CHOICES:
        if feature not in chosen:
            continue
        for mode in modes:
            if feature == "queue":
                rep = await _section_queue(client, models, stream=mode, parallel=parallel)
            else:
                rep = await _section_single(client, models, feature, stream=mode, context_tokens=context_tokens)
            reports.append(rep)
            _print_section_summary(rep, context_tokens=context_tokens, parallel=parallel)
            if rep.abort:
                print("\nclient key rejected (401) — stopping the matrix")
                return 1

    print("\n=== feature × transport comparison ===")
    print(f"  {_col('feature', 8)} {_col('transport', 10)} requests exercised skipped4xx failed "
          f"p50_ms p95_ms  queue_events")
    for rep in reports:
        window = list(rep.stats.lat_window)
        print(f"  {_col(rep.feature, 8)} {_col(rep.transport, 10)} "
              f"{rep.stats.total:>8} {rep.exercised:>8} {sum(rep.skips.values()):>9} {rep.failed:>6} "
              f"{percentile(window, 50):>6.0f} {percentile(window, 95):>6.0f}  {rep.queue_events}")
    total_failed = sum(rep.failed for rep in reports)
    print(f"\nmatrix complete: {len(reports)} sections, {sum(r.stats.total for r in reports)} requests, "
          f"{total_failed} 5xx/transport failures")
    return 2 if total_failed else 0
