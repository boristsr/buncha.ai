"""Pre-first-byte failover accounting and bounded backoff (#104; stream twins #126).

The 2026-10-20 soak made non-stream client traffic look like transport failures, but the
audit (see #104) showed the router already fails over *before the first byte* when an
engine 5xx's or refuses the request: what was missing was (a) evidence — per-attempt
requestlog rows proving the rescue — and (b) a bounded pause between attempts so a
retry lands seconds later, not microseconds later (`failover_backoff_s`).

The soak's 1:1 client failures were single-candidate models: with no second server,
failover has nowhere to go. These tests always give the request a real second candidate
and assert the rescue, the rows, and the backoff bounds.

#126 adds `stream: true` twins of each non-stream assertion: the rescue, the pause, the
passthrough and the transport-error accounting must hold identically at the pre-first-delta
boundary, where a stream client could otherwise be left half-served.

#512 changed *how the pause is measured*. The upper bounds here used to be whole-request wall
clock, which carries the candidate walk, admission, the engine round trip and the client's own
round trip: it crossed its ceiling on a machine still busy with the simulated-fleet files that run
just before this one, and a request that normally lands in ~0.1 s read as "paused anyway". The
pause is a router-side act between two dispatches, so it is now measured between the two engine
arrivals — see `_gaps`. Lower bounds stay as they were: a pause that ran cannot make them false.
"""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import os
import time
import uuid

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlmodel import select

import live_uvicorn
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app as router_app
from buncha_ai.models import ClientKey, ConnectMode, KeyPriority, RequestLog, Server, ServerModel, User
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.routing.log_writer import flush_logs
from buncha_ai.routing.metrics import _TRIP_FAILURES, metrics_registry
from buncha_ai.routing.pins import pin_table

# Long set (#354): 9.1 s measured — the tests wait on real router timers and stub-engine latency.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]


# --------------------------------------------------------------------------- settings / harness
@contextlib.contextmanager
def _settings(**overrides):
    s = get_settings()
    prev = {k: getattr(s, k) for k in overrides}
    for k, v in overrides.items():
        setattr(s, k, v)
    try:
        yield
    finally:
        for k, v in prev.items():
            setattr(s, k, v)


# Aliased to the helper that reads the port back from the socket uvicorn bound (#939): the servers a test
# needs are still started by the test, it just stops picking numbers nothing held afterwards.
_start = live_uvicorn.start
_shutdown = live_uvicorn.stop


async def _admin_id() -> int:
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return admin.id


async def _create_key(user_id: int) -> str:
    raw = generate_client_key()
    factory = get_session_factory()
    async with factory() as session:
        session.add(ClientKey(
            user_id=user_id, name="fo-key", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False,
        ))
        await session.commit()
    return raw


async def _create_server(
    owner_id: int, engine_port: int, *, max_concurrent: int = 2, name: str = "fo",
) -> int:
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=f"{name}-{engine_port}", connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", max_concurrent=max_concurrent,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    await discover_server(server_id)
    return server_id


async def _wait_models(server_id: int, timeout_s: float = 10.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    factory = get_session_factory()
    while loop.time() < deadline:
        async with factory() as session:
            rows = (await session.exec(
                select(ServerModel).where(ServerModel.server_id == server_id)
            )).all()
        if rows:
            return True
        await asyncio.sleep(0.05)
    return False


async def _log_rows(model: str) -> list[RequestLog]:
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model)
        )).all()
    return list(rows)


