"""buncha-top's picture and its reads (#1159).

No router, no sockets: the client is driven through `httpx.MockTransport` (the technique
`test_loadtest_core.py` uses), and the picture is tested as the plain strings `render_lines`
returns — the same strings the curses driver draws and `--once` prints. Fixtures carry the shapes
the real endpoints answer with, including #206's withheld rows, because the whole point of the tool
is that it renders what the credential is allowed to know and nothing more.
"""
from __future__ import annotations

import json

import httpx
import pytest

from buncha_ai import top
from buncha_ai.top import Snapshot, fetch_snapshot, render_lines

BASE = "https://router.example.test"

ME_ADMIN = {"id": 1, "username": "admin", "email": "admin@example.test", "is_admin": True}
ME_USER = {"id": 7, "username": "lee", "email": "lee@example.test", "is_admin": False}


def _server(**over) -> dict:
    """One row of `analytics.server_status`, in the shape the poll answers with."""
    row = {
        "id": 1, "name": "gpu1", "display_name": None, "connect_mode": "direct",
        "status": "online", "status_label": "online", "status_note": None,
        "enabled": True, "disabled_by_guard": None, "guard_reason": None,
        "disable_label": None, "disable_note": None, "owned": True,
        "node_type": "inference", "max_concurrent": 4, "single_model_mode": True,
        "serving_model": "qwen3-32b", "owner_id": 1, "owner": "admin",
        "active": 2, "queued": 1, "swaps_in_window": 0, "swap_refusals": 0, "swap_holds": 0,
        "startability": {}, "ewma_ttfb_ms": 210.0, "ewma_latency_ms": 850.0, "ewma_tps": 42.1,
        "error_rate_1h": 0.012,
    }
    row.update(over)
    return row


def _withheld_server() -> dict:
    """A server shared with the viewer but owned by somebody else: every owner-only field reads
    None (#206), while the name, the status and the owner's name stay (#489)."""
    return _server(
        id=2, name="shared-box", owner="ada", owner_id=9, owned=False,
        active=None, queued=None, max_concurrent=None, single_model_mode=None,
        serving_model=None, startability=None, ewma_ttfb_ms=None, ewma_latency_ms=None,
        ewma_tps=None, error_rate_1h=None,
    )


def _dashboard(servers: list[dict], *, minutes: int = 60) -> dict:
    series = [
        {"minute": f"2026-12-27T12:{m:02d}", "count": m % 7,
         "errors": 1 if m % 13 == 0 else 0, "unsupported": 0, "avg_latency_ms": 800.0}
        for m in range(minutes)
    ]
    return {
        "servers": servers,
        "totals": {
            "active": sum(s["active"] for s in servers if s["active"] is not None),
            "queued": sum(s["queued"] for s in servers if s["queued"] is not None),
            "realtime": 3,
            "yours": 1,
        },
        "backlog": {
            "total_waiting": 2,
            "models": [{
                "model": "qwen3-32b", "waiting": 2, "oldest_wait_s": 12.4,
                "servers": [{"id": 1, "name": "gpu1", "display_name": None, "waiting": 2,
                             "oldest_wait_s": 12.4}],
            }],
        },
        "realtime": [{"key_id": 3, "key_name": "laptop", "owner_id": 7, "owner": "lee",
                      "sessions": 3}],
        "series": series,
    }


SUMMARY = {
    "total": 1234, "errors": 23, "unsupported": 5, "refusals": 7, "refusals_streamed": 2,
    "error_rate": 23 / 1234, "avg_latency_ms": 850.0, "avg_ttft_ms": 210.0,
    "prompt_tokens": 9_000_000, "completion_tokens": 300_000, "total_tokens": 9_300_000,
    "cached_tokens": 4_000_000, "uncached_tokens": 5_000_000,
    "cache_reporting_prompt_tokens": 9_000_000,
    "cost_total": 0.42, "cost_input": 0.30, "cost_cached_input": 0.10, "cost_output": 0.12,
}


