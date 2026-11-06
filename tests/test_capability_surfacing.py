"""#64 commit 5: surfacing — what `/v1/models` and the retrieve route say about a model.

Step 4 of ticket #64 puts the capability view and the context window on **both** listing shapes and
on retrieve, and closes #192 comment 5017's retrieve gap on the way: the header decided the list's
shape and filter but not the candidacy, so an OpenAI-only model retrieved successfully on the
Messages door.

The rules pinned here, and why each is that way:

* an entry describes **the door being served** — the effective view is declared > that door's
  observation > the engine's floor, so an Anthropic client is told what the Messages wire can do.
  The Messages door answers `embedding: false` however the engine's floor reports the capability,
  because that wire has no embeddings endpoint at all;
* a qualified id reports its own server's numbers. A **bare** id, which may be served by any of its
  hosts, reports what a request to it would actually get: a capability is `true` when *any* host
  claims it (a request needing it is routed to that host) and `false` only when every host denies it
  — which is exactly when commit 3's routing refuses the request. Listing and behaviour are the same
  policy (comment 5206's decision 2), so an entry cannot promise what the router would then refuse;
* context is aggregated the other way — the **smallest** window across hosts, because routing does
  not narrow by context, so anything larger would be a lie (comment 5018). An unknown window is
  `null`, never `0`, or one engine that publishes nothing would drag every bare id's minimum down;
* a virtual profile's entry describes its dispatchable pool, and profiles stay off the Anthropic
  listing — so they are not retrievable there either.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import uuid
from collections.abc import Callable, Coroutine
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
    Server,
    ServerModel,
    ShareScope,
    User,
    VirtualProfile,
    VirtualStrategy,
)
from llm_router.names import public_id
from llm_router.proxy.discovery import discover_server

# Long set (#354): 5.3 s measured — the tests wait on real router timers and stub-engine latency.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ANTHROPI = {"anthropic-version": "2023-06-01"}
TOOLS = [{"type": "function", "function": {"name": "get_weather"}}]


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


# --------------------------------------------------------------------------- mock engine
def _engine(tag: str, models: dict[str, Any], *, messages: bool) -> FastAPI:
    """An origin advertising `models` (id → engine entry fields) on one door or on both.

    ``messages`` decides whether the Messages route is mounted: discovery's #192 battery claims the
    Anthropic door from the answer it gets there, so this flag — not a manual pin — is what makes an
    engine single- or dual-door. `/v1/embeddings` is always mounted and validates its body before
    anything resolves a model, which is what keeps #64's capability probe from reading an absence
    this mock does not mean.
    """
    app = FastAPI(openapi_version=None)

    @app.get("/v1/models")
    async def _models():
        return {"object": "list", "data": [
            {"id": mid, "object": "model", "owned_by": tag, **spec} for mid, spec in models.items()
        ]}

    @app.post("/v1/embeddings")
    async def _embeddings(request: Request):
        body = await request.json()
        if not body.get("input"):
            return JSONResponse({"error": "'input' field is required"}, status_code=400)
        return {"object": "list", "model": body.get("model"), "served_by": tag,
                "data": [{"object": "embedding", "embedding": [0.1], "index": 0}]}

    @app.post("/v1/chat/completions")
    async def _chat(request: Request):
        body = await request.json()
        return {"id": "chatcmpl-1", "object": "chat.completion", "model": body.get("model"),
                "served_by": tag, "choices": [{"index": 0, "message": {
                    "role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}

    if messages:
        @app.post("/v1/messages")
        async def _messages(request: Request):
            body = await request.json()
            if not isinstance(body.get("messages"), list) or not body.get("max_tokens"):
                return JSONResponse({"type": "error", "error": {
                    "type": "invalid_request_error", "message": "missing messages/max_tokens"}},
                    status_code=400)
            return {"id": f"msg-{tag}", "type": "message", "role": "assistant",
                    "model": body.get("model"),
                    "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                    "usage": {"input_tokens": 1, "output_tokens": 1}}

    return app


async def _fleet(specs: list[tuple[str, str, dict, bool]],
                 body: Callable[[httpx.AsyncClient], Coroutine[Any, Any, Any]],
                 prepare: Callable[[dict[str, int]], Coroutine[Any, Any, None]] | None = None
                 ) -> Any:
    """One live mock engine per `(name, tag, models, messages)` spec, the router, a client for the
    admin's key, and `body` run against it. `prepare` runs after discovery and receives the server
    ids by name — that is how an overlay is written onto a row discovery has already filled, and how
    a test re-runs the fingerprint cycle to show what a probe does to an operator's declaration.
    """
    owner = await _admin_id()
    raw = generate_client_key()
    async with get_session_factory()() as session:
        session.add(ClientKey(
            user_id=owner, name="surf-key", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False,
        ))
        await session.commit()

    engines: list[Any] = []
    server_ids: dict[str, int] = {}
    for name, tag, models, messages in specs:
        port = _free_port()
        handle = await _start(_engine(tag, models, messages=messages), port)
        engines.append(handle)
        async with get_session_factory()() as session:
            session.add(Server(
                owner_id=owner, name=name, connect_mode=ConnectMode.direct,
                engine_url=f"http://127.0.0.1:{port}", share_scope=ShareScope.all,
            ))
            await session.commit()
            sid = (await session.exec(select(Server).where(Server.name == name))).first().id
        assert await discover_server(sid), f"{name}: the mock engine must be discoverable"
        server_ids[name] = sid

    router_port = _free_port()
    router = await _start(router_app, router_port)
    try:
        if prepare is not None:
            await prepare(server_ids)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                     headers={"Authorization": f"Bearer {raw}"}, timeout=30) as c:
            return await body(c)
    finally:
        await _stop(router, *engines)


async def _declare(server_name: str, model_id: str, *, declared: dict[str, bool] | None = None,
                   protocols: dict[str, dict[str, bool]] | None = None) -> None:
    """Write one row's overlay through the same serializer the admin PATCH uses."""
    async with get_session_factory()() as session:
        srv = (await session.exec(select(Server).where(Server.name == server_name))).first()
        assert srv is not None, server_name
        row = (await session.exec(select(ServerModel).where(
            ServerModel.server_id == srv.id, ServerModel.model_id == model_id))).first()
        assert row is not None, f"{server_name}/{model_id}"
        row.capability_overlay_json = overlay_json(declared or {}, protocols or {})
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