# --------------------------------------------------------------------------- engine mock
def _make_engine(
    model: str, served_by: str, hits: list[dict], *,
    fail: bool = False,        # every completion attempt -> instant engine 500
    slow_s: float = 0.0,
    stream_ok: bool = False,   # stream requests answered with a normal SSE flow
) -> FastAPI:
    app = FastAPI(openapi_url=None)

    @app.get("/v1/models")
    async def _models():
        return {"object": "list", "data": [{"id": model, "object": "model", "owned_by": "mock"}]}

    @app.post("/v1/chat/completions")
    async def _chat(request: Request):
        hits.append({"served_by": served_by, "at": time.monotonic()})
        body = await request.json()
        if fail:
            return JSONResponse(
                {"error": {"message": f"{served_by}-fail", "type": "server_error", "code": "engine_500"}},
                status_code=500,
            )
        if slow_s:
            await asyncio.sleep(slow_s)
        if body.get("stream") and stream_ok:
            async def _gen():
                yield b'data: {"choices":[{"delta":{"content":"Hello"}}]}\n\n'
                await asyncio.sleep(0.05)
                yield b'data: {"choices":[{"delta":{"content":" world"}}],"usage":{"prompt_tokens":1,"completion_tokens":2,"total_tokens":3}}\n\n'
                yield b"data: [DONE]\n\n"
            return StreamingResponse(_gen(), media_type="text/event-stream")
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:8]}", "object": "chat.completion",
            "created": int(time.time()), "model": model, "served_by": served_by,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    return app


async def _boot_two(model: str, spec_a: dict, spec_b: dict):
    """Router + two direct servers hosting the same model id. Server A is created first,
    so with everything else tied the deterministic rank tiebreak (server id) puts it
    first: it is the failing *first* attempt in every test here."""
    hits_a: list[dict] = []
    hits_b: list[dict] = []
    engine_a = await _start(_make_engine(model, "A", hits_a, **spec_a))
    port_a = engine_a.port
    engine_b = await _start(_make_engine(model, "B", hits_b, **spec_b))
    port_b = engine_b.port
    router = await _start(router_app)
    router_port = router.port
    admin_id = await _admin_id()
    key = await _create_key(admin_id)
    server_a = await _create_server(admin_id, port_a, name="foa")
    server_b = await _create_server(admin_id, port_b, name="fob")
    assert server_a < server_b
    assert await _wait_models(server_a) and await _wait_models(server_b)
    client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=30)
    return {
        "client": client, "key": key, "servers": (server_a, server_b), "hits": (hits_a, hits_b),
        "engines": (engine_a, engine_b), "router": router,
    }


async def _boot_one(model: str, spec: dict):
    """Router + one direct server hosting `model`; the sole-candidate shape #1111 refuses on."""
    hits: list[dict] = []
    engine = await _start(_make_engine(model, "A", hits, **spec))
    router = await _start(router_app)
    admin_id = await _admin_id()
    key = await _create_key(admin_id)
    server = await _create_server(admin_id, engine.port, name="fo-one")
    assert await _wait_models(server)
    client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{router.port}", timeout=30)
    return {
        "client": client, "key": key, "server": server, "hits": hits,
        "engine": engine, "router": router,
    }


async def _teardown_one(h) -> None:
    await h["client"].aclose()
    await _shutdown(h["engine"], h["router"])


async def _teardown(h) -> None:
    await h["client"].aclose()
    await _shutdown(*h["engines"], h["router"])


async def _chat(h, model: str) -> tuple[httpx.Response, float]:
    t0 = time.monotonic()
    r = await h["client"].post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {h['key']}"},
        json={"model": model, "messages": [{"role": "user", "content": "hello"}]},
    )
    return r, time.monotonic() - t0


async def _stream(h, model: str) -> tuple[int, str, str, float]:
    """Streaming twin of `_chat`: returns (status, content-type, full body, elapsed)."""
    t0 = time.monotonic()
    async with h["client"].stream(
        "POST", "/v1/chat/completions",
        headers={"Authorization": f"Bearer {h['key']}"},
        json={"model": model, "messages": [{"role": "user", "content": "hello"}], "stream": True},
    ) as r:
        status, ctype = r.status_code, r.headers.get("content-type", "")
        body = (await r.aread()).decode("utf-8", "replace")
    return status, ctype, body, time.monotonic() - t0


