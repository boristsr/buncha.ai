"""#64 commit 3: capability-aware routing on the proxy hot path.

`proxy/requirements.py` says what a request needs; `proxy/eligibility.py` applies that answer to
every candidate. The policy agreed in ticket #64 (comment 5206) is asymmetric on purpose, and this
suite is mostly about that asymmetry:

* an explicit ``false`` **excludes** a candidate — a server the operator says cannot do tools must
  not be sent a tools request it can only fail;
* an absent key is **unknown**, which only ranks a candidate last. Dropping unknown candidates would
  refuse every model on oMLX, whose engine publishes nothing at all;
* a candidate that reports the capability is tried before one that stayed silent, and that tier
  outranks the warm (``ready``) preference — cold is temporary on a server that *can* serve the
  request, while an unreported capability is a question nobody answered.

The refusal is the router's own, not an engine's: 400 ``capability_not_supported`` naming the
capability and why the request needed it, logged as one ``server_id = NULL`` row (#133's out-of-queue
family) because the answer is the router's decision, not any server's failure. So the refused
server's runtime metrics stay untouched, exactly as for an ``unsupported_endpoint`` gap, and its
engine never sees the body.

Status ordering is load-bearing and pinned here: a host that could serve this request but is offline
answers **503** (retrying is honest), a host that refuses answers **400** (retrying is not), and a
model nobody hosts answers **404**. The overlay's per-door scope is exercised on both wires: an
Anthropic-only ``tools: false`` must not disturb the OpenAI door beside it.

Overlays are written onto the row through ``capabilities.overlay_json`` — the same serializer the
admin PATCH uses — since that surface has its own suite (``test_model_capabilities.py``); what is
under test here is what routing does with the fact.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import uuid
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlmodel import select

from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.capabilities import overlay_json
from llm_router.db import get_session_factory
from llm_router.main import app as router_app
from llm_router.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    ModelStatus,
    RequestLog,
    Server,
    ServerModel,
    ServerStatus,
    ShareScope,
    User,
    VirtualProfile,
    VirtualStrategy,
)
from llm_router.names import public_id
from llm_router.proxy.discovery import discover_server
from llm_router.proxy.eligibility import candidates_for_model
from llm_router.proxy.protocols import ANTHROPIC, OPENAI
from llm_router.proxy.requirements import requirements_for
from llm_router.routing.log_writer import flush_logs
from llm_router.routing.metrics import metrics_registry

# Long set (#354): 8.0 s measured — the tests wait on real router timers and stub-engine latency.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
# Port 9 (discard): direct discovery probes it and fails fast — the #32 "unreachable host" shape.
DEAD_ENGINE = "http://127.0.0.1:9/"

TOOLS = [{"type": "function", "function": {"name": "get_weather"}}]
ANTHROPI = {"anthropic-version": "2023-06-01"}


# --------------------------------------------------------------------------- harness
def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def _start(app: FastAPI, port: int):
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            return server, task
        await asyncio.sleep(0.05)
    raise RuntimeError(f"server on port {port} failed to start")


async def _stop(*pairs) -> None:
    for server, task in pairs:
        if server is not None:
            server.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5)
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass


async def _admin_id() -> int:
    async with get_session_factory()() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return admin.id


async def _create_key(user_id: int) -> str:
    raw = generate_client_key()
    async with get_session_factory()() as session:
        session.add(ClientKey(
            user_id=user_id, name="cap-key", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False,
        ))
        await session.commit()
    return raw


# --------------------------------------------------------------------------- mock engine
def _make_engine(tag: str, models: dict[str, Any], served: list[str]) -> FastAPI:
    """A mock engine advertising `models` (id → optional capability spellings) on every door.

    Each accepted request appends ``"<tag>:<path>"`` to `served`, so a test can prove which engine
    was actually asked: the whole point of a capability refusal is that the refusing engine hears
    nothing. Advertising no capabilities at all mirrors oMLX — the router then knows nothing about
    the row, which is the case that must keep routing.

    ``/v1/messages`` behaves like a real routed Messages route under #192's probe: an empty body is
    rejected before any model is resolved, in Anthropic's own envelope — the signal that makes
    discovery claim the Anthropic door for this origin. Probe traffic is deliberately not recorded
    in `served`: a probe is not a served request.

    The same guard is on every inference route here, because #197's route battery posts an empty
    body to each of them: a real engine's validation layer refuses that before it resolves a model,
    and `served` is what a test proves the router *asked* an engine to serve.
    """
    app = FastAPI(openapi_version=None)

    @app.get("/v1/models")
    async def _models():
        return {"object": "list", "data": [
            {"id": mid, "object": "model", "owned_by": tag, **spec} for mid, spec in models.items()
        ]}

    @app.post("/v1/chat/completions")
    async def _chat(request: Request):
        body = await request.json()
        if not body.get("messages"):
            # #197's route battery arrives here with a model id or an empty body and no `messages`,
            # the way a real engine's validation layer answers it, and — like the embeddings and
            # Messages probes beside it — a probe is not recorded as a served request.
            return JSONResponse({"error": "'messages' field is required"}, status_code=400)
        served.append(f"{tag}:/v1/chat/completions")
        return {
            "id": "chatcmpl-1", "object": "chat.completion", "model": body.get("model"),
            "served_by": tag,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    @app.post("/v1/embeddings")
    async def _embeddings(request: Request):
        body = await request.json()
        if not body.get("input"):
            # #64's door battery arrives here with an empty body, the way the live engines'
            # validation layer answers it. Like the Messages probe beside it, a probe is not a
            # served request: `served` is what a test proves the router *asked* an engine.
            return JSONResponse({"error": "'input' field is required"}, status_code=400)
        served.append(f"{tag}:/v1/embeddings")
        return {
            "object": "list", "model": body.get("model"), "served_by": tag,
            "data": [{"object": "embedding", "embedding": [0.1, 0.2, 0.3], "index": 0}],
            "usage": {"prompt_tokens": 1, "total_tokens": 1},
        }

    @app.post("/v1/responses")
    async def _responses(request: Request):
        body = await request.json()
        if not body.get("input") and not body.get("messages"):
            # #197's route battery, same rule as the two handlers above; the refusal names `input`,
            # which is what makes discovery's claim about this route conclusive.
            return JSONResponse({"error": "'input' field is required"}, status_code=400)
        served.append(f"{tag}:/v1/responses")
        return {
            # model is uuid-scoped, so a chain's response id is unique per test
            "id": f"resp-{body.get('model')}", "object": "response", "model": body.get("model"),
            "served_by": tag, "output": [{"type": "message", "content": "ok"}],
        }

    @app.post("/v1/messages")
    async def _messages(request: Request):
        body = await request.json()
        if not isinstance(body.get("messages"), list) or not body.get("max_tokens"):
            return JSONResponse({"type": "error", "error": {
                "type": "invalid_request_error", "message": "missing messages/max_tokens"}},
                status_code=400)
        served.append(f"{tag}:/v1/messages")
        return {
            "id": f"msg-{tag}", "type": "message", "role": "assistant", "model": body.get("model"),
            "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }

    return app


# --------------------------------------------------------------------------- seeding
async def _live_server(owner_id: int, name: str, tag: str, models: dict[str, Any],
                       served: list[str]) -> tuple[int, Any]:
    """A direct server on a live mock engine, discovered so its rows carry the engine's floor.

    Which doors are effective is decided by discovery's own #192 probe battery, not by `protocols`:
    an engine that answers the Messages probe gains the Anthropic door, one that 404s that path keeps
    only the OpenAI floor. Returns (server_id, engine_handle) — the caller shuts the engine down with
    its own handles.
    """
    port = _free_port()
    engine = await _start(_make_engine(tag, models, served), port)
    async with get_session_factory()() as session:
        session.add(Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{port}", share_scope=ShareScope.all,
        ))
        await session.commit()
        sid = (await session.exec(select(Server).where(Server.name == name))).first().id
    assert await discover_server(sid), "the mock engine must be discoverable"
    return sid, engine


async def _offline_server(owner_id: int, name: str, model: str,
                          *, protocols: tuple[str, ...] = (OPENAI,)) -> int:
    """A degraded server (dead engine) with `model` cached — the #32 503 shape."""
    async with get_session_factory()() as session:
        session.add(Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE,
            share_scope=ShareScope.all, status=ServerStatus.degraded,
            protocols_json=json.dumps(list(protocols)),
        ))
        await session.commit()
        sid = (await session.exec(select(Server).where(Server.name == name))).first().id
        session.add(ServerModel(server_id=sid, model_id=model, status=ModelStatus.ready))
        await session.commit()
    return sid


