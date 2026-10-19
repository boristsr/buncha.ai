"""Realtime (websocket) load-test mode (#101): sessions through the router's /v1/realtime.

The router landed its realtime turn protocol (#100); this mode drives it like the other load
generators drive HTTP: sessions open, run streamed turns, hold under sustained load, reconnect,
and the report places **realtime sessions side by side with the plain-HTTP and SSE request
styles** on the same fixed question.

Design rule carried over from #96: **each request tests exactly one feature** — a realtime turn
carries only the fixed prompt (no tools, no images, no reasoning knobs), so a failure points at
the realtime path alone. Realtime is its own subcommand, exactly as reasoning comparison (#97)
is its own mode.

Failure attribution mirrors the feature matrix, using the router's own error-event codes
(docs/api.md §7/§8):

- **skips** — request-shape / capability signals: 4xx handshake denials (404 unknown/blocked
  model, 400 shape), engine 4xx relays (``upstream_rejection``), engines without a chat route
  (``endpoint_not_supported``);
- **admission** — intended router load signals, counted separately like queue mode's 503/504:
  ``queue_full`` / ``queue_timeout`` / ``model_unavailable`` (cold) / ``server_offline`` /
  ``rate_limit_exceeded``;
- **faults** — what the mode is meant to catch: ``upstream_error``, ``stream_error``, transport
  socket drops, hung turns, failed reconnects.

A 401 (key rejected, or revoked mid-run) aborts the run.

Event names are scripted from the router's protocol (docs/api.md §8): session.created,
response.created, response.output_text.delta, response.output_text.done, response.completed,
response.failed, error.
"""
from __future__ import annotations

import asyncio
import json
import ssl
import time
from collections import Counter
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException
from websockets.typing import Subprotocol

from .client import ModelSpec, Outcome, RouterClient, percentile
from .commands import Stats, _col, _header, _select

STYLES = ("http", "stream", "realtime")
STYLE_NOTES = {
    "http": "plain POST /v1/chat/completions — the baseline request style.",
    "stream": "SSE streaming /v1/chat/completions — the HTTP streaming request style.",
    "realtime": "WebSocket /v1/realtime turn — the realtime session request style (#100).",
}

# The router's error vocabulary (proxy/errors.py codes — §7 envelope + §8 error events), mapped to
# the HTTP-shaped status the histogram wants, and bucketed the way the feature matrix buckets 4xx
# skips vs queue-mode 503/504 signals vs 5xx faults.
_CODE_STATUS = {
    "missing_key": 401, "invalid_api_key": 401, "ip_not_allowed": 403,
    "model_not_found": 404, "endpoint_not_supported": 404,
    "request_too_large": 400, "unknown_event_type": 400, "upstream_rejection": 400,
    "rate_limit_exceeded": 429, "queue_full": 503, "model_unavailable": 503,
    "server_offline": 503, "queue_timeout": 504, "upstream_error": 502, "stream_error": 502,
}
_SKIP_CODES = {  # request-shape / capability gaps: probe signal, not a fault
    "model_not_found", "endpoint_not_supported", "upstream_rejection",
    "request_too_large", "unknown_event_type", "invalid_request_error", "ip_not_allowed",
}
_LOAD_CODES = {  # router admission/rate decisions — the concurrent section's intended signal
    "queue_full", "queue_timeout", "model_unavailable", "server_offline", "rate_limit_exceeded",
}


def ws_uri(base_url: str, model: str) -> str:
    """The realtime websocket URI for ``base_url`` (http/https → ws/wss) with the model quoted."""
    parts = urlsplit(base_url.rstrip("/"))
    scheme = "wss" if parts.scheme == "https" else "ws"
    netloc = parts.netloc or "127.0.0.1:8000"
    return f"{scheme}://{netloc}/v1/realtime?model={quote(model, safe='')}"


def _ssl_context(verify: bool) -> ssl.SSLContext | None:
    if verify:
        return None  # websockets builds a proper validating context for wss:// on its own
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


@dataclass
class RtTurn:
    """One exercised request — a realtime turn or a compared HTTP call — with the observables
    the report needs: attribution bucket, timings, realtime delta/usage counts."""

    model_id: str
    style: str
    ok: bool
    status_code: int  # real HTTP code, or 0 (transport) / 599 (failed turn: no HTTP layer)
    error: str | None = None
    kind: str = ""  # set by _attribute: ok / skip / load / fault / auth
    connect_ms: int | None = None  # websocket handshake (realtime styles only)
    ttfb_ms: int | None = None
    turn_ms: int = 0
    deltas: int = 0
    chars: int = 0
    usage: tuple[int | None, int | None] = (None, None)
    event_codes: tuple[str, ...] = ()  # error-event codes seen during this turn

    def as_outcome(self) -> Outcome:
        endpoint = "/v1/realtime" if self.style == "realtime" else "/v1/chat/completions"
        return Outcome(
            self.model_id, endpoint, self.ok, self.status_code, self.turn_ms,
            ttfb_ms=self.ttfb_ms, error=self.error, feature=self.style,
            prompt_tokens=self.usage[0], completion_tokens=self.usage[1],
        )