def _gaps(h) -> list[float]:
    """Seconds between consecutive attempts, timed at the engines (#512).

    Every test here boots its own two engines and sends exactly one request, so every recorded
    hit belongs to that request's attempt chain. Both mock engines are asyncio tasks in *this*
    process (`_start`), so their `time.monotonic()` stamps are comparable with each other and with
    the router's clock: arrival-to-arrival is the router's inter-attempt pause plus the first
    engine's handling time, and nothing client-side. A gap is therefore a measurement of the act
    the setting controls, where the whole-request clock was a proxy for it.

    A candidate whose listener is gone records no arrival at all, so this cannot see the pause
    before the first attempt after a transport error; those tests keep the wall-clock bound.
    """
    arrivals = sorted(hit["at"] for hits in h["hits"] for hit in hits)
    return [later - earlier for earlier, later in itertools.pairwise(arrivals)]


# --------------------------------------------------------------------------- non-stream rescue
async def test_nonstream_5xx_is_rescued_by_the_second_server_after_a_pause():
    """Engine A 500s the request; before the first byte reaches the client the router
    re-dispatches to B with a bounded pause, and both attempts are visible in the log."""
    model = f"fo-{uuid.uuid4().hex[:8]}"
    h = await _boot_two(model, {"fail": True}, {})
    try:
        with _settings(failover_backoff_s=0.4):
            r, elapsed = await _chat(h, model)
        assert r.status_code == 200 and r.json()["served_by"] == "B", r.text
        assert len(h["hits"][0]) == 1 and len(h["hits"][1]) == 1  # each engine attempted once
        assert _gaps(h) and _gaps(h)[0] >= 0.4, f"no bounded pause between attempts ({_gaps(h)})"
        assert elapsed >= _gaps(h)[0], "the pause ran after the first byte reached the client"
        rows = await _log_rows(model)
        assert [(row.server_id, row.status, row.error_class) for row in rows] == [
            (h["servers"][0], 500, "upstream_5xx"),   # attempt 1: the engine 500, logged
            (h["servers"][1], 200, None),             # attempt 2: the rescue, client saw only this
        ], [(row.server_id, row.status, row.error_class) for row in rows]
    finally:
        await _teardown(h)


async def test_failover_with_zero_backoff_skips_the_pause():
    """`failover_backoff_s=0` keeps the old microsecond-scale retry: the rescue still
    happens, without sleeping between attempts."""
    model = f"fo-{uuid.uuid4().hex[:8]}"
    h = await _boot_two(model, {"fail": True}, {})
    try:
        with _settings(failover_backoff_s=0.0):
            r, _elapsed = await _chat(h, model)
        assert r.status_code == 200 and r.json()["served_by"] == "B", r.text
        assert len(h["hits"][0]) == 1 and len(h["hits"][1]) == 1
        gaps = _gaps(h)
        assert len(gaps) == 1, gaps
        # The bound is the pause this setting is switched off from: 0.4 s in its twin test. A
        # dispatch-to-dispatch gap under a tenth of that can only mean no sleep ran.
        assert gaps[0] < 0.25, f"paused anyway ({gaps[0]:.3f}s between attempts)"
    finally:
        await _teardown(h)


async def test_both_servers_failing_passes_through_the_last_engines_answer():
    """No rescue possible: each candidate is attempted exactly once (no engine re-hits,
    no attempt past `candidates`), the last engine's 500 body reaches the client
    untouched, and only one backoff pause runs (between attempts, never after the last)."""
    model = f"fo-{uuid.uuid4().hex[:8]}"
    h = await _boot_two(model, {"fail": True}, {"fail": True})
    try:
        with _settings(failover_backoff_s=0.4):
            r, _elapsed = await _chat(h, model)
        assert r.status_code == 500, r.text
        assert "B-fail" in r.text  # passthrough of the last-attempted candidate's body
        assert len(h["hits"][0]) == 1 and len(h["hits"][1]) == 1  # each engine hit exactly once
        gaps = _gaps(h)
        # One gap, one pause's length: a second pause would need a third attempt, and a pause
        # after the last candidate would show as elapsed without a gap to match it.
        assert len(gaps) == 1, f"attempt count wrong: {gaps}"
        assert 0.4 <= gaps[0] < 0.8, f"pause count wrong ({gaps[0]:.3f}s between attempts)"
        rows = await _log_rows(model)
        assert [(row.server_id, row.status, row.error_class) for row in rows] == [
            (h["servers"][0], 500, "upstream_5xx"),
            (h["servers"][1], 500, "upstream_5xx"),
        ], [(row.server_id, row.status, row.error_class) for row in rows]
    finally:
        await _teardown(h)


