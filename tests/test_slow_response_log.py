"""#221: a slow handler must become a log line, not a pause somebody has to feel.

The report was "pages aren't loading instantly anymore, about a second" with no page named, and the
router recorded no duration anywhere — so nothing could confirm or refute it. Two halves follow: the
pages were measured (4–95 ms over the network, see the ticket), and the router now says out loud when a
response takes longer than `slow_response_log_ms` to reach its first byte. These tests pin the second
half:

* the measurement is time-to-first-byte, which for a page is auth + handler + template render — the
  part a browser waits on before painting;
* a stream is judged at its first chunk, so a ten-minute SSE response is never called slow;
* the `/v1` proxy surface is left alone — its durations belong to the request log, and a slow first
  byte there is the engine's prefill, not a router fault;
* the threshold is a runtime knob, and `0` means the guard is off;
* the line carries the path and status only — never the query string or headers, which can hold a token.
"""
from __future__ import annotations

import asyncio
import time

from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from buncha_ai.config import get_settings
from buncha_ai.main import app as router_app
from buncha_ai.monitor.slow_log import SlowResponseLog
from buncha_ai.settings_runtime import RUNTIME_SETTINGS


def _app() -> FastAPI:
    inner = FastAPI()

    @inner.get("/fast")
    async def fast():
        return {"ok": True}

    @inner.get("/slow")
    async def slow():
        await asyncio.sleep(0.06)
        return {"ok": True}

    @inner.get("/stream")
    async def stream():
        # #798: the pauses are what the exchange is made of, so they decide how far the whole stream
        # sits above any threshold this file judges it against. They were 80 ms against a 60 ms
        # threshold — a 1.66x margin, and the first byte only had to reach 60 ms for the test to fail,
        # which a busy machine can do. 250 ms puts the exchange at ~500 ms.
        async def chunks():
            for i in range(3):
                if i:
                    await asyncio.sleep(0.25)
                yield b"chunk\n"

        return StreamingResponse(chunks(), media_type="text/plain")

    @inner.post("/v1/chat/completions")
    async def completions():
        await asyncio.sleep(0.06)
        return {"id": "chatcmpl-1", "choices": [{"message": {"content": "hi"}}]}

    inner.add_middleware(SlowResponseLog)
    return inner


def _slow_events(events: list[dict]) -> list[dict]:
    return [e for e in events if e.get("event") == "slow_response"]


def _warmed(client: TestClient, events: list[dict]) -> None:
    """#798: pay the portal's first-request cost before the request whose first byte is judged.

    `with TestClient(app) as c` starts an event-loop portal, and the first request through it carries
    that setup. The middleware's clock starts inside the request, so the setup lands in
    `first_byte_ms` and a busy machine can push a ~10 ms handler over a 60 ms threshold. One throwaway
    request moves that cost out of the measurement; the events captured with it are dropped, because
    `/fast` is not part of what the caller asserts.
    """
    assert client.get("/fast").status_code == 200
    del events[:]


def test_a_response_past_the_threshold_is_logged_with_path_status_and_duration(monkeypatch):
    monkeypatch.setattr(get_settings(), "slow_response_log_ms", 15.0)
    with TestClient(_app()) as c, capture_logs() as events:
        assert c.get("/slow").status_code == 200
    logged = _slow_events(events)
    assert logged, "a 60 ms handler must be reported against a 15 ms threshold"
    assert logged[0]["path"] == "/slow"
    assert logged[0]["status"] == 200
    assert logged[0]["method"] == "GET"
    assert logged[0]["first_byte_ms"] >= 15
    assert logged[0]["threshold_ms"] == 15.0


def test_a_response_inside_the_threshold_is_not_logged(monkeypatch):
    monkeypatch.setattr(get_settings(), "slow_response_log_ms", 5000.0)
    with TestClient(_app()) as c, capture_logs() as events:
        assert c.get("/fast").status_code == 200
        assert c.get("/slow").status_code == 200
    assert not _slow_events(events)


def test_zero_turns_the_guard_off(monkeypatch):
    monkeypatch.setattr(get_settings(), "slow_response_log_ms", 0.0)
    with TestClient(_app()) as c, capture_logs() as events:
        assert c.get("/slow").status_code == 200
    assert not _slow_events(events), "0 ms must mean off, not 'log everything'"