def _entry(data: list[dict], mid: str) -> dict:
    return next(e for e in data if e["id"] == mid)


def _chat(model: str, *, tools: bool = False) -> dict:
    body: dict[str, Any] = {"model": model, "messages": [{"role": "user", "content": "hi"}]}
    if tools:
        body["tools"] = TOOLS
    return body


# --------------------------------------------------------------------------- the listing
def test_a_listed_model_reports_its_own_view_and_window():
    """Both keys are present on every entry: the row's own facts for the door being served. A model
    whose engine publishes nothing gets `{}` and `null` — not advertised, which is not "cannot"."""
    model, quiet = f"surf-{uuid.uuid4().hex[:8]}", f"quiet-{uuid.uuid4().hex[:8]}"
    name_a, name_b = f"sfcA-{model}", f"sfcB-{quiet}"

    async def _body(c: httpx.AsyncClient) -> dict:
        listed = (await c.get("/v1/models")).json()["data"]
        return {"full": _entry(listed, public_id(name_a, model)),
                "quiet": _entry(listed, public_id(name_b, quiet))}

    out = asyncio.run(_fleet([
        (name_a, "A", {model: {"capabilities": ["tools", "vision"], "context_length": 4096}}, False),
        (name_b, "B", {quiet: {}}, False),
    ], _body))
    assert out["full"]["capabilities"] == {"tools": True, "vision": True}
    assert out["full"]["context_length"] == 4096
    assert out["quiet"]["capabilities"] == {}
    assert out["quiet"]["context_length"] is None, "an unknown window must not read as 0"


def test_the_anthropic_listing_describes_the_messages_wire():
    """Same row, two doors, two answers: that door's observation outranks the engine's floor, and the
    Messages door cannot embed because that wire has no embeddings endpoint. The OpenAI entry beside
    it is untouched — a per-door fact is not a fact about the model."""
    model = f"door-{uuid.uuid4().hex[:8]}"
    name = f"sfd-{model}"

    async def _prepare(sids: dict[str, int]) -> None:
        await _declare(name, model, protocols={"anthropic": {"tools": False}})
        # The operator's word about a door, then the cycle that re-derives that door's facts: the
        # probe may rewrite only the key it owns, so its `embedding: false` must be back beside the
        # operator's `tools: false` (#64's merge contract, seen from the listing side).
        assert await discover_server(sids[name], force_reprobe=True)

    async def _body(c: httpx.AsyncClient) -> dict:
        openai = (await c.get("/v1/models")).json()["data"]
        anth = (await c.get("/v1/models", headers=ANTHROPI)).json()["data"]
        return {"openai": _entry(openai, public_id(name, model)),
                "anth": _entry(anth, public_id(name, model)),
                "anth_ids": [e["id"] for e in anth]}

    out = asyncio.run(_fleet(
        [(name, "D", {model: {"capabilities": ["tools", "embedding"],
                              "context_length": 8192}}, True)],
        _body, prepare=_prepare,
    ))
    assert out["openai"]["capabilities"] == {"tools": True, "embedding": True}
    assert out["openai"]["context_length"] == 8192
    assert out["anth"]["type"] == "model" and "object" not in out["anth"]
    assert out["anth"]["display_name"] == model
    assert out["anth"]["capabilities"] == {"tools": False, "embedding": False}, \
        "the door's own word about tools, plus the Messages wire's rule about embeddings"
    assert out["anth"]["context_length"] == 8192, "the window is the model's, on either door"
    assert out["anth_ids"] == [public_id(name, model)]


