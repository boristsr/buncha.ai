"""Phase 6 integration tests (§16.6 acceptance): sticky Responses routing and the
priority queue under saturation.

Runs the router + mock engine(s) in one event loop. Model names are unique per test
(uuid-scoped) so servers from other tests never collide with routing here.
"""
from __future__ import annotations

import asyncio
import os
import socket
import time
import uuid

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from sqlmodel import select

from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app as router_app
from buncha_ai.models import ClientKey, ConnectMode, KeyPriority, Server, ServerModel, User
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.routing.metrics import metrics_registry

# Long set (#354): 14.8 s measured — the tests wait on real router timers and stub-engine latency.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _make_engine(model_name: str, served_by: str, *, slow_s: float = 0.0) -> FastAPI:
    """A mock engine advertising one model and tagging responses with `served_by` so a
    test can tell which server actually handled a request."""
    app = FastAPI()

    @app.get("/v1/models")
    async def _models():
        return {"object": "list", "data": [{"id": model_name, "object": "model", "owned_by": "mock"}]}

    @app.post("/v1/responses")
    async def _responses(request: Request):
        body = await request.json()
        if slow_s:
            await asyncio.sleep(slow_s)
        return {
            "id": f"resp-{served_by}", "object": "response", "model": body.get("model"),
            "served_by": served_by, "output": [{"type": "message", "content": "ok"}],
        }

    @app.post("/v1/chat/completions")
    async def _chat(request: Request):
        body = await request.json()
        if slow_s:
            await asyncio.sleep(slow_s)
        return {
            "id": "chatcmpl-1", "object": "chat.completion", "model": body.get("model"),
            "served_by": served_by,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    return app


def _make_recording_engine(
    delays: dict[str, float], runs: list[tuple[str, float, float]]
) -> FastAPI:
    """A mock engine advertising every model in `delays`; logs (model, start, end) wall
    intervals so a test can prove what actually overlapped on the engine (#98)."""
    app = FastAPI()

    @app.get("/v1/models")
    async def _models():
        return {"object": "list", "data": [
            {"id": m, "object": "model", "owned_by": "mock"} for m in delays
        ]}

    @app.post("/v1/chat/completions")
    async def _chat(request: Request):
        body = await request.json()
        model = body.get("model")
        start = time.monotonic()
        await asyncio.sleep(delays[model])
        runs.append((model, start, time.monotonic()))
        return {
            "id": "chatcmpl-1", "object": "chat.completion", "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    @app.post("/v1/embeddings")
    async def _embeddings(request: Request):
        body = await request.json()
        model = body.get("model")
        start = time.monotonic()
        await asyncio.sleep(delays[model])
        runs.append((model, start, time.monotonic()))
        return {
            "object": "list", "model": model,
            "data": [{"object": "embedding", "embedding": [0.1, 0.2, 0.3], "index": 0}],
            "usage": {"prompt_tokens": 1, "total_tokens": 1},
        }

    return app


async def _start(app: FastAPI, port: int):
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            return server, task
        await asyncio.sleep(0.05)
    raise RuntimeError(f"server on port {port} failed to start")


async def _shutdown(*pairs) -> None:
    for server, task in pairs:
        if server is not None:
            server.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5)
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass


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
            user_id=user_id, name="test-key", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False,
        ))
        await session.commit()
    return raw


async def _create_server(
    owner_id: int, engine_port: int, *, max_concurrent: int = 1, single_model_mode: bool = False,
) -> int:
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=f"direct-{engine_port}", connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", max_concurrent=max_concurrent,
            single_model_mode=single_model_mode,  # #98 admission flag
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