# --------------------------------------------------------------------------- stream & transport
async def test_stream_failover_before_first_delta_rescues_to_the_streaming_engine():
    """A stream request whose first upstream answer is a 500 is re-dispatched before any
    delta reaches the client: the client sees a clean 200 SSE from B."""
    model = f"fo-{uuid.uuid4().hex[:8]}"
    h = await _boot_two(model, {"fail": True}, {"stream_ok": True})
    try:
        with _settings(failover_backoff_s=0.4):
            t0 = time.monotonic()
            async with h["client"].stream(
                "POST", "/v1/chat/completions",
                headers={"Authorization": f"Bearer {h['key']}"},
                json={"model": model, "messages": [{"role": "user", "content": "hello"}],
                      "stream": True},
            ) as r:
                assert r.status_code == 200, r.status_code
                body = (await r.aread()).decode()
                elapsed = time.monotonic() - t0
        assert "Hello" in body and "[DONE]" in body, body
        assert len(h["hits"][0]) == 1 and len(h["hits"][1]) == 1
        assert _gaps(h) and _gaps(h)[0] >= 0.4, f"no bounded pause between attempts ({_gaps(h)})"
        assert elapsed >= _gaps(h)[0], "the pause ran after the first delta reached the client"
        rows = await _log_rows(model)
        assert [(row.server_id, row.status, row.error_class) for row in rows] == [
            (h["servers"][0], 500, "upstream_5xx"),
            (h["servers"][1], 200, None),
        ], [(row.server_id, row.status, row.error_class) for row in rows]
    finally:
        await _teardown(h)


async def test_transport_error_attempt_is_looked_up_and_rescued_with_a_pause():
    """Engine refuses the connection outright: the attempt is recorded (status 0 /
    transport_error), the backoff pauses before the next candidate, and B answers 200."""
    model = f"fo-{uuid.uuid4().hex[:8]}"
    h = await _boot_two(model, {}, {})
    try:
        await _shutdown(*h["engines"][:1])  # A was discovered online, then its engine dies
        with _settings(failover_backoff_s=0.4):
            r, elapsed = await _chat(h, model)
        assert r.status_code == 200 and r.json()["served_by"] == "B", r.text
        # Wall clock, deliberately: a candidate whose listener is gone records no arrival, so
        # `_gaps` has nothing to measure the pause against here. The bound is a lower one, which
        # #512 leaves alone — a pause that ran cannot make it false.
        assert elapsed >= 0.4, f"no bounded pause between attempts ({elapsed:.3f}s)"
        rows = await _log_rows(model)
        assert [(row.server_id, row.status, row.error_class) for row in rows] == [
            (h["servers"][0], 0, "transport_error"),
            (h["servers"][1], 200, None),
        ], [(row.server_id, row.status, row.error_class) for row in rows]
    finally:
        await _teardown(h)


# --------------------------------------------------------------------------- stream twins (#126)
async def test_stream_zero_backoff_skips_the_pause():
    """Stream twin of the zero-backoff rescue: with `failover_backoff_s=0` the stream attempt is
    re-dispatched without pause and the client still receives a clean 200 SSE from B."""
    model = f"fo-{uuid.uuid4().hex[:8]}"
    h = await _boot_two(model, {"fail": True}, {"stream_ok": True})
    try:
        with _settings(failover_backoff_s=0.0):
            status, ctype, body, _elapsed = await _stream(h, model)
        assert status == 200 and "text/event-stream" in ctype, (status, ctype)
        assert "Hello" in body and "[DONE]" in body, body
        assert len(h["hits"][0]) == 1 and len(h["hits"][1]) == 1
        gaps = _gaps(h)
        assert len(gaps) == 1, gaps
        assert gaps[0] < 0.25, f"paused anyway ({gaps[0]:.3f}s between attempts)"
    finally:
        await _teardown(h)