async def _declare(server_name: str, model_id: str, *, declared: dict[str, bool] | None = None,
                   protocols: dict[str, dict[str, bool]] | None = None) -> None:
    """Write one row's capability overlay, serialized exactly as the admin PATCH serializes it."""
    async with get_session_factory()() as session:
        srv = (await session.exec(select(Server).where(Server.name == server_name))).first()
        assert srv is not None, server_name
        row = (await session.exec(select(ServerModel).where(
            ServerModel.server_id == srv.id, ServerModel.model_id == model_id))).first()
        assert row is not None, f"{server_name}/{model_id} has no model row"
        row.capability_overlay_json = overlay_json(declared or {}, protocols or {})
        session.add(row)
        await session.commit()


async def _set_model_status(sid: int, model_id: str, status: ModelStatus) -> None:
    async with get_session_factory()() as session:
        row = (await session.exec(select(ServerModel).where(
            ServerModel.server_id == sid, ServerModel.model_id == model_id))).first()
        assert row is not None
        row.status = status
        session.add(row)
        await session.commit()


async def _profile(owner_id: int, name: str, models: list[str]) -> None:
    async with get_session_factory()() as session:
        session.add(VirtualProfile(
            owner_id=owner_id, name=name, strategy=VirtualStrategy.any,
            entries_json=json.dumps([{"model": m} for m in models]),
            share_scope=ShareScope.all,
        ))
        await session.commit()


