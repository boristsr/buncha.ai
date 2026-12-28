"""buncha-top: a realtime terminal dashboard of a live buncha instance (#1159).

The web dashboard at ``/`` is the product's picture of "what is the fleet doing right now". This is
the same picture for a terminal — an SSH session, a tmux pane, a monitor you leave running — built
from the REST surface the page's own polling script uses, so the two cannot disagree about what the
numbers mean:

* ``GET /admin/api/v1/me`` — who this credential is, and whether it is an administrator. The header
  says so, and the tile wording follows it the way ``dashboard.html`` does: a non-admin's ACTIVE and
  QUEUED tiles are labelled "on your servers", because that is what they count (#206's scope).
* ``GET /admin/api/v1/analytics/dashboard`` — the one poll the web page makes every few seconds:
  live per-server state, the in-flight/queued/realtime/yours totals (#763), the per-model queue
  backlog (#314), the live realtime sockets per key (#270), and the per-minute graph series.
* ``GET /admin/api/v1/analytics/summary`` — the window tiles (requests, errors, refusals, latency,
  tokens, cost) over ``--window``.
* ``GET /admin/api/v1/analytics/requests`` — the newest-first attempt table, ``--recent`` rows.

Scoping is the server's, not this tool's: every endpoint above already answers with #206's rules
applied — an admin sees the fleet, an ordinary account sees its own traffic plus the machines it
owns, and a server merely shared with the viewer reports no load figures at all. buncha-top renders
what the credential is allowed to know and shows ``—`` where a figure was withheld; it never
reconstructs a number the router chose not to tell this viewer.

What "running requests" means here is the same thing it means on the web dashboard: the live
scheduler counts (active, queued, yours), the per-model backlog, the open realtime sockets, and the
recent *completed* attempts. The ledger has no per-request in-flight row for anyone to list — the
counts are the present tense of this API.

Rendering is pure (``render_lines`` returns plain strings), so the picture is testable without a
terminal; the curses driver is a thin loop over it. No dependency beyond ``httpx``, which the router
already carries. Standard-library ``curses`` drives the TUI on Linux and macOS; where it is missing
(or stdout is not a terminal), the tool prints one snapshot and exits, which is also what ``--once``
and ``--json`` ask for explicitly.

    buncha-ai top --base https://router.example --token-file tok
    BUNCHA_TOP_BASE=https://router.example BUNCHA_TOP_TOKEN=tok buncha-ai top
    buncha-ai top --base … --token-file tok --once --json   # for scripts and `watch`

Keys in the TUI: ``q`` quit, ``r`` refresh now, ``p`` pause/resume, ``+``/``-`` speed up/slow down.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

import httpx

__all__ = ["Snapshot", "TopClient", "TopError", "fetch_snapshot", "main", "render_lines"]

# The window grammar the analytics routes accept (#463): a named window or a raw hour count. The
# tool passes whatever it is given and lets a 422 name the offender, the way the API does.
DEFAULT_WINDOW = "24h"
DEFAULT_MINUTES = 60
DEFAULT_RECENT = 15
DEFAULT_INTERVAL = 2.0
MIN_INTERVAL = 0.5
MAX_INTERVAL = 60.0

_SPARK = "▁▂▃▄▅▆▇█"
_WITHHELD = "—"


class TopError(Exception):
    """A read failed, with a sentence an operator can act on. Never carries the token."""


# --------------------------------------------------------------------------- the client
class TopClient:
    """Bearer-authenticated reader of the admin REST API, one question per GET.

    A fresh ``httpx.Client`` per call keeps the tool honest about what it is — a sequence of
    independent reads a refresh can retry — and the connection pool the router's keep-alive gives
    back is cheap enough that pooling across refreshes buys nothing at a 2 s cadence.
    """

    def __init__(self, base_url: str, token: str, *, timeout: float = 5.0,
                 transport: Any = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        # A transport seam for the tests' MockTransport; production leaves it None and httpx
        # builds its own.
        self._transport = transport

    def _get(self, path: str, **params: Any) -> Any:
        query = {k: v for k, v in params.items() if v is not None}
        try:
            with httpx.Client(
                base_url=self.base_url,
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=self.timeout,
                transport=self._transport,
            ) as client:
                response = client.get(path, params=query)
        except httpx.HTTPError as exc:
            raise TopError(f"cannot reach {self.base_url}: {exc.__class__.__name__}: {exc}") from exc
        if response.status_code in (401, 403):
            raise TopError(
                f"the router refused this credential ({response.status_code}): check the token "
                "(--token / --token-file / BUNCHA_TOP_TOKEN / BUNCHA_AI_ADMIN_TOKEN)"
            )
        if response.status_code >= 400:
            raise TopError(f"GET {path} answered {response.status_code}: {_error_detail(response)}")
        return response.json()

    def me(self) -> dict:
        return cast(dict, self._get("/admin/api/v1/me"))

    def dashboard(self, minutes: int = DEFAULT_MINUTES) -> dict:
        return cast(dict, self._get("/admin/api/v1/analytics/dashboard", minutes=minutes))

    def summary(self, window: str = DEFAULT_WINDOW) -> dict:
        return cast(dict, self._get("/admin/api/v1/analytics/summary", window=window))

    def recent(self, window: str = DEFAULT_WINDOW, limit: int = DEFAULT_RECENT) -> list:
        return cast(list, self._get("/admin/api/v1/analytics/requests", window=window, limit=limit))


def _error_detail(response: httpx.Response) -> str:
    """The router's ``{"detail": "…"}`` sentence when there is one, else a clipped body."""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, str):
            return detail
    return response.text[:200]


