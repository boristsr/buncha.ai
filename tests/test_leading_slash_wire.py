"""#981: the leading-slash fallback reaches the wire, the ledger and conversation identity.

The model body must still be rewritten to the concrete id the engine hosts (the raw `/model`
spelling was normalised before dispatch), and two turns that differ only by the leading slash
share one conversation identity so a caller does not lose residency by changing spelling.
"""
from __future__ import annotations

import asyncio
import os
import uuid

import httpx
from fastapi import FastAPI, Request
from sqlmodel import select

import live_uvicorn
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    ServerModel,
    ShareScope,
    User,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
_SEEN: dict[int, list[dict]] = {}


def _engine_app() -> FastAPI:
    engine_app = FastAPI()

    @engine_app.get("/v1/models")
    async def _models(request: Request):
        port = request.url.port
        return {"object": "list", "data": [{"id": f"chat-{port}", "object": "model", "owned_by": "mock"}]}

    @engine_app.post("/v1/chat/completions")
    async def _chat(request: Request):
        body = await request.json()
        if not body.get("messages"):
            return {"error": "'messages' field is required"}
        _SEEN.setdefault(request.url.port, []).append(body)
        return {
            "id": "chatcmpl-981", "object": "chat.completion", "model": body.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    @engine_app.post("/v1/moderations")
    async def _moderations(request: Request):
        body = await request.json()
        _SEEN.setdefault(request.url.port, []).append(body)
        return {"id": "mod-1171", "object": "moderation", "model": body.get("model"),
                "results": [{"flagged": False, "categories": [], "category_scores": {}}]}

    return engine_app


async def _ensure_tables() -> None:
    async with get_engine().begin() as conn:
        from sqlmodel import SQLModel

        await conn.run_sync(SQLModel.metadata.create_all)


async def _admin_id() -> int:
    async with get_session_factory()() as s:
        admin = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return admin.id


async def _mint_key(user_id: int) -> str:
    raw = generate_client_key()
    async with get_session_factory()() as s:
        s.add(ClientKey(user_id=user_id, name=f"slash-{uuid.uuid4().hex[:6]}",
                        key_hash=hash_token(raw), key_prefix="sk-lr-test",
                        priority=KeyPriority.medium, privacy_mode=False))
        await s.commit()
    return raw


async def _seed_server(owner_id: int, engine_port: int) -> tuple[int, str]:
    from buncha_ai.proxy.discovery import discover_server

    name = f"slashw-{uuid.uuid4().hex[:8]}"
    async with get_session_factory()() as s:
        server = Server(owner_id=owner_id, name=name,
                        connect_mode=ConnectMode.direct,
                        engine_url=f"http://127.0.0.1:{engine_port}", share_scope=ShareScope.owner)
        s.add(server)
        await s.commit()
        await s.refresh(server)
        sid = server.id
    await discover_server(sid)
    for _ in range(100):
        async with get_session_factory()() as s:
            rows = (await s.exec(select(ServerModel).where(ServerModel.server_id == sid))).all()
        if rows:
            return sid, name
        await asyncio.sleep(0.05)
    raise AssertionError(f"no model rows discovered for server {sid}")


def test_a_leading_slash_request_resolves_rewrites_the_body_and_keeps_residency():
    async def _go():
        await _ensure_tables()
        engine = await live_uvicorn.start(_engine_app())
        engine_port = engine.port
        router = await live_uvicorn.start(app)
        router_port = router.port
        try:
            admin = await _admin_id()
            sid, server_name = await _seed_server(admin, engine_port)
            model = f"chat-{engine_port}"
            key = await _mint_key(admin)
            _SEEN.clear()
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                         headers={"Authorization": f"Bearer {key}"}) as client:
                for spelling in (f"/{model}", f"/{server_name}/{model}", model):
                    r = await client.post("/v1/chat/completions",
                                          json={"model": spelling,
                                                "messages": [{"role": "user", "content": "hi"}]})
                    assert r.status_code == 200, (spelling, r.text)
            sent = _SEEN[engine_port]
            assert len(sent) == 3
            assert all(b["model"] == model for b in sent), "the engine must receive the concrete model id"
            rows = []
            for _ in range(100):
                async with get_session_factory()() as s:
                    rows = (await s.exec(select(RequestLog).where(
                        RequestLog.server_id == sid).order_by(RequestLog.id))).all()
                if len(rows) >= 3:
                    break
                await asyncio.sleep(0.05)
            assert len(rows) == 3
            assert [r.model_requested for r in rows] == [model, f"{server_name}/{model}", model]
            assert all(r.model_resolved == model for r in rows)
            # The slash and non-slash spellings share one conversation identity (residency).
            assert rows[0].conversation_id == rows[2].conversation_id
        finally:
            _SEEN.clear()
            await live_uvicorn.stop(engine, router)

    asyncio.run(_go())


def test_a_model_that_resolves_to_nothing_reaches_the_engine_as_the_caller_wrote_it():
    """#1171: on the route-only path nothing resolves, so the model rewrite has no id to write.

    #981 keeps the caller's spelling in `raw_requested` so the body can be rewritten to the concrete
    id the engine hosts. An endpoint that names no model never resolves one, and the rewrite used to
    write that absence anyway: `/v1/moderations` carrying `"model": "omni-moderation-latest"` arrived
    as `"model": null`, so an engine that requires the field refused a request its caller had written
    correctly. The rewrite needs an id; without one the caller's name travels untouched.

    The rewrite above this test still runs: `test_a_leading_slash_request_resolves_rewrites_the_body_and_keeps_residency`
    asserts the engine receives the concrete id, so #497's award-to-a-different-machine rule is
    guarded on the same helper this change narrows.
    """
    async def _go():
        await _ensure_tables()
        engine = await live_uvicorn.start(_engine_app())
        engine_port = engine.port
        router = await live_uvicorn.start(app)
        router_port = router.port
        try:
            admin = await _admin_id()
            await _seed_server(admin, engine_port)
            key = await _mint_key(admin)
            _SEEN.clear()
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                         headers={"Authorization": f"Bearer {key}"}) as client:
                r = await client.post("/v1/moderations",
                                      json={"model": "omni-moderation-latest", "input": "hi"})
                assert r.status_code == 200, r.text
                assert r.json()["model"] == "omni-moderation-latest"
            sent = _SEEN[engine_port]
            assert len(sent) == 1
            assert sent[0]["model"] == "omni-moderation-latest", \
                "nothing resolved, so the caller's own model must reach the engine untouched"
            assert sent[0]["input"] == "hi"
        finally:
            _SEEN.clear()
            await live_uvicorn.stop(engine, router)

    asyncio.run(_go())
