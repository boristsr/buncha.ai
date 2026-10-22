"""#166: fake OpenAI-compatible echo engine for router throughput / priority testing.

Two layers:

- **fixture shape** tests drive `scripts/loadtest/fake_engine` directly (ASGITransport):
  echo content carries the model-name prefix, token counts are exact and deterministic
  (word counts; `max_tokens` cuts/pads the completion to land on exactly the requested
  target), SSE streaming reassembles to the same echo with a usage chunk and `[DONE]`,
  `--no-stream` refuses `stream: true`, unknown models answer `model_not_found`.
- one **router integration** test registers a fake engine as a direct server and runs the
  full proxy path: model discovered from `/v1/models`, a non-stream chat whose echoed
  usage lands in the requestlog, the simulated latency really slept, and a streamed
  request whose chunks reassemble the echo through the router.

The throughput/priority load runs (4–6 fake instances driven by the loadtest suite) belong
to a live fleet session; the fixture itself is CI-friendly: no GPU, no upstream keys,
fixed latency.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import time
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI  # noqa: F401  (mirrors the harness imports used across tests)
from sqlmodel import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # repo root: `scripts` import

from scripts.loadtest import fake_engine  # noqa: E402

from llm_router import models  # noqa: E402
from llm_router.auth.tokens import generate_client_key, hash_token  # noqa: E402
from llm_router.db import get_engine, get_session_factory  # noqa: E402
from llm_router.main import app as router_app  # noqa: E402
from llm_router.models import (  # noqa: E402
    ClientKey,
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    ServerModel,
    ShareScope,
    User,
)
from llm_router.proxy.discovery import discover_server  # noqa: E402
from llm_router.routing.log_writer import flush_logs  # noqa: E402
from llm_router.security import hash_password  # noqa: E402

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]


# --------------------------------------------------------------------------- fixture helpers
def _fx(**kw) -> None:
    """Set the fake engine's behavior for one test (reset fully every time)."""
    cfg = {"models": ["fx-echo"], "latency_ms": 0.0, "jitter_ms": 0.0,
           "max_echo_tokens": 2048, "stream_chunk_ms": 0.0, "streaming": True}
    cfg.update(kw)
    fake_engine.configure(**cfg)


def _unit_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fake_engine.app), base_url="http://fake-engine"
    )


def _sse_payloads(text: str) -> tuple[list[dict], str]:
    """Split an SSE body into (json payload list, last data token)."""
    lines = [b[len("data:"): ].strip() for b in text.split("\n\n") if b.strip().startswith("data:")]
    payloads = [json.loads(x) for x in lines[:-1]]
    return payloads, lines[-1]


# --------------------------------------------------------------------------- shape tests
async def test_chat_echo_and_exact_token_counts():
    _fx()
    async with _unit_client() as c:
        r = await c.post("/v1/chat/completions", json={
            "model": "fx-echo", "messages": [{"role": "user", "content": "hi there fake engine"}]})
        assert r.status_code == 200
        d = r.json()
        assert d["object"] == "chat.completion"
        assert d["model"] == "fx-echo"
        assert d["choices"][0]["message"]["content"] == "[fx-echo] hi there fake engine"
        assert d["choices"][0]["finish_reason"] == "stop"
        # prompt = 4 words; echo = 5 words (model-name tag counts as one word)
        assert d["usage"] == {"prompt_tokens": 4, "completion_tokens": 5, "total_tokens": 9}

        # max_tokens cuts the echo to exactly the target…
        r = await c.post("/v1/chat/completions", json={
            "model": "fx-echo", "messages": [{"role": "user", "content": "hi there fake engine"}],
            "max_tokens": 3})
        d = r.json()
        assert d["choices"][0]["message"]["content"] == "[fx-echo] hi there"
        assert d["usage"]["completion_tokens"] == 3

        # …and pads with filler to exactly the target when the echo is shorter.
        r = await c.post("/v1/chat/completions", json={
            "model": "fx-echo", "messages": [{"role": "user", "content": "hi there fake engine"}],
            "max_tokens": 8})
        d = r.json()
        assert d["choices"][0]["message"]["content"] == "[fx-echo] hi there fake engine lorem ipsum dolor"
        assert d["usage"]["completion_tokens"] == 8

        # the #103 warmth probe shape (max_tokens: 1) answers with exactly one token.
        r = await c.post("/v1/chat/completions", json={
            "model": "fx-echo", "messages": [{"role": "user", "content": "warm me up"}],
            "max_tokens": 1})
        assert r.json()["choices"][0]["message"]["content"] == "[fx-echo]"
        assert r.json()["usage"]["completion_tokens"] == 1

        # OpenAI `n` duplicates choices.
        r = await c.post("/v1/chat/completions", json={
            "model": "fx-echo", "messages": [{"role": "user", "content": "count them"}], "n": 2})
        choices = r.json()["choices"]
        assert [ch["index"] for ch in choices] == [0, 1]
        assert choices[0]["message"]["content"] == choices[1]["message"]["content"]