async def test_sticky_responses_hard_routes_to_owning_server():
    """A `previous_response_id` request must return to the server that produced the
    response, even when scoring would prefer a different (faster) server (§6.8)."""
    model_name = f"resp-{uuid.uuid4().hex[:8]}"
    port_a, port_b, router_port = _free_port(), _free_port(), _free_port()
    engine_a = await _start(_make_engine(model_name, "A"), port_a)
    engine_b = await _start(_make_engine(model_name, "B"), port_b)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_a = await _create_server(admin_id, port_a)
        server_b = await _create_server(admin_id, port_b)
        assert await _wait_models(server_a) and await _wait_models(server_b)

        headers = {"Authorization": f"Bearer {key}"}
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", headers=headers) as client:
            # First turn: no metrics yet → deterministic tie-break picks the lower-id server (A).
            first = await client.post("/v1/responses", json={"model": model_name, "input": "hi"})
            assert first.status_code == 200
            assert first.json()["served_by"] == "A"
            response_id = first.json()["id"]
            assert response_id == "resp-A"

        # Make B strictly better than A on throughput and latency.
        metrics_registry.get(server_a).update(tps=1.0, latency_ms=1000.0, ok=True)
        metrics_registry.get(server_b).update(tps=1000.0, latency_ms=100.0, ok=True)

        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", headers=headers) as client:
            # Sticky must override scoring and return to A despite B now scoring higher.
            second = await client.post(
                "/v1/responses",
                json={"model": model_name, "input": "again", "previous_response_id": response_id},
            )
            assert second.status_code == 200
            assert second.json()["served_by"] == "A"

            # An unknown previous_response_id is a 400 in the OpenAI envelope.
            bad = await client.post(
                "/v1/responses",
                json={"model": model_name, "input": "x", "previous_response_id": "resp-does-not-exist"},
            )
            assert bad.status_code == 400
            assert bad.json()["error"]["code"] == "previous_response_id_not_found"
    finally:
        metrics_registry.drop(server_a)
        metrics_registry.drop(server_b)
        await _shutdown(engine_a, engine_b, router)


async def test_sticky_conflict_honors_model_and_drops_chain():
    """A `previous_response_id` chain built on model M, continued with a *different* model X,
    must honor the requested model (route X normally) instead of overriding it back to M (§6.8)."""
    model_m = f"chainM-{uuid.uuid4().hex[:8]}"
    model_x = f"otherX-{uuid.uuid4().hex[:8]}"
    port_a, port_b, router_port = _free_port(), _free_port(), _free_port()
    engine_a = await _start(_make_engine(model_m, "A"), port_a)
    engine_b = await _start(_make_engine(model_x, "B"), port_b)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_a = await _create_server(admin_id, port_a)
        server_b = await _create_server(admin_id, port_b)
        assert await _wait_models(server_a) and await _wait_models(server_b)

        headers = {"Authorization": f"Bearer {key}"}
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", headers=headers) as client:
            first = await client.post("/v1/responses", json={"model": model_m, "input": "hi"})
            assert first.status_code == 200
            assert first.json()["served_by"] == "A"
            response_id = first.json()["id"]  # chain recorded on server A, model M

            # Continue the chain but ask for a different model: the model choice wins, the chain
            # is dropped, and the request routes to the server that actually hosts X (not A).
            follow = await client.post(
                "/v1/responses",
                json={"model": model_x, "input": "again", "previous_response_id": response_id},
            )
            assert follow.status_code == 200, follow.text
            assert follow.json()["served_by"] == "B"
            assert follow.json()["model"] == model_x
    finally:
        await _shutdown(engine_a, engine_b, router)