# --------------------------------------------------------------------------- one refresh
@dataclass
class Snapshot:
    """Everything one refresh collected. Parts are optional: a failed read leaves its part None
    and its sentence in ``errors``, and the picture renders what arrived."""

    base_url: str
    me: dict | None = None
    dashboard: dict | None = None
    summary: dict | None = None
    recent: list | None = None
    window: str = DEFAULT_WINDOW
    errors: list[str] = field(default_factory=list)
    fetched_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def is_admin(self) -> bool:
        return bool(self.me and self.me.get("is_admin"))

    def as_dict(self) -> dict:
        return {
            "base_url": self.base_url,
            "fetched_at": self.fetched_at.isoformat(),
            "me": self.me,
            "dashboard": self.dashboard,
            "summary": self.summary,
            "recent": self.recent,
            "errors": self.errors,
        }


def fetch_snapshot(
    client: TopClient, *, minutes: int = DEFAULT_MINUTES, window: str = DEFAULT_WINDOW,
    recent_limit: int = DEFAULT_RECENT,
) -> Snapshot:
    """One refresh: every read in parallel, failures collected rather than raised.

    The four GETs are independent, so they run concurrently — a slow endpoint delays the refresh by
    its own latency, not by the sum of four. ``me`` is read first-of-equals because the header and
    the tile wording depend on it, but a failure there is collected like any other: the TUI keeps
    showing the last picture plus the error sentence, and ``--once`` exits non-zero only when
    nothing at all arrived.
    """
    snap = Snapshot(base_url=client.base_url, window=window)
    jobs = {
        "me": client.me,
        "dashboard": lambda: client.dashboard(minutes),
        "summary": lambda: client.summary(window),
        "recent": lambda: client.recent(window, recent_limit),
    }
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = {name: pool.submit(fn) for name, fn in jobs.items()}
        for name, future in futures.items():
            try:
                setattr(snap, name, future.result())
            except TopError as exc:
                snap.errors.append(f"{name}: {exc}")
            except Exception as exc:  # a malformed payload is this read's failure, not the run's
                snap.errors.append(f"{name}: unexpected {exc.__class__.__name__}: {exc}")
    return snap


# --------------------------------------------------------------------------- formatting
def _compact(value: float) -> str:
    """1234 → 1.2k, 2100000 → 2.1M: the tile figures stay one word wide."""
    abs_value = abs(value)
    if abs_value >= 1_000_000_000:
        return f"{value / 1_000_000_000:.1f}B"
    if abs_value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if abs_value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return f"{value:.0f}" if float(value).is_integer() else f"{value:.1f}"


def _ms(value: Any) -> str:
    if value is None:
        return _WITHHELD
    ms = float(value)
    if ms >= 10_000:
        return f"{ms / 1000:.1f}s"
    return f"{ms:.0f}ms"


def _pct(value: Any) -> str:
    return _WITHHELD if value is None else f"{float(value) * 100:.1f}%"


def _int(value: Any) -> str:
    return _WITHHELD if value is None else _compact(float(value))