# --------------------------------------------------------------------------- several hosts, one id
def test_a_bare_id_advertises_the_window_its_request_may_get():
    """The qualified entry shows its own server's window; a bare id shows the smallest across hosts,
    because routing does not narrow by context and promising more would be a lie (comment 5018)."""
    model = f"shared-{uuid.uuid4().hex[:8]}"
    small, big = f"sfbA-{model}", f"sfbB-{model}"

    async def _body(c: httpx.AsyncClient) -> dict:
        bare = (await c.get(f"/v1/models/{model}")).json()
        return {"bare": bare["context_length"], "bare_id": bare["id"],
                "small": (await c.get(f"/v1/models/{public_id(small, model)}")).json(),
                "big": (await c.get(f"/v1/models/{public_id(big, model)}")).json()}

    out = asyncio.run(_fleet([
        (small, "A", {model: {"context_length": 4096}}, False),
        (big, "B", {model: {"context_length": 32768}}, False),
    ], _body))
    assert out["small"]["context_length"] == 4096
    assert out["big"]["context_length"] == 32768, "a qualified id is not dragged down by its twins"
    assert out["bare"] == 4096
    assert out["bare_id"] == public_id(small, model), "owned_by names the server it would reach first"


def test_a_capability_is_advertised_when_any_host_can_serve_it():
    """A bare id whose hosts disagree about a capability promises it: the router routes a request
    needing it to the host that claims it, and the request really is served."""
    model = f"mix-{uuid.uuid4().hex[:8]}"
    able, silent = f"sfaA-{model}", f"sfaB-{model}"

    async def _body(c: httpx.AsyncClient) -> dict:
        listed = (await c.get("/v1/models")).json()["data"]
        bare = (await c.get(f"/v1/models/{model}")).json()
        served = await c.post("/v1/chat/completions", json=_chat(model, tools=True))
        return {"bare": bare["capabilities"], "silent": _entry(listed, public_id(silent, model)),
                "able": _entry(listed, public_id(able, model)),
                "served": (served.status_code, served.json().get("served_by"))}

    out = asyncio.run(_fleet([
        (able, "A", {model: {"capabilities": ["tools"]}}, False),
        (silent, "B", {model: {}}, False),
    ], _body))
    assert out["able"]["capabilities"] == {"tools": True}
    assert out["silent"]["capabilities"] == {}
    assert out["bare"] == {"tools": True}, "unknown hosts neither add nor cancel the promise"
    assert out["served"] == (200, "A")


def test_a_capability_is_false_only_when_every_host_denies_it():
    """The listing's `false` is the router's own refusal, in the same sentence: an id is said not to
    do a capability exactly when a request needing it gets `capability_not_supported` — and one host
    that denies it while another is able still promises, and still serves."""
    both = f"deny-{uuid.uuid4().hex[:8]}"
    one = f"half-{uuid.uuid4().hex[:8]}"
    deny_a, deny_b = f"sfxA-{both}", f"sfxB-{both}"
    deny_c, able_d = f"sfxC-{one}", f"sfxD-{one}"

    async def _prepare(_sids: dict[str, int]) -> None:
        await _declare(deny_a, both, declared={"tools": False})
        await _declare(deny_b, both, declared={"tools": False})
        await _declare(deny_c, one, declared={"tools": False})

    async def _body(c: httpx.AsyncClient) -> dict:
        denied = await c.post("/v1/chat/completions", json=_chat(both, tools=True))
        partial = await c.post("/v1/chat/completions", json=_chat(one, tools=True))
        return {
            "bare": (await c.get(f"/v1/models/{both}")).json()["capabilities"],
            "qualified": _entry((await c.get("/v1/models")).json()["data"],
                                public_id(deny_a, both))["capabilities"],
            "half": (await c.get(f"/v1/models/{one}")).json()["capabilities"],
            "denied": (denied.status_code, denied.json()["error"].get("code")),
            "partial": (partial.status_code, partial.json().get("served_by")),
        }

    out = asyncio.run(_fleet([
        (deny_a, "A", {both: {"capabilities": ["tools"]}}, False),
        (deny_b, "B", {both: {"capabilities": ["tools"]}}, False),
        (deny_c, "C", {one: {"capabilities": ["tools"]}}, False),
        (able_d, "D", {one: {"capabilities": ["tools"]}}, False),
    ], _body, prepare=_prepare))
    assert out["bare"] == {"tools": False}
    assert out["qualified"] == {"tools": False}, "the operator's word outranks the engine's floor"
    assert out["half"] == {"tools": True}, "one able host is enough to keep the promise"
    assert out["denied"] == (400, "capability_not_supported")
    assert out["partial"] == (200, "D")