def test_a_stream_is_judged_at_its_first_byte_not_at_its_end(monkeypatch):
    """The first chunk goes out immediately; the pauses are between later chunks.

    Timing the whole exchange would call this slow (~500 ms against a 250 ms threshold). Timing the
    first byte is the only reading that matches what the guard is for: a long stream is not a stall.

    #798 widened this. The pauses used to be 80 ms against a 60 ms threshold, so the first byte only
    had to reach 60 ms for the test to fail — which it did, once, in a full quick run on a machine
    carrying other sessions' suites. The contrast is the same shape with more room: the exchange is
    still several times the threshold, and the first byte has to be 250 ms late to fail.
    """
    monkeypatch.setattr(get_settings(), "slow_response_log_ms", 250.0)
    with TestClient(_app()) as c, capture_logs() as events:
        _warmed(c, events)
        assert c.get("/stream").status_code == 200
    logged = _slow_events(events)
    assert not logged, "a stream whose first byte is immediate is not a slow response"


def test_a_streams_logged_duration_is_its_first_byte_not_the_whole_exchange(monkeypatch):
    """#798: the same rule asserted with no threshold margin for load to eat.

    Turning the guard effectively always-on makes it *report* the stream, so its number can be
    compared with how long the exchange actually took. The pauses are most of that total, so a
    middleware that timed the stream's end would report a figure close to it; a first-byte reading has
    to sit well below half. No fixed millisecond figure appears in the assertion, so machine load
    cannot flip this the way it flipped a 60 ms threshold.
    """
    monkeypatch.setattr(get_settings(), "slow_response_log_ms", 0.0001)
    with TestClient(_app()) as c, capture_logs() as events:
        _warmed(c, events)
        started = time.perf_counter()
        assert c.get("/stream").status_code == 200
        total_ms = (time.perf_counter() - started) * 1000.0
    logged = _slow_events(events)
    assert logged, "an effectively zero threshold must report the stream"
    first_byte_ms = logged[0]["first_byte_ms"]
    assert first_byte_ms < total_ms * 0.5, (
        f"first byte {first_byte_ms} ms against a {total_ms:.0f} ms exchange: "
        "the guard is timing the stream, not its start"
    )


def test_the_proxy_surface_is_left_to_the_request_log(monkeypatch):
    """A slow `/v1` first byte is the engine thinking, and the request log already times that.

    Every non-streaming completion answers after prefill, so at the shipped 300 ms default the guard
    would report almost every request on the proxy and bury the page signal it exists for. The
    exclusion is a path prefix, so the page surface beside it still reports.
    """
    monkeypatch.setattr(get_settings(), "slow_response_log_ms", 15.0)
    with TestClient(_app()) as c, capture_logs() as events:
        assert c.post("/v1/chat/completions").status_code == 200
        assert c.get("/slow").status_code == 200
    assert [e["path"] for e in _slow_events(events)] == ["/slow"], "the proxy path must not appear"


def test_the_line_carries_no_query_string_or_headers(monkeypatch):
    """A slow-page log must not launder a token or a filter value into the log stream."""
    monkeypatch.setattr(get_settings(), "slow_response_log_ms", 15.0)
    with TestClient(_app()) as c, capture_logs() as events:
        assert c.get("/slow?authorization=sk-lr-secret&model=box-d-lms/private-model").status_code == 200
    logged = _slow_events(events)
    assert logged
    assert logged[0]["path"] == "/slow", logged[0]["path"]
    for event in events:
        for key, value in event.items():
            assert "sk-lr-secret" not in str(value), (key, value)
            assert "private-model" not in str(value), (key, value)


def test_the_guard_is_mounted_on_the_router_itself(monkeypatch):
    """Mounted outside the routers, so it measures auth + handler + render on a real page."""
    assert SlowResponseLog in [m.cls for m in router_app.user_middleware]
    monkeypatch.setattr(get_settings(), "slow_response_log_ms", 0.0001)
    with TestClient(router_app) as c, capture_logs() as events:
        assert c.get("/healthz").status_code == 200
    logged = _slow_events(events)
    assert logged, "with the threshold effectively at zero the router must report its own response"
    assert logged[0]["path"] == "/healthz"


def test_the_threshold_is_a_runtime_knob():
    """The Settings page and PUT /admin/api/v1/settings can move it, and 0 is a valid value."""
    assert "slow_response_log_ms" in RUNTIME_SETTINGS
    typ, low, high = RUNTIME_SETTINGS["slow_response_log_ms"]
    assert typ is float
    assert low == 0.0, "0 must be accepted: that is how the guard is turned off"
    assert high is not None and high > 0


def test_the_default_threshold_leaves_normal_pages_alone(monkeypatch):
    """The shipped default must not make the live pages noisy: they measured 4–95 ms (#221)."""
    assert get_settings().slow_response_log_ms == 300.0
    with TestClient(router_app) as c, capture_logs() as events:
        for path in ("/healthz", "/readyz", "/login"):
            assert c.get(path).status_code == 200
    assert not _slow_events(events)
