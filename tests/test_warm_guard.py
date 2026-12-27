"""Warm-handoff guard on single-model servers (#103).

Mock engines here behave like a one-resident-model engine (LM Studio / ollama / llama.cpp
on a JIT): loading a model takes time, and during the swap window the engine refuses
*every* completion attempt in a few milliseconds — the 2026-10-20 2080ti soak signature
(951 × 500 at ~11 ms). The guard's contract: client traffic never lands inside that
window; an internal 1-token probe (or a native-state read) carries the engine through
the load instead.

Coverage: Tier 1 native-state admission (lmstudio `/api/v0/models`, ollama `/api/ps`),
Tier 2 probing on opaque engines, verdict policy for probe answers (2xx / slow 4xx /
fast 4xx / 5xx), warmth invalidation on model swap, Tier 3 demotion after an instant
upstream 5xx, the `model_warming` 503 + Retry-After when every candidate is gated, and
the scheduler-level probing gate + pin-headroom rule (#122) that keeps queue grants from
re-entering the swap window, the engine-wide single-flight probe gate (#180) that
stops two cold models' probes from colliding in one swap window, and the busy-vs-broken
probe-cooldown split (#181). #312 adds the load-failure memory: a load that spent real time failing —
a slow probe, or a wait out of a load the engine reported as `loading` — is remembered for
`warm_cooldown_s`, the requests behind it are refused `model_load_failed` + Retry-After before a slot
is taken and without a second engine round trip, an instant swap-signature refusal is *not*
remembered, and both re-asking the engine and the model row proving residency end the memory.
Embeddings ride the same gate
(#154), and the window the gate spends carrying an engine through a load is recorded on the attempt row
as `warm_gate_ms` (#211) — outside `latency_ms`, and NULL on any attempt where the gate did not run.

#226: engine, router and client all run on one event loop in this process, so a CPU-saturated
machine delays every hop equally. Sequences here are therefore established by rendezvous — a load
parked on an event until the test releases it — and by explicit settings with headroom, never by a
wall-clock window: a scheduling stall of the size a loaded box produces (B6's own signature) would
otherwise read as an engine verdict or reorder a request that was only waiting for the loop.
Under that saturation the reproduction also caught a product race: a request queued behind a load
and granted on the drain was admitted by the cached native read that predates the swap, dispatching
real traffic into the window the gate exists to shield — `warmth` now forgets a cached `LOADED`
for any model its own swap inference or Tier-3 demote says left the engine.
"""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
import time
import uuid

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlmodel import select

import live_uvicorn
from buncha_ai import settings_catalog
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app as router_app
from buncha_ai.models import (
    ClientKey,
    ConnectMode,
    EngineType,
    KeyPriority,
    ModelStatus,
    RequestLog,
    Server,
    ServerModel,
    ShareScope,
    User,
)
from buncha_ai.monitor import analytics
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.proxy.router import _pin_has_capacity
from buncha_ai.routing import warmth
from buncha_ai.routing.log_writer import flush_logs
from buncha_ai.routing.scheduler import QueueEntry, ServerScheduler, scheduler_registry
from buncha_ai.routing.startability import START_HELD, START_QUIET, START_RESIDENT
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import RUNTIME_SETTINGS

# Long set (#354): 34.6 s measured — each test pays real argon2 hashes and waits on real router timers.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
DEAD_ENGINE = "http://127.0.0.1:59999"

LOADED, LOADING, NOT_LOADED = "loaded", "loading", "not-loaded"


# --------------------------------------------------------------------------- settings / harness
@contextlib.contextmanager
def _settings(**overrides):
    """Override live settings on the cached instance (restored afterwards)."""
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
            user_id=user_id, name="warm-key", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False,
        ))
        await session.commit()
    return raw


async def _create_server(
    owner_id: int, engine_port: int, *, max_concurrent: int = 1, single_model_mode: bool = True,
) -> int:
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=f"warm-{engine_port}", connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", max_concurrent=max_concurrent,
            single_model_mode=single_model_mode,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    await discover_server(server_id)
    return server_id


async def _wait_models(server_id: int, timeout_s: float = 30.0) -> bool:
    """Hang guard for discovery, not a timing assertion (#226): under suite load the health check
    and model listing share the starved loop with everything else, and a 10 s bound turned a slow
    boot into a failed test that had nothing to do with the warm guard."""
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


async def _boot(engine_app: FastAPI, *, max_concurrent: int = 2, single_model_mode: bool = True):
    """Engine + router + key + server (discovered), plus a chat client."""
    warmth.reset()
    engine = await _start(engine_app)
    engine_port = engine.port
    router = await _start(router_app)
    router_port = router.port
    admin_id = await _admin_id()
    key = await _create_key(admin_id)
    server_id = await _create_server(
        admin_id, engine_port, max_concurrent=max_concurrent, single_model_mode=single_model_mode
    )
    assert await _wait_models(server_id)
    client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=30)
    return engine, router, key, server_id, client


async def _teardown(client: httpx.AsyncClient, *pairs) -> None:
    await client.aclose()
    await _shutdown(*pairs)


async def _chat(client: httpx.AsyncClient, key: str, model: str) -> httpx.Response:
    return await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "messages": [{"role": "user", "content": "hello"}]},
    )


async def _embed(client: httpx.AsyncClient, key: str, model: str) -> httpx.Response:
    # Real client traffic must not look like the router's internal warm-up payload
    # (`input: "warmup"`) — same discipline as the chat helper's content.
    return await client.post(
        "/v1/embeddings",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "input": "hello"},
    )


async def _log_rows(model: str) -> list[RequestLog]:
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model)
        )).all()
    return list(rows)


def _kinds(events: list[tuple[str, str, int]]) -> list[tuple[str, str]]:
    return [(model, kind) for model, kind, _ in events]


# --------------------------------------------------------------------------- JIT engine mock
def _make_jit_engine(
    loads: dict[str, float],                 # model -> load time (seconds)
    events: list[tuple[str, str, int]],      # records (model, probe|real, engine status)
    *,
    kind: str = "opaque",                    # "lmstudio" | "ollama" | "opaque"
    initial_loaded: set[str] | None = None,  # models resident at engine start
    external: dict[str, float | None] | None = None,  # model -> secs (load starts on first
    # native read; None = wedged loading forever),
    probe_override: tuple[int, float, bool] | None = None,  # every probe -> (status, delay, load_after)
    abort_first: set[str] | None = None,     # first probe load is aborted right after it
    # "succeeds" (2080ti behavior: warm verdict, cold engine)
    serve_cold_real: bool = False,           # real traffic JIT-loads instead of refusing
    busy_probe_refusal: bool = False,        # a mid-swap engine refuses every new request,
    # probes included, in milliseconds — the B6 probe-vs-probe collision signature (#180)
    park_load: dict[str, asyncio.Event] | None = None,  # model -> gate: that model's load opens
    # only when the test releases it, so "a load is in flight" is a fact the test controls rather
    # than a duration it hopes the machine respects (#226)
    park_entered: asyncio.Event | None = None,  # signalled the moment a parked load begins, so a
    # test can dispatch alongside it without racing a sleep for the probe's arrival
) -> FastAPI:
    """Mock single-resident-model engine. `is_probe` is decided by the router's internal
    1-token warmup payload (`_warm_probe_body` in proxy/router.py): content "warmup"
    with max_tokens 1 — real client traffic in these tests never looks like that."""
    states: dict[str, str] = dict.fromkeys(loads, NOT_LOADED)
    for m in (initial_loaded or ()):
        states[m] = LOADED
    external_secs = dict(external or {})
    for m in external_secs:
        states[m] = LOADING  # the engine is already mid-swap before the router ever looks
    external_until: dict[str, float] = {}
    aborts = set(abort_first or ())
    parks = dict(park_load or {})
    resident: str | None = next(iter(initial_loaded), None) if initial_loaded else None
    load_lock = asyncio.Lock()

    def _load(model: str) -> None:
        nonlocal resident
        if resident and resident != model:
            states[resident] = NOT_LOADED  # single-model engine: swap evicts the previous model
        states[model] = LOADED
        resident = model

    def _refuse(model: str) -> JSONResponse:
        # The swap-window signature: refusal with ~0 latency while the model is cold.
        return JSONResponse(
            {"error": {"message": f"model '{model}' is loading", "type": "server_error",
                       "code": "model_loading"}},
            status_code=500,
        )

    def _completion(model: str) -> dict:
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:8]}", "object": "chat.completion",
            "created": int(time.time()), "model": model, "served_by": "jit",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    def _embed_payload(model: str) -> dict:
        return {
            "object": "list", "model": model, "served_by": "jit",
            "data": [{"object": "embedding", "embedding": [0.1, 0.2, 0.3], "index": 0}],
            "usage": {"prompt_tokens": 1, "total_tokens": 1},
        }

    def _external_tick() -> None:
        now = time.monotonic()
        for m, secs in external_secs.items():
            if secs is None:
                continue  # wedged load: never completes, engine keeps reporting "loading"
            if m not in external_until:
                external_until[m] = now + secs  # the load starts when the router first looks
            elif states[m] == LOADING and external_until[m] <= now:
                _load(m)

    app = FastAPI(openapi_url=None)

    @app.get("/v1/models")
    async def _models():  # OpenAI listing: no state fields (like real LM Studio)
        return {"object": "list", "data": [{"id": m, "object": "model", "owned_by": "mock"}
                                           for m in loads]}

    # Engine fingerprint markers are gated by `kind`: exposing them unconditionally makes
    # the fingerprinter classify every mock as ollama (it checks /api/version first) and
    # Tier 1 then reads the wrong native API.
    @app.get("/api/v0/models")  # LM Studio native API: per-model `state`
    async def _native_models():
        if kind != "lmstudio":
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        _external_tick()
        return {"data": [{"id": m, "type": "llm", "state": states[m], "publisher": "mock",
                          "max_context_length": 4096} for m in loads]}

    @app.get("/api/version")  # ollama marker for the fingerprinter
    async def _version():
        if kind != "ollama":
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        return {"version": "0.0.0-mock"}

    @app.get("/api/ps")  # ollama residency list
    async def _ps():
        if kind != "ollama":
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        _external_tick()
        return {"models": ([{"model": resident}] if resident else [])}

    @app.post("/v1/chat/completions")
    async def _chat(request: Request):
        nonlocal resident
        body = await request.json()
        model = str(body.get("model") or "")
        msgs = body.get("messages") or []
        is_probe = body.get("max_tokens") == 1 and bool(msgs) and msgs[0].get("content") == "warmup"
        if model not in states:
            return JSONResponse(
                {"error": {"message": f"model {model} not found", "type": "invalid_request_error"}},
                status_code=404,
            )
        if is_probe and probe_override is not None:
            status, delay, load_after = probe_override
            await asyncio.sleep(delay)
            if load_after:
                _load(model)
            events.append((model, "probe", status))
            return JSONResponse(
                {"error": {"message": "probe rejected", "type": "invalid_request_error"}},
                status_code=status,
            )
        if is_probe and busy_probe_refusal and any(s == LOADING for s in states.values()):
            # The engine is already swapping for another request: a probe arriving now is
            # the B6 collision — refused in milliseconds instead of carried through.
            events.append((model, "probe", 500))
            return _refuse(model)
        if states[model] == LOADING:
            until = external_until.get(model)
            if not is_probe:
                events.append((model, "real", 500))
                return _refuse(model)
            if until is None:  # wedged load: a probe cannot complete it either
                events.append((model, "probe", 500))
                return _refuse(model)
            await asyncio.sleep(max(0.0, until - time.monotonic()))
            _load(model)
            events.append((model, "probe", 200))
            return _completion(model)
        if states[model] == NOT_LOADED:
            if not is_probe and not serve_cold_real:
                events.append((model, "real", 500))
                return _refuse(model)
            lied = False
            async with load_lock:
                if states[model] == NOT_LOADED:
                    states[model] = LOADING
                    park = parks.get(model)
                    if park is not None:  # the load stays open until the test releases it (#226)
                        if park_entered is not None:
                            park_entered.set()
                        await park.wait()
                    await asyncio.sleep(loads[model])
                    _load(model)
                    if model in aborts:  # reports ready, then aborts the load anyway
                        aborts.discard(model)
                        states[model] = NOT_LOADED
                        resident = None
                        lied = is_probe
            status = 200 if states[model] == LOADED or lied else 500
            events.append((model, "probe" if is_probe else "real", status))
            return _completion(model) if status == 200 else _refuse(model)
        await asyncio.sleep(0.02)  # resident model: fast answer
        events.append((model, "probe" if is_probe else "real", 200))
        return _completion(model)

    @app.post("/v1/embeddings")  # #154: embeddings ride the same warm gate as chat
    async def _embeddings(request: Request):
        nonlocal resident
        body = await request.json()
        model = str(body.get("model") or "")
        is_probe = body.get("input") == "warmup"  # _warm_probe_body's minimal payload
        if model not in states:
            return JSONResponse(
                {"error": {"message": f"model {model} not found", "type": "invalid_request_error"}},
                status_code=404,
            )
        if "input" not in body:
            # #310's route battery asks this path with a resident model id and no `input`, and every
            # engine measured answers this sentence before anything resolves — a probe is not served
            # traffic, so it is not recorded. Serving an embedding here would make the mock answer a
            # probe like an engine that generates, which is the shape these tests exist to exclude.
            return JSONResponse({"error": "'input' field is required"}, status_code=400)
        if states[model] == LOADING:
            until = external_until.get(model)
            if not is_probe:
                events.append((model, "real", 500))
                return _refuse(model)
            if until is None:  # wedged load: a probe cannot complete it either
                events.append((model, "probe", 500))
                return _refuse(model)
            await asyncio.sleep(max(0.0, until - time.monotonic()))
            _load(model)
            events.append((model, "probe", 200))
            return _embed_payload(model)
        if states[model] == NOT_LOADED:
            if not is_probe and not serve_cold_real:
                events.append((model, "real", 500))
                return _refuse(model)
            async with load_lock:
                if states[model] == NOT_LOADED:
                    states[model] = LOADING
                    await asyncio.sleep(loads[model])
                    _load(model)
            status = 200 if states[model] == LOADED else 500
            events.append((model, "probe" if is_probe else "real", status))
            return _embed_payload(model) if status == 200 else _refuse(model)
        await asyncio.sleep(0.02)  # resident model: fast answer
        events.append((model, "probe" if is_probe else "real", 200))
        return _embed_payload(model)

    return app