async def _log_rows(model_requested: str) -> list[RequestLog]:
    await flush_logs()
    async with get_session_factory()() as session:
        return list((await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model_requested)
        )).all())


def _shape(rows: list[RequestLog]) -> list[tuple]:
    """(status, error_class, server-attributed?) — the reconciliation tuple #133 promises."""
    return [(r.status, r.error_class, r.server_id is not None) for r in rows]


def _tools_request(model: str) -> dict:
    return {"model": model, "messages": [{"role": "user", "content": "hi"}], "tools": TOOLS}


def _plain_request(model: str) -> dict:
    return {"model": model, "messages": [{"role": "user", "content": "hi"}]}


def _image_request(model: str) -> dict:
    return {"model": model, "messages": [{"role": "user", "content": [
        {"type": "text", "text": "what is in this picture?"},
        {"type": "image_url", "image_url": {"url": "https://x/y.png"}}]}]}


# --------------------------------------------------------------------------- eligibility unit surface
def test_a_declared_false_excludes_a_candidate_an_unknown_one_stays_eligible():
    """The two halves of the policy, one assertion each: exclusion for `false`, inclusion for silence."""
    model = f"cap-{uuid.uuid4().hex[:8]}"
    served: list[str] = []

    async def _go() -> tuple[int, int, list[int], list[int]]:
        owner = await _admin_id()
        sid_a, eng_a = await _live_server(owner, f"capA-{model}", "A", {model: {}}, served)
        sid_b, eng_b = await _live_server(owner, f"capB-{model}", "B", {model: {}}, served)
        try:
            await _declare(f"capA-{model}", model, declared={"tools": False})
            req = requirements_for(OPENAI, "/v1/chat/completions", _tools_request(model))
            async with get_session_factory()() as session:
                servers = [await session.get(Server, sid_a), await session.get(Server, sid_b)]
                refused = await candidates_for_model(session, servers, model, OPENAI, req)
                silent = await candidates_for_model(session, servers, model, OPENAI)
            return sid_a, sid_b, [s.id for s, _ in refused], [s.id for s, _ in silent]
        finally:
            await _stop(eng_a, eng_b)

    sid_a, sid_b, refused, silent = asyncio.run(_go())
    assert refused == [sid_b], "a declared false is not a candidate for a tools request"
    assert sorted(silent) == sorted([sid_a, sid_b]), "the same server stays a plain-chat candidate"