def _http_denial(model_id: str, exc: InvalidStatus) -> RtTurn:
    """Handshake denials (#100): the upgrade never completes; the body is the §7 envelope."""
    status = exc.response.status_code
    try:
        code = str(json.loads(exc.response.body).get("error", {}).get("code") or f"http_{status}")
    except (ValueError, AttributeError):
        code = f"http_{status}"
    return RtTurn(model_id, "realtime", False, status, error=code)


async def _collect_turn(ws, model_id: str, wait_s: float, start: float) -> RtTurn:
    """Collect one turn on an open session until its terminal event. Never raises on protocol
    failure — every odd shape lands as a failed RtTurn the caller can attribute."""
    turn = RtTurn(model_id, "realtime", False, 0)
    deltas = chars = 0
    ttfb_ms: int | None = None
    usage: tuple[int | None, int | None] = (None, None)
    event_codes: list[str] = []
    try:
        async with asyncio.timeout(wait_s):
            while True:
                ev = json.loads(await ws.recv())
                etype = ev.get("type")
                if etype == "response.output_text.delta":
                    if ttfb_ms is None:
                        ttfb_ms = int((time.perf_counter() - start) * 1000)
                    deltas += 1
                    piece = ev.get("delta")
                    chars += len(piece) if isinstance(piece, str) else 0
                elif etype == "error":
                    err = ev.get("error") or {}
                    code = str(err.get("code") or err.get("type") or "router_error")
                    event_codes.append(code)
                    turn.error = code
                elif etype == "response.completed":
                    resp = ev.get("response") or {}
                    u = resp.get("usage")
                    if isinstance(u, dict):
                        usage = (u.get("input_tokens"), u.get("output_tokens"))
                    turn.ok = True
                    turn.status_code = 200
                    turn.error = None
                    break
                elif etype == "response.failed":
                    turn.error = turn.error or "response_failed"
                    break
    except TimeoutError:
        turn.error = turn.error or "client_timeout"
    except json.JSONDecodeError:
        turn.error = turn.error or "bad_event_json"
    except ConnectionClosed as exc:
        turn.error = turn.error or f"socket_closed:{exc.__class__.__name__}"
    turn.deltas, turn.chars, turn.ttfb_ms, turn.usage = deltas, chars, ttfb_ms, usage
    turn.turn_ms = int((time.perf_counter() - start) * 1000)
    turn.event_codes = tuple(event_codes)
    if not turn.ok:
        # A turn that ended on an error event takes that event's router status; a bare socket
        # drop or a hang is a transport fault (0) / protocol fault (599).
        turn.status_code = _CODE_STATUS.get(turn.error or "", 599 if turn.error else 0)
    return turn