# --------------------------------------------------------------------------- Tier 1: native state
async def test_native_cold_model_is_probed_real_traffic_never_hits_swap_window():
    """LM Studio-like server: native state says not-loaded → the router probes (carrying
    the engine through the load) before it dispatches the client's real request."""
    uid = uuid.uuid4().hex[:8]
    m_a, m_b = f"lms-a-{uid}", f"lms-b-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine({m_a: 0.4, m_b: 0.45}, events, kind="lmstudio")
    engine, router, key, _sid, client = await _boot(engine_app)
    try:
        # `model_lease_idle_release_s: 0` because #400 would hold the second request in the queue for the
        # quiet period before it ever reached the gate — and what this test pins is the probe carrying
        # each load, which is the guard's own downstream path, not the guard.
        with _settings(model_lease_idle_release_s=0.0):
            r_b = await _chat(client, key, m_b)
            r_a = await _chat(client, key, m_a)
            assert r_b.status_code == 200 and r_a.status_code == 200, (r_b.text, r_a.text)
        assert _kinds(events) == [
            (m_b, "probe"), (m_b, "real"),   # first arrival for B: probe carries the load
            (m_a, "probe"), (m_a, "real"),   # swap to A: same protection
        ], events
        assert all(status < 500 for _, _, status in events), events  # window never saw client traffic
    finally:
        await _teardown(client, engine, router)


async def test_native_loading_state_is_polled_not_probed():
    """Engine already mid-swap: the router waits on the native state instead of poking
    the swap window with a probe; the engine only ever sees the real request."""
    uid = uuid.uuid4().hex[:8]
    m_b = f"lmsload-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine({m_b: 0.6}, events, kind="lmstudio", external={m_b: 1.2})
    engine, router, key, _sid, client = await _boot(engine_app)
    try:
        with _settings(warm_state_cache_s=0.3):
            r = await _chat(client, key, m_b)
        assert r.status_code == 200, r.text
        assert events == [(m_b, "real", 200)], events  # zero probes: pure state polling
    finally:
        await _teardown(client, engine, router)


async def test_stuck_load_times_out_to_503_model_warming_without_touching_engine():
    """A wedged load (2080ti aborts) must not stall the request forever: after
    `warm_wait_timeout_s` of polling the client gets 503 `model_warming` + Retry-After,
    and — no engine attempt, so no attempt row — but the refusal itself is logged as one
    null-server row (#133)."""
    uid = uuid.uuid4().hex[:8]
    m_b = f"lmsstuck-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine({m_b: 0.6}, events, kind="lmstudio", external={m_b: None})
    engine, router, key, _sid, client = await _boot(engine_app)
    try:
        with _settings(warm_state_cache_s=0.3, warm_wait_timeout_s=0.6):
            r = await _chat(client, key, m_b)
        assert r.status_code == 503, r.text
        assert r.json()["error"]["code"] == "model_warming"
        assert int(r.headers["retry-after"]) >= 1
        assert events == []                 # the engine was never handed a completion request
        rows = await _log_rows(m_b)         # #133: the gate skip leaves no attempt row; the
        assert [(r.status, r.error_class, r.server_id) for r in rows] == [
            (503, "model_warming", None),   # refusal does leave exactly one null-server row
        ], [(r.status, r.error_class, r.server_id) for r in rows]
    finally:
        await _teardown(client, engine, router)


async def test_stream_request_to_a_wedged_warm_model_is_refused_before_any_delta():
    """#126 stream twin: the warm guard gates admission, not transport — a `stream: true` request
    against a wedged-warming model gets the same 503 `model_warming` + Retry-After envelope, the
    SSE never begins, and the engine is still never attempted."""
    uid = uuid.uuid4().hex[:8]
    m_b = f"lmsstuck-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine({m_b: 0.6}, events, kind="lmstudio", external={m_b: None})
    engine, router, key, _sid, client = await _boot(engine_app)
    try:
        with _settings(warm_state_cache_s=0.3, warm_wait_timeout_s=0.6):
            async with client.stream(
                "POST", "/v1/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={"model": m_b, "messages": [{"role": "user", "content": "hello"}], "stream": True},
            ) as r:
                status, ctype = r.status_code, r.headers.get("content-type", "")
                body = (await r.aread()).decode("utf-8", "replace")
        assert status == 503, body
        assert json.loads(body)["error"]["code"] == "model_warming"
        assert "event-stream" not in ctype      # admission refused: the SSE stream was never opened
        assert int(r.headers.get("retry-after", "0")) >= 1
        assert events == []                     # the engine was never handed a completion request
        rows = await _log_rows(m_b)             # #133: same admission-refusal rule on the stream
        assert [(r.status, r.error_class, r.server_id) for r in rows] == [
            (503, "model_warming", None),       # transport: refusal is a row, the skip is not
        ], [(r.status, r.error_class, r.server_id) for r in rows]
    finally:
        await _teardown(client, engine, router)


async def test_ollama_residency_is_read_from_api_ps():
    """Tier 1 for ollama: `/api/ps` lists the resident model — no probe for it; a model
    absent from `/api/ps` is probed."""
    uid = uuid.uuid4().hex[:8]
    m_1, m_2 = f"ollama-1-{uid}", f"ollama-2-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine(
        {m_1: 0.3, m_2: 0.3}, events, kind="ollama", initial_loaded={m_1}
    )
    engine, router, key, _sid, client = await _boot(engine_app)
    try:
        # #400's quiet period is off here for the same reason as the native-cold test above: this one
        # pins which read answers "is it resident", and a second-model arrival would otherwise queue
        # behind the quiet clock before the router ever asked the engine.
        with _settings(model_lease_idle_release_s=0.0):
            r1 = await _chat(client, key, m_1)
            r2 = await _chat(client, key, m_2)
            assert r1.status_code == 200 and r2.status_code == 200, (r1.text, r2.text)
        assert _kinds(events) == [
            (m_1, "real"),                 # resident per /api/ps → admitted directly
            (m_2, "probe"), (m_2, "real"),  # absent → probed, then served
        ], events
    finally:
        await _teardown(client, engine, router)


# --------------------------------------------------------------------------- Tier 2: probes
async def test_opaque_engine_probes_then_reprobes_after_a_model_swap():
    """No native state (openai-family mock): first arrival for a model is a 1-token probe;
    warm hits within `warm_valid_s` skip re-probing; serving a *different* model demotes
    the previous warm verdict (a single-model engine swapped away from it) → re-probe.

    `model_swap_cooldown_s: 0` here because #333 turns this test's own shape — coming back to the
    model that was just evicted — into a refusal before the slot, and `model_lease_idle_release_s: 0`
    because #400 would queue each swap for the quiet period before the probe that carries it. The
    re-probe path below is the demotion behaviour this test exists to pin; the guards on that path are
    `test_a_model_the_router_just_evicted_is_not_loaded_back` and the quiet-period tests.
    """
    uid = uuid.uuid4().hex[:8]
    m_a, m_b = f"opaque-a-{uid}", f"opaque-b-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine({m_a: 0.3, m_b: 0.3}, events, kind="opaque")
    engine, router, key, _sid, client = await _boot(engine_app)
    try:
        with _settings(model_swap_cooldown_s=0.0, model_lease_idle_release_s=0.0):
            for model in (m_a, m_a, m_b, m_a):
                r = await _chat(client, key, model)
                assert r.status_code == 200, r.text
        assert _kinds(events) == [
            (m_a, "probe"), (m_a, "real"),
            (m_a, "real"),                  # warm verdict reused, no re-probe
            (m_b, "probe"), (m_b, "real"),  # B cold → probe; serving B swaps out A
            (m_a, "probe"), (m_a, "real"),  # A demoted by the swap → re-verified
        ], events
        assert all(status == 200 for _, _, status in events), events
    finally:
        await _teardown(client, engine, router)


async def test_embedding_requests_also_pass_the_warm_gate():
    """#154: /v1/embeddings joined _WARM_GATE_PATHS. On a single-model server a cold
    embedding model is carried through its load by an internal 1-token embedding probe
    before the client's embedding is served, and swap demotion applies across families:
    after a chat model is served, the returning embedding re-probes. The batchsoak's
    instant 500/502 embedding rows were landing unprotected in exactly this window.

    As on the chat re-probe test, `model_swap_cooldown_s: 0` keeps #333's ping-pong guard out of
    the way, and `model_lease_idle_release_s: 0` keeps #400's quiet clock out of it too: the returning
    embedding model is what this test is about, and both guards act on exactly that arrival — #333
    refuses it when its hold is open, #400 queues it for the period.
    """
    uid = uuid.uuid4().hex[:8]
    m_e, m_c = f"embed-wg-{uid}", f"llm-wg-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine({m_e: 0.3, m_c: 0.3}, events, kind="opaque")
    engine, router, key, _sid, client = await _boot(engine_app)
    try:
        with _settings(model_swap_cooldown_s=0.0, model_lease_idle_release_s=0.0):
            r = await _embed(client, key, m_e)
            assert r.status_code == 200, r.text
            assert r.json()["data"][0]["embedding"] == [0.1, 0.2, 0.3]
            r = await _chat(client, key, m_c)   # engine swaps to the chat model…
            assert r.status_code == 200, r.text
            r = await _embed(client, key, m_e)  # …the embedding model is now swapped out
            assert r.status_code == 200, r.text
        assert _kinds(events) == [
            (m_e, "probe"), (m_e, "real"),   # cold embedding: probe carries the load
            (m_c, "probe"), (m_c, "real"),   # chat swap: same protection
            (m_e, "probe"), (m_e, "real"),   # demoted by the swap → re-verified first
        ], events
        assert all(status < 500 for _, _, status in events), events
    finally:
        await _teardown(client, engine, router)


async def test_probe_5xx_cools_down_and_yields_503_model_warming():
    """Probe fails → cooldown: the client gets 503 `model_warming` + Retry-After, the
    failed probe is logged (502 / warm_probe_failed), and the next arrival is refused
    without re-probing (cooldown — same refusal class, still no engine-attempt row). Each
    refusal logs one null-server row now (#133), so row counts track client answers."""
    uid = uuid.uuid4().hex[:8]
    model = f"wedged-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine(
        {model: 0.3}, events, kind="opaque", probe_override=(500, 0.01, False)
    )
    engine, router, key, _sid, client = await _boot(engine_app)
    try:
        r1 = await _chat(client, key, model)
        r2 = await _chat(client, key, model)  # immediate retry: must hit the cooldown
        assert r1.status_code == 503 and r1.json()["error"]["code"] == "model_warming", r1.text
        ra2 = int(r2.headers["retry-after"])
        assert r2.status_code == 503 and r2.json()["error"]["code"] == "model_warming", r2.text
        assert 1 <= ra2 <= get_settings().warm_cooldown_s + 1
        assert _kinds(events) == [(model, "probe")], events  # exactly one probe: cooldown held
        rows = await _log_rows(model)
        assert [(row.status, row.error_class, row.server_id is not None) for row in rows] == [
            (502, "warm_probe_failed", True),   # r1's probe: an engine attempt, server-attributed
            (503, "model_warming", False),      # r1's refusal: out-of-queue, null server (#133)
            (503, "model_warming", False),      # r2's cooldown refusal: same class, still no attempt
        ], [(row.status, row.error_class, row.server_id) for row in rows]
    finally:
        await _teardown(client, engine, router)