async def test_completions_echo_and_models_listing():
    _fx()
    async with _unit_client() as c:
        r = await c.post("/v1/completions", json={"model": "fx-echo", "prompt": "once upon a time"})
        assert r.status_code == 200
        d = r.json()
        assert d["object"] == "text_completion"
        assert d["choices"][0]["text"] == "[fx-echo] once upon a time"
        assert d["usage"] == {"prompt_tokens": 4, "completion_tokens": 5, "total_tokens": 9}

        # /v1/models advertises the configured ids — the router's health/discovery shape (§11).
        r = await c.get("/v1/models")
        assert r.status_code == 200
        body = r.json()
        assert body["object"] == "list"
        assert [m["id"] for m in body["data"]] == ["fx-echo"]


async def test_streaming_reassembles_the_echo_with_usage_and_done():
    _fx()
    async with _unit_client() as c:
        r = await c.post("/v1/chat/completions", json={
            "model": "fx-echo", "messages": [{"role": "user", "content": "stream echo words here"}],
            "stream": True, "stream_options": {"include_usage": True}})
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        payloads, last = _sse_payloads(r.text)
        assert last == "[DONE]"
        assert payloads[0]["object"] == "chat.completion.chunk"
        assert payloads[0]["choices"][0]["delta"]["role"] == "assistant"
        content = "".join(
            ch["delta"].get("content", "") for p in payloads for ch in p["choices"])
        assert content == "[fx-echo] stream echo words here"
        assert any(ch.get("finish_reason") == "stop" for p in payloads for ch in p["choices"])
        usage_chunks = [p for p in payloads if not p["choices"]]
        assert usage_chunks and usage_chunks[0]["usage"] == {
            "prompt_tokens": 4, "completion_tokens": 5, "total_tokens": 9}


async def test_errors_invalid_json_model_not_found_and_no_stream():
    _fx()
    async with _unit_client() as c:
        r = await c.post("/v1/chat/completions", content=b"{not json",
                         headers={"content-type": "application/json"})
        assert r.status_code == 400
        assert r.json()["error"]["type"] == "invalid_request_error"

        r = await c.post("/v1/chat/completions", json={
            "model": "fx-nope", "messages": [{"role": "user", "content": "hello"}]})
        assert r.status_code == 404
        assert r.json()["error"]["type"] == "model_not_found"

        # --no-stream: a streamed request is refused with a 400 (exercises router error paths).
        _fx(streaming=False)
        r = await c.post("/v1/chat/completions", json={
            "model": "fx-echo", "messages": [{"role": "user", "content": "hello"}], "stream": True})
        assert r.status_code == 400
        assert r.json()["error"]["type"] == "invalid_request_error"