async def test_stream_both_servers_failing_passes_through_the_last_answer():
    """Stream twin of the double-failure passthrough: no rescue exists, the SSE never begins, and
    the last-attempted engine's 500 body reaches the client as a plain error envelope — with
    exactly one pause between the two attempts."""
    model = f"fo-{uuid.uuid4().hex[:8]}"
    h = await _boot_two(model, {"fail": True}, {"fail": True})
    try:
        with _settings(failover_backoff_s=0.4):
            status, ctype, body, _elapsed = await _stream(h, model)
        assert status == 500, body
        assert "event-stream" not in ctype  # the failure lands pre-delta, never mid-stream
        assert "B-fail" in body  # passthrough of the last-attempted candidate's body
        assert len(h["hits"][0]) == 1 and len(h["hits"][1]) == 1
        gaps = _gaps(h)
        assert len(gaps) == 1, f"attempt count wrong: {gaps}"
        assert 0.4 <= gaps[0] < 0.8, f"pause count wrong ({gaps[0]:.3f}s between attempts)"
        rows = await _log_rows(model)
        assert [(row.server_id, row.status, row.error_class) for row in rows] == [
            (h["servers"][0], 500, "upstream_5xx"),
            (h["servers"][1], 500, "upstream_5xx"),
        ], [(row.server_id, row.status, row.error_class) for row in rows]
    finally:
        await _teardown(h)


async def test_stream_transport_error_attempt_is_rescued_with_a_pause():
    """Stream twin of the transport-error rescue: engine A's listener is gone before the attempt,
    the stream attempt records status 0 / transport_error, and B answers a clean 200 SSE after a
    bounded pause — a dead candidate never leaves a stream request half-open."""
    model = f"fo-{uuid.uuid4().hex[:8]}"
    h = await _boot_two(model, {}, {"stream_ok": True})
    try:
        await _shutdown(*h["engines"][:1])  # A was discovered online, then its engine dies
        with _settings(failover_backoff_s=0.4):
            status, ctype, body, elapsed = await _stream(h, model)
        assert status == 200 and "text/event-stream" in ctype, (status, ctype)
        assert "Hello" in body and "[DONE]" in body, body
        # Wall clock for the same reason as the non-stream twin: engine A's listener is gone
        # before the attempt, so no arrival exists to measure the pause from.
        assert elapsed >= 0.4, f"no bounded pause between attempts ({elapsed:.3f}s)"
        rows = await _log_rows(model)
        assert [(row.server_id, row.status, row.error_class) for row in rows] == [
            (h["servers"][0], 0, "transport_error"),
            (h["servers"][1], 200, None),
        ], [(row.server_id, row.status, row.error_class) for row in rows]
    finally:
        await _teardown(h)