async def test_probes_are_single_flight_per_engine_under_multi_model_contention():
    """#180 — the B6 signature: a single-model engine has ONE swap window shared by all
    its models, and with only the per-model probing gate two cold models probe at once
    and refuse each other in milliseconds (B6: 194 instant-500 warm_probe_failed rows
    cascading into 749 refusals). The engine-wide gate serializes the probes: no probe
    ever reaches a mid-swap engine (zero 500s), and all three requests are served."""
    uid = uuid.uuid4().hex[:8]
    names = [f"c1a-{uid}", f"c1b-{uid}", f"c1c-{uid}"]
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine(
        dict.fromkeys(names, 0.30), events, kind="opaque", busy_probe_refusal=True
    )
    engine, router, key, _sid, client = await _boot(engine_app, max_concurrent=3)
    try:
        # The grace is shortened, not switched off, and it has to be said: this is three cold models
        # wanting one single-model engine at once, which is the shape #478's lease defers — the first
        # model served, the other two held on its claim. At the shipped 60 s each of them pays about half
        # of that in the queue before its probe can run, which is the ruled cost and not this test's
        # subject. What the test measures is #180's engine-wide probe gate, so the grace is set to the
        # shortest value that still runs the lease path, the same way #333's tests say which clock they
        # are stepping around (`test_a_model_the_router_just_evicted_is_not_loaded_back`).
        with _settings(model_lease_idle_release_s=0.2):
            rs = await asyncio.gather(*(_chat(client, key, n) for n in names))
        assert [r.status_code for r in rs] == [200, 200, 200], [(r.status_code, r.text) for r in rs]
        probes = sorted((m, st) for m, kind, st in events if kind == "probe")
        assert probes == sorted((n, 200) for n in names), events  # one clean probe per model
        assert all(st != 500 for _, _, st in events), events  # no collision ever reached the engine
    finally:
        await _teardown(client, engine, router)


async def test_second_probe_queued_behind_the_gate_gives_up_as_probe_busy():
    """#180's bound: while a probe holds the engine gate, an arrival wanting to probe
    *another* model queues behind it, and past `warm_probe_wait_s` it returns
    `probe_busy` — the proxy's warm gate turns that into 503 model_warming + Retry-After,
    and because the reason is not `probe_failed` no engine attempt / 502
    warm_probe_failed row is recorded (#133 keeps deferrals distinct from attempts).
    The probe that held the gate completes collision-free.

    This drives `warmth._probe` directly (the pattern the ServerScheduler tests at the end
    of this file use for scheduler internals): at the HTTP layer the pin-headroom rule
    (#122) queues a cold request behind a busy single-model server before its probe can
    reach the gate, so the bounded-wait fallback is not producible deterministically
    through the full stack."""
    uid = uuid.uuid4().hex[:8]
    ma, mb = f"c1w-a-{uid}", f"c1w-b-{uid}"
    events: list[tuple[str, str, int]] = []
    holding = asyncio.Event()   # the in-flight probe's load stays open until the test releases it…
    entered = asyncio.Event()   # …and the waiter's bound therefore races only the bound (#226)
    engine_app = _make_jit_engine(
        {ma: 0.8, mb: 0.8}, events, kind="opaque", busy_probe_refusal=True,
        park_load={ma: holding}, park_entered=entered,
    )
    engine, router, _key, sid, client = await _boot(engine_app, max_concurrent=2)
    try:
        factory = get_session_factory()
        async with factory() as session:
            server = await session.get(Server, sid)
        loop = asyncio.get_running_loop()

        async def _probe_timed(model: str) -> tuple[tuple[bool, str], float]:
            body = {"model": model, "messages": [{"role": "user", "content": "warmup"}],
                    "max_tokens": 1}  # the router's internal 1-token warmup payload
            t0 = loop.time()
            verdict = await warmth._probe(server, model, "/v1/chat/completions", body)
            return verdict, loop.time() - t0

        with _settings(warm_probe_wait_s=0.3):
            task_a = asyncio.create_task(_probe_timed(ma))
            # A hang guard, not a timing bound: the parked load is held until this test lets go.
            await asyncio.wait_for(entered.wait(), timeout=20)
            (vb, tb) = await _probe_timed(mb)  # queued behind the parked probe…
            # …and it gave up at the bound, which is all the wall time here is allowed to prove.
            assert vb == (False, "probe_busy"), vb
            assert 0.3 <= tb < 45.0, tb  # the bound fired, not the shipped 45 s default
            assert not events, events  # the loser never touched the busy engine
            holding.set()
            (va, ta) = await task_a
        # Exactly one probe ran, collision-free, and the waiter gave up while it was still open.
        assert va[1] == "probed", va
        assert len(events) == 1 and events[0] == (ma, "probe", 200), events
        assert tb < ta, (ta, tb)
    finally:
        await _teardown(client, engine, router)


async def test_warm_traffic_queues_behind_a_load_and_rechecks_on_the_drain():
    """#180 gates probes only, never dispatch: traffic for the resident model is refused
    by no gate — on a busy single-model server it queues behind the load (#98's drain
    rule) and is served when it drains. #226's reproduction showed the drain grant is the
    dangerous moment: the cached native read predates the swap, still spells the resident
    model `LOADED`, and admits the queued request's dispatch straight into the swap window
    (the load-average-81 failure: warm traffic answered 500 "model is loading").
    `warmth` must therefore forget a cached LOADED for any model its own swap inference
    evicted. The load is parked on an event so the queue, the swap and the drain happen in
    this order whatever the machine's scheduling does — no sleep, no elapsed assertion."""
    uid = uuid.uuid4().hex[:8]
    warm, cold = f"c1h-{uid}", f"c1g-{uid}"
    events: list[tuple[str, str, int]] = []
    holding = asyncio.Event()   # the cold load stays open until the test releases it…
    entered = asyncio.Event()   # …and the probe's arrival is a fact, not a sleep race
    engine_app = _make_jit_engine(
        {warm: 0.02, cold: 0.02}, events, kind="lmstudio", initial_loaded={warm},
        park_load={cold: holding}, park_entered=entered,
    )
    engine, router, key, _sid, client = await _boot(engine_app, max_concurrent=2)
    try:
        # #400's quiet period is off: this test's ordering — resident served, cold load parked, warm
        # traffic queued behind it, drain re-verifies — is the shape it exists to pin, and a cold
        # arrival one request after a serve would now wait out the quiet period before the parked load
        # was even offered to the engine.
        #
        # #333's ping-pong hold is off for the same reason one rule later: since #499 the drain asks it,
        # and this test's warm request parked behind the load is exactly a queued waiter for the model the
        # cold swap just evicted, so it would wait the cooldown rather than be served on the drain. What
        # this test exists to pin is that the drain re-verifies a stale `LOADED` instead of answering 500
        # (#180, #226); the hold binding at the drain is `tests/test_swap_guard_award.py` and the
        # end-to-end twin below.
        with _settings(model_lease_idle_release_s=0.0, model_swap_cooldown_s=0.0):
            r0 = await _chat(client, key, warm)   # resident model: served, verdict learned
            assert r0.status_code == 200, r0.text
            task_cold = asyncio.create_task(_chat(client, key, cold))
            # A hang guard, not a timing bound: the parked load is held until this test lets go,
            # and the warm request therefore queues while the engine is verifiably mid-load.
            await asyncio.wait_for(entered.wait(), timeout=20)
            task_warm = asyncio.create_task(_chat(client, key, warm))
            holding.set()
            r_cold, r_warm = await asyncio.gather(task_cold, task_warm)
            assert r_cold.status_code == 200, r_cold.text
            # The drain must not ride the stale verdict into the swap window. Without #226's
            # cache correction this is the 500: dispatch admitted on a cached read that predates
            # the swap, engine has already evicted the model.
            assert r_warm.status_code == 200, r_warm.text
            assert _kinds(events) == [
                (warm, "real"),    # resident before anything else arrived
                (cold, "probe"),   # the parked load completed after the release
                (cold, "real"),
                (warm, "probe"),   # drained behind the load, re-verified: the cached LOADED is gone
                (warm, "real"),
            ], events
            assert not [ev for ev in events if ev[1] == "real" and ev[2] >= 400], events
            # Client traffic never landed in the swap window — the guard's whole contract.
    finally:
        await _teardown(client, engine, router)


async def test_a_queued_request_for_a_just_evicted_model_waits_the_hold_and_is_still_served():
    """#499 end to end: the drain asks #333's guard, and what it does is wait, not refuse.

    The rig is the one above, with the ping-pong hold left on at a short length. A request for `warm` is
    queued behind a parked cold load; the load completes, which evicts `warm` and opens the hold; the
    freed slot is then offered to that queued request. Before #499 it took it, and the router swapped
    straight back to the model it had dropped seconds ago — the behaviour #499 was opened for. Now the
    slot is declined for that pair until the hold runs out.

    Two things had to be true for that to be a ruling rather than a new way to lose a request, and both
    are asserted here: the caller is **answered** (the ruling's `not a refusal`, #165), and it is answered
    *late* rather than never — the hold's own deadline wakes the dispatcher, so no second arrival is
    needed. The engine's own order is asserted too: nothing reaches the engine for `warm` until the hold
    has run, so the swap the guard refuses is genuinely not made.

    An elapsed assertion is the point here, where the test above deliberately avoids one: without it, a
    build that dispatched the request straight from the drain would pass.
    """
    uid = uuid.uuid4().hex[:8]
    warm, cold = f"c1h-{uid}", f"c1g-{uid}"
    events: list[tuple[str, str, int]] = []
    holding = asyncio.Event()
    entered = asyncio.Event()
    engine_app = _make_jit_engine(
        {warm: 0.02, cold: 0.02}, events, kind="lmstudio", initial_loaded={warm},
        park_load={cold: holding}, park_entered=entered,
    )
    engine, router, key, _sid, client = await _boot(engine_app, max_concurrent=2)
    hold_s = 1.2
    try:
        with _settings(model_lease_idle_release_s=0.0, model_swap_cooldown_s=hold_s):
            r0 = await _chat(client, key, warm)
            assert r0.status_code == 200, r0.text
            task_cold = asyncio.create_task(_chat(client, key, cold))
            await asyncio.wait_for(entered.wait(), timeout=20)
            task_warm = asyncio.create_task(_chat(client, key, warm))
            holding.set()                      # the cold load completes, which is the eviction
            started = time.monotonic()
            r_cold, r_warm = await asyncio.gather(task_cold, task_warm)
            waited = time.monotonic() - started

            assert r_cold.status_code == 200, r_cold.text
            assert r_warm.status_code == 200, (
                f"the held waiter got {r_warm.status_code}: the guard became the refusal (#165) — body "
                f"{r_warm.text}")
            assert waited > hold_s * 0.6, (
                f"the warm request was answered after {waited:.2f}s against a {hold_s}s hold: the drain "
                "took the swap #333 refuses")
            assert _kinds(events) == [
                (warm, "real"),    # resident before anything else arrived
                (cold, "probe"),   # the parked load, then the eviction
                (cold, "real"),
                (warm, "probe"),   # only after the hold: the drain re-verifies, as #226 requires
                (warm, "real"),
            ], events
            assert not [ev for ev in events if ev[1] == "real" and ev[2] >= 400], events
    finally:
        await _teardown(client, engine, router)


def test_probe_gate_knob_is_runtime_tunable():
    """#180: `warm_probe_wait_s` joins the runtime-settings allow-list like every other
    warm-guard knob — the settings-page help renders only for registered keys, and re-validating
    a live fleet (B7+) needs the gate bound adjustable without a router restart."""
    assert "warm_probe_wait_s" in RUNTIME_SETTINGS


async def test_instant_probe_failure_takes_the_short_busy_cooldown_and_reprobes_soon():
    """#181 — the B6 class: every B6 probe failure answered 5xx in 16-32 ms (the swap
    signature codified as warm_instant_failure_ms) yet took the full 30 s cooldown,
    turning 194 collisions into ~5,820 cooldown-seconds and 749 fast refusals. An instant
    refusal means "engine mid-swap": here an engine wedged mid-swap forever refuses every
    probe in milliseconds, and the candidate must reach the engine AGAIN within about a
    second — not 30 s later. Both classes keep logging 502 attempt rows (#133 shape)."""
    uid = uuid.uuid4().hex[:8]
    wedged, cold = f"c2w-{uid}", f"c2c-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine(
        {wedged: 0.3, cold: 0.3}, events, kind="opaque",
        external={wedged: None},     # the engine is stuck mid-swap from the start...
        busy_probe_refusal=True,     # ...so any probe arriving now is refused in ms
    )
    engine, router, key, sid, client = await _boot(engine_app, max_concurrent=1)
    try:
        # Explicit knobs with headroom (#226): the probe refusal is answered in milliseconds by
        # the mock, but a saturated box adds its scheduling delay on top of that round trip, and
        # the default 150 ms boundary would read the *machine's* stall as a slow load failure —
        # the full 30 s cooldown instead of the short one this test exists to prove. The gap the
        # sequence relies on is the router's own cooldown (1 s), not scheduling luck.
        with _settings(warm_busy_cooldown_s=1.0, warm_instant_failure_ms=800):
            r1 = await _chat(client, key, cold)
            r2 = await _chat(client, key, cold)  # immediate retry: still inside the short cooldown
            # #312: a mid-swap refusal is not a failed load, so nothing is remembered — the next
            # arrival must re-probe rather than be refused on a memory of this one.
            assert not warmth.load_failed(sid, cold)
            await asyncio.sleep(1.3)
            r3 = await _chat(client, key, cold)  # cooldown expired: a second probe must reach the engine
        for r in (r1, r2, r3):
            assert r.status_code == 503 and r.json()["error"]["code"] == "model_warming", r.text
        assert [ev for ev in events if ev[1] == "probe"] == [(cold, "probe", 500)] * 2, events
        assert not [ev for ev in events if ev[1] == "real"], events  # nothing was ever dispatched
        rows = await _log_rows(cold)
        assert sorted(row.status for row in rows) == [502, 502, 503, 503, 503], [
            (row.status, row.error_class) for row in rows
        ]  # two probe attempts (r1, r3) + three client refusals
        # #718's instrument is what `warm_busy_cooldown_s` is now chosen from: this window leaves no
        # ledger row of its own, so these counters are its only record. Two probes reached the wedged
        # engine, the second is a repeat inside the same episode, and the arrival between them was
        # passed over rather than poking the engine again.
        stats = warmth.busy_swap_stats()
        assert stats["verdicts"] == 2, stats
        assert stats["reprobes"] == 1, stats
        assert stats["skips"] == 1, stats
        assert stats["open_episodes"] == 1, "the engine never answered, so this gap stays unmeasured"
        assert stats["gaps_s"] == []
    finally:
        await _teardown(client, engine, router)