async def test_queue_saturates_and_rejects_over_cap_with_503():
    """A saturated server queues requests up to its depth bound, then rejects the overflow with an
    OpenAI-format 503 whose headers say which bound spoke.

    The burst is 12 concurrent requests on **one client key** against one slot. That shape meets the
    **per-key** bound (`queue_per_key_depth`, default 8) long before the fleet's (`queue_global_depth`,
    default 256) — 12 arrivals on one credential cannot reach 256 — so every refusal here is a per-key
    one. #642 ruled that refusal carries **no `Retry-After`**: the caller is not behind a drain it can
    wait out — the work ahead of it empties whether or not it waits — and a number pointed at the wrong
    clock is what #338's storm followed. The absence on the wire is the assertion below. The fleet bound's
    header — the one `Retry-After` is honest about — is proven in `tests/test_queue_full_hint.py` (the
    projection, its floor, the unmeasured-candidate exclusion, and it arriving over a live router).
    """
    model_name = f"queued-{uuid.uuid4().hex[:8]}"
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_engine(model_name, "Q", slow_s=0.3), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, engine_port, max_concurrent=1)
        assert await _wait_models(server_id)

        headers = {"Authorization": f"Bearer {key}"}
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", headers=headers) as client:
            async def one():
                r = await client.post(
                    "/v1/chat/completions",
                    json={"model": model_name, "messages": [{"role": "user", "content": "hi"}]},
                )
                return r.status_code, r

            results = await asyncio.gather(*(one() for _ in range(12)))

        statuses = [code for code, _ in results]
        assert set(statuses) <= {200, 503}
        assert 503 in statuses, "expected queue-full rejections once the cap is exceeded"
        assert 200 in statuses, "expected admitted requests to be served"

        rejected = next(r for code, r in results if code == 503)
        assert rejected.json()["error"]["code"] == "queue_full"
        # #642: the per-key bound spoke (12 arrivals on one key against a depth of 8), and a refusal on
        # the caller's own share carries no Retry-After — the docstring says why, and test_queue_full_hint.py
        # is where the fleet bound's header is proven. This fixture is the only place that shape occurs, so
        # the absence on the wire is pinned here rather than left to happen by accident.
        assert "retry-after" not in {k.lower() for k in rejected.headers}
    finally:
        await _shutdown(engine, router)


async def test_single_model_mode_never_interleaves_models_on_a_server():
    """#98 acceptance on a live router + recording engine, server flagged single_model_mode:
    (a) the engine never runs two different models at once on that server; (b) a new request
    for the served model jumps ahead of the queued other-model request (batch affinity);
    (c) the deferred request starts only after the served model has FULLY drained; (d) same-
    model requests still run concurrently (max_concurrent is not serialized)."""
    uid = uuid.uuid4().hex[:8]
    model_x, model_y = f"smmx-{uid}", f"smmy-{uid}"
    delays = {model_x: 0.8, model_y: 0.4}
    runs: list[tuple[str, float, float]] = []
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_recording_engine(delays, runs), engine_port)
    router = await _start(router_app, router_port)
    # The warm-handoff guard (#103) would add 1-token probe requests that this mock engine
    # must record as runs (they are real engine traffic by design) and that would skew the
    # run-counting below. This test isolates the #98 admission-queue semantics; the guard's
    # behaviour on the same harness is asserted in tests/test_warm_guard.py.
    settings = get_settings()
    settings.warm_guard_enabled = False
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_id = await _create_server(
            admin_id, engine_port, max_concurrent=2, single_model_mode=True
        )
        assert await _wait_models(server_id)

        headers = {"Authorization": f"Bearer {key}"}

        async def ask(model: str) -> int:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{router_port}", headers=headers, timeout=30
            ) as cl:
                r = await cl.post(
                    "/v1/chat/completions",
                    json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
                )
                return r.status_code

        t_x1 = asyncio.create_task(ask(model_x))
        await asyncio.sleep(0.15)  # X1 is in flight on the engine
        t_y1 = asyncio.create_task(ask(model_y))
        await asyncio.sleep(0.15)  # Y1 sits deferred in the admission queue…
        t_x2 = asyncio.create_task(ask(model_x))  # …a fresh X request piles onto the batch

        statuses = await asyncio.gather(t_x1, t_y1, t_x2)
        assert statuses == [200, 200, 200], "deferral must queue, not reject (no 503/504 here)"

        runs.sort(key=lambda r: r[1])
        xs = [r for r in runs if r[0] == model_x]
        ys = [r for r in runs if r[0] == model_y]
        assert len(xs) == 2 and len(ys) == 1

        # (a) no cross-model overlap on the engine, ever
        for x in xs:
            for y in ys:
                assert x[2] <= y[1] or y[2] <= x[1], f"cross-model overlap: {x} vs {y}"
        # (b) batch affinity: X2 started before the queued Y1 got its turn
        assert xs[1][1] < ys[0][1], "same-model arrival must skip the deferred waiter"
        # (c) full drain before the model switch
        assert ys[0][1] >= max(x[2] for x in xs), "Y must wait for X's complete drain"
        # (d) X1 and X2 ran concurrently (same-model batch keeps engine throughput)
        assert xs[1][1] < xs[0][2], "same-model requests must run concurrently, not serialize"
    finally:
        settings.warm_guard_enabled = True
        await _shutdown(engine, router)