def _secs(value: Any) -> str:
    if value is None:
        return _WITHHELD
    seconds = float(value)
    if seconds >= 60:
        return f"{seconds / 60:.1f}m"
    return f"{seconds:.1f}s"


def _cost(value: Any) -> str:
    if value is None:
        return _WITHHELD
    amount = float(value)
    if amount == 0:
        return "$0"
    if amount < 0.01:
        return "<$0.01"
    return f"${amount:,.2f}"


def _spark(values: list[float], width: int) -> str:
    """A per-minute series as block glyphs, scaled to the series' own peak."""
    if not values:
        return _WITHHELD
    window = values[-width:] if len(values) > width else values
    peak = max(window)
    if peak <= 0:
        return _SPARK[0] * len(window)
    top = len(_SPARK) - 1
    return "".join(_SPARK[min(top, int(v / peak * top))] for v in window)


def _clock(ts: Any) -> str:
    """A ledger timestamp as HH:MM:SS UTC; anything unparseable prints clipped as it came."""
    if ts is None:
        return _WITHHELD
    if isinstance(ts, str):
        try:
            parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            return ts[:8]
    else:
        parsed = ts
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).strftime("%H:%M:%S")


def _clip(line: str, width: int) -> str:
    if width <= 0 or len(line) <= width:
        return line[:width] if width > 0 else ""
    return line[: width - 1] + "…"


def _table(headers: list[str], rows: list[list[str]]) -> list[str]:
    """A fixed-column table: each column as wide as its widest cell, capped so one long name
    cannot push the rest off the screen."""
    widths = []
    for i, header in enumerate(headers):
        widest = max([len(header), *(len(row[i]) for row in rows)])
        widths.append(min(widest, 28))
    out = ["  ".join(h.ljust(widths[i])[: widths[i]] for i, h in enumerate(headers)).rstrip()]
    for row in rows:
        cells = []
        for i, cell in enumerate(row):
            cell = cell[: widths[i]] if len(cell) > widths[i] else cell
            cells.append(cell.ljust(widths[i]))
        out.append("  ".join(cells).rstrip())
    return out


# --------------------------------------------------------------------------- the picture
def _header(snap: Snapshot, width: int) -> list[str]:
    who = "unknown"
    if snap.me:
        role = "admin" if snap.me.get("is_admin") else "user"
        who = f"{snap.me.get('username', '?')} ({role})"
    stamp = snap.fetched_at.astimezone(UTC).strftime("%H:%M:%S UTC")
    line0 = f"buncha-top · {snap.base_url} · signed in as {who} · updated {stamp}"
    lines = [_clip(line0, width)]
    if snap.errors:
        lines.append(_clip("! " + " · ".join(snap.errors), width))
    return lines


def _tiles(snap: Snapshot, width: int) -> list[str]:
    dash = snap.dashboard or {}
    totals = dash.get("totals") or {}
    scope = "" if snap.is_admin else " on your servers"
    cells = [
        f"ACTIVE {_int(totals.get('active'))}{scope}",
        f"QUEUED {_int(totals.get('queued'))}{scope}",
        f"REALTIME {_int(totals.get('realtime'))}",
        f"YOURS {_int(totals.get('yours'))}",
    ]
    lines = ["  ".join(cells)]
    stats = snap.summary or {}
    if stats:
        parts = [
            f"{_compact(float(stats.get('total', 0)))} requests",
            f"{_int(stats.get('errors'))} errors ({_pct(stats.get('error_rate'))})",
            f"{_int(stats.get('refusals'))} refusals",
            f"avg {_ms(stats.get('avg_latency_ms'))}",
            f"ttft {_ms(stats.get('avg_ttft_ms'))}",
            f"{_compact(float(stats.get('total_tokens', 0)))} tokens",
            _cost(stats.get("cost_total")),
        ]
        lines.append(_clip(f"{snap.window}: " + " · ".join(parts), width))
    return lines


def _series(snap: Snapshot, width: int) -> list[str]:
    dash = snap.dashboard or {}
    series = dash.get("series") or []
    if not series:
        return []
    graph_width = max(20, min(60, width - 20))
    counts = [float(b.get("count", 0)) for b in series]
    errors = [float(b.get("errors", 0)) for b in series]
    label = f"last {len(series)}m"
    return [
        _clip(f"{label}  {_spark(counts, graph_width)}  requests/min", width),
        _clip(f"{' ' * len(label)}  {_spark(errors, graph_width)}  errors/min", width),
    ]