def test_busy_cooldown_knob_is_runtime_tunable():
    """#181: `warm_busy_cooldown_s` joins the runtime-settings allow-list beside the long
    `warm_cooldown_s` it splits — same registration contract as the #180 knob."""
    assert "warm_busy_cooldown_s" in RUNTIME_SETTINGS


async def test_slow_probe_failure_keeps_the_long_cooldown():
    """#181's other class: a probe that spent real time before failing — here 300 ms, above
    warm_instant_failure_ms — is a failed load, not a busy engine. The full warm_cooldown_s
    applies: an immediate re-arrival is refused (Retry-After close to the full cooldown)
    without a second probe. #312 names that second refusal `model_load_failed` rather than
    `model_warming`, and skips the candidate before its slot: the engine said it could not do
    this load, so a waiter is not charged a second attempt at it."""
    uid = uuid.uuid4().hex[:8]
    model = f"c2s-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine(
        {model: 0.3}, events, kind="opaque", probe_override=(500, 0.3, False)
    )
    engine, router, key, _sid, client = await _boot(engine_app, max_concurrent=1)
    try:
        r1 = await _chat(client, key, model)
        r2 = await _chat(client, key, model)  # immediate retry: must hit the long cooldown
        assert r1.status_code == 503 and r1.json()["error"]["code"] == "model_warming", r1.text
        assert r2.status_code == 503 and r2.json()["error"]["code"] == "model_load_failed", r2.text
        ra2 = int(r2.headers["retry-after"])
        assert 4 <= ra2 <= get_settings().warm_cooldown_s + 1, ra2  # ~30 s left, not ~3
        assert _kinds(events) == [(model, "probe")], events  # exactly one probe: cooldown held
        # #181's other class is not this instrument's business: a probe that spent real time is a
        # failed load, so no mid-swap verdict is counted, and the long window's skip on r2 is not
        # counted as a `warm_busy_cooldown_s` skip either.
        stats = warmth.busy_swap_stats()
        assert stats["verdicts"] == 0 and stats["skips"] == 0, stats
    finally:
        await _teardown(client, engine, router)


async def test_a_failed_load_is_remembered_so_no_waiter_pays_the_wait_twice():
    """#312's load-failure memory on the Tier-1 path, measured on the engine's own traffic.

    A wedged LM Studio load (native state says `loading` forever, which is what an engine that does
    not load on request reports) makes the first request pay `warm_wait_timeout_s` polling and then
    refuse `model_warming`. Without the memory the next request pays that wait again, and every
    request queued behind it does: on a fleet this is the most expensive repeat the router has. With
    it the second request is refused `model_load_failed` before its slot — no polling wait, no slot,
    no attempt row — carrying the rest of the window as `Retry-After`, and the ledger records both
    refusals as null-server rows (#133)."""
    uid = uuid.uuid4().hex[:8]
    model = f"lmswedged-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine({model: 0.6}, events, kind="lmstudio", external={model: None})
    engine, router, key, sid, client = await _boot(engine_app)
    try:
        with _settings(warm_state_cache_s=0.3, warm_wait_timeout_s=0.6, warm_cooldown_s=60.0):
            r1 = await _chat(client, key, model)
            assert r1.status_code == 503, r1.text
            assert r1.json()["error"]["code"] == "model_warming"  # it paid the wait: it learned the load failed
            assert int(r1.headers["retry-after"]) >= 1
            assert warmth.load_failed(sid, model)

            r2 = await _chat(client, key, model)
            assert r2.status_code == 503, r2.text
            assert r2.json()["error"]["code"] == "model_load_failed"
            assert 1 <= int(r2.headers["retry-after"]) <= get_settings().warm_cooldown_s + 1
            assert events == []          # the engine was never asked a second time, in either door
        rows = await _log_rows(model)
        assert [(r.status, r.error_class, r.server_id) for r in rows] == [
            (503, "model_warming", None),     # the refusal that paid the wait
            (503, "model_load_failed", None),  # #312: the refusal that did not
        ], [(r.status, r.error_class, r.server_id) for r in rows]
    finally:
        await _teardown(client, engine, router)


async def test_relearning_the_engine_ends_the_load_failure_memory():
    """#312's memory ends when something says the engine's state may have moved, not on a grudge:
    invalidating the server's learned warmth (what a rediscovered engine and a reconnecting agent
    do) makes the next arrival re-ask the engine — the `model_warming` wait again, not the
    remembered refusal."""
    uid = uuid.uuid4().hex[:8]
    model = f"lmsrelearn-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine({model: 0.6}, events, kind="lmstudio", external={model: None})
    engine, router, key, sid, client = await _boot(engine_app)
    try:
        with _settings(warm_state_cache_s=0.3, warm_wait_timeout_s=0.6, warm_cooldown_s=60.0):
            r1 = await _chat(client, key, model)
            assert r1.status_code == 503 and r1.json()["error"]["code"] == "model_warming", r1.text
            assert warmth.load_failed(sid, model)

            warmth.invalidate_server(sid)
            assert not warmth.load_failed(sid, model)
            r2 = await _chat(client, key, model)
            assert r2.status_code == 503, r2.text
            assert r2.json()["error"]["code"] == "model_warming"  # the engine was asked again
            assert events == []
    finally:
        await _teardown(client, engine, router)


async def test_a_proven_resident_model_outranks_the_load_failure_memory():
    """#312's memory is evidence about a load attempt, never a fact about residency: the model row
    this router holds says `ready`, so the remembered failure is stale and dispatch re-asks the
    engine instead of refusing on it. The refusal here is the wait's own `model_warming` — the
    router went and looked."""
    uid = uuid.uuid4().hex[:8]
    model = f"lmsresident-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine({model: 0.6}, events, kind="lmstudio", external={model: None})
    engine, router, key, sid, client = await _boot(engine_app)
    try:
        with _settings(warm_state_cache_s=0.3, warm_wait_timeout_s=0.6, warm_cooldown_s=60.0):
            r1 = await _chat(client, key, model)
            assert r1.status_code == 503 and r1.json()["error"]["code"] == "model_warming", r1.text
            assert warmth.load_failed(sid, model)

            factory = get_session_factory()
            async with factory() as session:
                row = (await session.exec(
                    select(ServerModel).where(
                        ServerModel.server_id == sid, ServerModel.model_id == model
                    )
                )).first()
                assert row is not None
                row.status = ModelStatus.ready
                session.add(row)
                await session.commit()

            r2 = await _chat(client, key, model)
            assert r2.status_code == 503, r2.text
            assert r2.json()["error"]["code"] == "model_warming"  # residency outranked the memory
            assert events == []
    finally:
        await _teardown(client, engine, router)


def test_the_patience_ladder_is_ordered_within_the_warm_gate():
    """#312's patience ladder, as it now stands. `warm_wait_timeout_s` must sit **under**
    `warm_probe_timeout_s`, or a wait on a load the engine reported could outlive the probe that
    carries the same load.

    The ladder used to have a second rung — `queue_wait_timeout_s` below `warm_wait_timeout_s` — and
    #409 deliberately broke it by moving the queue ceiling from 60 s to 600 s. That rung's premise was
    that the router must out-wait the caller's own queue or it skips a machine about to serve, which
    was sound while the queue ceiling *was* the router's statement of patience. It is not sound now
    that the ceiling is a backstop and patience belongs to the client (#382): with a 600 s ceiling the
    caller may still be there at 200 s while the load is abandoned at 120 s. That inversion was #410,
    and the maintainer ruled it (2026-12-13, option B): the bounds stay at 120 s and 180 s, the
    inverted ladder is an accepted tuning state, and the live deployment answers "is three minutes the
    right number" by counting `loading_timeout` refusals in the ledger rather than by raising the
    bounds, which Option A would have done and which would let a wedged engine hold a caller for
    fifteen minutes. So this rung is asserted exactly as #409 rewrote it — `warm_wait < warm_probe`,
    nothing about the queue ceiling — with #410 named where the inverted half used to stand. Asserted
    on the class default, because the test suite overrides these knobs to fractions of a second.
    """
    from buncha_ai.config import Settings

    defaults = {k: f.default for k, f in Settings.model_fields.items()}
    assert defaults["warm_wait_timeout_s"] == 120.0
    assert defaults["warm_wait_timeout_s"] < defaults["warm_probe_timeout_s"]
    assert defaults["warm_probe_wait_s"] < defaults["warm_probe_timeout_s"]


async def test_fast_4xx_probe_is_inconclusive_real_request_still_served():
    """A ~instant 404 says the engine answers HTTP but not this probe payload — not a
    warmth verdict and not a failure: the real request proceeds immediately, no cooldown.
    Serving that real request successfully is Tier 3 evidence (the model *was* resident),
    so the next arrival reuses the warm verdict instead of poking it again."""
    uid = uuid.uuid4().hex[:8]
    model = f"refused-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine(
        {model: 0.3}, events, kind="opaque",
        probe_override=(404, 0.01, False), serve_cold_real=True,
    )
    engine, router, key, _sid, client = await _boot(engine_app)
    try:
        # `warm_instant_failure_ms` widened with headroom (#226), so the classification below
        # measures the engine's ~instant refusal and not a scheduling stall on a loaded machine.
        with _settings(warm_instant_failure_ms=800):
            r1 = await _chat(client, key, model)
            r2 = await _chat(client, key, model)
        assert r1.status_code == 200 and r2.status_code == 200, (r1.text, r2.text)
        assert _kinds(events) == [
            (model, "probe"), (model, "real"),   # refused probe → real served anyway
            (model, "real"),                     # real success confirmed warm → no re-probe
        ], events
        # The refusal is a 4xx, not a 5xx: it never enters cooldown, so both client
        # requests completed 200 and the second one didn't even re-probe.
        assert [s for _, k, s in events if k == "probe"] == [404], events
        assert [s for _, k, s in events if k == "real"] == [200, 200], events
    finally:
        await _teardown(client, engine, router)


async def test_slow_4xx_probe_confirms_warm():
    """A 4xx *after* the engine spent its load time means the model loaded and only the
    synthetic body was rejected: warm verdict, no re-probe on the next arrival."""
    uid = uuid.uuid4().hex[:8]
    model = f"slow4xx-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine(
        {model: 0.3}, events, kind="opaque", probe_override=(400, 0.35, True)
    )
    engine, router, key, _sid, client = await _boot(engine_app)
    try:
        r1 = await _chat(client, key, model)
        r2 = await _chat(client, key, model)
        assert r1.status_code == 200 and r2.status_code == 200, (r1.text, r2.text)
        assert _kinds(events) == [
            (model, "probe"), (model, "real"),
            (model, "real"),  # probe_4xx_warm confirmed: no second probe
        ], events
    finally:
        await _teardown(client, engine, router)


# --------------------------------------------------------------------------- Tier 3: feedback
async def test_instant_upstream_5xx_demotes_warm_verdict_for_recheck():
    """Engine lies about readiness (probe "succeeds", then aborts the load — the 2080ti
    `gemma-4-12b` behavior): the first real request gets the swap-window 500, the
    instant-failure hook demotes the model, and the *next* arrival re-probes before
    touching the engine with real traffic → success."""
    uid = uuid.uuid4().hex[:8]
    model = f"abort-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine({model: 0.35}, events, kind="opaque", abort_first={model})
    engine, router, key, _sid, client = await _boot(engine_app)
    try:
        # Tier 3's demote hook keys on `latency_ms <= warm_instant_failure_ms`; with headroom
        # (#226) a saturated loop cannot delay the 500 past the boundary and skip the demote,
        # which would leave r2 riding the stale warm verdict into a second swap-window 500.
        with _settings(warm_instant_failure_ms=800):
            r1 = await _chat(client, key, model)
            r2 = await _chat(client, key, model)
        assert r1.status_code == 500 and "error" in r1.json(), r1.text  # passthrough
        assert r2.status_code == 200, r2.text
        assert _kinds(events) == [
            (model, "probe"), (model, "real"),   # false-warm → instant 500
            (model, "probe"), (model, "real"),   # demoted → re-probe carried the real load
        ], events
        assert [status for _, _, status in events] == [200, 500, 200, 200], events
        rows = [(row.status, row.error_class) for row in await _log_rows(model)]
        assert (500, "upstream_5xx") in rows and (200, None) in rows, rows
    finally:
        await _teardown(client, engine, router)


# --------------------------------------------------------------------------- scope & kill switch
async def test_multi_model_servers_are_not_gated():
    """The guard exists for single-model engines; a multi-model server keeps the old
    behavior (no probes at all)."""
    uid = uuid.uuid4().hex[:8]
    model = f"multi-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine({model: 0.3}, events, kind="opaque")
    engine, router, key, _sid, client = await _boot(engine_app, single_model_mode=False)
    try:
        r = await _chat(client, key, model)  # old behavior: cold engine answers (refuses)
        assert r.status_code == 500, r.text
        assert _kinds(events) == [(model, "real")], events  # zero probes on a multi-model server
    finally:
        await _teardown(client, engine, router)