async def test_single_model_mode_defers_embeddings_across_model_types():
    """#154 repro step: the #98 gate must span model *families*, not just chat models. On a
    single-model server with a chat batch in flight, an embedding request for a different
    model must defer until the batch fully drains — and symmetrically, a fresh chat request
    must defer while an embedding batch is in flight. The recording engine proves what the
    engine itself saw: cross-family runs never overlap."""
    uid = uuid.uuid4().hex[:8]
    model_x, model_e, model_c = f"smmx-{uid}", f"embed-{uid}", f"smmc-{uid}"
    delays = {model_x: 0.6, model_e: 1.0, model_c: 0.6}
    runs: list[tuple[str, float, float]] = []
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_recording_engine(delays, runs), engine_port)
    router = await _start(router_app, router_port)
    settings = get_settings()
    settings.warm_guard_enabled = False  # same harness choice as the #98 acceptance test
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_id = await _create_server(
            admin_id, engine_port, max_concurrent=2, single_model_mode=True
        )
        assert await _wait_models(server_id)

        headers = {"Authorization": f"Bearer {key}"}

        async def ask_chat(model: str) -> int:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{router_port}", headers=headers, timeout=30
            ) as cl:
                r = await cl.post(
                    "/v1/chat/completions",
                    json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
                )
                return r.status_code

        async def ask_embed(model: str) -> int:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{router_port}", headers=headers, timeout=30
            ) as cl:
                r = await cl.post("/v1/embeddings", json={"model": model, "input": "hi"})
                return r.status_code

        t_x1 = asyncio.create_task(ask_chat(model_x))
        await asyncio.sleep(0.2)  # X1 in flight on the engine…
        t_e1 = asyncio.create_task(ask_embed(model_e))
        await asyncio.sleep(0.1)  # …E1 sits deferred in the admission queue…
        t_x2 = asyncio.create_task(ask_chat(model_x))  # …same-model arrival joins the batch
        await asyncio.sleep(0.8)  # ≈1.1s mark: E1's embedding batch is mid-run
        t_c1 = asyncio.create_task(ask_chat(model_c))  # …a fresh chat arrives mid-embed-batch

        statuses = await asyncio.gather(t_x1, t_e1, t_x2, t_c1)
        assert statuses == [200, 200, 200, 200], "deferral must queue, not reject (no 503/504 here)"

        runs.sort(key=lambda r: r[1])
        xs = [r for r in runs if r[0] == model_x]
        es = [r for r in runs if r[0] == model_e]
        cs = [r for r in runs if r[0] == model_c]
        assert len(xs) == 2 and len(es) == 1 and len(cs) == 1

        # (a) no cross-family overlap on the engine, ever — chat runs vs embedding run
        for x in xs + cs:
            for e in es:
                assert x[2] <= e[1] + 1e-6 or e[2] <= x[1] + 1e-6, f"cross-family overlap: {x} vs {e}"
        # (b) batch affinity: the later X joined the batch before the queued embedding got its turn
        assert xs[1][1] < es[0][1], "same-model arrival must skip the deferred embedding waiter"
        # (c) full drain before the family switch
        assert es[0][1] >= max(x[2] for x in xs) - 0.05, "embedding must wait for the chat drain"
        # (d) symmetrically: the late chat defers until the embedding batch drains
        assert cs[0][1] >= es[0][2] - 0.05, "chat must wait for the embedding batch to drain"
        # (e) same-model batch still runs concurrently (admission, not serialization)
        assert xs[1][1] < xs[0][2], "same-model requests must run concurrently, not serialize"
    finally:
        settings.warm_guard_enabled = True
        await _shutdown(engine, router)


