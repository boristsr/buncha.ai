"""#434's evidence probe: is this engine's stream safe to answer a non-streamed caller with?

Ruling 23210 made usage surviving reassembly the verification gate for the stream-to-upstream lever, and
23215 said the lever is on by default only for an engine family a probe has measured. This is that probe.
It sends one prompt to one model on one server through three legs and prints a verdict, so a family's
default in `proxy/engines/base.py` arrives behind a measurement rather than as enthusiasm — the rule #329
applies to any claim about a machine: name the machine, the version, and the date.

    python -m scripts.loadtest streamprobe --server gpu1 --key-file secure_content/client-key \
        --admin-token "$ADMIN_TOKEN" --reps 3

The three legs are the same request to the same model, and the lever is the only thing that moves:

    A  lever off   — the engine is asked for one body. This is the baseline every other leg is judged
                     against: its text, its `usage`, its latency.
    B  lever on    — the router asks the engine to stream and reassembles it into one JSON body. The
                     caller sees a body either way, so this leg is the gate itself: the same text and the
                     same `prompt_tokens`/`completion_tokens` out of the other shape.
    C  caller streams — the caller asks for SSE. Its text is the engine's own streamed answer, so a leg B
                     that disagrees with this leg has lost something in reassembly.

Verdicts, and the exit code each returns:

    earns-on      0  A and B agree on text and on usage, C agrees with B, nothing was refused, and the
                     router's log shows the reassembly happening. The evidence sentence is printed ready to
                     paste into that family's `stream_to_upstream_evidence`.
    keep-off      1  The measurement answered *no*: a stream refused to reassemble, the token counts do not
                     survive reassembly, the engine reports no usage in either shape, or the reassembled
                     body is not the buffered answer.
    inconclusive  2  The measurement could not be made: a leg did not answer, the engine is nondeterministic
                     at the temperature sent, the router's log could not be read, the server is out of
                     rotation, or the token is not the server owner's and may not turn the lever on.

**What this probe cannot see from outside the router** is whether the engine really streamed. The caller's
answer is a JSON body in both positions (#159's invisibility), so an engine that ignored the stream ask and
answered a body would compare identical here. Engagement is read from the router's own log:
`stream_answer_reassembled` is written at DEBUG per reassembled answer, which is why a run that passes
`--log-file` reports engagement and a run that does not reports it unconfirmed rather than claiming it. A
family earning the lever on a false positive would be worse than a family staying off, so engagement is
part of the verdict and not a footnote.

One interpretation of the ruling is stated here rather than left implicit: 23210 names usage accounting as
the gate, so an engine that reports no token counts in *either* shape cannot earn the default even when its
text reassembles perfectly — the ledger would price a reassembled answer at nothing, which is the reading
#66 forbids. That reads the ruling as "counts survive", not "the body survives"; it is recorded on #434.

What it writes is one field, and it puts it back: the server's `stream_to_upstream`. A value the probe
changed is restored on the way out, including when a leg raises, so a run leaves a fleet where it found it.
Authority is #434's own (#439's direction): only the server's owner may turn the lever on, so an admin token
belonging to somebody else gets a refusal and this mode reports that instead of working around it.

Load discipline: this is a handful of sequential requests, not load, and it honours a `Retry-After` (#182)
instead of booking a refusal. Run it only on a fleet you own — #338 is what a repro loop against a machine
that cannot serve costs.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

DEFAULT_PROMPT = (
    "List exactly ten short reasons a warehouse has to count its stock by hand at least once a year. "
    "Answer as a numbered list, one sentence per reason."
)

# The router's refusal name for a stream it cannot put back together (`proxy/reassemble.py`). A leg that
# sees it has answered the question the probe exists to ask, so it is matched by name rather than by status.
REASSEMBLY_REFUSAL = "stream_not_reassemblable"
REASSEMBLED_EVENT = "stream_answer_reassembled"
NO_USAGE_EVENT = "stream_reassembled_without_usage"
FAILED_EVENT = "stream_reassembly_failed"
_LOG_EVENTS = (REASSEMBLED_EVENT, NO_USAGE_EVENT, FAILED_EVENT)

VERDICT_EARNS = "earns-on"
VERDICT_KEEP_OFF = "keep-off"
VERDICT_INCONCLUSIVE = "inconclusive"
EXIT_CODES = {VERDICT_EARNS: 0, VERDICT_KEEP_OFF: 1, VERDICT_INCONCLUSIVE: 2}


@dataclass
class Sample:
    """One request's answer, in the three facts the verdict reads: text, token counts, refusal name."""

    ok: bool
    status: int = 0
    latency_ms: int = 0
    text: str = ""
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    error_code: str | None = None
    detail: str = ""
    retried: bool = False
    # The router's own `Retry-After` on this refusal (#182), kept on the sample so `ask` can defer it once
    # instead of booking a queue refusal as an answer-shape failure.
    retry_after_s: float | None = None

    @property
    def text_hash(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()[:12]

    @property
    def usage(self) -> tuple[int | None, int | None]:
        return (self.prompt_tokens, self.completion_tokens)


@dataclass
class Leg:
    """One leg's samples, with the comparisons the verdict needs expressed over them."""

    name: str
    samples: list[Sample] = field(default_factory=list)

    @property
    def answered(self) -> list[Sample]:
        return [s for s in self.samples if s.ok]

    @property
    def failures(self) -> list[Sample]:
        return [s for s in self.samples if not s.ok]

    @property
    def codes(self) -> Counter[str]:
        return Counter(s.error_code or f"http {s.status}" for s in self.failures)

    @property
    def text_hashes(self) -> set[str]:
        return {s.text_hash for s in self.answered}

    @property
    def usages(self) -> set[tuple[int | None, int | None]]:
        return {s.usage for s in self.answered}

    @property
    def p50_ms(self) -> int:
        latencies = sorted(s.latency_ms for s in self.answered)
        return latencies[len(latencies) // 2] if latencies else 0


def read_log_events(path: Path, *, start_offset: int = 0) -> dict[str, int]:
    """Count the router's own #434 log lines in a file, without parsing the rest of it.

    A router's stdout carries every request; only the three events this probe reads are decoded, and a line
    that is not JSON (a uvicorn access line, a traceback) is skipped rather than counted. A missing file is
    reported by the caller as engagement-not-available, not as zero, because "no lines" and "no log" are
    different answers to "did the engine stream".

    `start_offset` is where this run's lines begin — the file's size when the probe started. Without it a
    second run against a log that already holds a first one would credit this run with the earlier run's
    reassemblies, which is exactly the kind of evidence that reads as proof and is not.
    """
    counts = dict.fromkeys(_LOG_EVENTS, 0)
    with path.open(encoding="utf-8", errors="replace") as fh:
        if start_offset:
            fh.seek(start_offset)
        for line in fh:
            for event in _LOG_EVENTS:
                if f'"{event}"' in line:
                    try:
                        json.loads(line)
                    except (json.JSONDecodeError, ValueError):
                        continue
                    counts[event] += 1
                    break
    return counts


def build_verdict(a: Leg, b: Leg, c: Leg, *, reps: int, family: str | None,
                  log_counts: dict[str, int] | None) -> tuple[str, list[str], list[str]]:
    """The three legs in, the verdict and its reasons out — pure, so the rules are testable without a router.

    Returns `(verdict, reasons, notes)`: reasons are why a run did not earn the lever, notes are the things
    worth reading beside a run that did (a stream that answered without usage, an engine version that
    changed mid-run).
    """
    reasons: list[str] = []
    notes: list[str] = []

    if len(a.answered) < reps:
        reasons.append(f"leg A (lever off) answered {len(a.answered)}/{reps}: {dict(a.codes)}")
    if len(a.text_hashes) > 1:
        reasons.append(f"leg A's own answers differ ({len(a.text_hashes)} distinct texts): the engine is "
                       "not deterministic at the temperature sent, so nothing can be compared")
    if reasons:
        return VERDICT_INCONCLUSIVE, reasons, notes

    refused = [s for s in b.failures if s.error_code == REASSEMBLY_REFUSAL]
    if refused:
        reasons.append(f"{len(refused)}/{reps} of leg B's streams were refused as {REASSEMBLY_REFUSAL}: "
                       "this engine's stream shape does not put back into one body")
    if len(b.answered) < reps:
        other = {k: v for k, v in b.codes.items() if k != REASSEMBLY_REFUSAL}
        if other:
            reasons.append(f"leg B answered {len(b.answered)}/{reps} with other failures: {other}")
    if refused or len(b.answered) < reps:
        return VERDICT_KEEP_OFF if refused else VERDICT_INCONCLUSIVE, reasons, notes

    if len(b.text_hashes) > 1:
        reasons.append(f"leg B's own answers differ ({len(b.text_hashes)} distinct texts) while leg A is "
                       "stable: streamed and buffered shapes are not producing one answer")
        return VERDICT_INCONCLUSIVE, reasons, notes
    if b.text_hashes != a.text_hashes:
        reasons.append("the reassembled body is not the buffered answer: leg A "
                       f"{sorted(a.text_hashes)} vs leg B {sorted(b.text_hashes)}")
        return VERDICT_KEEP_OFF, reasons, notes

    a_usage, b_usage = a.usages, b.usages
    if len(a_usage) > 1 or len(b_usage) > 1:
        reasons.append(f"the token counts move between requests (leg A {sorted(a_usage)}, "
                       f"leg B {sorted(b_usage)})")
        return VERDICT_INCONCLUSIVE, reasons, notes
    if a_usage == {(None, None)}:
        reasons.append("this engine reports no usage in either shape, so a reassembled answer would price "
                       f"{reps} requests at nothing — 23210's gate is the counts, not only the text")
        return VERDICT_KEEP_OFF, reasons, notes
    if b_usage != a_usage:
        if b_usage == {(None, None)}:
            # The two causes read the same from outside and are fixed in different places, so the reason
            # names both: an engine that puts no counts on its stream, and a router that never asked because
            # #159's ask is limited to the families that were probed to accept it.
            reasons.append("the token counts do not survive reassembly: the buffered answer reported "
                           f"{sorted(a_usage)} and the reassembled body reported none. Either this engine "
                           "puts no usage on its stream, or the router is not asking for it on this "
                           "family's behalf — #159's ask goes only to the families it probed and that "
                           "accepted it, and widening it is a separate decision from turning the lever on")
        else:
            reasons.append(f"the token counts do not survive reassembly: leg A {sorted(a_usage)}, "
                           f"leg B {sorted(b_usage)}")
        return VERDICT_KEEP_OFF, reasons, notes

    if c.answered and c.text_hashes != b.text_hashes:
        reasons.append("the caller's own SSE answer disagrees with the reassembled body: "
                       f"leg B {sorted(b.text_hashes)} vs leg C {sorted(c.text_hashes)} — reassembly lost "
                       "or added content")
        return VERDICT_KEEP_OFF, reasons, notes
    if len(c.answered) < reps:
        notes.append(f"leg C (caller streams) answered {len(c.answered)}/{reps}: {dict(c.codes)}")

    if log_counts is None:
        reasons.append("engagement not confirmed: pass --log-file with the router's own log. A body that "
                       "matches could also come from an engine that ignored the stream ask, and a family "
                       "default earned that way would be a false claim about the family")
        return VERDICT_INCONCLUSIVE, reasons, notes
    if log_counts.get(FAILED_EVENT, 0):
        reasons.append(f"the router logged {log_counts[FAILED_EVENT]} {FAILED_EVENT} lines during this run")
        return VERDICT_KEEP_OFF, reasons, notes
    if not log_counts.get(REASSEMBLED_EVENT, 0):
        reasons.append(f"no {REASSEMBLED_EVENT} line in the log: either the router ran above DEBUG, or the "
                       "engine answered a body and the lever did nothing on this machine")
        return VERDICT_INCONCLUSIVE, reasons, notes
    if log_counts[REASSEMBLED_EVENT] < len(b.answered):
        reasons.append(f"the log shows {log_counts[REASSEMBLED_EVENT]} reassembled answers for "
                       f"{len(b.answered)} leg B answers: some requests never went upstream as a stream")
        return VERDICT_INCONCLUSIVE, reasons, notes
    if log_counts.get(NO_USAGE_EVENT, 0):
        reasons.append(f"the router logged {log_counts[NO_USAGE_EVENT]} answers that came back without "
                       "usage while the bodies reported token counts — the two cannot both be true")
        return VERDICT_INCONCLUSIVE, reasons, notes

    verdict = VERDICT_EARNS if family else VERDICT_INCONCLUSIVE
    if not family:
        reasons.append("the server has no fingerprinted engine family, so there is no family to record this "
                       "evidence against — refresh the server's discovery first")
    return verdict, reasons, notes


def evidence_sentence(*, family: str, server: str, engine_version: str | None, router_build: str,
                      reps: int, usage: tuple[int | None, int | None], model: str) -> str:
    """The line a family's `stream_to_upstream_evidence` ClassVar holds, in #329's shape.

    Machine, version, date, and the measured number — a sentence that cannot be reused for a second machine
    is the point of naming them.
    """
    prompt_tokens, completion_tokens = usage
    return (
        f"{family} on {server} (engine {engine_version or 'version unknown'}, router {router_build}, "
        f"{datetime.now(UTC).date().isoformat()}): {reps}/{reps} non-streamed answers on {model} served "
        f"from the engine's stream with identical text and identical usage "
        f"(prompt_tokens={prompt_tokens}, completion_tokens={completion_tokens}), no "
        f"{REASSEMBLY_REFUSAL}"
    )


class RouterAdmin:
    """The three admin calls this probe needs: who am I, which server, and the lever's position."""

    def __init__(self, base_url: str, token: str, *, verify: bool, timeout: float = 30.0) -> None:
        self._http = httpx.AsyncClient(base_url=base_url, verify=verify, timeout=timeout,
                                       headers={"Authorization": f"Bearer {token}"})

    async def aclose(self) -> None:
        await self._http.aclose()

    async def build(self) -> dict[str, Any]:
        """Which build is answering (#464). Best effort: a router below that build says nothing."""
        r = await self._http.get("/admin/api/v1/build")
        return r.json() if r.status_code == 200 else {}

    async def servers(self) -> list[dict[str, Any]]:
        r = await self._http.get("/admin/api/v1/servers")
        if r.status_code != 200:
            raise SystemExit(f"GET /admin/api/v1/servers -> {r.status_code}: {_detail(r)} "
                             "(is --admin-token an admin token?)")
        return [s for s in r.json() if isinstance(s, dict)]

    async def set_flag(self, server_id: int, value: bool | str) -> tuple[bool, str]:
        """Put the lever in a position. Returns `(applied, refusal)` — a refusal is never worked around."""
        r = await self._http.patch(f"/admin/api/v1/servers/{server_id}",
                                   json={"stream_to_upstream": value})
        if r.status_code == 200:
            return True, ""
        return False, _detail(r) or f"HTTP {r.status_code}"


def _detail(r: httpx.Response) -> str:
    try:
        payload = r.json()
    except (json.JSONDecodeError, ValueError):
        return ""
    detail = payload.get("detail") if isinstance(payload, dict) else None
    return str(detail or "")


def _error_code(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    err = payload.get("error")
    if not isinstance(err, dict):
        return None
    return str(err.get("code") or err.get("type") or "") or None


def _joined_text(payload: Any) -> str:
    """The answer's text, chat shape then completions shape, concatenated over every choice."""
    if not isinstance(payload, dict):
        return ""
    out: list[str] = []
    for choice in payload.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            out.append(message["content"])
        elif isinstance(choice.get("text"), str):
            out.append(choice["text"])
    return "".join(out)


def _usage_of(payload: Any) -> tuple[int | None, int | None]:
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        return (None, None)
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    return (prompt if isinstance(prompt, int) else None,
            completion if isinstance(completion, int) else None)


def _sse_text(raw: str) -> tuple[str, tuple[int | None, int | None]]:
    """Fold an SSE body into its text and the usage its last frame carried, if any."""
    parts: list[str] = []
    usage: tuple[int | None, int | None] = (None, None)
    for line in raw.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except (json.JSONDecodeError, ValueError):
            continue
        for choice in obj.get("choices") or [] if isinstance(obj, dict) else []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                parts.append(delta["content"])
            elif isinstance(choice.get("text"), str):
                parts.append(choice["text"])
        seen = _usage_of(obj)
        if seen != (None, None):
            usage = seen
    return "".join(parts), usage


def _retry_after(r: httpx.Response) -> float | None:
    raw = r.headers.get("retry-after")
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


class ProxyClient:
    """The inference door, with raw bodies: the verdict compares answer *text*, not a char count."""

    def __init__(self, base_url: str, api_key: str, *, verify: bool, timeout: float) -> None:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._http = httpx.AsyncClient(base_url=base_url, verify=verify, timeout=timeout, headers=headers)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def models(self) -> list[str]:
        r = await self._http.get("/v1/models")
        if r.status_code != 200:
            raise SystemExit(f"GET /v1/models -> {r.status_code}: {_detail(r) or r.text[:120]} "
                             "(is the client key valid?)")
        data = (r.json() or {}).get("data") or []
        return [str(m["id"]) for m in data if isinstance(m, dict) and m.get("id")]

    async def ask(self, model: str, prompt: str, *, max_tokens: int, temperature: float,
                  stream: bool, retry_after_max: float) -> Sample:
        """One request, with #182's courtesy: a refusal carrying a Retry-After is deferred once, not booked."""
        body: dict[str, Any] = {"model": model, "messages": [{"role": "user", "content": prompt}],
                                "max_tokens": max_tokens, "temperature": temperature}
        if stream:
            body["stream"] = True
        sample = await self._one(body, stream=stream)
        hint = sample.retry_after_s
        if hint is not None and hint <= retry_after_max:
            await asyncio.sleep(hint)
            again = await self._one(body, stream=stream)
            again.retried = True
            return again
        return sample

    async def _one(self, body: dict[str, Any], *, stream: bool) -> Sample:
        start = time.perf_counter()
        try:
            if stream:
                async with self._http.stream("POST", "/v1/chat/completions", json=body) as r:
                    raw = (await r.aread()).decode("utf-8", "replace")
                    latency = int((time.perf_counter() - start) * 1000)
                    if r.status_code != 200:
                        return Sample(False, r.status_code, latency, error_code=_error_code(
                            _safe_json(raw)), detail=raw[:200], retry_after_s=_retry_after(r))
                    text, usage = _sse_text(raw)
                    return Sample(True, r.status_code, latency, text=text,
                                  prompt_tokens=usage[0], completion_tokens=usage[1])
            r = await self._http.post("/v1/chat/completions", json=body)
        except httpx.HTTPError as exc:
            return Sample(False, 0, int((time.perf_counter() - start) * 1000),
                          error_code=f"transport_error:{exc.__class__.__name__}")
        latency = int((time.perf_counter() - start) * 1000)
        payload = _safe_json(r.text)
        if r.status_code != 200:
            return Sample(False, r.status_code, latency, error_code=_error_code(payload),
                          detail=r.text[:200], retry_after_s=_retry_after(r))
        text, usage = _joined_text(payload), _usage_of(payload)
        return Sample(True, r.status_code, latency, text=text,
                      prompt_tokens=usage[0], completion_tokens=usage[1])


def _safe_json(raw: str) -> Any:
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None


def _percentile(values: list[int], pct: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(pct / 100 * (len(ordered) - 1)))]


def _pick_model(models: list[str], server_name: str, wanted: str | None) -> str | None:
    """The model to probe: an explicit id, else the server's own advertised ids.

    The advertised namespaced id is `ServerName/model` (the stored server name is the prefix of every
    public id on that machine), so filtering on the prefix is what keeps the run on the server the probe
    switched the lever on rather than anywhere else hosting the same model.
    """
    if wanted:
        return wanted
    prefix = f"{server_name}/"
    owned = [m for m in models if m.startswith(prefix)]
    return owned[0] if owned else None


def _select_server(servers: list[dict[str, Any]], wanted: str) -> dict[str, Any] | None:
    """By numeric id, then by name — exact spelling first, then the case-folded match #677 allows."""
    if wanted.isdigit():
        for row in servers:
            if row.get("id") == int(wanted):
                return row
        return None
    needle = wanted.lower()
    for row in servers:
        if str(row.get("name") or "") == wanted:
            return row
    for row in servers:
        if str(row.get("name") or "").lower() == needle:
            return row
    return None


async def cmd_streamprobe(base_url: str, *, api_key: str, admin_token: str, server: str,
                          model: str | None = None, prompt: str = DEFAULT_PROMPT,
                          max_tokens: int = 128, temperature: float = 0.0, reps: int = 3,
                          verify: bool = True, request_timeout: float = 600.0, log_file: str | None = None,
                          retry_after_max: float = 30.0, json_file: Any = None) -> int:
    """Run the three legs, restore the lever, print the verdict. Returns the verdict's exit code."""
    admin = RouterAdmin(base_url, admin_token, verify=verify)
    client = ProxyClient(base_url, api_key, verify=verify, timeout=request_timeout)
    log_path = Path(log_file) if log_file else None
    log_offset = 0
    if log_path is not None:
        if not log_path.exists():
            print(f"log file not found: {log_path} — engagement cannot be confirmed")
            log_path = None
        else:
            # Everything written before this run started belongs to another run.
            log_offset = log_path.stat().st_size

    try:
        build = await admin.build()
        servers = await admin.servers()
        row = _select_server(servers, server)
        if row is None:
            print(f"no server matching {server!r} — GET /admin/api/v1/servers returned "
                  f"{len(servers)} rows")
            return EXIT_CODES[VERDICT_INCONCLUSIVE]
        server_id = int(row["id"])
        name = str(row.get("name") or "")
        family = row.get("engine_type")
        if not row.get("enabled", True):
            print(f"server {name} is out of rotation, so nothing can be measured on it")
            return EXIT_CODES[VERDICT_INCONCLUSIVE]

        models = await client.models()
        target = _pick_model(models, name, model)
        if target is None:
            print(f"no model to probe on server {name}: its advertised ids are "
                  f"{[m for m in models if m.startswith(f'{name}/')][:5] or 'none'}")
            return EXIT_CODES(VERDICT_INCONCLUSIVE) if False else EXIT_CODES[VERDICT_INCONCLUSIVE]

        stored = row.get("stream_to_upstream")
        print(f"streamprobe (#434) — {base_url}")
        print(f"server   {name} (id {server_id}) · family={family or 'unknown'} · "
              f"engine={row.get('engine_version') or 'unknown'} · "
              f"lever stored={stored if stored is not None else 'default'} · "
              f"effective={'on' if row.get('stream_to_upstream_effective') else 'off'}")
        print(f"         reason: {row.get('stream_to_upstream_reason') or 'none reported'}")
        print(f"router   {build.get('commit_display') or build.get('commit') or 'build unknown'}")
        print(f"model    {target} · prompt {len(prompt)} chars · max_tokens={max_tokens} · "
              f"temperature={temperature} · reps={reps}")
        print(f"log      {log_path or 'not read: engagement will be unconfirmed'}")

        leg_a, leg_b, leg_c = Leg("A lever off"), Leg("B lever on"), Leg("C caller streams")
        restore_label = "unchanged"
        try:
            for position, leg, stream in ((False, leg_a, False), (True, leg_b, False),
                                          (True, leg_c, True)):
                if row.get("stream_to_upstream") != position:
                    applied, refusal = await admin.set_flag(server_id, position)
                    if not applied:
                        print(f"\ncannot set stream_to_upstream={position} on {name}: {refusal}")
                        print("the lever can only be turned on by the server's owner (#434, inherited "
                              "from #439) — run this with the owner's token")
                        return EXIT_CODES[VERDICT_INCONCLUSIVE]
                    row["stream_to_upstream"] = position
                    restore_label = ("restored to the engine family's default" if stored is None
                                     else f"restored to {stored}")
                for _ in range(reps):
                    leg.samples.append(await client.ask(target, prompt, max_tokens=max_tokens,
                                                       temperature=temperature, stream=stream,
                                                       retry_after_max=retry_after_max))
        finally:
            if row.get("stream_to_upstream") != stored:
                back: bool | str = "default" if stored is None else bool(stored)
                applied, refusal = await admin.set_flag(server_id, back)
                print(f"\nlever restore on {name}: {'done' if applied else f'FAILED — {refusal}'} "
                      f"({restore_label})")
    finally:
        await admin.aclose()
        await client.aclose()

    counts = read_log_events(log_path, start_offset=log_offset) if log_path else None
    verdict, reasons, notes = build_verdict(leg_a, leg_b, leg_c, reps=reps, family=family,
                                            log_counts=counts)
    print()
    for leg in (leg_a, leg_b, leg_c):
        texts = sorted(leg.text_hashes)
        usages = sorted(leg.usages)
        print(f"{leg.name:16} {len(leg.answered)}/{len(leg.samples)} answered · "
              f"text {'+'.join(texts) if len(texts) == 1 else f'{len(texts)} distinct'} · "
              f"usage {usages} · p50 {leg.p50_ms} ms · p95 {_percentile([s.latency_ms for s in leg.answered], 95)} ms"
              + (f" · failures {dict(leg.codes)}" if leg.failures else ""))
    if counts is not None:
        print(f"router log       {REASSEMBLED_EVENT}={counts[REASSEMBLED_EVENT]} · "
              f"{NO_USAGE_EVENT}={counts[NO_USAGE_EVENT]} · {FAILED_EVENT}={counts[FAILED_EVENT]}")
    for note in notes:
        print(f"note             {note}")

    print(f"\nverdict          {verdict}")
    for reason in reasons:
        print(f"                 · {reason}")
    if verdict == VERDICT_EARNS and family:
        usage = next(iter(leg_b.usages))
        line = evidence_sentence(family=str(family), server=name,
                                 engine_version=row.get("engine_version"),
                                 router_build=str(build.get("commit_display")
                                                  or build.get("commit") or "unknown"),
                                 reps=reps, usage=usage, model=target)
        print(f"\npaste this into `EngineAdapter.stream_to_upstream_evidence` for {family}, and set its "
              f"`stream_to_upstream_default = True` in packages/router/src/buncha_ai/proxy/engines/base.py:")
        print(f'    stream_to_upstream_evidence = "{line}"')

    if json_file is not None:
        record = {
            "verdict": verdict, "reasons": reasons, "notes": notes,
            "server": {"id": server_id, "name": name, "family": family,
                       "engine_version": row.get("engine_version"),
                       "lever_stored": stored},
            "router_build": build.get("commit_display") or build.get("commit"),
            "model": target, "reps": reps, "max_tokens": max_tokens, "temperature": temperature,
            "legs": {leg.name: {"answered": len(leg.answered), "sent": len(leg.samples),
                                "texts": sorted(leg.text_hashes), "usages": sorted(leg.usages),
                                "p50_ms": leg.p50_ms, "codes": dict(leg.codes)}
                     for leg in (leg_a, leg_b, leg_c)},
            "log_events": counts,
        }
        json_file.write(json.dumps(record) + "\n")
        json_file.flush()
    return EXIT_CODES[verdict]