def test_a_reported_capability_is_tried_before_a_silent_engine():
    """Ranking: capable before silent, and inert when the request asks for nothing.

    B is created second (higher server id), so an id tie-break would put A first — the capability
    tier must be what decides.
    """
    model = f"rank-{uuid.uuid4().hex[:8]}"
    served: list[str] = []

    async def _go() -> tuple[int, int, list[int], list[int]]:
        owner = await _admin_id()
        sid_a, eng_a = await _live_server(owner, f"rankA-{model}", "A", {model: {}}, served)
        sid_b, eng_b = await _live_server(
            owner, f"rankB-{model}", "B", {model: {"capabilities": ["tools"]}}, served)
        try:
            req = requirements_for(OPENAI, "/v1/chat/completions", _tools_request(model))
            async with get_session_factory()() as session:
                servers = [await session.get(Server, sid_a), await session.get(Server, sid_b)]
                gated = await candidates_for_model(session, servers, model, OPENAI, req)
                plain = await candidates_for_model(session, servers, model, OPENAI)
            return sid_a, sid_b, [s.id for s, _ in gated], [s.id for s, _ in plain]
        finally:
            await _stop(eng_a, eng_b)

    sid_a, sid_b, gated, plain = asyncio.run(_go())
    assert gated == [sid_b, sid_a], "the engine that reported tools is tried first"
    assert plain == [sid_a, sid_b], "a request needing nothing keeps the pre-#64 order"


def test_the_capability_tier_outranks_the_warm_preference():
    """Cold is temporary on a server that *can* serve the request; an unanswered capability is a
    question nobody answered — so capable-but-loading beats silent-but-ready, and warmth still
    decides when the request demands nothing."""
    model = f"warm-{uuid.uuid4().hex[:8]}"
    served: list[str] = []

    async def _go() -> tuple[int, int, list[int]]:
        owner = await _admin_id()
        sid_a, eng_a = await _live_server(owner, f"warmA-{model}", "A", {model: {}}, served)
        sid_b, eng_b = await _live_server(owner, f"warmB-{model}", "B", {model: {}}, served)
        try:
            # B is cold *and* capable, A is warm but silent: the capability tier has to win.
            await _declare(f"warmB-{model}", model, declared={"tools": True})
            await _set_model_status(sid_b, model, ModelStatus.loading)
            req = requirements_for(OPENAI, "/v1/chat/completions", _tools_request(model))
            async with get_session_factory()() as session:
                servers = [await session.get(Server, sid_a), await session.get(Server, sid_b)]
                gated = await candidates_for_model(session, servers, model, OPENAI, req)
                plain = await candidates_for_model(session, servers, model, OPENAI)
            return sid_a, sid_b, [s.id for s, _ in gated] + [s.id for s, _ in plain]
        finally:
            await _stop(eng_a, eng_b)

    sid_a, sid_b, order = asyncio.run(_go())
    assert order[:2] == [sid_b, sid_a], "capable-and-cold beats silent-and-ready"
    assert order[2:] == [sid_a, sid_b], "without a requirement, warmth still decides"


