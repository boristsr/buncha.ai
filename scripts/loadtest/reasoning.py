"""Reasoning-effort comparison mode (#97): same question × low/medium/high effort, per model.

The OpenAI-compatible knob is ``reasoning_effort``; the router forwards client bodies verbatim
(only ``model`` is rewritten), so the parameter reaches the engine untouched, and an engine that
rejects it answers with its own 4xx — which this mode attributes as **knob rejection**, distinctly
from a model fault. ``--knob`` overrides the field name for engines that spell the equivalent
differently (thinking budgets etc.).

Each model is measured with a fixed question: one baseline request **without** the knob, then one
request per effort on each transport (non-streaming JSON and SSE streaming — the two paths are
compared side by side). The table columns are completion tokens, reported reasoning tokens,
answer/reasoning character counts and latency; the verdict says whether the knob **varies** output
depth/length, is **ignored** (engine accepts it, output identical), or is **rejected** (4xx — the
model is cleanly skipped, not failed). 5xx/transport errors are the only faults (exit 2).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .client import ModelSpec, Outcome, RouterClient
from .commands import Stats, _col, _header, _select

# A multi-step arithmetic word problem: enough legitimate work that a deeper reasoning budget
# should produce a visibly longer chain-of-thought, and a numeric answer that makes truncation
# obvious. Fixed by design — the ONLY thing varied across a model's runs is the effort knob.
REASONING_PROMPT = (
    "A train travels 60 km in 45 minutes at constant speed. How many minutes will the same "
    "train take to travel 150 km? Work through the problem step by step, then end with "
    "'Answer: N minutes'."
)

DEFAULT_EFFORTS = ["low", "medium", "high"]
DEFAULT_KNOB = "reasoning_effort"

_NO_KNOB = "(none)"


def reasoning_body(
    spec: ModelSpec, question: str, *, knob: str | None, effort: str | None, max_tokens: int,
) -> dict:
    """One comparison request: identical question, identical cap — only the effort knob varies."""
    body: dict = {"model": spec.id, "messages": [{"role": "user", "content": question}],
                  "max_tokens": max_tokens}
    if knob and effort:
        body[knob] = effort
    return body


@dataclass
class _Row:
    """One measured run (transport × effort) for one model."""

    transport: str
    effort: str
    outcome: Outcome


@dataclass
class ModelReport:
    """Per-model comparison: rows, faults, and the verdict inputs."""

    spec: ModelSpec
    rows: list[_Row] = field(default_factory=list)
    stats: Stats = field(default_factory=Stats)
    faults: int = 0            # 5xx / transport — the only faults
    knob_4xx: int = 0          # 4xx on knob-carrying requests → rejection evidence
    baseline_4xx: bool = False # 4xx even on the no-knob baseline → model unusable here
    abort: bool = False

    def _effort_rows(self, transport: str) -> list[_Row]:
        return [r for r in self.rows if r.transport == transport and r.effort != _NO_KNOB]

    def knob_rejected(self) -> bool:
        """Every knob-carrying request 4xx'd while the baseline itself worked."""
        effort_rows = [r for r in self.rows if r.effort != _NO_KNOB]
        return bool(effort_rows) and self.knob_4xx == len(effort_rows) and not self.baseline_4xx

    def verdict(self) -> str:
        if self.baseline_4xx:
            return "SKIPPED — model rejects even the baseline request (4xx)"
        if self.knob_rejected():
            detail = next((r.outcome.error or "" for r in self.rows if r.effort != _NO_KNOB and not r.outcome.ok), "")
            return f"SKIPPED — engine rejects the knob (4xx {detail})"
        # Compare on the non-streaming transport where usage is parsed; fall back to stream chars.
        samples = [(r.effort, r.outcome) for r in self._effort_rows("non-stream") if r.outcome.ok]
        if not samples:
            samples = [(r.effort, r.outcome) for r in self._effort_rows("stream") if r.outcome.ok]
        if not samples:
            return f"FAULTED — no successful comparison run ({self.faults} 5xx/transport)"
        lengths = [o.completion_tokens if o.completion_tokens else o.content_chars for _, o in samples]
        depths = [o.reasoning_tokens if o.reasoning_tokens is not None else o.reasoning_chars
                  for _, o in samples]
        has_depth_evidence = any(d > 0 for d in depths)
        varies = len(set(lengths)) > 1 or len(set(depths)) > 1
        tok = "/".join(str(o.completion_tokens or o.content_chars) for _, o in samples)
        dep = "/".join(str(d) for d in depths)
        if varies:
            return f"VARIES — output lengths {tok}, reasoning depth {dep}"
        if has_depth_evidence:
            return f"VARIES (depth only) — reasoning exposed at {dep}, answer lengths {tok}"
        return f"IGNORED — identical output across efforts ({tok}), no reasoning tokens exposed"


