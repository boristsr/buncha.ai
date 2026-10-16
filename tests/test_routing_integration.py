"""Phase 6 integration tests (§16.6 acceptance): sticky Responses routing and the
priority queue under saturation.

Runs the router + mock engine(s) in one event loop. Model names are unique per test
(uuid-scoped) so servers from other tests never collide with routing here.
"""
from __future__ import annotations

import asyncio
import os
import socket
import uuid

import httpx
import uvicorn
from fastapi import FastAPI, Request
from sqlmodel import select

from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.db import get_session_factory
from llm_router.main import app as router_app
from llm_router.models import ClientKey, ConnectMode, KeyPriority, Server, ServerModel, User
from llm_router.proxy.discovery import discover_server
from llm_router.routing.metrics import metrics_registry

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]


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
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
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


async def _create_server(owner_id: int, engine_port: int, *, max_concurrent: int = 1) -> int:
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=f"direct-{engine_port}", connect_mode=ConnectMode.direct,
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
    """A saturated server queues requests up to its per-server cap, then rejects the
    overflow with an OpenAI-format 503 + Retry-After (§6.2)."""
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
        assert "retry-after" in {k.lower() for k in rejected.headers}
    finally:
        await _shutdown(engine, router)