async def test_an_engine_that_fails_every_completion_stops_being_the_first_attempt():
    """#556 option A end to end: the request path's own failures move real routing.

    Everything above this line is about *one* failed attempt and the rescue that follows it. This is about
    the pattern that follows the rescue — the same dead candidate chosen again, and again, on every
    request. #556's hour was 205 dispatches and 150 failures against one machine that answered every
    health probe, so neither #32's backoff window nor eligibility's `degraded` mark ever appeared;
    `routing/reachability.py`'s trip is the fact that did. The trip's own rules — the threshold, the
    escalation, what `count=False` means — are pinned in `tests/test_engine_trip.py`. What this test
    proves is the wiring: that a failure recorded by `_record_failure` reaches the ordering that decides
    the *next* dispatch.

    Engine A 500s every completion; B answers. Three requests reach A and are rescued by B; the trip
    opens on the third; the next two answer from B **without attempting A at all**. Then the control:
    A's runtime is seeded with successes — which is what a recovery looks like to the ordering, and what
    clears a trip — and A is attempted again.

    Two things are held constant so the test measures the trip and not an accident:

    * **The throughput, latency and error weights are zeroed.** They are not neutral in this harness, and
      the reason is #556's own: a dead engine's failure arrives in about 2 ms, which a latency term reads
      as a *fast* machine, while the error term drags the same machine the other way — in a measured run
      here, one failure was enough for the error term to win, and that would have made the assertion below
      true with or without the trip. With those three weights off, free slots are the only thing
      separating the two machines, so the only way the walk can stop choosing A is that A was credited no
      room to start.
    * **Pins are cleared between requests.** §6.4's pin would move every follow-up to B after the first
      rescue, and then "A was not tried" would be true with or without the trip — a confound this file's
      other tests do not have, because each of them sends exactly one request.
    """
    model = f"fo-trip-{uuid.uuid4().hex[:8]}"
    with _settings(score_w_tps=0.0, score_w_lat=0.0, score_w_err=0.0):
        h = await _boot_two(model, {"fail": True}, {})
        try:
            server_a = h["servers"][0]
            hits_a, hits_b = h["hits"]

            for _ in range(_TRIP_FAILURES):
                pin_table.clear()
                resp, _ = await _chat(h, model)
                assert resp.status_code == 200, resp.text
            assert len(hits_a) == _TRIP_FAILURES, (
                "engine A stopped being the first attempt before its trip opened, so the assertion below "
                "would not be measuring the trip")
            assert len(hits_b) >= _TRIP_FAILURES
            assert metrics_registry.get(server_a).engine_tripped(), (
                "the dispatch path's counted failures never reached the state the ordering reads")

            for _ in range(2):
                pin_table.clear()
                resp, _ = await _chat(h, model)
                assert resp.status_code == 200, resp.text
            assert len(hits_a) == _TRIP_FAILURES, (
                "a tripped engine was dispatched again while a healthy one was free to answer")
            assert len(hits_b) >= _TRIP_FAILURES + 2

            # Control: the machine serves again (its runtime says so, which is all the ordering can see),
            # the trip clears, and A is worth trying again — with an error window worse than the one it
            # was being chosen behind, so what stopped it cannot have been the error rate.
            rt = metrics_registry.get(server_a)
            assert rt.trip_until is not None
            for _ in range(10):
                rt.update(latency_ms=100.0, tps=20.0, ok=True)
            assert not rt.engine_tripped()
            pin_table.clear()
            resp, _ = await _chat(h, model)
            assert resp.status_code == 200, resp.text
            assert len(hits_a) == _TRIP_FAILURES + 1, (
                "A was still not attempted with its trip cleared: something other than the trip is moving "
                "traffic off it, and this test has stopped proving anything")
        finally:
            await _teardown(h)


async def test_a_sole_candidate_inside_its_trip_gets_a_fast_refusal_then_a_retest_after_expiry():
    """#1111 amends #556: an open trip hard-excludes the machine, even when it is the only candidate.

    Three 500s open the trip. The fourth request is refused with the #32 `model_unavailable` shape and
    the trip's remaining time as `Retry-After`, writes a null-server refusal row naming the machine as
    `tripped` in the admission note, and does not touch the engine at all. When the deadline expires the
    next request is the re-test and reaches the engine again.
    """
    model = f"fo-sole-trip-{uuid.uuid4().hex[:8]}"
    h = await _boot_one(model, {"fail": True})
    try:
        with _settings(score_w_tps=0.0, score_w_lat=0.0, score_w_err=0.0):
            server_id = h["server"]
            for _ in range(_TRIP_FAILURES):
                resp, _ = await _chat(h, model)
                assert resp.status_code == 500, resp.text
            assert len(h["hits"]) == _TRIP_FAILURES
            rt = metrics_registry.get(server_id)
            assert rt.engine_tripped()

            resp, elapsed = await _chat(h, model)
            assert resp.status_code == 503, resp.text
            body = resp.json()["error"]
            assert body["code"] == "model_unavailable", body
            retry_after = int(resp.headers["retry-after"])
            assert 1 <= retry_after <= 30, retry_after
            assert len(h["hits"]) == _TRIP_FAILURES, "a tripped sole candidate was dispatched anyway"
            assert elapsed < 2.0, f"the fast refusal took {elapsed:.2f}s"

            rows = await _log_rows(model)
            refusal = [row for row in rows if row.error_class == "model_unavailable"]
            assert len(refusal) == 1, [(row.status, row.error_class) for row in rows]
            assert refusal[0].server_id is None and refusal[0].status == 503
            assert refusal[0].admission_note == f"{server_id}:tripped"

            # Expiry is the re-test: the next request reaches the engine, fails, and re-opens a
            # doubled trip rather than refusing forever.
            rt.trip_until = time.monotonic() - 1.0
            resp, _ = await _chat(h, model)
            assert resp.status_code == 500, resp.text
            assert len(h["hits"]) == _TRIP_FAILURES + 1
            assert rt.trip_cycles == 2
    finally:
        await _teardown_one(h)