def _servers(snap: Snapshot, width: int) -> list[str]:
    dash = snap.dashboard or {}
    servers = dash.get("servers") or []
    lines = ["SERVERS"]
    if not servers:
        lines.append(f"  {_WITHHELD} no servers visible to this credential")
        return lines
    headers = ["NAME", "STATUS", "OWNER", "ACTIVE", "QUEUED", "CAP", "SERVING", "TTFB", "LAT",
               "TPS", "ERR"]
    rows = []
    for server in servers:
        name = server.get("display_name") or server.get("name") or f"#{server.get('id')}"
        status = server.get("status_label") or server.get("status") or "?"
        if server.get("enabled") is False:
            status = f"{status} (disabled)"
        rows.append([
            str(name),
            str(status),
            str(server.get("owner") or _WITHHELD),
            _int(server.get("active")),
            _int(server.get("queued")),
            _int(server.get("max_concurrent")),
            str(server.get("serving_model") or ""),
            _ms(server.get("ewma_ttfb_ms")),
            _ms(server.get("ewma_latency_ms")),
            _WITHHELD if server.get("ewma_tps") is None else f"{server['ewma_tps']:.1f}",
            _pct(server.get("error_rate_1h")) if server.get("owned", True) else _WITHHELD,
        ])
    lines.extend("  " + line for line in _table(headers, rows))
    return lines


def _backlog(snap: Snapshot, width: int) -> list[str]:
    dash = snap.dashboard or {}
    backlog = (dash.get("backlog") or {}).get("models") or []
    lines = ["QUEUE BACKLOG"]
    if not backlog:
        lines.append(f"  {_WITHHELD} nothing is waiting")
        return lines
    headers = ["MODEL", "WAITING", "OLDEST", "ON"]
    rows = []
    for entry in backlog:
        on = ", ".join(str(s.get("name", "?")) for s in entry.get("servers") or [])
        rows.append([
            str(entry.get("model", "?")),
            _int(entry.get("waiting")),
            _secs(entry.get("oldest_wait_s")),
            on,
        ])
    lines.extend("  " + line for line in _table(headers, rows))
    return lines


def _realtime(snap: Snapshot, width: int) -> list[str]:
    dash = snap.dashboard or {}
    rows_data = dash.get("realtime") or []
    if not rows_data:
        return []
    lines = ["REALTIME SOCKETS"]
    headers = ["KEY", "OWNER", "SESSIONS"]
    rows = [
        [str(r.get("key_name") or f"#{r.get('key_id')}"), str(r.get("owner") or _WITHHELD),
         str(r.get("sessions", 0))]
        for r in rows_data
    ]
    lines.extend("  " + line for line in _table(headers, rows))
    return lines


def _recent(snap: Snapshot, width: int) -> list[str]:
    recent = snap.recent
    lines = [f"RECENT REQUESTS ({len(recent) if recent is not None else 0})"]
    if recent is None:
        lines.append(f"  {_WITHHELD} unavailable")
        return lines
    if not recent:
        lines.append(f"  {_WITHHELD} no requests in this window")
        return lines
    headers = ["TIME", "USER", "KEY", "MODEL", "SERVER", "STATUS", "LAT", "TOK p/c"]
    rows = []
    for row in recent:
        model = row.get("model_resolved") or row.get("model") or "?"
        server = row.get("server_display_name") or row.get("server_name")
        if server is None and row.get("relay_server_name"):
            server = f"relay · {row['relay_server_name']}"
        status = str(row.get("status", "?"))
        if row.get("error_class"):
            status = f"{status} {row['error_class']}"
        tokens = (
            f"{_int(row.get('prompt_tokens'))}/{_int(row.get('completion_tokens'))}"
            if row.get("prompt_tokens") is not None else _WITHHELD
        )
        rows.append([
            _clock(row.get("ts")),
            str(row.get("username") or ("anonymous" if row.get("anonymous") else _WITHHELD)),
            str(row.get("key_name") or _WITHHELD),
            str(model),
            str(server or _WITHHELD),
            status,
            _ms(row.get("latency_ms")),
            tokens,
        ])
    lines.extend("  " + line for line in _table(headers, rows))
    return lines