async def test_guard_kill_switch_restores_pre_guard_behavior():
    """`warm_guard_enabled=False` → no probes, direct dispatch, exactly the old path."""
    uid = uuid.uuid4().hex[:8]
    model = f"killswitch-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine(
        {model: 0.3}, events, kind="opaque", serve_cold_real=True
    )
    engine, router, key, _sid, client = await _boot(engine_app)
    try:
        with _settings(warm_guard_enabled=False):
            r = await _chat(client, key, model)
        assert r.status_code == 200, r.text
        assert _kinds(events) == [(model, "real")], events  # no probe was ever sent
    finally:
        await _teardown(client, engine, router)


def test_warm_gate_scope_is_completion_and_embedding_paths():
    """Gate scope (#103, extended by #154): the model-selected completion paths plus
    /v1/embeddings — every path where a single-model JIT engine must first have the
    named model resident, and which the soak showed can land raw in a swap window.
    #192 adds /v1/messages: the Messages route is the same completion path on a
    different wire, with the same swap-window exposure. #163 Phase 5 adds
    /v1/messages/count_tokens: a count is only exact when the model is resident (the
    gate probes via the Messages generation route, since a count never loads a model
    itself). Capability fan-out paths (images/audio/moderations) select servers by
    capability and are covered by their own failover, so they stay out of scope."""
    from buncha_ai.proxy import router as proxy_router

    assert frozenset(
        {"/v1/chat/completions", "/v1/completions", "/v1/embeddings", "/v1/messages",
         "/v1/messages/count_tokens"}
    ) == proxy_router._WARM_GATE_PATHS


# --------------------------------------------------------------------------- scheduler & pins
async def test_probing_gate_holds_same_model_waiters_until_probe_ends():
    """While the leader's probe runs on its slot, grants for that model are blocked —
    even with free slots — and `end_probe` dispatches the held waiter immediately."""
    sched = ServerScheduler(
        server_id=777001, owner_id=100, max_concurrent=2, single_model_mode=True
    )
    assert sched.try_acquire("X")           # leader holds its slot across the probe
    sched.begin_probe("X")
    waiter = QueueEntry(
        rank=1, enqueue_time=1.0, seq=1, future=asyncio.get_running_loop().create_future(),
        user_id=200, model="X",
    )
    sched.enqueue(waiter)
    assert not waiter.future.done()         # queued behind the probe…
    assert not sched.try_acquire("X")       # …free slots exist, but grants are blocked (#103)
    sched.end_probe("X")
    assert waiter.future.done()             # end_probe hands the freed gate to the waiter
    assert sched.active == 2                # leader slot + granted waiter


async def test_fail_all_clears_probing_state():
    sched = ServerScheduler(
        server_id=777002, owner_id=100, max_concurrent=2, single_model_mode=True
    )
    assert sched.try_acquire("X")
    sched.begin_probe("X")
    waiter = QueueEntry(
        rank=1, enqueue_time=1.0, seq=1, future=asyncio.get_running_loop().create_future(),
        user_id=200, model="X",
    )
    sched.enqueue(waiter)
    sched.fail_all(RuntimeError("server gone"))
    assert waiter.future.done()
    assert not sched.probing                # a closed server must not leave a gate behind
    waiter.future.exception()               # consume the set exception (no warnings)


async def test_pin_requires_usable_headroom_not_just_queue_room():
    """#122: `_pin_has_capacity` must mean *usable* headroom. A saturated pinned server —
    or one with waiters already queued, where a fresh grab would queue-jump them — is
    skipped so the request can go to an idle candidate instead."""
    sid = 7_700_000 + int(uuid.uuid4().hex[:5], 16)
    server = Server(
        id=sid, owner_id=100, name=f"cap-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.tunnel,
        engine_url=DEAD_ENGINE, max_concurrent=1, single_model_mode=True,
    )
    sched = scheduler_registry.get(server)
    waiter = QueueEntry(
        rank=1, enqueue_time=1.0, seq=1, future=asyncio.get_running_loop().create_future(),
        user_id=200, model="X",
    )
    try:
        assert _pin_has_capacity(server, "X")          # idle pin: usable
        assert sched.try_acquire("X")
        assert not _pin_has_capacity(server, "X")      # saturated (headroom 0): skip the pin
        sched.enqueue(waiter)
        assert not _pin_has_capacity(server, "X")      # waiter queued: never overtake it
        sched.release("X")                         # release dispatches the held waiter
        assert waiter.future.done()
        assert not _pin_has_capacity(server, "X")      # waiter now active: still saturated
        # Queued-while-free case (probe gate): headroom exists but a waiter must go first.
        sched2_sid = sid + 1
        server2 = Server(
            id=sched2_sid, owner_id=100, name=f"cap2-{uuid.uuid4().hex[:8]}",
            connect_mode=ConnectMode.tunnel, engine_url=DEAD_ENGINE,
            max_concurrent=2, single_model_mode=True,
        )
        sched2 = scheduler_registry.get(server2)
        assert sched2.try_acquire("X")
        sched2.begin_probe("X")
        waiter2 = QueueEntry(
            rank=1, enqueue_time=1.0, seq=1, future=asyncio.get_running_loop().create_future(),
            user_id=200, model="X",
        )
        sched2.enqueue(waiter2)
        assert sched2.headroom("X") > 0 and sched2.queued > 0
        assert not _pin_has_capacity(server2, "X")     # queued waiter outranks a fresh pin grab
    finally:
        for entry in (waiter,):
            if not entry.future.done():
                entry.future.cancel()
            else:
                entry.future.exception()               # consume (no "never retrieved" noise)
        scheduler_registry.drop(sid)
        scheduler_registry.drop(sid + 1)


# --------------------------------------------------------------------------- the load window in the ledger (#211)
async def test_the_load_window_is_recorded_on_the_row_that_waited_for_it():
    """#211: the gate's seconds land on the row, outside `latency_ms`.

    The dispatch loop starts a clock when the slot is granted and restarts it after `ensure_warm`
    returns, deliberately, so an engine's load cannot inflate latency or EWMA metrics (#103 Tier 3).
    The span between those two lines is this column: before #211 it was measured and thrown away, which
    is why B13 needed a driver outside the repo to get these seconds at all. Asserting the two columns
    separately is the whole point of decision 2 on that ticket — queue, load and engine time are
    consecutive, so adding them is what the client waited, and a load folded into `latency_ms` here
    would make the sum overshoot.
    """
    uid = uuid.uuid4().hex[:8]
    model = f"gate-ledger-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine({model: 0.5}, events, kind="opaque")
    engine, router, key, _sid, client = await _boot(engine_app)
    try:
        r = await _chat(client, key, model)
        assert r.status_code == 200, r.text
        served = [row for row in await _log_rows(model) if row.status == 200]
        assert len(served) == 1
        cold = served[0]
        assert cold.warm_gate_ms is not None and cold.warm_gate_ms >= 400, "the load was not recorded"
        assert cold.latency_ms is not None and cold.latency_ms < 200, "the load leaked into latency_ms"
        assert cold.queue_wait_ms is not None

        # The engine-side lie this column exists to explain: a verdict that passed the probe reads
        # `ready` even though the engine spent half a second swapping, because that is the state at the
        # dispatch boundary. The load window beside it is what makes the row honest (#211).
        assert cold.model_status == "ready"

        r2 = await _chat(client, key, model)  # warm verdict reused: the gate runs, finds it resident
        assert r2.status_code == 200, r2.text
        served = [row for row in await _log_rows(model) if row.status == 200]
        assert len(served) == 2
        reuse = max(served, key=lambda row: row.id or 0)
        # A number, not NULL: "gate ran, nothing to load" and "no gate ran" are different facts (#66).
        assert reuse.warm_gate_ms is not None
        assert reuse.warm_gate_ms < cold.warm_gate_ms
    finally:
        await _teardown(client, engine, router)


async def test_a_server_the_gate_never_runs_leaves_the_window_absent_not_zero():
    """A multi-model server has no warm gate, so its rows must read NULL rather than 0 ms.

    `single_model_mode=False` never enters the gate (`proxy/router.py`), and the candidate's window is
    reset per attempt so nothing from an earlier candidate can ride onto this row. The model is resident
    at engine start: the point is that nothing was gated at all, so no probe ran either — the same
    request on a single-model server would have cost a probe before dispatching.
    """
    uid = uuid.uuid4().hex[:8]
    model = f"gate-none-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine(
        {model: 0.5}, events, kind="opaque", initial_loaded={model}
    )
    engine, router, key, _sid, client = await _boot(engine_app, single_model_mode=False)
    try:
        r = await _chat(client, key, model)
        assert r.status_code == 200, r.text
        assert _kinds(events) == [(model, "real")], "a multi-model server ran the warm gate"
        served = [row for row in await _log_rows(model) if row.status == 200]
        assert len(served) == 1
        assert served[0].warm_gate_ms is None
    finally:
        await _teardown(client, engine, router)


async def test_the_gate_s_own_failed_attempt_carries_the_window_the_refusal_does_not():
    """Per attempt, not per client request (#211 decision 2): the seconds belong to the engine attempt.

    A probe that reached the engine and failed leaves a server-attributed `warm_probe_failed` row; the
    client's 503 is the out-of-queue refusal row (#133), which has no server and no attempt, so it
    carries no window. The wait really happened on the first row — that is the row a cost model has to
    read, and the reason summing a request's rows is the correct total when a request warms two servers.
    """
    uid = uuid.uuid4().hex[:8]
    model = f"gate-probe-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine(
        {model: 0.3}, events, kind="opaque", probe_override=(500, 0.5, False)
    )
    engine, router, key, _sid, client = await _boot(engine_app)
    try:
        r = await _chat(client, key, model)
        assert r.status_code == 503 and r.json()["error"]["code"] == "model_warming", r.text
        rows = await _log_rows(model)
        attempt = [row for row in rows if row.error_class == "warm_probe_failed"]
        refusal = [row for row in rows if row.error_class == "model_warming"]
        assert len(attempt) == 1 and len(refusal) == 1
        assert attempt[0].server_id is not None and attempt[0].warm_gate_ms is not None
        assert attempt[0].warm_gate_ms >= 400  # the probe's own half-second wait on the engine
        assert refusal[0].server_id is None and refusal[0].warm_gate_ms is None
    finally:
        await _teardown(client, engine, router)


# --------------------------------------------------------------------------- model-thrash cooldown (#333)
#
# The three cooldowns above all bound an engine that is *failing*. #333 bounds the one the router
# *causes*: a single-model machine must not be made to load back a model it has just evicted
# (`model_swap_cooldown_s`), and must not make more than `model_swap_cooldown_max_swaps` swaps per
# `model_swap_cooldown_window_s`. Both bind only where a load evicts something, both are skipped
# before the slot in #312's shape, and both yield to a caller that is starving.
def _thrash_server(server_id: int, *, single_model: bool = True,
                   engine_type: str | None = None) -> Server:
    """A server row for the guard's own unit reads — no engine behind it, nothing persisted.

    `swap_guard_holds` reads `id`, `single_model_mode` and `engine_type` plus this module's memories and
    the scheduler's queue, so a row that exists only in memory is the whole truth it can see. The family
    matters from #375 on: it is what decides whether residency may be *inferred* at all.
    """
    return Server(
        id=server_id, owner_id=1, name=f"thrash-{server_id}", connect_mode=ConnectMode.direct,
        engine_url=DEAD_ENGINE, max_concurrent=1, single_model_mode=single_model,
        engine_type=engine_type,
    )


_seq_for_tests = itertools.count(1)


def _park_waiter(server: Server, model: str, waited_s: float) -> None:
    """A waiter that has been queued on this machine for `model` for `waited_s` (#314's reader).

    Attached straight to the fleet queue with a back-dated `enqueue_time`, because the age of a waiter
    is the fact the starvation floor reads, and making that true by sleeping would make the test's
    verdict depend on how loaded the machine running it is.
    """
    sched = scheduler_registry.get(server)
    entry = QueueEntry(
        rank=1, enqueue_time=time.monotonic() - waited_s, seq=next(_seq_for_tests),
        future=asyncio.get_running_loop().create_future(), model=model,
    )
    entry.server_id = sched.server_id
    sched.wait_queue.put(entry)