async def test_a_healthy_peer_still_serves_when_the_other_machine_is_tripped():
    """The breaker drops the failing candidate before its slot; the healthy peer is served as before."""
    model = f"fo-peer-trip-{uuid.uuid4().hex[:8]}"
    with _settings(score_w_tps=0.0, score_w_lat=0.0, score_w_err=0.0):
        h = await _boot_two(model, {"fail": True}, {})
        try:
            server_a = h["servers"][0]
            for _ in range(_TRIP_FAILURES):
                pin_table.clear()
                resp, _ = await _chat(h, model)
                assert resp.status_code == 200, resp.text
            assert metrics_registry.get(server_a).engine_tripped()
            assert len(h["hits"][0]) == _TRIP_FAILURES
            pin_table.clear()
            resp, _ = await _chat(h, model)
            assert resp.status_code == 200 and resp.json()["served_by"] == "B", resp.text
            assert len(h["hits"][0]) == _TRIP_FAILURES, "the tripped machine was attempted again"
            assert len(h["hits"][1]) >= _TRIP_FAILURES + 1
        finally:
            await _teardown(h)


async def test_a_healthy_probe_between_two_failures_does_not_hide_the_third():
    """A probe that answers `/models` must not reset an unopened streak between inference failures."""
    model = f"fo-probe-streak-{uuid.uuid4().hex[:8]}"
    with _settings(score_w_tps=0.0, score_w_lat=0.0, score_w_err=0.0):
        h = await _boot_two(model, {"fail": True}, {})
        try:
            server_a = h["servers"][0]
            rt = metrics_registry.get(server_a)
            for _ in range(_TRIP_FAILURES - 1):
                pin_table.clear()
                resp, _ = await _chat(h, model)
                assert resp.status_code == 200, resp.text
            assert rt.fail_streak == _TRIP_FAILURES - 1
            assert await discover_server(server_a)
            assert not rt.engine_tripped()
            assert rt.fail_streak == _TRIP_FAILURES - 1, (
                "a healthy probe erased the unopened inference-failure streak")
            pin_table.clear()
            resp, _ = await _chat(h, model)
            assert resp.status_code == 200, resp.text
            assert rt.engine_tripped(), "two failures + healthy probe + one failure did not trip"
            assert len(h["hits"][0]) == _TRIP_FAILURES
        finally:
            await _teardown(h)


async def test_a_successful_health_probe_clears_the_trip_so_the_machine_is_retried():
    """A probe that answers models recovers the machine before the trip deadline (#1111)."""
    model = f"fo-probe-trip-{uuid.uuid4().hex[:8]}"
    with _settings(score_w_tps=0.0, score_w_lat=0.0, score_w_err=0.0):
        h = await _boot_two(model, {"fail": True}, {})
        try:
            server_a = h["servers"][0]
            for _ in range(_TRIP_FAILURES):
                pin_table.clear()
                resp, _ = await _chat(h, model)
                assert resp.status_code == 200, resp.text
            rt = metrics_registry.get(server_a)
            assert rt.engine_tripped()

            assert await discover_server(server_a)
            assert not rt.engine_tripped(), "a successful probe did not clear the engine trip"

            pin_table.clear()
            resp, _ = await _chat(h, model)
            assert resp.status_code == 200 and resp.json()["served_by"] == "B", resp.text
            assert len(h["hits"][0]) == _TRIP_FAILURES + 1, (
                "the machine was not retried after its probe cleared the trip")
        finally:
            await _teardown(h)