class _RealtimeConnection:
    """Connect/auth settings shared by every session of a run. No pool: a websocket IS the
    session — holding one open is what the sustained section measures."""

    def __init__(self, base_url: str, api_key: str, *, timeout: float, verify: bool,
                 max_tokens: int = 128) -> None:
        self.base_url = base_url
        self.api_key = api_key
        self.timeout = timeout
        self.max_tokens = max_tokens  # same cap on every turn style — only the style varies
        self.ssl_ctx = _ssl_context(verify)

    async def open(self, model: str) -> tuple[object, RtTurn]:
        """Open one realtime session: connect + first session.created. Raises (InvalidStatus for
        a clean HTTP denial, WebSocketException/OSError/TimeoutError for transport trouble)."""
        start = time.perf_counter()
        ws = await connect(
            ws_uri(self.base_url, model),
            additional_headers={"Authorization": f"Bearer {self.api_key}"} if self.api_key else {},
            subprotocols=[Subprotocol("realtime.v1.lr")],  # the router echoes it back (#100)
            ssl=self.ssl_ctx, close_timeout=3, max_size=2 ** 23,
        )
        created = json.loads(await ws.recv())
        if created.get("type") != "session.created":
            await ws.close()
            raise WebSocketException(f"expected session.created, got {created.get('type')!r}")
        opened = RtTurn(model, "realtime", True, 200)
        opened.connect_ms = int((time.perf_counter() - start) * 1000)
        return ws, opened

    async def _open_guarded(self, model: str) -> tuple[object, RtTurn] | RtTurn:
        """open() with every failure mode flattened into a denial/transport RtTurn."""
        try:
            async with asyncio.timeout(self.timeout):
                return await self.open(model)
        except InvalidStatus as exc:
            return _http_denial(model, exc)
        except (WebSocketException, OSError, TimeoutError, json.JSONDecodeError) as exc:
            return RtTurn(model, "realtime", False, 0,
                          error=f"transport_error:{exc.__class__.__name__}")

    async def one_turn(self, model: str, prompt: str) -> RtTurn:
        """Open → one turn → close: a whole realtime session."""
        result = await self._open_guarded(model)
        if isinstance(result, RtTurn):
            return result
        ws, opened = result
        try:
            await ws.send(json.dumps({"type": "response.create", "input": prompt,
                                      "max_tokens": self.max_tokens}))
            turn = await _collect_turn(ws, model, self.timeout, time.perf_counter())
        except ConnectionClosed as exc:  # session died between open and the turn
            turn = RtTurn(model, "realtime", False, 0,
                          error=f"socket_closed:{exc.__class__.__name__}")
        finally:
            await ws.close()
        turn.model_id, turn.connect_ms = model, opened.connect_ms
        return turn

    async def run_turn(self, ws, model: str, prompt: str) -> RtTurn:
        """One turn on an already-open session (the sustained-load path)."""
        try:
            await ws.send(json.dumps({"type": "response.create", "input": prompt,
                                      "max_tokens": self.max_tokens}))
        except ConnectionClosed as exc:
            return RtTurn(model, "realtime", False, 0,
                          error=f"socket_closed:{exc.__class__.__name__}")
        return await _collect_turn(ws, model, self.timeout, time.perf_counter())


@dataclass
class RealtimeReport:
    """Counters for a whole realtime run: per-style stats, skip/admission/fault buckets,
    session stability, reconnect tally."""

    turns: list[RtTurn] = field(default_factory=list)
    stats: Stats = field(default_factory=Stats)
    by_style: dict[str, Stats] = field(default_factory=lambda: {s: Stats() for s in STYLES})
    connect_window: list[int] = field(default_factory=list)
    delta_total: int = 0
    skips: Counter[str] = field(default_factory=Counter)
    admission: Counter[str] = field(default_factory=Counter)
    fault_events: Counter[str] = field(default_factory=Counter)
    fault_turns: int = 0
    sessions_held: int = 0
    sessions_dropped: int = 0
    reconnects_ok: int = 0
    reconnects_failed: int = 0
    abort: bool = False

    @property
    def faults(self) -> int:
        """What a realtime run is meant to catch: upstream/stream faults, transport drops,
        hung turns — plus failed reconnects."""
        return self.fault_turns + self.reconnects_failed


def _attribute(report: RealtimeReport, turn: RtTurn) -> str:
    """Bucket one turn the way the feature matrix buckets outcomes, and record it."""
    report.turns.append(turn)
    report.stats.record(turn.as_outcome())
    report.by_style[turn.style].record(turn.as_outcome())
    if turn.connect_ms is not None:
        report.connect_window.append(turn.connect_ms)
    report.delta_total += turn.deltas

    code = turn.error or f"http_{turn.status_code}"
    if turn.status_code == 401 or "invalid_api_key" in turn.event_codes or "missing_key" in turn.event_codes:
        report.abort = True
        turn.kind = "auth"
        return "AUTH 401 — client key rejected/revoked, stopping"
    if turn.ok:
        turn.kind = "ok"
        return "ok"
    first = turn.event_codes[0] if turn.event_codes else code
    if first in _SKIP_CODES or (400 <= turn.status_code < 500 and turn.status_code != 429):
        report.skips[first] += 1
        turn.kind = "skip"
        return f"skipped: {code}"
    if first in _LOAD_CODES or turn.status_code in (429, 503, 504):
        report.admission[first] += 1
        turn.kind = "load"
        return f"router decision: {code}"
    report.fault_events[code] += 1
    report.fault_turns += 1
    turn.kind = "fault"
    return f"FAULT: {code}"