def test_a_door_observation_excludes_only_the_door_it_describes():
    """`protocols.anthropic.tools = false` leaves the OpenAI door beside it untouched, while a
    declared `true` outranks that observation on both wires (#64's precedence)."""
    model = f"door-{uuid.uuid4().hex[:8]}"
    served: list[str] = []

    async def _go() -> tuple[int, int, dict[str, list[int]], dict[str, list[int]]]:
        owner = await _admin_id()
        sid_a, eng_a = await _live_server(
            owner, f"doorA-{model}", "A", {model: {"capabilities": ["tools"]}}, served)
        sid_b, eng_b = await _live_server(
            owner, f"doorB-{model}", "B", {model: {"capabilities": ["tools"]}}, served)
        try:
            openai_req = requirements_for(OPENAI, "/v1/chat/completions", _tools_request(model))
            anth_req = requirements_for(ANTHROPIC, "/v1/messages", {
                "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8,
                "tools": [{"name": "get_weather"}]})

            async def _read() -> dict[str, list[int]]:
                async with get_session_factory()() as session:
                    servers = [await session.get(Server, sid_a), await session.get(Server, sid_b)]
                    return {
                        "openai": [s.id for s, _ in await candidates_for_model(
                            session, servers, model, OPENAI, openai_req)],
                        "anthropic": [s.id for s, _ in await candidates_for_model(
                            session, servers, model, ANTHROPIC, anth_req)],
                    }

            await _declare(f"doorA-{model}", model, protocols={"anthropic": {"tools": False}})
            observed = await _read()
            await _declare(f"doorA-{model}", model, declared={"tools": True},
                           protocols={"anthropic": {"tools": False}})
            overridden = await _read()
            return sid_a, sid_b, observed, overridden
        finally:
            await _stop(eng_a, eng_b)

    sid_a, sid_b, observed, overridden = asyncio.run(_go())
    assert observed["openai"] == [sid_a, sid_b], "the OpenAI door is unaffected"
    assert observed["anthropic"] == [sid_b], "that door excludes the server which denies it"
    assert overridden["anthropic"] == [sid_a, sid_b], "declared > protocols[door]"


# --------------------------------------------------------------------------- the refusal, end to end
async def test_a_refusing_model_is_answered_by_the_router_not_the_engine():
    """Every authorized host says `tools: false`: a 400 naming the capability and why it was needed,
    one null-server log row, the refusing engine never asked, its runtime metrics untouched."""
    model = f"refuse-{uuid.uuid4().hex[:8]}"
    served: list[str] = []
    router_port = _free_port()
    owner = await _admin_id()
    sid, engine = await _live_server(owner, f"ref-{model}", "R", {model: {}}, served)
    key = await _create_key(owner)
    await _declare(f"ref-{model}", model, declared={"tools": False})
    pid = public_id(f"ref-{model}", model)
    router = await _start(router_app, router_port)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=20) as client:
            auth = {"Authorization": f"Bearer {key}"}
            refused = await client.post("/v1/chat/completions", headers=auth, json=_tools_request(pid))
            assert refused.status_code == 400, refused.text
            err = refused.json()["error"]
            assert err["type"] == "invalid_request_error"
            assert err["code"] == "capability_not_supported"
            assert err["param"] == "model"
            assert "tools" in err["message"] and model in err["message"], err["message"]
            # The client is told *why* the capability was required, not only that it is missing.
            assert "tool definitions" in err["message"], err["message"]
            assert list(metrics_registry.get(sid).outcomes) == [], \
                "a capability refusal says nothing about this server's health (#7 discipline)"

            # A request needing nothing is untouched by the overlay: the gate is per request.
            plain = await client.post("/v1/chat/completions", headers=auth, json=_plain_request(pid))
            assert plain.status_code == 200, plain.text

        assert _shape(await _log_rows(pid)) == [
            (400, "capability_not_supported", False), (200, None, True)], \
            "exactly one router-owned refusal row, attributed to no server"
        assert served == ["R:/v1/chat/completions"], \
            "the refusing engine must hear only the request it can serve"
    finally:
        await _stop(router, engine)
        metrics_registry.drop(sid)


async def test_a_silent_engine_still_routes_a_tools_request():
    """The oMLX case: an engine that publishes nothing is unknown, not unsupported.

    This is the assertion that keeps the policy from turning strict — a "must be declared" rule
    would refuse every model on such an engine.
    """
    model = f"silent-{uuid.uuid4().hex[:8]}"
    served: list[str] = []
    router_port = _free_port()
    owner = await _admin_id()
    _sid, engine = await _live_server(owner, f"sil-{model}", "S", {model: {}}, served)
    key = await _create_key(owner)
    router = await _start(router_app, router_port)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=20) as client:
            r = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                                  json=_tools_request(public_id(f"sil-{model}", model)))
            assert r.status_code == 200, r.text
            assert r.json()["served_by"] == "S"
        assert served == ["S:/v1/chat/completions"]
    finally:
        await _stop(router, engine)