async def test_single_model_mode_drain_prefers_same_family_end_to_end():
    """#154 at engine level: the embedding request was queued BEFORE the chat request,
    yet the chat batch drains to the chat waiter first — one engine reload for the whole
    chat sequence instead of a chat→embed→chat alternation — and the embedding runs right
    after chat demand dries. The recording engine shows the actual served order."""
    uid = uuid.uuid4().hex[:8]
    model_x, model_c, model_e = f"affx-{uid}", f"affc-{uid}", f"embed-{uid}"
    delays = {model_x: 0.6, model_c: 0.6, model_e: 0.5}
    runs: list[tuple[str, float, float]] = []
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_recording_engine(delays, runs), engine_port)
    router = await _start(router_app, router_port)
    settings = get_settings()
    settings.warm_guard_enabled = False  # admission-order semantics only
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_id = await _create_server(
            admin_id, engine_port, max_concurrent=1, single_model_mode=True
        )
        assert await _wait_models(server_id)

        headers = {"Authorization": f"Bearer {key}"}

        async def ask_chat(model: str) -> int:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{router_port}", headers=headers, timeout=30
            ) as cl:
                r = await cl.post(
                    "/v1/chat/completions",
                    json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
                )
                return r.status_code

        async def ask_embed(model: str) -> int:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{router_port}", headers=headers, timeout=30
            ) as cl:
                r = await cl.post("/v1/embeddings", json={"model": model, "input": "hi"})
                return r.status_code

        t_x = asyncio.create_task(ask_chat(model_x))
        await asyncio.sleep(0.2)  # X in flight on the engine…
        t_e = asyncio.create_task(ask_embed(model_e))  # …embedding queued FIRST…
        await asyncio.sleep(0.1)
        t_c = asyncio.create_task(ask_chat(model_c))   # …chat waiter queued after it

        statuses = await asyncio.gather(t_x, t_e, t_c)
        assert statuses == [200, 200, 200], statuses

        order = [m for m, _, _ in sorted(runs, key=lambda r: r[1])]
        assert order == [model_x, model_c, model_e], (
            f"drain affinity expected X→C→E, the engine actually saw {order}"
        )
        order = [m for m, _, _ in sorted(runs, key=lambda r: r[1])]
        assert order == [model_x, model_c, model_e], (
            f"drain affinity expected X→C→E, the engine actually saw {order}"
        )
        chat = [r for r in runs if r[0] in (model_x, model_c)]
        embed = next(r for r in runs if r[0] == model_e)
        # One family switch for the whole run, and only after the chat sequence fully drained.
        assert embed[1] >= max(c[2] for c in chat) - 0.05
    finally:
        settings.warm_guard_enabled = True
        await _shutdown(engine, router)


async def test_multi_model_server_still_interleaves_models():
    """flag False (the default) leaves today's behaviour untouched: different models may
    overlap freely on one server — #98 must not regress non-flagged servers."""
    uid = uuid.uuid4().hex[:8]
    model_c, model_d = f"smmc-{uid}", f"smmd-{uid}"
    delays = {model_c: 0.5, model_d: 0.5}
    runs: list[tuple[str, float, float]] = []
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_make_recording_engine(delays, runs), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        server_id = await _create_server(admin_id, engine_port, max_concurrent=2)
        assert await _wait_models(server_id)

        headers = {"Authorization": f"Bearer {key}"}

        async def ask(model: str) -> int:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{router_port}", headers=headers, timeout=30
            ) as cl:
                r = await cl.post(
                    "/v1/chat/completions",
                    json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
                )
                return r.status_code

        statuses = await asyncio.gather(ask(model_c), ask(model_d))
        assert statuses == [200, 200]
        assert len(runs) == 2
        (_, c1, c2), (_, d1, d2) = sorted(runs, key=lambda r: r[1])
        assert c1 < d2 and d1 < c2, "unflagged servers must keep interleaving models"
    finally:
        await _shutdown(engine, router)