async def test_a_model_the_router_just_evicted_is_not_loaded_back():
    """Ping-pong guard: the model that was just pushed out is refused before the slot (#333 scope 1/2).

    Served `keep`, then served `swap` — which the engine implemented by evicting `keep`. The caller
    that now wants `keep` again is the second half of the thrash shape, and the guard is what stops it
    from paying a third load: no engine attempt, no slot, one null-server refusal row with Retry-After.
    """
    uid = uuid.uuid4().hex[:8]
    keep = f"thrash-keep-{uid}"
    swap = f"thrash-swap-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine({keep: 0.3, swap: 0.3}, events, kind="opaque")
    engine, router, key, sid, client = await _boot(engine_app)
    try:
        # The swap must reach the engine *now* for this test's shape to exist at all, so #400's quiet
        # clock is off while it is set up: without it the second request waits out the period in the
        # queue before evicting anything, and there is no eviction left to hold. The refusal below is
        # #333's ping-pong hold, which binds before the quiet period does.
        with _settings(model_lease_idle_release_s=0.0):
            assert (await _chat(client, key, keep)).status_code == 200
            # A first load onto an idle engine evicts nothing, so it is not a swap and pays no cap.
            assert warmth.swap_counters(sid)["swaps_in_window"] == 0
            assert (await _chat(client, key, swap)).status_code == 200
        assert warmth.swap_counters(sid)["swaps_in_window"] == 1
        assert (sid, keep) in warmth._swap_hold

        factory = get_session_factory()
        async with factory() as session:
            server_row = (await session.exec(select(Server).where(Server.id == sid))).one()
        name = server_row.name

        tried = len(events)
        sched = scheduler_registry.peek(sid)
        r = await _chat(client, key, keep)
        assert r.status_code == 503, r.text
        assert r.json()["error"]["code"] == "model_swap_cooldown"
        # The hint is the rest of the hold, and it is a number the caller can act on.
        assert int(r.headers["retry-after"]) >= 1
        # #206: the message must not name a server the caller may not be able to see.
        assert name not in r.text
        assert len(events) == tried, "the refused request reached the engine"
        assert sched is not None and sched.active == 0 and sched.queued == 0
        # Which guard bit, and on which machine, is the operator's fact — it rides the log line
        # (`model_swap_cooldown_skip`, `model_swap_cooldown_all_candidates`), not the caller's
        # message (#206). Read back here rather than captured: the app logs on its own server's
        # pipeline, so the guard's verdict and the counter are what this process can assert.
        assert warmth.swap_guard_holds(server_row, keep)[0] == "ping_pong"
        assert warmth.swap_counters(sid)["swap_refusals"] == 1

        rows = await _log_rows(keep)
        refusal = [row for row in rows if row.error_class == "model_swap_cooldown"]
        assert len(refusal) == 1
        assert refusal[0].server_id is None, "a refusal is the router's decision, not the engine's"
        assert refusal[0].queue_wait_ms is None, "it was refused before its slot, so it never waited"
        assert warmth.swap_counters(sid)["swap_holds"] == 1
    finally:
        await _teardown(client, engine, router)


async def test_a_request_the_quiet_period_holds_is_queued_then_served_not_refused():
    """The ruling on #400 in one request: *eviction waits out a quiet period, it is not a refusal*.

    Served `keep`, then asked for `wanted` one request later — the shape the maintainer's shadow said
    should usually not evict. So the caller is admitted to that machine's queue like any other busy-server
    wait, and served when the period runs out: 200, not 503; `queue_wait_ms` on its row, not a refusal
    row; and the swap still happens, one period later. The period is 1.5 s here rather than the shipped
    10 so the test states the rule without paying it.
    """
    uid = uuid.uuid4().hex[:8]
    keep = f"quiet-keep-{uid}"
    wanted = f"quiet-wanted-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine({keep: 0.3, wanted: 0.3}, events, kind="opaque")
    engine, router, key, sid, client = await _boot(engine_app)
    try:
        with _settings(model_lease_idle_release_s=1.5):
            assert (await _chat(client, key, keep)).status_code == 200
            assert warmth.swap_counters(sid)["swaps_in_window"] == 0
            r = await _chat(client, key, wanted)
            assert r.status_code == 200, r.text
        assert warmth.swap_counters(sid)["swaps_in_window"] == 1, "the swap happened, after the period"
        rows = await _log_rows(wanted)
        assert not [row for row in rows if row.error_class == "model_swap_cooldown"], \
            "a quiet period never produces the cooldown refusal"
        served = [row for row in rows if row.error_class is None and row.server_id is not None]
        assert served, "and the request was served"
        assert served[0].queue_wait_ms is not None and served[0].queue_wait_ms >= 1_200, \
            "it paid its wait in the router's queue, which is where the wait is recorded"
    finally:
        await _teardown(client, engine, router)


async def test_the_ping_pong_hold_ends_and_the_model_answers_again():
    """A clock, not a grudge (#333's own wording): past the window the same request is served.

    `model_lease_idle_release_s: 0` keeps #400 out of the way: every arrival for the other model in this
    sequence is one request after a serve, so the quiet clock would hold each of them in the queue for
    its period — and the hold this test expires by hand is #333's, the one with a deadline that does not
    move.
    """
    uid = uuid.uuid4().hex[:8]
    keep = f"thrash-expire-{uid}"
    swap = f"thrash-expire-b-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine({keep: 0.3, swap: 0.3}, events, kind="opaque")
    engine, router, key, sid, client = await _boot(engine_app)
    try:
        with _settings(model_lease_idle_release_s=0.0):
            assert (await _chat(client, key, keep)).status_code == 200
            assert (await _chat(client, key, swap)).status_code == 200
            assert (await _chat(client, key, keep)).status_code == 503
            # Expire the hold rather than sleep it out: the guard's rule is "the deadline has passed",
            # and a sleep of the full window would fail on a starved loop for the wrong reason.
            warmth._swap_hold[(sid, keep)] = time.monotonic() - 0.1
            assert (await _chat(client, key, keep)).status_code == 200
            assert [e for e in events if e[0] == keep and e[1] == "real"][-1][2] == 200
    finally:
        await _teardown(client, engine, router)


async def test_the_hold_survives_a_flap_and_ends_when_nothing_is_resident():
    """#132's invalidation clears warmth and the native read but not the swap memories (#333).

    A flap that only lost the network leaves the engine holding the same model, so dropping the hold
    there would restore the thrash on the first arrival after recovery. A real restart needs no
    clearing: with nothing believed resident, the guard's own "a load that evicts nothing is not a
    swap" test spends the hold and lets the load through.
    """
    server = _thrash_server(941, single_model=True)
    warmth.reset()
    try:
        warmth._warm[(server.id, "a")] = time.monotonic() + 120
        warmth._confirm(server.id, "b", True)  # b served → a pushed out
        assert (server.id, "a") in warmth._swap_hold

        warmth.invalidate_server(server.id)
        assert (server.id, "a") in warmth._swap_hold, "a network flap must not restore the thrash"

        # Recovery on the *same* engine: `b` is proven resident again by the first arrival after the
        # flap, the rival is back, and the hold bites exactly as it did before the outage.
        warmth._warm[(server.id, "b")] = time.monotonic() + 120
        assert warmth.swap_guard_holds(server, "a")[0] == "ping_pong"

        # A restarted engine needs no clearing either: with nothing believed resident, loading `a`
        # back evicts nothing, so the guard's own scope-4 test spends the hold on that arrival.
        warmth._warm.pop((server.id, "b"))
        assert warmth.swap_guard_holds(server, "a") == ("", 0)
        assert (server.id, "a") not in warmth._swap_hold
    finally:
        warmth.reset()


def test_the_swap_rate_cap_bites_only_past_the_limit():
    """Rate guard: the cap counts observed swaps and refuses past it, with the window's end as hint."""
    warmth.reset()
    scheduler_registry.clear()
    server = _thrash_server(942)
    try:
        # `model_lease_idle_release_s=0` because this test measures the *rate* axis alone. #400's quiet
        # period defers a swap immediately after a serve — which is the state between two of these
        # confirms — so leaving it on would report the quiet hold where the cap is being measured.
        with _settings(model_swap_cooldown_s=0.0, model_swap_cooldown_max_swaps=2,
                       model_swap_cooldown_window_s=300.0, model_lease_idle_release_s=0.0):
            warmth._warm[(server.id, "m1")] = time.monotonic() + 120
            assert warmth.swap_guard_holds(server, "m2") == ("", 0)
            warmth._confirm(server.id, "m2", True)          # swap 1
            assert warmth.swap_guard_holds(server, "m3") == ("", 0)
            warmth._confirm(server.id, "m3", True)          # swap 2 — at the cap
            reason, wait_s = warmth.swap_guard_holds(server, "m4")
            assert reason == "rate"
            assert 1 <= wait_s <= 300, "the hint is when the oldest swap leaves the window"
    finally:
        warmth.reset()
        scheduler_registry.clear()


def test_the_swap_rate_cap_has_an_off_value():
    """#407: `model_swap_cooldown_max_swaps=0` is the cap off, not a cap of one. The cap was the one
    guard in this group nobody could switch off — its runtime minimum was 1 while both arms beside it
    (`model_swap_cooldown_s`, the lease pair) had 0 — and the maintainer's #382 ruling says this guard
    is a backstop meant to be retireable."""
    warmth.reset()
    scheduler_registry.clear()
    server = _thrash_server(1142)
    try:
        # The same shape the test above refuses on the third swap: cap off, so none of them is refused,
        # and the swaps are still booked, because the queue view and #381's rotation clock read them.
        with _settings(model_swap_cooldown_s=0.0, model_swap_cooldown_max_swaps=0,
                       model_swap_cooldown_window_s=300.0, model_lease_idle_release_s=0.0):
            warmth._warm[(server.id, "m1")] = time.monotonic() + 120
            for nxt in ("m2", "m3", "m4", "m5"):
                assert warmth.swap_guard_holds(server, nxt) == ("", 0), \
                    "0 per window is the cap off; the guard above refused this same fourth swap"
                warmth._confirm(server.id, nxt, True)
            assert warmth.swap_counters(server.id)["swaps_in_window"] == 4, \
                "switching the cap off does not switch the counting off"
        # The other arm is untouched by this: with the cap still off, a model the router itself just
        # evicted is still held off that machine for its ping-pong cooldown.
        with _settings(model_swap_cooldown_s=60.0, model_swap_cooldown_max_swaps=0,
                       model_lease_idle_release_s=10.0):
            other = _thrash_server(1143)
            warmth._warm[(other.id, "m1")] = time.monotonic() + 120
            warmth._confirm(other.id, "m2", True)            # m1 pushed out
            assert warmth.swap_guard_holds(other, "m1")[0] == "ping_pong", \
                "the cap's off value is the cap alone"
    finally:
        warmth.reset()
        scheduler_registry.clear()


def test_the_swap_rate_cap_gives_way_to_a_machine_nobody_is_waiting_for():
    """The rate guard's starvation floor: a machine that has served nothing for a window may swap."""
    warmth.reset()
    scheduler_registry.clear()
    server = _thrash_server(943)
    try:
        # Quiet period off for the same reason as the test above: this one is about the rate cap's own
        # starvation floor, and #400's clock would bind between the swap and the assertion.
        with _settings(model_swap_cooldown_s=0.0, model_swap_cooldown_max_swaps=1,
                       model_swap_cooldown_window_s=300.0, model_lease_idle_release_s=0.0):
            warmth._warm[(server.id, "m1")] = time.monotonic() + 120
            warmth._confirm(server.id, "m2", True)          # swap 1 — cap reached
            assert warmth.swap_guard_holds(server, "m3")[0] == "rate"
            # Nothing served for a whole window: the cache the cap protects belongs to no caller.
            warmth._last_service[server.id] = time.monotonic() - 301.0
            assert warmth.swap_guard_holds(server, "m3") == ("", 0)
    finally:
        warmth.reset()
        scheduler_registry.clear()


# --------------------------------------------------------------------------- the quiet period (#400)


def test_a_model_this_machine_just_served_is_not_pushed_out_for_another():
    """The quiet period (#400): a resident model gets the window in which the next request it could
    have served warm would have arrived, instead of losing its cache to whichever caller arrived first.

    The maintainer's ruling is the whole shape of this assertion: *eviction waits out a quiet period, it
    is not a refusal*. So the reason is the quiet one — which the candidate walk treats as "keep this
    machine and queue on it", not as a pass-over — and the wait is mirrored to the dispatcher with its
    deadline, because the eviction an already-queued waiter walks into happens at the dispatch.
    """
    warmth.reset()
    scheduler_registry.clear()
    server = _thrash_server(951)
    try:
        with _settings(model_lease_idle_release_s=10.0):
            warmth._confirm(server.id, "m1", True)   # a real serve of m1: resident, and stamped
            reason, wait_s = warmth.swap_guard_holds(server, "m2")
            assert reason == warmth.QUIET_REASON
            assert 1 <= wait_s <= 10, "the hint is the rest of the wait, never a guess (#362)"
            fact = scheduler_registry.load_states.claim(server.id, "m2")
            assert fact is not None and fact.state == START_QUIET, \
                "the dispatcher has to decline the pair too, or a queued waiter pays the eviction"
    finally:
        warmth.reset()
        scheduler_registry.clear()


def test_the_quiet_period_binds_only_when_a_swap_would_evict_something():
    """#333 scope 4's rule first, and for the same reason: a load that evicts nothing is not a swap.

    An idle single-model engine bringing up its first model has no resident model to protect, and a
    host that really holds several models is not being pushed anywhere. Taxing either would make the
    quiet period a delay on the one thing it is not about.
    """
    warmth.reset()
    scheduler_registry.clear()
    idle = _thrash_server(952)
    multi = _thrash_server(953, single_model=False)
    try:
        with _settings(model_lease_idle_release_s=10.0):
            assert warmth.swap_guard_holds(idle, "m1") == ("", 0), "nothing resident: nothing to protect"
            warmth._warm[(multi.id, "m1")] = time.monotonic() + 120
            assert warmth.swap_guard_holds(multi, "m2") == ("", 0), "multi-model: a load evicts nothing"
    finally:
        warmth.reset()
        scheduler_registry.clear()