def render_lines(
    snap: Snapshot, *, width: int = 100, show_keys: bool = False,
) -> list[str]:
    """The whole picture as plain strings, one entry per terminal line, every line clipped to
    `width`. Pure: no curses, no sockets — this is what the tests read and what `--once` prints."""
    if snap.dashboard is None and snap.me is None and snap.errors:
        lines = [f"buncha-top · {snap.base_url}"]
        lines.extend(_clip(f"! {error}", width) for error in snap.errors)
        return lines
    lines = _header(snap, width)
    lines.append("─" * min(width, 72))
    lines.extend(_tiles(snap, width))
    lines.append("")
    lines.extend(_series(snap, width))
    lines.append("")
    lines.extend(_servers(snap, width))
    lines.append("")
    lines.extend(_backlog(snap, width))
    realtime = _realtime(snap, width)
    if realtime:
        lines.append("")
        lines.extend(realtime)
    lines.append("")
    lines.extend(_recent(snap, width))
    if show_keys:
        lines.append("")
        lines.append("q quit · r refresh · p pause · +/- interval")
    return [_clip(line, width) for line in lines]


# --------------------------------------------------------------------------- the TUI
def run_tui(
    client: TopClient, *, minutes: int, window: str, recent_limit: int, interval: float,
) -> int:
    """The curses loop: refresh on a deadline, redraw, read one key. Errors keep the last picture
    and add a banner line — a dashboard that disappears when the network blinks is not one."""
    try:
        import curses
    except ImportError:  # Windows and stripped builds: the snapshot form is the honest fallback
        print("buncha-ai top: curses is unavailable here; printing one snapshot instead "
              "(use --once in scripts).", file=sys.stderr)
        return _print_once(fetch_snapshot(client, minutes=minutes, window=window,
                                          recent_limit=recent_limit))
    state = {"interval": interval, "paused": False}

    def _loop(scr: Any) -> int:
        curses.curs_set(0)
        scr.nodelay(True)
        if curses.has_colors():
            curses.start_color()
            curses.use_default_colors()
            curses.init_pair(1, curses.COLOR_CYAN, -1)    # header
            curses.init_pair(2, curses.COLOR_RED, -1)    # error banner
            curses.init_pair(3, curses.COLOR_GREEN, -1)  # online
            curses.init_pair(4, curses.COLOR_YELLOW, -1) # unreachable/offline/disabled
        snap: Snapshot | None = None
        next_fetch = 0.0
        while True:
            now = time.monotonic()
            if not state["paused"] and now >= next_fetch:
                snap = fetch_snapshot(client, minutes=minutes, window=window,
                                      recent_limit=recent_limit)
                next_fetch = time.monotonic() + state["interval"]
            height, width = scr.getmaxyx()
            lines = render_lines(snap or Snapshot(base_url=client.base_url), width=width,
                                 show_keys=True)
            if state["paused"]:
                lines.insert(1, "(paused — p to resume)")
            scr.erase()
            for y, line in enumerate(lines[: height - 1]):
                try:
                    scr.addnstr(y, 0, line, width - 1, _attr(curses, line))
                except curses.error:
                    pass  # the bottom-right cell refuses writes; nothing is lost by skipping it
            scr.refresh()
            key = scr.getch()
            if key in (ord("q"), ord("Q")):
                return 0
            if key in (ord("r"), ord("R")):
                next_fetch = 0.0
            elif key in (ord("p"), ord("P")):
                state["paused"] = not state["paused"]
            elif key in (ord("+"), ord("=")):
                state["interval"] = max(MIN_INTERVAL, state["interval"] / 2)
            elif key in (ord("-"), ord("_")):
                state["interval"] = min(MAX_INTERVAL, state["interval"] * 2)
            time.sleep(0.05)

    return curses.wrapper(_loop)


def _attr(curses: Any, line: str) -> int:
    """Colour a rendered line: cyan header, red banner, and the server status words in their
    badge colours. Anything else stays default — the picture must read in monochrome too."""
    if line.startswith("buncha-top"):
        return int(curses.color_pair(1))
    if line.startswith("! "):
        return int(curses.color_pair(2))
    for word, pair in (("online", 3), ("unreachable", 4), ("offline", 4), ("disabled", 4)):
        if word in line:
            return int(curses.color_pair(pair))
    return int(curses.A_NORMAL)