async def test_latency_is_simulated_on_the_wall_clock():
    _fx(latency_ms=80)
    async with _unit_client() as c:
        t0 = time.monotonic()
        r = await c.post("/v1/chat/completions", json={
            "model": "fx-echo", "messages": [{"role": "user", "content": "slow down"}]})
        elapsed = time.monotonic() - t0
        assert r.status_code == 200
        assert elapsed >= 0.08  # the sleep really slept; ASGITransport adds negligible extra


# --------------------------------------------------------------------------- router harness
def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def _start(app, port: int):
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


async def _seed_admin() -> int:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(models.SQLModel.metadata.create_all)
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        if admin is None:
            admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True)
            session.add(admin)
            await session.commit()
            await session.refresh(admin)
        return admin.id


async def _create_key(user_id: int) -> str:
    raw = generate_client_key()
    factory = get_session_factory()
    async with factory() as session:
        session.add(ClientKey(
            user_id=user_id, name="fake-engine-key", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False,
        ))
        await session.commit()
    return raw


async def _create_server(owner_id: int, engine_port: int, *, name: str) -> int:
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", share_scope=ShareScope.all,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    ok = await discover_server(server_id)
    assert ok, "fake engine failed health + discovery"
    return server_id


# --------------------------------------------------------------------------- router integration
async def test_fake_engine_registers_and_serves_through_the_router():
    _fx(models=["fx-router-echo"], latency_ms=30)
    eng_port = _free_port()
    router_port = _free_port()

    admin_id = await _seed_admin()
    key = await _create_key(admin_id)

    eng_server = eng_task = router_server = router_task = None
    try:
        eng_server, eng_task = await _start(fake_engine.app, eng_port)
        router_server, router_task = await _start(router_app, router_port)
        server_id = await _create_server(admin_id, eng_port, name="fake1")

        factory = get_session_factory()
        async with factory() as session:
            discovered = (await session.exec(
                select(ServerModel).where(ServerModel.server_id == server_id))).all()
            assert {m.model_id for m in discovered} == {"fx-router-echo"}

        auth = {"Authorization": f"Bearer {key}"}
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=30) as client:
            t0 = time.monotonic()
            r = await client.post("/v1/chat/completions", headers=auth, json={
                "model": "fx-router-echo",
                "messages": [{"role": "user", "content": "ping the fake engine now"}]})
            elapsed = time.monotonic() - t0
            assert r.status_code == 200
            d = r.json()
            assert d["choices"][0]["message"]["content"] == "[fx-router-echo] ping the fake engine now"
            # prompt = 5 words; echo = 6 (the model-name tag counts as one word)
            assert d["usage"] == {"prompt_tokens": 5, "completion_tokens": 6, "total_tokens": 11}
            assert elapsed >= 0.03  # the fake engine's 30 ms latency is real wall-clock time

            r = await client.post("/v1/chat/completions", headers=auth, json={
                "model": "fx-router-echo",
                "messages": [{"role": "user", "content": "stream echo through the router"}],
                "stream": True, "stream_options": {"include_usage": True}})
            assert r.status_code == 200
            assert r.headers["content-type"].startswith("text/event-stream")
            payloads, last = _sse_payloads(r.text)
            assert last == "[DONE]"
            content = "".join(
                ch["delta"].get("content", "") for p in payloads for ch in p.get("choices", []))
            assert content == "[fx-router-echo] stream echo through the router"
            usage_chunks = [p for p in payloads if "usage" in p]
            assert usage_chunks and usage_chunks[-1]["usage"]["completion_tokens"] == 6

        rows = await _log_rows("fx-router-echo")
        assert rows and all(r.status == 200 and r.server_id == server_id for r in rows)
        assert {r.streamed for r in rows} == {False, True}
        # Both rows carry the fixture's exact counts — the stream row via usage-chunk capture.
        assert all((r.prompt_tokens, r.completion_tokens) == (5, 6) for r in rows)
    finally:
        await _shutdown((eng_server, eng_task), (router_server, router_task))


async def _log_rows(model_requested: str) -> list[RequestLog]:
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        return list((await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model_requested)
        )).all())