def test_the_quiet_clock_restarts_while_the_resident_model_keeps_serving():
    """What the period measures is *time since this machine last served*, so the clock restarts on every
    serve. Without that, a model with steady traffic would lose its cache the moment the *first* window
    expired, however busy it had been since — the opposite of the rule, and the failure mode #165's
    residency floor was written against: a guard protecting a cache starving a cache.
    """
    warmth.reset()
    scheduler_registry.clear()
    server = _thrash_server(954)
    try:
        with _settings(model_lease_idle_release_s=10.0):
            warmth._confirm(server.id, "m1", True)   # a real serve: resident, and stamped for the clock
            assert warmth.swap_guard_holds(server, "m2") == (warmth.QUIET_REASON, 10)
            # Most of the period ago, m1 served again — the wait is now nearly over.
            warmth._served_at[server.id]["m1"] = time.monotonic() - 9.5
            reason, wait_s = warmth.swap_guard_holds(server, "m2")
            assert reason == warmth.QUIET_REASON and 1 <= wait_s <= 3, \
                "the hint shrank with the clock: about half a second of hold left, not ten"
            # m1 serves once more, and the wait is a full period again.
            warmth._confirm(server.id, "m1", True)
            assert warmth.swap_guard_holds(server, "m2") == (warmth.QUIET_REASON, 10)
    finally:
        warmth.reset()
        scheduler_registry.clear()


def test_an_expired_quiet_period_is_released_from_the_mirror_as_well_as_the_walk():
    """The period running out has to clear *both* halves. The candidate walk re-reads `_served_at` every
    time, so the walk would let the load through; but the dispatcher reads only the mirror, so a claim
    left behind would keep declining the pair after the wait it stands for had ended.
    """
    warmth.reset()
    scheduler_registry.clear()
    server = _thrash_server(955)
    try:
        with _settings(model_lease_idle_release_s=10.0):
            warmth._confirm(server.id, "m1", True)   # a real serve: resident, and stamped for the clock
            assert warmth.swap_guard_holds(server, "m2")[0] == warmth.QUIET_REASON
            assert scheduler_registry.load_states.claim(server.id, "m2") is not None
            warmth._served_at[server.id]["m1"] = time.monotonic() - 11.0
            assert warmth.swap_guard_holds(server, "m2") == ("", 0)
            assert scheduler_registry.load_states.claim(server.id, "m2") is None
    finally:
        warmth.reset()
        scheduler_registry.clear()


def test_the_quiet_period_never_replaces_what_the_swap_guards_were_already_refusing():
    """The quiet period is evaluated **last**, only when both #333 axes would let the swap through.

    A pair already refused on its cooldown or its rate cap keeps the reason, the hint and the 503 shape
    it had before this rule existed. That ordering is what makes the change safe to read: nothing here
    is softer than what was already binding, and no refusal is re-attributed to a guard that is not the
    one stopping it.
    """
    warmth.reset()
    scheduler_registry.clear()
    server = _thrash_server(956)
    try:
        with _settings(model_lease_idle_release_s=10.0, model_swap_cooldown_s=60.0):
            warmth._warm[(server.id, "a")] = time.monotonic() + 120
            warmth._confirm(server.id, "b", True)              # a pushed out; both guards now apply to a
            assert warmth.swap_guard_holds(server, "a")[0] == "ping_pong", \
                "a model the router itself just evicted is refused for the older, harder reason"
        with _settings(model_lease_idle_release_s=10.0, model_swap_cooldown_s=0.0,
                       model_swap_cooldown_max_swaps=1, model_swap_cooldown_window_s=300.0):
            # Fresh machine: one swap booked, so the cap binds — and it keeps the reason.
            server2 = _thrash_server(957)
            warmth._warm[(server2.id, "m1")] = time.monotonic() + 120
            warmth._confirm(server2.id, "m2", True)            # swap 1, cap reached
            assert warmth.swap_guard_holds(server2, "m3")[0] == "rate"
    finally:
        warmth.reset()
        scheduler_registry.clear()


def test_a_swap_that_happened_leaves_the_pushed_out_model_on_a_fixed_hold_not_a_moving_clock():
    """The quiet period ends on the model it was protecting the moment the swap happens — the eviction it
    guarded has been paid. What keeps that model off the machine from then on is #333's ping-pong hold,
    whose deadline does *not* move on every serve: a clock that restarted each time something else was
    served would be a way of never loading a model back at all.
    """
    warmth.reset()
    scheduler_registry.clear()
    server = _thrash_server(958)
    try:
        with _settings(model_lease_idle_release_s=10.0, model_swap_cooldown_s=60.0):
            warmth._warm[(server.id, "a")] = time.monotonic() + 120
            warmth._confirm(server.id, "b", True)              # swap: a out, b in
            assert warmth.swap_guard_holds(server, "a")[0] == "ping_pong"
            # A serve of the new model must not convert the fixed hold into a renewable one.
            warmth._confirm(server.id, "b", True)
            reason, wait_s = warmth.swap_guard_holds(server, "a")
            assert reason == "ping_pong" and wait_s <= 61
            fact = scheduler_registry.load_states.claim(server.id, "a")
            assert fact is not None and fact.state == START_HELD
    finally:
        warmth.reset()
        scheduler_registry.clear()


def test_the_quiet_period_is_off_at_zero_and_with_the_warm_guard():
    """Two switches, both honoured. `0` is the operator's off-switch on the Settings page, and
    `warm_guard_enabled: false` means "route exactly as before #103" — a new delay could not be true of
    a router whose warm-handoff behaviour is the pre-#103 one.
    """
    warmth.reset()
    scheduler_registry.clear()
    server = _thrash_server(959)
    try:
        warmth._warm[(server.id, "m1")] = time.monotonic() + 120
        with _settings(model_lease_idle_release_s=0.0):
            assert warmth.swap_guard_holds(server, "m2") == ("", 0)
        with _settings(model_lease_idle_release_s=10.0, warm_guard_enabled=False):
            assert warmth.swap_guard_holds(server, "m2") == ("", 0)
    finally:
        warmth.reset()
        scheduler_registry.clear()


async def test_the_quiet_period_yields_to_a_waiter_that_has_already_paid_it():
    """#165's residency floor applies to a quiet period as it does to #333's holds: a guard that
    protects a cache must never become the reason a real caller waits longer than it would have taken to
    load. A waiter here is queued on *this* machine, so the read is this machine's own queue rather than
    #314's fleet scan.
    """
    warmth.reset()
    scheduler_registry.clear()
    server = _thrash_server(960)
    try:
        with _settings(model_lease_idle_release_s=10.0):
            warmth._confirm(server.id, "m1", True)   # a real serve: resident, and stamped for the clock
            assert warmth.swap_guard_holds(server, "m2")[0] == warmth.QUIET_REASON
            # Younger than the wait has left to run: the period still protects something.
            _park_waiter(server, "m2", 4.0)
            assert warmth.swap_guard_holds(server, "m2")[0] == warmth.QUIET_REASON
            # Older than the whole period: it has already paid it, and making it wait more buys nothing.
            _park_waiter(server, "m2", 20.0)
            assert warmth.swap_guard_holds(server, "m2") == ("", 0)
            assert scheduler_registry.load_states.claim(server.id, "m2") is None
    finally:
        warmth.reset()
        scheduler_registry.clear()


async def test_the_ping_pong_hold_yields_to_a_waiter_that_has_already_waited():
    """#314's backlog reader is the escape hatch (#333 scope 3) — and only for an old enough waiter."""
    warmth.reset()
    scheduler_registry.clear()
    server = _thrash_server(944)
    try:
        with _settings(model_swap_cooldown_s=60.0):
            warmth._warm[(server.id, "a")] = time.monotonic() + 120
            warmth._confirm(server.id, "b", True)           # a pushed out, held for 60 s
            assert warmth.swap_guard_holds(server, "a")[0] == "ping_pong"

            # A waiter younger than the rest of the hold does not release it: refusing it costs it
            # nothing, and loading would pay a swap for a request that has barely waited.
            _park_waiter(server, "a", 5.0)
            assert warmth.swap_guard_holds(server, "a")[0] == "ping_pong"

            # A waiter older than the hold has already paid the cooldown's worth of waiting.
            _park_waiter(server, "a", 90.0)
            assert warmth.swap_guard_holds(server, "a") == ("", 0)
    finally:
        warmth.reset()
        scheduler_registry.clear()


def test_a_multi_model_machine_pays_no_swap_tax():
    """Scope 4: on a host that really holds several models a load is not a swap (#333)."""
    warmth.reset()
    scheduler_registry.clear()
    server = _thrash_server(945, single_model=False)
    try:
        warmth._warm[(server.id, "m1")] = time.monotonic() + 120
        with _settings(model_swap_cooldown_max_swaps=1):
            warmth._confirm(server.id, "m2", False)         # multi-model: nothing was evicted
            assert warmth.swap_guard_holds(server, "m3") == ("", 0)
        assert warmth.swap_counters(server.id)["swaps_in_window"] == 0
        assert warmth.swap_counters(server.id)["swap_holds"] == 0
    finally:
        warmth.reset()
        scheduler_registry.clear()


async def test_the_swap_guard_is_off_when_the_warm_guard_is_off():
    """`warm_guard_enabled: false` means "route exactly as before #103" — no new refusal class."""
    uid = uuid.uuid4().hex[:8]
    keep = f"thrash-off-{uid}"
    swap = f"thrash-off-b-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine(
        {keep: 0.3, swap: 0.3}, events, kind="opaque", serve_cold_real=True
    )
    engine, router, key, sid, client = await _boot(engine_app)
    try:
        with _settings(warm_guard_enabled=False):
            assert (await _chat(client, key, keep)).status_code == 200
            assert (await _chat(client, key, swap)).status_code == 200
            assert (await _chat(client, key, keep)).status_code == 200, "the guard is not off"
        assert warmth.swap_counters(sid) == {
            "swaps_in_window": 0, "swap_refusals": 0, "swap_holds": 0,
        }, "a guard that is off must not leave bookkeeping behind"
        assert not warmth._swap_hold
    finally:
        await _teardown(client, engine, router)


async def test_the_swap_counters_reach_the_owner_only_live_rows():
    """Scope 6: the counter is on the fleet rows, and withheld with the rest of a foreign load (#206)."""
    uid = uuid.uuid4().hex[:8]
    keep = f"thrash-count-{uid}"
    swap = f"thrash-count-b-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine({keep: 0.3, swap: 0.3}, events, kind="opaque")
    engine, router, key, sid, client = await _boot(engine_app)
    try:
        # #400's quiet clock is off: which account may read the counters is the whole of this test, and
        # the second request would otherwise sit in the queue for the period before the swap was booked.
        with _settings(model_lease_idle_release_s=0.0):
            assert (await _chat(client, key, keep)).status_code == 200
            assert (await _chat(client, key, swap)).status_code == 200

        factory = get_session_factory()
        async def _rows(user_id: int | None, is_admin: bool) -> list[dict]:
            async with factory() as session:
                return await analytics.server_status(session, user_id=user_id, is_admin=is_admin)

        mine = [row for row in await _rows(None, True) if row["id"] == sid]
        assert mine[0]["swaps_in_window"] == 1
        assert mine[0]["swap_holds"] == 1

        # A second account that only has this server shared with it reads no load figures at all.
        async with factory() as session:
            stranger = User(username=f"thrash-viewer-{uid}", password_hash=hash_password("x"),
                            is_admin=False)
            session.add(stranger)
            await session.commit()
            await session.refresh(stranger)
            server = (await session.exec(select(Server).where(Server.id == sid))).one()
            server.share_scope = ShareScope.all
            session.add(server)
            await session.commit()
        shared = [row for row in await _rows(stranger.id, False) if row["id"] == sid]
        assert shared, "a shared server stays visible"
        for key_name in ("swaps_in_window", "swap_refusals", "swap_holds"):
            assert shared[0][key_name] is None, key_name
    finally:
        await _teardown(client, engine, router)


def test_the_swap_settings_are_runtime_knobs_on_the_warm_card():
    """Scope 5: settings, not policy — editable live, grouped with the warm guard they complement.

    #400's quiet period joins the list. It is not a refusal knob, but it is the knob that decides how
    long a request waits before a machine swaps, so an operator reading the log line
    `model_swap_quiet_queue` has to find it on the same card as the two guards that produced it.

    #1124's key-by-key review moved the release half of the lease into the Advanced tier, ruling it a
    cadence constant rather than the knob an operator reaches for when clients start getting refused.
    A demotion is presentation only (#251): the key stays a runtime row, keeps its label and meaning,
    and stays on this card. So the guard states both halves — the tier changed, the membership did not.
    """
    for key in ("model_swap_cooldown_s", "model_swap_cooldown_window_s",
                "model_swap_cooldown_max_swaps", "model_lease_idle_release_s"):
        assert key in RUNTIME_SETTINGS, key
        assert key in settings_catalog.SETTING_LABELS, key
        assert key in settings_catalog.SETTING_MEANINGS, key
        # Neither tier claim is the other: #303's `TUNING_DEFAULTS` marks defaults that were
        # *researched*, and #1124 kept the lease pair out of it while demoting where it renders.
        assert key not in settings_catalog.TUNING_DEFAULTS, key
    # The three cooldown knobs stay above the fold: a caller asking "why am I getting 503s" has to
    # find these without expanding a collapsed card.
    for key in ("model_swap_cooldown_s", "model_swap_cooldown_window_s",
                "model_swap_cooldown_max_swaps"):
        assert key not in settings_catalog.ADVANCED_KEYS, key
    # The release half is the one #1124 demoted, and it must still be claimed by this card rather
    # than falling through to the "Other" fail-safe (`tests/test_settings_advanced_tier.py`).
    assert "model_lease_idle_release_s" in settings_catalog.ADVANCED_KEYS
    warm_keys = {name: keys for name, _title, _blurb, keys in settings_catalog.ROUTING_GROUPS}["warm"]
    for key in ("model_swap_cooldown_s", "model_swap_cooldown_window_s",
                "model_swap_cooldown_max_swaps", "model_lease_idle_release_s"):
        assert key in warm_keys, key