async def _section_style_compare(
    http_client: RouterClient, rt: _RealtimeConnection, report: RealtimeReport,
    models: list[ModelSpec], *, prompt: str, turns: int,
) -> None:
    """The SAME fixed question and cap on all three request styles, per model: only the style varies."""
    _header(
        f"Section 1/3: request-style comparison — {len(models)} model(s) × {len(STYLES)} styles × {turns} turn(s)",
        ["EXACTLY ONE FEATURE per request — realtime sessions tested through the realtime path only",
         "identical prompt and max_tokens cap across styles (#97 discipline): only the request style varies",
         *[STYLE_NOTES[s] for s in STYLES]],
        ["each cell is one complete request/turn; realtime cells open and close a whole session each"],
    )
    for spec in models:
        for _ in range(turns):
            for style in STYLES:
                if style == "realtime":
                    turn = await rt.one_turn(spec.id, prompt)
                else:
                    body = {"model": spec.id, "messages": [{"role": "user", "content": prompt}],
                            "max_tokens": rt.max_tokens}
                    outcome = await http_client.send_feature(
                        spec, feature=style, body=body, stream=(style == "stream"))
                    turn = RtTurn(spec.id, style, outcome.ok, outcome.status_code, error=outcome.error,
                                  ttfb_ms=outcome.ttfb_ms, turn_ms=outcome.latency_ms)
                note = _attribute(report, turn)
                conn = f" connect={turn.connect_ms:>5}ms" if turn.connect_ms is not None else " " * 15
                print(f"  {_col(spec.id, 42)} {_col(turn.style, 8)} {_col(str(turn.status_code), 5, right=True)} "
                      f"{turn.turn_ms:>6}ms{conn} deltas={turn.deltas:>3} chars={turn.chars:>4}  {note}")
                if report.abort:
                    return