def _print_model_table(report: ModelReport, *, knob: str, max_tokens: int) -> None:
    spec = report.spec
    _header(
        f"Reasoning comparison: {spec.id} (knob={knob}, max_tokens={max_tokens})",
        ["SAME fixed question every request — the only variable is the effort value",
         "baseline row = no knob at all: reference length + knob-rejection attribution",
         "columns: completion tokens, reported reasoning tokens, reasoning/answer chars, latency"],
        ["efforts per transport: low/medium/high (non-stream JSON then SSE stream)"],
    )
    for row in report.rows:
        o = row.outcome
        tok = str(o.completion_tokens) if o.completion_tokens else "—"
        rtok = str(o.reasoning_tokens) if o.reasoning_tokens is not None else "—"
        ttfb = f"{o.ttfb_ms}" if o.ttfb_ms is not None else "—"
        note = ""
        if o.ok:
            note = o.detail or ""
        elif 400 <= o.status_code < 500:
            note = f"4xx: {o.error or ''}"
        else:
            note = f"FAULT: {o.status_code} {o.error or ''}"
        print(f"  {_col(row.transport, 11)} {_col(row.effort, 8)} {_col(str(o.status_code), 5, right=True)} "
              f"tok={_col(tok, 5, right=True)} rtok={_col(rtok, 5, right=True)} "
              f"chars ans/rsn={_col(f'{o.content_chars}/{o.reasoning_chars}', 11, right=True)} "
              f"lat={_col(str(o.latency_ms), 7, right=True)}ms ttfb={_col(ttfb, 6, right=True)}ms  {note}")
    print(f"  verdict: {report.verdict()}")


async def _measure_model(
    client: RouterClient, spec: ModelSpec, *, question: str, knob: str, efforts: list[str],
    max_tokens: int, modes: tuple[bool, ...],
) -> ModelReport:
    """Baseline + one request per effort per transport for ONE model (sequential by design)."""
    rep = ModelReport(spec)

    def record(row: _Row) -> bool:
        rep.rows.append(row)
        rep.stats.record(row.outcome)
        o = row.outcome
        if o.status_code == 401:
            rep.abort = True
            return True
        if o.ok:
            return False
        if 400 <= o.status_code < 500:
            if row.effort == _NO_KNOB:
                rep.baseline_4xx = True
            else:
                rep.knob_4xx += 1
        else:
            rep.faults += 1
        return False

    baseline = await client.send_feature(
        spec, feature="reasoning", body=reasoning_body(spec, question, knob=None, effort=None,
                                                       max_tokens=max_tokens),
        stream=False, capture=True,
    )
    if record(_Row("non-stream", _NO_KNOB, baseline)):
        return rep
    if rep.baseline_4xx:
        _print_model_table(rep, knob=knob, max_tokens=max_tokens)
        return rep

    for stream in modes:
        transport = "stream" if stream else "non-stream"
        for effort in efforts:
            outcome = await client.send_feature(
                spec, feature="reasoning",
                body=reasoning_body(spec, question, knob=knob, effort=effort, max_tokens=max_tokens),
                stream=stream, capture=True,
            )
            if record(_Row(transport, effort, outcome)):
                _print_model_table(rep, knob=knob, max_tokens=max_tokens)
                return rep
    _print_model_table(rep, knob=knob, max_tokens=max_tokens)
    return rep


async def cmd_reasoning(
    client: RouterClient, *, question: str, knob: str, efforts: list[str], max_tokens: int,
    stream: bool, model_filter: str | None,
) -> int:
    """Run the reasoning-effort comparison across the chat surface and report per-model verdicts."""
    try:
        models = _select(await client.list_models(), model_filter)
    except Exception as exc:  # unreachable router / rejected key: clean error beats a traceback
        print(f"model enumeration failed (router unreachable or client key rejected?): {exc}")
        return 1
    models = [m for m in models if not m.embedding]
    if not models:
        print("no chat models advertised for this key/filter (reasoning comparison is chat-route)")
        return 1
    modes = (True,) if stream else (False, True)
    print(f"reasoning comparison: knob={knob} efforts={efforts} max_tokens={max_tokens} "
          f"transports={'stream-only' if stream else 'non-stream + stream'} models={len(models)}")

    reports: list[ModelReport] = []
    for spec in models:
        rep = await _measure_model(
            client, spec, question=question, knob=knob, efforts=efforts, max_tokens=max_tokens, modes=modes,
        )
        if rep.abort:
            print("\nclient key rejected (401) — stopping the comparison")
            return 1
        reports.append(rep)

    print("\n=== per-model verdicts ===")
    counts = {"VARIES": 0, "IGNORED": 0, "SKIPPED": 0, "FAULTED": 0}
    for rep in reports:
        verdict = rep.verdict()
        counts[verdict.split(" ", 1)[0]] += 1
        print(f"  {_col(rep.spec.id, 46)} {verdict}")
    faults = sum(rep.faults for rep in reports)
    requests = sum(rep.stats.total for rep in reports)
    print(f"\ncomparison complete: {len(reports)} model(s), {requests} requests, "
          f"varies={counts['VARIES']} ignored={counts['IGNORED']} skipped={counts['SKIPPED']} "
          f"(4xx unsupported is a skip, not a fault), {faults} 5xx/transport failures")
    return 2 if faults else 0