# --------------------------------------------------------------------------- the retrieve route
def test_the_retrieve_route_honours_the_door():
    """#192 comment 5017's gap: the header chose the list's shape and filter but not the candidacy,
    so the two disagreed. Retrieve now narrows candidacy the same way, answers in the door's own
    shape, and a cross-protocol id gets the door's own 404."""
    model = f"ret-{uuid.uuid4().hex[:8]}"
    dual_name, openai_name = f"sfrA-{model}", f"sfrB-{model}"

    async def _body(c: httpx.AsyncClient) -> dict:
        dual = public_id(dual_name, model)
        return {
            "anth_shape": (await c.get(f"/v1/models/{dual}", headers=ANTHROPI)).json(),
            "openai_shape": (await c.get(f"/v1/models/{dual}")).json(),
            "cross": await c.get(f"/v1/models/{public_id(openai_name, model)}", headers=ANTHROPI),
        }

    out = asyncio.run(_fleet([
        (dual_name, "A", {model: {"capabilities": ["tools"], "context_length": 4096}}, True),
        (openai_name, "B", {model: {"capabilities": ["tools"], "context_length": 4096}}, False),
    ], _body))
    shape = out["anth_shape"]
    assert shape["type"] == "model" and "object" not in shape
    assert shape["capabilities"] == {"tools": True, "embedding": False}
    assert shape["context_length"] == 4096
    assert out["openai_shape"]["object"] == "model"
    assert out["openai_shape"]["capabilities"] == {"tools": True}
    assert out["cross"].status_code == 404, "not listed on that door ⇒ not retrievable on it"
    assert out["cross"].json()["type"] == "error"
    assert out["cross"].json()["error"]["type"] == "not_found_error"


def test_a_profile_entry_describes_its_pool():
    """A pool promises what any member can deliver and the smallest window any member has, and it is
    an OpenAI-door construct: retrieving it on the Messages door is as unavailable as listing it."""
    able = f"poolA-{uuid.uuid4().hex[:8]}"
    quiet = f"poolB-{uuid.uuid4().hex[:8]}"
    name_a, name_b = f"sfpA-{able}", f"sfpB-{quiet}"
    profile = f"sfp-{uuid.uuid4().hex[:8]}"
    pid = public_id(ADMIN_USER, profile)

    async def _prepare(_sids: dict[str, int]) -> None:
        owner = await _admin_id()
        await _profile(owner, profile, [public_id(name_a, able), public_id(name_b, quiet)])

    async def _body(c: httpx.AsyncClient) -> dict:
        listed = (await c.get("/v1/models")).json()["data"]
        anth = (await c.get("/v1/models", headers=ANTHROPI)).json()["data"]
        got = await c.get(f"/v1/models/{pid}")
        cross = await c.get(f"/v1/models/{pid}", headers=ANTHROPI)
        return {"entry": _entry(listed, pid), "listed_on_anthropic": pid in
                {e["id"] for e in anth}, "got": got.json(),
                "cross": (cross.status_code, cross.json().get("error", {}).get("type"))}

    out = asyncio.run(_fleet([
        (name_a, "A", {able: {"capabilities": ["tools"], "context_length": 4096}}, False),
        (name_b, "B", {quiet: {"context_length": 32768}}, False),
    ], _body, prepare=_prepare))
    assert out["entry"]["capabilities"] == {"tools": True}
    assert out["entry"]["context_length"] == 4096, "the pool's smallest window is the honest one"
    assert out["got"]["capabilities"] == {"tools": True}
    assert out["got"]["context_length"] == 4096
    assert out["listed_on_anthropic"] is False, "profiles are router constructs, not engine models"
    assert out["cross"] == (404, "not_found_error"), "and the door cannot reach what it never lists"