async def _section_concurrent_sessions(
    rt: _RealtimeConnection, report: RealtimeReport, models: list[ModelSpec], *,
    prompt: str, concurrency: int,
) -> None:
    """N simultaneous realtime sessions at ONE model: concurrent-session handling only."""
    _header(
        f"Section 2/3: concurrent realtime sessions — {len(models)} model(s), {concurrency} at once each",
        ["EXACTLY ONE FEATURE — simultaneous realtime sessions through the router",
         "models are loaded one at a time so session counts are per-model, not smeared",
         "turns queue behind each other on busy engines exactly like HTTP streaming requests (#100):",
         "queue_full / queue_timeout here are the intended signal, counted as admission, not faults"],
        [f"{concurrency} full open→turn→close sessions launched per model simultaneously"],
    )
    for spec in models:
        turns = await asyncio.gather(*(rt.one_turn(spec.id, prompt) for _ in range(concurrency)))
        for turn in turns:
            _attribute(report, turn)
        kinds = Counter(t.kind for t in turns)
        lats = sorted(t.turn_ms for t in turns if t.ok)
        conns = sorted(t.connect_ms for t in turns if t.connect_ms is not None)
        med = lats[len(lats) // 2] if lats else 0
        print(f"  {_col(spec.id, 42)} sessions={concurrency:>3} ok={kinds['ok']:>3} "
              f"skip={kinds['skip']:>2} admission={kinds['load']:>2} fault={kinds['fault']:>2}  "
              f"turn_ms ok_min/med/max={min(lats) if lats else 0}/{med}/{max(lats) if lats else 0} "
              f"connect_ms med={conns[len(conns) // 2] if conns else 0}")
        if report.abort:
            return


async def _section_sustained_sessions(
    rt: _RealtimeConnection, report: RealtimeReport, models: list[ModelSpec], *,
    prompt: str, sessions: int, duration: float,
) -> None:
    """Hold sessions open under sustained load, then close and reconnect: stability measurement."""
    _header(
        f"Section 3/3: sustained sessions + reconnects — {sessions} session(s) for {duration:.0f}s",
        ["EXACTLY ONE FEATURE — session persistence under sustained realtime load",
         "each session runs turns back-to-back until the deadline, then closes and reopens once",
         "a session that dies before its deadline counts as dropped; reconnect faults are faults"],
        ["sessions round-robin the model surface; reconnects prove sessions are re-openable, not sticky"],
    )
    opened: list[tuple[object, ModelSpec]] = []
    for i in range(sessions):
        spec = models[i % len(models)]
        result = await rt._open_guarded(spec.id)
        if isinstance(result, RtTurn):
            note = _attribute(report, result)
            print(f"  open      {_col(spec.id, 42)} {note}")
            if report.abort:
                return
            continue
        ws, _ = result
        opened.append((ws, spec))
        report.sessions_held += 1

    deadline = time.perf_counter() + duration
    while opened and time.perf_counter() < deadline:
        for ws, spec in list(opened):
            turn = await rt.run_turn(ws, spec.id, prompt)
            note = _attribute(report, turn)
            if turn.ok:
                print(f"  held      {_col(spec.id, 42)} {_col('200', 5, right=True)} "
                      f"{turn.turn_ms:>6}ms{' ' * 15} deltas={turn.deltas:>3} chars={turn.chars:>4}  ok")
            else:
                print(f"  held      {_col(spec.id, 42)} {note}")
                if report.abort:
                    return
                await ws.close()
                opened.remove((ws, spec))
                report.sessions_dropped += 1

    for ws, _ in opened:  # healthy close at the deadline
        await ws.close()
    for _, spec in opened:  # one reconnect attempt per held session
        turn = await rt.one_turn(spec.id, prompt)
        note = _attribute(report, turn)
        if turn.ok:
            report.reconnects_ok += 1
        elif turn.kind == "fault":
            report.reconnects_failed += 1
        print(f"  reconnect {_col(spec.id, 42)} {_col(str(turn.status_code), 5, right=True)} "
              f"{turn.turn_ms:>6}ms  {note}")
        if report.abort:
            return


def _print_style_comparison(report: RealtimeReport) -> None:
    kinds: dict[str, Counter[str]] = {s: Counter() for s in STYLES}
    ttfb: dict[str, list[int]] = {s: [] for s in STYLES}
    for turn in report.turns:
        kinds[turn.style][turn.kind] += 1
        if turn.ttfb_ms is not None:
            ttfb[turn.style].append(turn.ttfb_ms)
    print("\n=== request-style comparison: realtime vs streaming vs plain HTTP ===")
    print(f"  {_col('style', 8)} requests    ok  skip  admitted  faults  p50_ms  p95_ms  p50_ttfb_ms")
    for style in STYLES:
        stats = report.by_style[style]
        window = list(stats.lat_window)
        k = kinds[style]
        print(f"  {_col(style, 8)} {stats.total:>8} {stats.ok:>5} {k['skip']:>5} {k['load']:>8} "
              f"{k['fault']:>7}  {percentile(window, 50):>6.0f} {percentile(window, 95):>6.0f} "
              f"{percentile(ttfb[style], 50):>11.0f}")
    print(f"  realtime connect_ms: p50={percentile(report.connect_window, 50):.0f} "
          f"p95={percentile(report.connect_window, 95):.0f}  delta_chunks={report.delta_total}")


async def cmd_realtime(
    http_client: RouterClient, rt: _RealtimeConnection, *, prompt: str, turns: int,
    concurrency: int, sessions: int, duration: float, model_filter: str | None,
) -> int:
    """Run the realtime load test: three sections, one semi-structured report, style comparison."""
    report = RealtimeReport()
    try:
        models = _select(await http_client.list_models(), model_filter)
    except Exception as exc:  # unreachable router / rejected key: clean error beats a traceback
        print(f"model enumeration failed (router unreachable or client key rejected?): {exc}")
        return 1
    models = [m for m in models if not m.embedding]
    if not models:
        print("no chat models advertised for this key/filter (realtime turns ride the chat route)")
        return 1
    print(f"mode=realtime  models={len(models)}  turns={turns}  concurrency={concurrency}  "
          f"sessions={sessions}  duration={duration:.0f}s  base_url={rt.base_url}")

    await _section_style_compare(http_client, rt, report, models, prompt=prompt, turns=turns)
    if report.abort:
        return _finish(report, "client key rejected or revoked (401)")
    await _section_concurrent_sessions(rt, report, models, prompt=prompt, concurrency=concurrency)
    if report.abort:
        return _finish(report, "client key rejected or revoked (401)")
    await _section_sustained_sessions(rt, report, models, prompt=prompt,
                                      sessions=sessions, duration=duration)

    _print_style_comparison(report)
    print("\n--- realtime run summary ---")
    for line in report.stats.summary_lines():
        print(line)
    extra = (f"sessions_held={report.sessions_held} dropped={report.sessions_dropped} "
             f"reconnects_ok={report.reconnects_ok} reconnects_failed={report.reconnects_failed}")
    if report.skips:
        extra += f"  skips={dict(report.skips)}"
    if report.admission:
        extra += f"  admission={dict(report.admission)}"
    if report.fault_events:
        extra += f"  turn_faults={dict(report.fault_events)}"
    print(extra)
    return _finish(report, None)


def _finish(report: RealtimeReport, aborted: str | None) -> int:
    if aborted:
        print(f"\n{aborted} — stopping the run")
        return 1
    faults = report.faults
    verdict = "PASS" if faults == 0 else f"FAILURES: {faults} (upstream/stream/transport/reconnect)"
    print(f"verdict: {verdict}  "
          f"(skips={sum(report.skips.values())} admission={sum(report.admission.values())})")
    return 2 if faults else 0