async def test_a_refusing_server_is_never_asked_while_another_serves():
    """Exclusion means failover never hands the request to the server that said no: the engine that
    denies tools is not even attempted, and the capable one answers."""
    model = f"two-{uuid.uuid4().hex[:8]}"
    served: list[str] = []
    router_port = _free_port()
    owner = await _admin_id()
    _a, eng_a = await _live_server(owner, f"twoA-{model}", "A",
                                   {model: {"capabilities": ["tools"]}}, served)
    _b, eng_b = await _live_server(owner, f"twoB-{model}", "B", {model: {}}, served)
    await _declare(f"twoB-{model}", model, declared={"tools": False})
    key = await _create_key(owner)
    router = await _start(router_app, router_port)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=20) as client:
            r = await client.post("/v1/chat/completions",
                                  headers={"Authorization": f"Bearer {key}"},
                                  json=_tools_request(public_id(f"twoA-{model}", model)))
            assert r.status_code == 200, r.text
            assert r.json()["served_by"] == "A"
        assert served == ["A:/v1/chat/completions"], "the denying engine hears nothing at all"
    finally:
        await _stop(router, eng_a, eng_b)


async def test_embeddings_requires_the_embedding_capability():
    """The requirement is the endpoint itself, so a chat model asked to embed is refused by the
    router while a model the engine reports as an embedding model routes normally."""
    chat = f"echat-{uuid.uuid4().hex[:8]}"
    emb = f"eemb-{uuid.uuid4().hex[:8]}"
    served: list[str] = []
    router_port = _free_port()
    owner = await _admin_id()
    _sid, engine = await _live_server(owner, f"emb-{chat}", "E",
                                     {chat: {}, emb: {"capabilities": ["embeddings"]}}, served)
    await _declare(f"emb-{chat}", chat, declared={"embedding": False})
    key = await _create_key(owner)
    router = await _start(router_app, router_port)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=20) as client:
            auth = {"Authorization": f"Bearer {key}"}
            denied = await client.post("/v1/embeddings", headers=auth,
                                       json={"model": public_id(f"emb-{chat}", chat), "input": "hi"})
            assert denied.status_code == 400, denied.text
            err = denied.json()["error"]
            assert err["code"] == "capability_not_supported"
            assert "embedding" in err["message"], err["message"]

            ok = await client.post("/v1/embeddings", headers=auth,
                                   json={"model": public_id(f"emb-{chat}", emb), "input": "hi"})
            assert ok.status_code == 200, ok.text
        assert served == ["E:/v1/embeddings"], "only the embedding model reached the engine"
    finally:
        await _stop(router, engine)


async def test_a_refused_model_is_400_and_an_unhosted_one_is_still_404():
    """A refusal is not "no route": a model every host denies says so, while a model nobody hosts
    keeps its 404 `model_not_found` — the two facts stay distinct, as they are on the column."""
    refused_model = f"nr-{uuid.uuid4().hex[:8]}"
    ghost = f"ghost-{uuid.uuid4().hex[:8]}"
    served: list[str] = []
    router_port = _free_port()
    owner = await _admin_id()
    _sid, engine = await _live_server(owner, f"nr-{refused_model}", "N", {refused_model: {}}, served)
    await _declare(f"nr-{refused_model}", refused_model, declared={"vision": False})
    key = await _create_key(owner)
    router = await _start(router_app, router_port)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=20) as client:
            auth = {"Authorization": f"Bearer {key}"}
            denied = await client.post("/v1/chat/completions", headers=auth,
                                       json=_image_request(public_id(f"nr-{refused_model}",
                                                                     refused_model)))
            assert (denied.status_code, denied.json()["error"]["code"]) == \
                   (400, "capability_not_supported"), denied.text

            missing = await client.post("/v1/chat/completions", headers=auth,
                                        json=_image_request(ghost))
            assert (missing.status_code, missing.json()["error"]["code"]) == \
                   (404, "model_not_found"), missing.text
        assert served == [], "a refused request must not reach an engine"
    finally:
        await _stop(router, engine)