def test_the_swap_cap_sees_a_model_the_engine_still_holds_after_a_quiet_gap():
    """#366: the guard decides with the engine's residency, not with memory aged out at `warm_valid_s`.

    The shape measured on `7600` on 2026-11-06: four swaps booked inside the window, then 170 s of
    quiet — long enough for the warm map to expire, short enough that all four swaps were still inside
    `model_swap_cooldown_window_s`. #334's pre-warm then loaded a fifth model and the log line read
    `swaps_in_window: 5` against a cap of 4, because `_resident_rivals` had found nothing: no warm flag,
    no cached native read (only an admission fills that one), no in-flight model. The engine had been
    answering `/api/v0/models` with its resident model on every health cycle the whole time.
    """
    warmth.reset()
    scheduler_registry.clear()
    server = _thrash_server(947)
    try:
        with _settings(model_swap_cooldown_s=0.0, model_swap_cooldown_max_swaps=2,
                       model_swap_cooldown_window_s=300.0):
            now = time.monotonic()
            warmth._swap_times[server.id] = [now - 130.0, now - 60.0]   # the cap is reached
            warmth._last_service[server.id] = now - 170.0               # quiet, but not a whole window
            assert warmth.swap_guard_holds(server, "m3") == ("", 0), \
                "today's blind spot: nothing resident in memory, so no swap to bound (#333 scope 4)"

            warmth.note_native_residency(server.id, {"m1": LOADED, "m2": NOT_LOADED, "m3": NOT_LOADED})
            assert warmth.resident_rivals(server.id, "m3") == ["m1"], \
                "the engine's own answer is a rival the guard must see"
            reason, wait_s = warmth.swap_guard_holds(server, "m3")
            assert reason == "rate"
            assert 1 <= wait_s <= 300, "the hint is when the oldest swap leaves the window"
    finally:
        warmth.reset()
        scheduler_registry.clear()


def test_a_native_read_taken_before_a_swap_does_not_resurrect_the_pushed_out_model():
    """#226 still outranks #366: a health read that left the engine before the swap is dropped.

    The correction stamp is what makes publishing the discovery read safe. `LOADED` in this cache is the
    answer that admits real traffic past the gate without a fresh read, so a read that was in flight
    while the machine swapped must not put the evicted model back — the lie is what the load-average-81
    500 in #226 was. A newer read is the next cycle's, so declining the stale one costs an interval.
    """
    warmth.reset()
    scheduler_registry.clear()
    server = _thrash_server(948)
    try:
        warmth.note_native_residency(server.id, {"a": LOADED, "b": NOT_LOADED})
        assert warmth._native_resident_rivals(server.id, "b") == ["a"]
        warmth._confirm(server.id, "b", True)            # serving b evicted a, and corrected the cache
        assert warmth._native_resident_rivals(server.id, "b") == []

        stale = time.monotonic() - 5.0                   # the request left the engine before the swap
        warmth.note_native_residency(server.id, {"a": LOADED, "b": NOT_LOADED}, observed_at=stale)
        assert warmth._native_resident_rivals(server.id, "b") == [], \
            "a read older than the router's own correction cannot overwrite it"

        warmth.note_native_residency(server.id, {"a": LOADED, "b": NOT_LOADED},
                                     observed_at=time.monotonic())
        assert warmth._native_resident_rivals(server.id, "b") == ["a"], \
            "a newer read wins: the engine reloaded a, and the guard should see that"
    finally:
        warmth.reset()
        scheduler_registry.clear()


def test_an_opaque_engine_teaches_no_residency():
    """#66: an engine that publishes no load state teaches the guard nothing (#333 scope 4 kept)."""
    warmth.reset()
    scheduler_registry.clear()
    server = _thrash_server(949)
    try:
        with _settings(model_swap_cooldown_max_swaps=1, model_swap_cooldown_window_s=300.0):
            now = time.monotonic()
            warmth._swap_times[server.id] = [now - 10.0]
            warmth._last_service[server.id] = now
            warmth.note_native_residency(server.id, None)   # the discovery read for vLLM, oMLX, hosted
            assert warmth.resident_rivals(server.id, "m2") == []
            assert warmth.swap_guard_holds(server, "m2") == ("", 0)
    finally:
        warmth.reset()
        scheduler_registry.clear()


async def test_a_health_cycle_makes_the_resident_model_visible_without_traffic():
    """The discovery read is what fills residency now (#366): a quiet machine is not an empty one.

    Driven through the real cycle rather than the module's own dict, because the finding was that two
    components read the same engine fact through different pipes: discovery wrote `ServerModel.status`
    and warmth's residency cache stayed empty until someone routed to the machine. `warmth.reset()`
    after boot stands in for `warm_valid_s` expiring with nobody asking.
    """
    uid = uuid.uuid4().hex[:8]
    resident = f"quiet-resident-{uid}"
    wanted = f"quiet-wanted-{uid}"
    events: list[tuple[str, str, int]] = []
    engine_app = _make_jit_engine(
        {resident: 0.3, wanted: 0.3}, events, kind="lmstudio", initial_loaded={resident}
    )
    engine, router, _key, sid, client = await _boot(engine_app)
    try:
        warmth.reset()
        assert warmth.resident_rivals(sid, wanted) == []  # the memory has aged out, nothing has arrived
        assert await discover_server(sid)
        assert warmth.resident_rivals(sid, wanted) == [resident], \
            "the engine said which model it holds, and the guard must be able to see it"
        assert not any(e[1] == "real" for e in events), "residency was read, not served into"
    finally:
        await _teardown(client, engine, router)


def test_a_model_proven_resident_is_never_held_out_by_the_memory():
    """#312's rule again, on the new memory: the router's current fact outranks what it remembers."""
    warmth.reset()
    scheduler_registry.clear()
    server = _thrash_server(946)
    try:
        warmth._swap_hold[(server.id, "a")] = time.monotonic() + 3600
        warmth._warm[(server.id, "a")] = time.monotonic() + 120  # proven resident since the swap
        warmth._warm[(server.id, "b")] = time.monotonic() + 120  # so there is a rival, and a hold
        assert warmth.swap_guard_holds(server, "a") == ("", 0)
        # The hold is stale rather than protective, and is dropped rather than kept to bite later.
        assert (server.id, "a") not in warmth._swap_hold
    finally:
        warmth.reset()
        scheduler_registry.clear()


# --------------------------------------------------------------------------- inferred residency (#375)
#
# Ruled 2026-11-18 (comment 13394): for **oMLX and LM Studio**, "the model this machine last served is
# resident until something else loaded" is a residency **fact**; vLLM and hosted OpenAI-compatible
# endpoints stay unknown. The gap it closes is #366's measured one — after `warm_valid_s` of quiet, or on
# a family that cannot be asked at all, `_resident_rivals()` had nothing to report and
# `swap_guard_holds()` concluded there was no swap to bound, which is how `7600` booked a 5th swap inside
# a window capped at 4. These four tests are the ruling's four moving parts: the inference binds the
# guard; a family the ruling did not name infers nothing; the engine's own answer outranks the inference;
# and the claim the inference licenses outlives the warm proof it came from.

def test_an_engine_that_cannot_be_asked_still_holds_a_residency_fact():
    """#375's whole point: an opaque single-model machine is not a machine holding nothing.

    The state here is #366's blind one on purpose — the served dispatch has proven `a` resident, and then
    the machine is invalidated (a flap, a rediscovery), which is exactly the moment `warm_valid_s` of
    quiet used to erase: warm flags gone, no native read possible, only the fact that this machine last
    answered with `a`. The guard must still name a rival and defer the eviction, because a swap it cannot
    see is a swap it cannot count, and #333's cap is calibrated on that count.
    """
    warmth.reset()
    scheduler_registry.clear()
    box = _thrash_server(971, engine_type=EngineType.omlx.value)
    try:
        with _settings(model_lease_idle_release_s=10.0, model_swap_cooldown_s=0.0):
            warmth._confirm(box.id, "resident-a", True, engine_type=box.engine_type)
            warmth.invalidate_server(box.id)  # the blind state #366 measured

            assert warmth.resident(box.id, "resident-a") is True, \
                "the model this machine last answered with is resident for the families #375 named"
            assert warmth.resident_rivals(box.id, "wanted-b") == ["resident-a"]

            reason, wait_s = warmth.swap_guard_holds(box, "wanted-b")
            assert reason == warmth.QUIET_REASON and wait_s >= 1, (
                "the inference feeds the lease, which is a wait and not a refusal (#400's ruling is "
                "untouched by #375: an inference may make a swap visible, not turn a defer into a 503)")
    finally:
        warmth.reset()
        scheduler_registry.clear()


def test_a_family_the_ruling_did_not_name_infers_no_residency():
    """The other half of the answer: vLLM and hosted endpoints stay unknown, on the conservative path.

    #333's scope 4 is the reason this control matters as much as the inference: a guard that imagines a
    resident model refuses a load that evicts nothing. On a family the ruling left unknown, an idle
    machine must keep reading as a machine holding nothing.
    """
    warmth.reset()
    scheduler_registry.clear()
    vllm = _thrash_server(972, engine_type=EngineType.vllm.value)
    unfingerprinted = _thrash_server(973, engine_type=None)  # hosted OpenAI-compatible: no adapter at all
    try:
        with _settings(model_lease_idle_release_s=10.0, model_swap_cooldown_s=0.0):
            for box in (vllm, unfingerprinted):
                warmth._confirm(box.id, "resident-a", True, engine_type=box.engine_type)
                warmth.invalidate_server(box.id)
                assert warmth.resident(box.id, "resident-a") is False
                assert warmth.resident_rivals(box.id, "wanted-b") == []
                assert warmth.swap_guard_holds(box, "wanted-b") == ("", 0)
    finally:
        warmth.reset()
        scheduler_registry.clear()


def test_the_engines_own_answer_outranks_the_inferred_residency():
    """Written by serving, corrected by evidence: the inference is self-correcting, not optimistic.

    LM Studio publishes load state, so this is the case where the router's inference and the engine's
    answer can disagree — and the ruling's rule is the one #66 already states for every other residency
    read: the engine wins, including when it contradicts a model this process served.
    """
    warmth.reset()
    scheduler_registry.clear()
    box = _thrash_server(974, engine_type=EngineType.lmstudio.value)
    try:
        with _settings(model_lease_idle_release_s=10.0, model_swap_cooldown_s=0.0):
            warmth._confirm(box.id, "resident-a", True, engine_type=box.engine_type)
            warmth.invalidate_server(box.id)
            assert warmth.resident(box.id, "resident-a") is True

            warmth.note_native_residency(box.id, {"resident-a": NOT_LOADED, "wanted-b": LOADED})
            assert warmth.resident(box.id, "resident-a") is False
            assert warmth.resident_rivals(box.id, "wanted-b") == []
            assert warmth.swap_guard_holds(box, "wanted-b") == ("", 0), \
                "a load that evicts nothing pays no swap tax (#333 scope 4), inference included"

            # And the inference is not gone forever: serving moves the fact to what was just served.
            warmth._confirm(box.id, "resident-a", True, engine_type=box.engine_type)
            assert warmth.resident(box.id, "resident-a") is True
            assert warmth.resident_rivals(box.id, "wanted-b") == ["resident-a"]
    finally:
        warmth.reset()
        scheduler_registry.clear()


def test_an_inferred_resident_claim_outlives_the_warm_proof_it_came_from():
    """#397's mirror carries the ruled expiry — "until evidence says otherwise" — and only there.

    Every other family's mirrored claim dies with the warm proof that wrote it, which is #397's bar that
    a projection must not be more optimistic than what it projects. For the two named families the ruling
    *is* an unbounded claim, so the mirror carries no deadline and the evidence that clears it is a native
    read saying otherwise or the machine going away. Left unbounded on a family the ruling did not name,
    #497's fleet-wide award would hand a machine's next request to whichever model it happened to serve
    longest ago.
    """
    warmth.reset()
    scheduler_registry.clear()
    inferred = _thrash_server(975, engine_type=EngineType.omlx.value)
    unknown = _thrash_server(976, engine_type=EngineType.vllm.value)
    try:
        warmth._confirm(inferred.id, "a", True, engine_type=inferred.engine_type)
        warmth._confirm(unknown.id, "a", True, engine_type=unknown.engine_type)
        for box in (inferred, unknown):
            fact = scheduler_registry.load_states.claim(box.id, "a")
            assert fact is not None and fact.state == START_RESIDENT
        assert scheduler_registry.load_states.claim(inferred.id, "a").until is None
        assert scheduler_registry.load_states.claim(unknown.id, "a").until is not None
    finally:
        warmth.reset()
        scheduler_registry.clear()
