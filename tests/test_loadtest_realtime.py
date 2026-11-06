"""#101: the realtime load-test mode — style comparison, buckets, sustained sessions, exits.

Two end-to-end runs drive a real router + mock engine through `cmd_realtime` (mirroring the
#100 harness in test_realtime.py): a clean engine must land `verdict: PASS` with sessions held,
reconnects ok and RequestLog rows for every turn; a mid-stream-dying engine must land
`FAILURES` with the faults attributed to the router's own error vocabulary. The pure parts
(URI mapping, skip/admission/fault bucketing, turn collection) are covered without servers.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import sys
import time

_ROOT = pathlib.Path(__file__).resolve().parents[1]
for _p in (str(_ROOT), str(_ROOT / "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# Reuse the #100 harness verbatim: same mock engine kinds, same router bootstrap helpers.
import pytest  # noqa: E402
from scripts.loadtest.client import RouterClient  # noqa: E402
from scripts.loadtest.realtime import (  # noqa: E402
    RealtimeReport,
    RtTurn,
    _attribute,
    _collect_turn,
    _RealtimeConnection,
    cmd_realtime,
    ws_uri,
)
from scripts.loadtest.run import _build_parser  # noqa: E402

import test_realtime as rth  # noqa: E402

PROMPT = "Reply with exactly one word."


async def _run_mode(router_port: int, key: str, *, model_filter: str, **flags) -> tuple[int, str]:
    base = f"http://127.0.0.1:{router_port}"
    async with RouterClient(base_url=base, api_key=key, timeout=15.0) as client:
        conn = _RealtimeConnection(base, key, timeout=15.0, verify=True)
        code = await cmd_realtime(client, conn, prompt=PROMPT, model_filter=model_filter, **flags)
    return code


# --------------------------------------------------------------------------- end to end
@pytest.mark.slow  # long set (#354): >= 1 s measured
async def test_realtime_mode_clean_engine_passes(capsys):
    """All three request styles + concurrency + sustained sessions against a healthy engine:
    exit 0, sessions held and reconnected, every realtime turn logged like an HTTP one."""
    engine_port, router_port = rth._free_port(), rth._free_port()
    engine = await rth._start(rth.engine_app, engine_port)
    router = await rth._start(rth.router_app, router_port)
    try:
        admin_id = await rth._admin_id()
        key, _ = await rth._create_key(admin_id)
        await rth._create_direct_server(admin_id, engine_port, f"fasteng-{engine_port}")
        # The load-test mode drives the namespaced public id (§6.5), exactly as the model list
        # advertises it — and RequestLog rows record the requested public id too.
        public = f"fasteng-{engine_port}/rt-{engine_port}"

        code = await _run_mode(
            router_port, key, model_filter=public,
            turns=1, concurrency=2, sessions=2, duration=1.2,
        )
        out = capsys.readouterr().out
        assert code == 0, out
        assert "Section 1/3: request-style comparison" in out
        assert "Section 2/3: concurrent realtime sessions" in out
        assert "Section 3/3: sustained sessions + reconnects" in out
        # The comparison the ticket asked for: realtime sessions beside both HTTP styles.
        assert "request-style comparison: realtime vs streaming vs plain HTTP" in out
        for style in ("http", "stream", "realtime"):
            assert f"  {style:<8}" in out or f"  {style[:7]}…" in out
        assert "connect=" in out  # websocket handshake time is its own observable
        assert "sessions_held=2 dropped=0 reconnects_ok=2 reconnects_failed=0" in out
        assert "delta_chunks=" in out
        assert "verdict: PASS  (skips=0 admission=0)" in out

        rows = await rth._log_rows(public)
        # compare(1 turn x 3 styles, 2 of them realtime) + concurrent(2) + sustained(>=2) + reconnects(2)
        assert len(rows) >= 8
        assert all(r.model_requested == public for r in rows)
        assert all(r.status == 200 for r in rows)
        realtime_rows = [r for r in rows if r.streamed]
        assert len(realtime_rows) >= 5
    finally:
        await rth._shutdown(engine, router)


async def test_realtime_mode_attributes_turn_faults(capsys):
    """An engine that dies mid-stream must fail the verdict — realtime and HTTP styles both
    attribute the failure, sessions drop honestly, and the run exits 2."""
    engine_port, router_port = rth._free_port(), rth._free_port()
    engine = await rth._start(rth.engine_app, engine_port)
    router = await rth._start(rth.router_app, router_port)
    try:
        admin_id = await rth._admin_id()
        key, _ = await rth._create_key(admin_id)
        await rth._create_direct_server(admin_id, engine_port, f"boomeng-{engine_port}")

        code = await _run_mode(
            router_port, key, model_filter=f"boomeng-{engine_port}/rt-boom-{engine_port}",
            turns=1, concurrency=1, sessions=1, duration=0.4,
        )
        out = capsys.readouterr().out
        assert code == 2, out
        assert "verdict: FAILURES" in out
        assert "turn_faults=" in out
        # every style sees the failure in its own vocabulary (§7/§8)
        assert "upstream_error" in out  # plain HTTP: router answered 502
        assert "stream_error" in out  # realtime + SSE: stream broke after the first byte
        # the sustained session died on its first turn and was recorded as dropped, not hung
        assert "sessions_held=1 dropped=1" in out
    finally:
        await rth._shutdown(engine, router)


# --------------------------------------------------------------------------- pure parts
def test_ws_uri_maps_scheme_and_quotes_model():
    assert ws_uri("http://127.0.0.1:8000/", "srv/model") == "ws://127.0.0.1:8000/v1/realtime?model=srv%2Fmodel"
    assert ws_uri("https://router.example.com", "m").startswith("wss://router.example.com/v1/realtime?model=m")


def test_attribute_buckets_like_the_feature_matrix():
    report = RealtimeReport()
    notes = [
        _attribute(report, RtTurn("m", "realtime", True, 200, connect_ms=4)),
        _attribute(report, RtTurn("m", "http", False, 404, error="model_not_found")),
        _attribute(report, RtTurn("m", "realtime", False, 404, error="endpoint_not_supported")),
        _attribute(report, RtTurn("m", "realtime", False, 504, error="queue_timeout",
                                  event_codes=("queue_timeout",))),
        _attribute(report, RtTurn("m", "realtime", False, 502, error="stream_error",
                                  event_codes=("stream_error",))),
        _attribute(report, RtTurn("m", "stream", False, 0, error="transport_error:ReadError")),
    ]
    assert notes[0] == "ok"
    assert notes[1].startswith("skipped") and notes[2].startswith("skipped")
    assert notes[3].startswith("router decision")  # 503/504 are admission, like queue mode (#96)
    assert notes[4].startswith("FAULT") and notes[5].startswith("FAULT")
    assert report.skips["model_not_found"] == 1 and report.skips["endpoint_not_supported"] == 1
    assert report.admission["queue_timeout"] == 1
    assert report.fault_turns == 2
    assert not report.abort

    aborted = RealtimeReport()
    note = _attribute(aborted, RtTurn("m", "realtime", False, 401, error="invalid_api_key",
                                      event_codes=("invalid_api_key",)))
    assert note.startswith("AUTH") and aborted.abort  # key revoked mid-run stops everything


def _scripted_ws(events: list[dict]):
    class _Scripted:
        def __init__(self) -> None:
            self._it = iter(json.dumps(e) for e in events)

        async def recv(self) -> str:
            return next(self._it)

    return _Scripted()


def test_collect_turn_reads_the_realtime_event_taxonomy():
    ws = _scripted_ws([
        {"type": "response.created", "response": {"id": "resp_1"}},
        {"type": "response.output_text.delta", "response_id": "resp_1", "delta": "Hello "},
        {"type": "response.output_text.delta", "response_id": "resp_1", "delta": "there"},
        {"type": "response.output_text.done", "response_id": "resp_1", "text": "Hello there"},
        {"type": "response.completed", "response": {"id": "resp_1", "status": "completed",
                                                    "usage": {"input_tokens": 7, "output_tokens": 3}}},
    ])
    turn = asyncio.run(_collect_turn(ws, "m", 5.0, time.perf_counter()))
    assert (turn.ok, turn.status_code, turn.error) == (True, 200, None)
    assert (turn.deltas, turn.chars, turn.usage) == (2, 11, (7, 3))
    assert turn.ttfb_ms is not None


def test_collect_turn_failed_turn_takes_the_error_event_status():
    ws = _scripted_ws([
        {"type": "response.created", "response": {"id": "resp_1"}},
        {"type": "response.output_text.delta", "response_id": "resp_1", "delta": "partial"},
        {"type": "error", "error": {"message": "Upstream stream failed", "type": "upstream_error",
                                    "code": "stream_error"}},
        {"type": "response.failed", "response": {"id": "resp_1", "status": "failed"}},
    ])
    turn = asyncio.run(_collect_turn(ws, "m", 5.0, time.perf_counter()))
    assert not turn.ok
    assert (turn.error, turn.status_code) == ("stream_error", 502)  # §8: mapped onto §7 statuses
    assert turn.event_codes == ("stream_error",)


def test_realtime_subcommand_flags_parse():
    args = _build_parser().parse_args(
        ["realtime", "--api-key", "sk-lr-x", "--turns", "3", "--concurrency", "5",
         "--sessions", "2", "--duration", "7.5", "--max-tokens", "16", "--filter", "apoc"],
    )
    assert args.command == "realtime"
    assert (args.turns, args.concurrency, args.sessions, args.duration, args.max_tokens, args.filter) == (
        3, 5, 2, 7.5, 16, "apoc")