async def test_an_offline_host_that_could_serve_answers_503_not_400():
    """#32 keeps priority: the model lives only on a degraded server that does not deny the
    capability, so the honest answer is a retry-later 503, not a capability refusal."""
    model = f"off-{uuid.uuid4().hex[:8]}"
    router_port = _free_port()
    owner = await _admin_id()
    await _offline_server(owner, f"off-{model}", model)
    key = await _create_key(owner)
    router = await _start(router_app, router_port)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=20) as client:
            r = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                                  json=_tools_request(public_id(f"off-{model}", model)))
            assert r.status_code == 503, r.text
            assert r.json()["error"]["code"] == "model_unavailable"
            assert r.headers.get("retry-after") is not None, "a refusal the client can retry"
        assert _shape(await _log_rows(public_id(f"off-{model}", model))) == \
               [(503, "model_unavailable", False)]
    finally:
        await _stop(router)


async def test_a_refusing_live_host_and_an_offline_supporting_host_answer_503():
    """The two refusals collide and 503 wins: a host that *could* serve this request is offline, so
    "this model cannot do tools, don't retry" would be wrong twice over."""
    model = f"mix-{uuid.uuid4().hex[:8]}"
    served: list[str] = []
    router_port = _free_port()
    owner = await _admin_id()
    _live_sid, engine = await _live_server(owner, f"mixLive-{model}", "L", {model: {}}, served)
    await _declare(f"mixLive-{model}", model, declared={"tools": False})
    _offline = await _offline_server(owner, f"mixOff-{model}", model)
    await _declare(f"mixOff-{model}", model, declared={"tools": True})
    key = await _create_key(owner)
    router = await _start(router_app, router_port)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=20) as client:
            # The bare id: a `<server>/<model>` public id names one server, and the offline host
            # would then never be considered. The 503/400 order only shows on the bare name.
            r = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                                  json=_tools_request(model))
            assert r.status_code == 503, r.text
            assert r.json()["error"]["code"] == "model_unavailable", \
                "a host that could serve this request is offline — retrying is the honest answer"
        assert served == [], "the live server that denies the capability is not asked either"
    finally:
        await _stop(router, engine)


async def test_the_anthropic_door_gates_on_its_own_observation_end_to_end():
    """One server speaking both wires (#192): an Anthropic-only `tools: false` refuses a Messages
    request that sends tools, while the same server still answers a tools request on the OpenAI door
    and a plain Messages request on this one."""
    model = f"wire-{uuid.uuid4().hex[:8]}"
    served: list[str] = []
    router_port = _free_port()
    owner = await _admin_id()
    _sid, engine = await _live_server(owner, f"wire-{model}", "W",
                                     {model: {"capabilities": ["tools"]}}, served)
    await _declare(f"wire-{model}", model, protocols={"anthropic": {"tools": False}})
    key = await _create_key(owner)
    pid = public_id(f"wire-{model}", model)
    router = await _start(router_app, router_port)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=20) as client:
            auth = {"Authorization": f"Bearer {key}"}
            msgs = await client.post("/v1/messages", headers={**auth, **ANTHROPI}, json={
                "model": pid, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"name": "get_weather"}]})
            assert msgs.status_code == 400, msgs.text
            body = msgs.json()
            assert body["type"] == "error"
            # This wire's error vocabulary is status-driven: `code`/`param` have no slot (§7), so the
            # capability and its reason must be legible in the message, and the refusal class is what
            # the requestlog row carries.
            assert body["error"]["type"] == "invalid_request_error"
            assert "tools" in body["error"]["message"], body["error"]
            assert "tool definitions" in body["error"]["message"], body["error"]

            chat = await client.post("/v1/chat/completions", headers=auth, json=_tools_request(pid))
            assert chat.status_code == 200, chat.text

            plain = await client.post("/v1/messages", headers={**auth, **ANTHROPI}, json={
                "model": pid, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]})
            assert plain.status_code == 200, plain.text
        assert served == ["W:/v1/chat/completions", "W:/v1/messages"]
        rows = await _log_rows(pid)
        assert (400, "capability_not_supported", False) in _shape(rows), _shape(rows)
    finally:
        await _stop(router, engine)