def _recent_row(**over) -> dict:
    row = {
        "id": 100, "ts": "2026-12-27T12:34:56.789000", "client_ip": "10.0.0.9",
        "key_id": 3, "key_name": "laptop", "username": "lee", "masked": False,
        "anonymous": False, "auth_source": "key", "router_work": False,
        "model": "qwen3-32b", "model_resolved": "qwen3-32b-q8", "virtual_profile": None,
        "server_id": 1, "server_name": "gpu1", "server_display_name": None,
        "relay_server_id": None, "relay_server_name": None, "relay_server_display_name": None,
        "status": 200, "error_class": None, "gap_reason": None, "admission_note": None,
        "queue_wait_ms": 12.0, "warm_gate_ms": None, "ttft_ms": 210.0, "latency_ms": 850.0,
        "prompt_tokens": 1200, "completion_tokens": 340, "cached_tokens": 800,
        "streamed": True, "pin_state": None, "model_status": None,
    }
    row.update(over)
    return row


def _snapshot(*, me: dict = ME_ADMIN, servers: list[dict] | None = None,
              errors: list[str] | None = None, recent: list[dict] | None = None,
              summary: dict | None = SUMMARY) -> Snapshot:
    servers = [_server()] if servers is None else servers
    return Snapshot(
        base_url=BASE, me=me, dashboard=_dashboard(servers), summary=summary,
        recent=[_recent_row()] if recent is None else recent, errors=errors or [],
    )