# --------------------------------------------------------------------------- entry point
def _print_once(snap: Snapshot) -> int:
    # `os.get_terminal_size` honours $COLUMNS when it is set, and falls back to 100 when there is
    # no terminal to ask — the piped case, where a fixed width is the honest one.
    try:
        width = os.get_terminal_size().columns
    except OSError:
        width = 100
    print("\n".join(render_lines(snap, width=width)))
    if snap.errors and snap.dashboard is None and snap.me is None:
        return 1
    return 0


def _resolve_token(args: argparse.Namespace) -> str | None:
    token = args.token
    if token:
        return cast(str, token)
    if args.token_file:
        try:
            with open(args.token_file, encoding="utf-8") as handle:
                return handle.read().strip()
        except OSError as exc:
            raise TopError(f"cannot read --token-file {args.token_file}: {exc}") from exc
    return os.environ.get("BUNCHA_TOP_TOKEN") or os.environ.get("BUNCHA_AI_ADMIN_TOKEN") or None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="buncha-ai top",
        description="A realtime terminal dashboard of a live buncha instance (#1159). "
                    "Read-only: it polls the same admin API the web dashboard polls.",
    )
    parser.add_argument("--base", help="router base URL, e.g. https://router.example "
                                       "(env BUNCHA_TOP_BASE)")
    parser.add_argument("--token", help="bearer token for the admin API; prefer --token-file, "
                                        "which keeps it out of the shell history")
    parser.add_argument("--token-file", help="file holding the bearer token, one line")
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL,
                        help=f"seconds between refreshes ({MIN_INTERVAL}–{MAX_INTERVAL}, "
                             f"default {DEFAULT_INTERVAL}; +/- in the TUI)")
    parser.add_argument("--timeout", type=float, default=5.0,
                        help="per-request timeout in seconds (default 5)")
    parser.add_argument("--minutes", type=int, default=DEFAULT_MINUTES,
                        help="graph window in minutes, 10–360 as the API allows (default 60)")
    parser.add_argument("--window", default=DEFAULT_WINDOW,
                        help="window for the summary and recent tiles: 1h/24h/7d/30d or a raw "
                             "hour count (default 24h, what the web dashboard's tiles use)")
    parser.add_argument("--recent", type=int, default=DEFAULT_RECENT,
                        help=f"rows in the recent-requests table, 1–500 (default {DEFAULT_RECENT})")
    parser.add_argument("--once", action="store_true",
                        help="print one snapshot and exit (for `watch` and scripts); the default "
                             "when stdout is not a terminal")
    parser.add_argument("--json", action="store_true",
                        help="print the fetched payloads as one JSON object and exit")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    base = (args.base or os.environ.get("BUNCHA_TOP_BASE") or "").strip()
    if not base:
        parser.error("no router base URL: pass --base or set BUNCHA_TOP_BASE")
    if not base.startswith(("http://", "https://")):
        parser.error(f"--base must be an http(s) URL, got {base!r}")
    if not MIN_INTERVAL <= args.interval <= MAX_INTERVAL:
        parser.error(f"--interval must be between {MIN_INTERVAL} and {MAX_INTERVAL} seconds")
    if not 10 <= args.minutes <= 360:
        parser.error("--minutes must be between 10 and 360 (the API's clamp)")
    if not 1 <= args.recent <= 500:
        parser.error("--recent must be between 1 and 500 (the API's clamp)")
    try:
        token = _resolve_token(args)
    except TopError as exc:
        print(f"buncha-ai top: {exc}", file=sys.stderr)
        return 2
    if not token:
        print("buncha-ai top: no token: pass --token or --token-file, or set BUNCHA_TOP_TOKEN "
              "(or BUNCHA_AI_ADMIN_TOKEN)", file=sys.stderr)
        return 2
    client = TopClient(base, token, timeout=args.timeout)
    if args.json:
        snap = fetch_snapshot(client, minutes=args.minutes, window=args.window,
                              recent_limit=args.recent)
        print(json.dumps(snap.as_dict(), indent=2, default=str))
        return 0 if (snap.dashboard is not None or snap.me is not None) else 1
    if args.once or not sys.stdout.isatty():
        return _print_once(fetch_snapshot(client, minutes=args.minutes, window=args.window,
                                          recent_limit=args.recent))
    return run_tui(client, minutes=args.minutes, window=args.window, recent_limit=args.recent,
                   interval=args.interval)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())