async def test_a_profile_pool_skips_a_member_that_refuses():
    """A virtual profile's pool is filtered per entry: the member that denies the capability is not
    a candidate, so the pool routes to the one that can serve the request."""
    model = f"pool-{uuid.uuid4().hex[:8]}"
    served: list[str] = []
    router_port = _free_port()
    owner = await _admin_id()
    _sid_a, eng_a = await _live_server(owner, f"poolA-{model}", "PA", {model: {}}, served)
    _sid_b, eng_b = await _live_server(owner, f"poolB-{model}", "PB", {model: {}}, served)
    await _declare(f"poolA-{model}", model, declared={"tools": False})
    await _declare(f"poolB-{model}", model, declared={"tools": True})
    await _profile(owner, f"pool-{model}", [model])
    key = await _create_key(owner)
    router = await _start(router_app, router_port)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=20) as client:
            r = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                                  json=_tools_request(f"{ADMIN_USER}/pool-{model}"))
            assert r.status_code == 200, r.text
            assert r.json()["served_by"] == "PB", "the refusing member must not be chosen"
        assert served == ["PB:/v1/chat/completions"], "the refusing member was never attempted"
    finally:
        await _stop(router, eng_a, eng_b)


async def test_a_pool_whose_only_refusing_member_is_asked_refuses_the_profile():
    """A profile is refused with the same 400 when every surviving member denies the capability: the
    profile's own name is what the client asked for, so that is what the refusal names."""
    model = f"poolno-{uuid.uuid4().hex[:8]}"
    served: list[str] = []
    router_port = _free_port()
    owner = await _admin_id()
    _sid, engine = await _live_server(owner, f"pn-{model}", "PN", {model: {}}, served)
    await _declare(f"pn-{model}", model, declared={"tools": False})
    await _profile(owner, f"pn-{model}", [model])
    key = await _create_key(owner)
    profile_id = f"{ADMIN_USER}/pn-{model}"
    router = await _start(router_app, router_port)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=20) as client:
            r = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                                  json=_tools_request(profile_id))
            assert r.status_code == 400, r.text
            assert r.json()["error"]["code"] == "capability_not_supported"
            assert profile_id in r.json()["error"]["message"]
        assert served == []
        assert _shape(await _log_rows(profile_id)) == [(400, "capability_not_supported", False)]
    finally:
        await _stop(router, engine)


async def test_a_sticky_chain_to_a_server_that_refuses_is_refused():
    """§6.8 pins a Responses chain to the server holding its state, so there is no other candidate to
    try: a chain continued with a capability that server denies is refused by the router, with one
    null-server row naming the chain's model."""
    model = f"sticky-{uuid.uuid4().hex[:8]}"
    served: list[str] = []
    router_port = _free_port()
    owner = await _admin_id()
    _sid, engine = await _live_server(owner, f"stk-{model}", "K", {model: {}}, served)
    key = await _create_key(owner)
    pid = public_id(f"stk-{model}", model)
    router = await _start(router_app, router_port)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=20) as client:
            auth = {"Authorization": f"Bearer {key}"}
            first = await client.post("/v1/responses", headers=auth,
                                      json={"model": pid, "input": "hi"})
            assert first.status_code == 200, first.text
            response_id = first.json()["id"]

            await _declare(f"stk-{model}", model, declared={"tools": False})

            follow = await client.post("/v1/responses", headers=auth, json={
                "model": pid, "input": "again", "previous_response_id": response_id,
                "tools": TOOLS})
            assert follow.status_code == 400, follow.text
            assert follow.json()["error"]["code"] == "capability_not_supported"
            assert served == ["K:/v1/responses"], "the chain's server was not sent a body it denies"

        rows = await _log_rows(pid)
        assert (400, "capability_not_supported", False) in _shape(rows), _shape(rows)
        row = next(r for r in rows if r.error_class == "capability_not_supported")
        assert row.model_resolved == model, "the refusal names the chain's model (#133)"
    finally:
        await _stop(router, engine)