# --------------------------------------------------------------------------- the client
def _mock_client(routes: dict[str, httpx.Response]) -> tuple[top.TopClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        for path, response in routes.items():
            if request.url.path == path:
                return response
        return httpx.Response(404, json={"detail": "not found"})

    return top.TopClient(BASE, "tok", transport=httpx.MockTransport(handle)), seen


def test_the_client_reads_the_four_endpoints_with_the_bearer() -> None:
    client, seen = _mock_client({
        "/admin/api/v1/me": httpx.Response(200, json=ME_ADMIN),
        "/admin/api/v1/analytics/dashboard": httpx.Response(200, json=_dashboard([_server()])),
        "/admin/api/v1/analytics/summary": httpx.Response(200, json=SUMMARY),
        "/admin/api/v1/analytics/requests": httpx.Response(200, json=[_recent_row()]),
    })
    assert client.me()["username"] == "admin"
    assert client.dashboard(minutes=30)["totals"]["active"] == 2
    assert client.summary(window="1h")["total"] == 1234
    assert client.recent(window="1h", limit=5) == [_recent_row()]
    paths = {str(r.url.path) for r in seen}
    assert paths == {
        "/admin/api/v1/me", "/admin/api/v1/analytics/dashboard",
        "/admin/api/v1/analytics/summary", "/admin/api/v1/analytics/requests",
    }
    assert all(r.headers["Authorization"] == "Bearer tok" for r in seen)
    by_path = {str(r.url.path): r for r in seen}
    assert by_path["/admin/api/v1/analytics/dashboard"].url.params["minutes"] == "30"
    assert by_path["/admin/api/v1/analytics/requests"].url.params["limit"] == "5"


def test_a_refused_credential_reads_as_a_refusal_not_a_crash() -> None:
    client, _ = _mock_client({"/admin/api/v1/me": httpx.Response(401, json={"detail": "no"})})
    with pytest.raises(top.TopError, match="refused this credential"):
        client.me()


def test_an_unreachable_instance_says_which_instance() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client = top.TopClient(BASE, "tok", transport=httpx.MockTransport(handle))
    with pytest.raises(top.TopError, match="cannot reach"):
        client.me()


def test_a_server_error_carries_the_routers_own_sentence() -> None:
    client, _ = _mock_client({
        "/admin/api/v1/analytics/requests": httpx.Response(
            500, json={"detail": "ledger is on fire"}),
    })
    with pytest.raises(top.TopError, match="ledger is on fire"):
        client.recent()


def test_fetch_snapshot_keeps_what_arrived_when_one_read_fails() -> None:
    client, _ = _mock_client({
        "/admin/api/v1/me": httpx.Response(200, json=ME_ADMIN),
        "/admin/api/v1/analytics/dashboard": httpx.Response(200, json=_dashboard([_server()])),
        "/admin/api/v1/analytics/summary": httpx.Response(200, json=SUMMARY),
        "/admin/api/v1/analytics/requests": httpx.Response(500, json={"detail": "boom"}),
    })
    snap = fetch_snapshot(client)
    assert snap.me == ME_ADMIN
    assert snap.dashboard is not None
    assert snap.recent is None
    assert len(snap.errors) == 1 and snap.errors[0].startswith("recent: ")


# --------------------------------------------------------------------------- the picture
def test_the_admin_picture_shows_the_fleet_and_the_window_tiles() -> None:
    lines = render_lines(_snapshot(servers=[_server(), _server(id=2, name="gpu2",
                                                               owner="ada", owner_id=9)]),
                         width=120)
    text = "\n".join(lines)
    assert "signed in as admin (admin)" in text
    assert "on your servers" not in text  # the non-admin qualifier is for non-admins only
    assert "ACTIVE 4" in text and "QUEUED 2" in text
    assert "gpu1" in text and "gpu2" in text and "ada" in text
    assert "qwen3-32b" in text  # the backlog row
    assert "24h: " in text and "1.2k requests" in text and "$0.42" in text
    assert "laptop" in text  # the recent row's key
    assert all(len(line) <= 120 for line in lines)


def test_the_user_picture_qualifies_the_tiles_and_withholds_the_shared_machine() -> None:
    lines = render_lines(_snapshot(me=ME_USER,
                                   servers=[_server(owner="lee", owner_id=7),
                                            _withheld_server()]),
                         width=120)
    text = "\n".join(lines)
    assert "signed in as lee (user)" in text
    assert "ACTIVE" in text and "on your servers" in text
    # The shared machine is named and its owner is named (#489), but its load is withheld (#206):
    # the cells read the em dash, never a zero and never the owner's figures.
    shared_row = next(line for line in lines if line.strip().startswith("shared-box"))
    assert top._WITHHELD in shared_row
    assert " 4 " not in shared_row  # gpu1's active count must not leak onto the shared row


def test_an_error_banner_sits_above_the_picture_and_the_last_data_survives() -> None:
    snap = _snapshot(errors=["recent: GET /admin/api/v1/analytics/requests answered 500: boom"])
    lines = render_lines(snap, width=120)
    assert lines[1].startswith("! ")
    assert "SERVERS" in "\n".join(lines)  # the rest of the picture still rendered


def test_a_picture_with_nothing_at_all_is_the_errors_and_no_more() -> None:
    snap = Snapshot(base_url=BASE, errors=["me: the router refused this credential (401)"])
    lines = render_lines(snap, width=120)
    assert lines[0].startswith("buncha-top")
    assert lines[1].startswith("! me: ")
    assert len(lines) == 2


# --------------------------------------------------------------------------- formatters
def test_the_compact_and_clock_formatters() -> None:
    assert top._compact(1234) == "1.2k"
    assert top._compact(2_100_000) == "2.1M"
    assert top._compact(999) == "999"
    assert top._ms(None) == top._WITHHELD
    assert top._ms(850) == "850ms"
    assert top._ms(12_400) == "12.4s"
    assert top._pct(0.0123) == "1.2%"
    assert top._secs(12.4) == "12.4s"
    assert top._secs(125) == "2.1m"
    assert top._clock("2026-12-27T12:34:56.789000") == "12:34:56"
    assert top._clock("nonsense") == "nonsense"[:8]


def test_the_sparkline_scales_to_its_own_peak_and_survives_an_empty_series() -> None:
    assert top._spark([], 10) == top._WITHHELD
    assert top._spark([0, 0, 0], 10) == top._SPARK[0] * 3
    drawn = top._spark([0, 5, 10], 10)
    assert len(drawn) == 3
    assert drawn[-1] == top._SPARK[-1]  # the peak draws the tallest glyph


# --------------------------------------------------------------------------- the command line
def _patched_client(monkeypatch, routes: dict[str, httpx.Response]) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        for path, response in routes.items():
            if request.url.path == path:
                return response
        return httpx.Response(404, json={"detail": "not found"})

    transport = httpx.MockTransport(handle)
    real_client = top.TopClient
    monkeypatch.setattr(
        top, "TopClient",
        lambda base, token, timeout: real_client(base, token, timeout=timeout,
                                                 transport=transport),
    )


def _all_routes(me: dict = ME_ADMIN, servers: list[dict] | None = None) -> dict:
    return {
        "/admin/api/v1/me": httpx.Response(200, json=me),
        "/admin/api/v1/analytics/dashboard": httpx.Response(
            200, json=_dashboard([_server()] if servers is None else servers)),
        "/admin/api/v1/analytics/summary": httpx.Response(200, json=SUMMARY),
        "/admin/api/v1/analytics/requests": httpx.Response(200, json=[_recent_row()]),
    }


def test_main_json_mode_prints_the_payloads_and_exits_zero(monkeypatch, capsys) -> None:
    _patched_client(monkeypatch, _all_routes())
    code = top.main(["--base", BASE, "--token", "tok", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["me"]["username"] == "admin"
    assert payload["dashboard"]["totals"]["active"] == 2
    assert payload["errors"] == []


def test_main_without_a_terminal_prints_one_snapshot_and_exits(monkeypatch, capsys) -> None:
    _patched_client(monkeypatch, _all_routes())
    code = top.main(["--base", BASE, "--token", "tok"])  # capsys: stdout is not a tty
    assert code == 0
    out = capsys.readouterr().out
    assert "buncha-top" in out and "SERVERS" in out and "q quit" not in out


def test_main_exits_two_without_a_base_or_a_token(monkeypatch, capsys) -> None:
    monkeypatch.delenv("BUNCHA_TOP_BASE", raising=False)
    monkeypatch.delenv("BUNCHA_TOP_TOKEN", raising=False)
    monkeypatch.delenv("BUNCHA_AI_ADMIN_TOKEN", raising=False)
    with pytest.raises(SystemExit) as excinfo:
        top.main(["--token", "tok"])
    assert excinfo.value.code == 2
    assert "no router base URL" in capsys.readouterr().err
    assert top.main(["--base", BASE]) == 2
    assert "no token" in capsys.readouterr().err


def test_main_refuses_values_the_api_would_refuse(monkeypatch) -> None:
    for argv in (["--minutes", "5"], ["--recent", "501"], ["--interval", "0.1"],
                 ["--base", "ftp://x"]):
        with pytest.raises(SystemExit):
            top.main(["--base", BASE, "--token", "tok", *argv])


def test_the_token_comes_from_the_file_or_the_environment(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("BUNCHA_TOP_TOKEN", raising=False)
    monkeypatch.delenv("BUNCHA_AI_ADMIN_TOKEN", raising=False)
    token_file = tmp_path / "tok"
    token_file.write_text("file-token\n")
    args = top.build_parser().parse_args(["--base", BASE, "--token-file", str(token_file)])
    assert top._resolve_token(args) == "file-token"
    monkeypatch.setenv("BUNCHA_TOP_TOKEN", "env-token")
    args = top.build_parser().parse_args(["--base", BASE])
    assert top._resolve_token(args) == "env-token"
    monkeypatch.delenv("BUNCHA_TOP_TOKEN")
    monkeypatch.setenv("BUNCHA_AI_ADMIN_TOKEN", "guard-token")
    args = top.build_parser().parse_args(["--base", BASE])
    assert top._resolve_token(args) == "guard-token"
    monkeypatch.delenv("BUNCHA_AI_ADMIN_TOKEN")
    args = top.build_parser().parse_args(["--base", BASE])
    assert top._resolve_token(args) is None


def test_a_missing_token_file_is_a_usage_error_not_a_traceback(monkeypatch, capsys) -> None:
    monkeypatch.delenv("BUNCHA_TOP_TOKEN", raising=False)
    monkeypatch.delenv("BUNCHA_AI_ADMIN_TOKEN", raising=False)
    code = top.main(["--base", BASE, "--token-file", "/nonexistent/tok"])
    assert code == 2
    assert "cannot read --token-file" in capsys.readouterr().err


# --------------------------------------------------------------------------- the dispatcher
def test_the_cli_dispatcher_routes_top_and_starts_no_server(monkeypatch) -> None:
    """#1159 landed as a subcommand of `buncha-ai`, so the dispatcher must reach it without the
    server path ever loading — the same discipline `restore-preflight` follows (#287)."""
    from buncha_ai import cli

    seen: list[list[str]] = []
    monkeypatch.setattr(top, "main", lambda argv: seen.append(argv) or 0)
    assert cli.dispatch(["top", "--base", BASE, "--once"]) == 0
    assert seen == [["--base", BASE, "--once"]]
    assert "top" in cli.HELP and "buncha-ai top" in cli.USAGE