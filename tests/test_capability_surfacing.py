"""#64 commit 5: surfacing — what `/v1/models` and the retrieve route say about a model.

Step 4 of ticket #64 puts the capability view and the context window on **both** listing shapes and
on retrieve, and closes #192 comment 5017's retrieve gap on the way: the header decided the list's
shape and filter but not the candidacy, so an OpenAI-only model retrieved successfully on the
Messages door. #800 adds the engine's modality object to those same reads, and settles what a shared
id may promise: what every machine behind it offers, not what the best of them does.

The rules pinned here, and why each is that way:

* an entry describes **the door being served** — the effective view is declared > that door's
  observation > the engine's floor, so an Anthropic client is told what the Messages wire can do.
  The Messages door answers `embedding: false` however the engine's floor reports the capability,
  because that wire has no embeddings endpoint at all;
* a qualified id reports its own server's numbers. An **id several machines answer for** — a bare id,
  or a profile's pooled entry — reports what every one of them offers: a capability is `true` only when
  every host that answered claims it, `false` when any host denies it, and absent while one host has
  not answered; the window is the smallest; the modality lists keep only what every host published.
  #64 shipped the capability half as a union ("what routing would do", comment 5206's decision 2) and
  #800 reversed it: a shared id must not advertise a feature some of its machines lack. The entry is
  therefore stricter than the hot path on purpose — routing still reads candidates one at a time, so a
  request the entry under-promises is served by the member that can take it. What the entry stops
  doing is naming which member will answer;
* context is aggregated the other way — the **smallest** window across hosts, because routing does
  not narrow by context, so anything larger would be a lie (comment 5018). An unknown window is
  `null`, never `0`, or one engine that publishes nothing would drag every bare id's minimum down;
* `architecture` — the engine's own `input_modalities` / `output_modalities` object — reaches a client
  on every read, not only on the OpenAI-door retrieve that already passed it through (#800): both
  listing shapes, and the Anthropic-door retrieve and the pool retrieve. For a shared id it follows the
  same intersection rule, with `[]` ("they spoke and share nothing") kept distinct from an absent key
  ("nobody in that set answered");
* a virtual profile's entry describes its dispatchable pool, and profiles stay off the Anthropic
  listing — so they are not retrievable there either.
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import Callable, Coroutine
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlmodel import select

import live_uvicorn
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.capabilities import overlay_json
from buncha_ai.db import get_session_factory
from buncha_ai.main import app as router_app
from buncha_ai.models import (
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
from buncha_ai.names import public_id
from buncha_ai.proxy.advertised import advertised_architecture
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.reasoning import levels_json

# Long set (#354): 5.3 s measured — the tests wait on real router timers and stub-engine latency.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ANTHROPI = {"anthropic-version": "2023-06-01"}
TOOLS = [{"type": "function", "function": {"name": "get_weather"}}]


# --------------------------------------------------------------------------- harness
# Aliased to the helper that reads the port back from the socket uvicorn bound (#939): the servers a test
# needs are still started by the test, it just stops picking numbers nothing held afterwards.
_start = live_uvicorn.start
_stop = live_uvicorn.stop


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
    app = FastAPI(openapi_url=None)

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
        handle = await _start(_engine(tag, models, messages=messages))
        port = handle.port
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

    router = await _start(router_app)
    router_port = router.port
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


async def _levels(server_name: str, model_id: str, blob: str) -> None:
    """Write one row's thinking levels directly, the way #501's read leaves them in the column.

    The mock engines here do not serve `/props`, so the discovery path that fills this column cannot run;
    writing the stored blob is what the listing reads afterwards, and it is the same column an operator's
    declaration would hold.
    """
    async with get_session_factory()() as session:
        srv = (await session.exec(select(Server).where(Server.name == server_name))).first()
        assert srv is not None, server_name
        row = (await session.exec(select(ServerModel).where(
            ServerModel.server_id == srv.id, ServerModel.model_id == model_id))).first()
        assert row is not None, f"{server_name}/{model_id}"
        row.reasoning_levels_json = blob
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
    """All three keys are present on every entry: the row's own facts for the door being served. A
    model whose engine publishes nothing gets `{}`, `null` and `null` — not advertised, which is not
    "cannot"."""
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
    assert out["full"]["architecture"] is None, "an engine that publishes no modality list says so"
    assert out["quiet"]["capabilities"] == {}
    assert out["quiet"]["context_length"] is None, "an unknown window must not read as 0"
    assert out["quiet"]["architecture"] is None


def test_the_listing_offers_the_stored_thinking_levels_on_both_reads():
    """#1031: a client can ask which effort levels an id takes instead of guessing one.

    Three things, because the ticket is three claims: the OpenAI listing entry carries the menu (#501's
    read, #502's storage, previously visible only on the admin surface); retrieve says the same, which is
    #800's rule that the two reads never disagree; and the Anthropic entry does **not** carry it, because
    that wire's thinking knob is `thinking` with a budget and naming an effort vocabulary there would
    promise a field §10 does not accept.
    """
    model = f"eff-{uuid.uuid4().hex[:8]}"
    name = f"sfe-{model}"

    async def _prepare(sids: dict[str, int]) -> None:
        await _levels(name, model, levels_json(["low", "medium", "none"], "medium", ["minimal"],
                                              "declared"))

    async def _body(c: httpx.AsyncClient) -> dict:
        listed = (await c.get("/v1/models")).json()["data"]
        got = (await c.get(f"/v1/models/{public_id(name, model)}")).json()
        anth = (await c.get("/v1/models", headers={"anthropic-version": "2023-06-01"})).json()["data"]
        return {"entry": _entry(listed, public_id(name, model)), "got": got,
                "anth": _entry(anth, public_id(name, model))}

    out = asyncio.run(_fleet(
        [(name, "A", {model: {"capabilities": ["reasoning"]}}, True)], _body, _prepare))
    assert out["entry"]["reasoning_levels"] == {
        "levels": ["low", "medium"], "off": True, "default": "medium", "rejected": ["minimal"]
    }, out["entry"]
    assert out["got"]["reasoning_levels"] == out["entry"]["reasoning_levels"], (
        "retrieve and the listing gave a caller two menus for one id (#800's rule)"
    )
    assert "reasoning_levels" not in out["anth"], (
        "the Messages shape advertised an effort vocabulary that door has no field for"
    )


def test_a_model_nobody_read_says_null_rather_than_an_empty_menu():
    """`null` is "nobody has said", `[]` is "this template takes none" (#66), and the wire keeps them apart.

    The row here has no levels blob at all — an engine with no `/props`, which is most of this fleet — and
    the entry must not read as an answer about the model. A client that sees `[]` configures no thinking;
    a client that sees `null` knows it has not been told.
    """
    model = f"uneff-{uuid.uuid4().hex[:8]}"
    name = f"sfn-{model}"

    async def _body(c: httpx.AsyncClient) -> dict:
        listed = (await c.get("/v1/models")).json()["data"]
        return {"entry": _entry(listed, public_id(name, model)),
                "got": (await c.get(f"/v1/models/{public_id(name, model)}")).json()}

    out = asyncio.run(_fleet([(name, "A", {model: {}}, False)], _body))
    assert out["entry"]["reasoning_levels"] is None
    assert out["got"]["reasoning_levels"] is None


def test_an_engines_own_reasoning_levels_key_does_not_become_the_routers_answer():
    """Retrieve spreads the engine's raw entry, so the router's key is written *after* that spread.

    A gateway that publishes its own `reasoning_levels` on a `/v1/models` entry would otherwise arrive on
    retrieve as though the router had vouched for it — the same reason `architecture` and
    `context_length` are written rather than spread (#800). Here the engine claims a menu the router never
    read, and the answer must be the router's `null`.
    """
    model = f"claim-{uuid.uuid4().hex[:8]}"
    name = f"sfg-{model}"

    async def _body(c: httpx.AsyncClient) -> dict:
        return {"got": (await c.get(f"/v1/models/{public_id(name, model)}")).json()}

    out = asyncio.run(_fleet(
        [(name, "A", {model: {"reasoning_levels": {"levels": ["bogus"], "off": True}}}, False)], _body))
    assert out["got"]["reasoning_levels"] is None, (
        "an engine's own key of that name was passed off as the router's answer about the id"
    )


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


# ------------------------------------------------------------------ the engine's modality object
def test_the_modality_lists_arrive_on_every_read():
    """One model, four reads, one answer (#800).

    The engine publishes its modalities under `architecture`, in the spelling vLLM and Ollama clients
    read. Only the OpenAI-door retrieve carried it, because that read merges the raw engine entry and
    the other three build their own shape — so "can this model take an image?" had three answers
    depending on which route a client thought to ask, and none at all for a pool. Every read now
    repeats the engine's own object, including keys this router does not interpret.
    """
    model = f"arch-{uuid.uuid4().hex[:8]}"
    name = f"sfh-{model}"
    published = {"input_modalities": ["text", "image"], "output_modalities": ["text"],
                 "modality": "Multimodal-Limited-Models"}

    async def _body(c: httpx.AsyncClient) -> dict:
        qualified = public_id(name, model)
        return {
            "openai_list": _entry((await c.get("/v1/models")).json()["data"], qualified),
            "anth_list": _entry((await c.get("/v1/models", headers=ANTHROPI)).json()["data"],
                                qualified),
            "openai_get": (await c.get(f"/v1/models/{qualified}")).json(),
            "anth_get": (await c.get(f"/v1/models/{qualified}", headers=ANTHROPI)).json(),
        }

    out = asyncio.run(_fleet([
        (name, "A", {model: {"architecture": published, "context_length": 4096}}, True),
    ], _body))
    for read in ("openai_list", "anth_list", "openai_get", "anth_get"):
        assert out[read]["architecture"] == published, f"{read} must say what the engine said"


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


def test_a_capability_one_host_has_not_answered_is_not_advertised():
    """A bare id whose hosts disagree about a capability promises nothing (#800).

    #64 advertised `true` here on the reasoning that a request needing the flag reaches the host that
    claims it, and the request below really is served by A. #800 reversed the advertisement: the caller
    cannot see which member will answer, and a pool or shared id that says `tools: true` is a promise
    about B as much as about A. Silence from one host is therefore not a silent `false` either — the
    key goes absent, which is the third answer the router keeps apart everywhere (#66).
    """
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
    assert out["able"]["capabilities"] == {"tools": True}, "a qualified id still speaks for its host"
    assert out["silent"]["capabilities"] == {}
    assert out["bare"] == {}, "an unasked question is not an assurance, and not a denial either"
    assert out["served"] == (200, "A"), \
        "routing still reads candidates one at a time, so the under-promise costs nothing"


def test_a_capability_is_false_when_any_host_denies_it():
    """The intersection's `false`: one host that denies a capability is enough for the shared id not
    to promise it, even while a twin offers it — and, because routing reads candidates one at a time,
    that is where the difference stops. Only the universal denial is the router's own refusal.
    """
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
            "half_able_entry": _entry((await c.get("/v1/models")).json()["data"],
                                      public_id(able_d, one))["capabilities"],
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
    assert out["half"] == {"tools": False}, "one denying host is enough to withdraw the promise"
    assert out["half_able_entry"] == {"tools": True}, \
        "and D, which offers it, still says so about its own copy"
    assert out["denied"] == (400, "capability_not_supported")
    assert out["partial"] == (200, "D"), "the withdrawn promise is still served by the able twin"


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
    """A pool promises what **every** member can deliver and the smallest window any member has, and
    it is an OpenAI-door construct: retrieving it on the Messages door is as unavailable as listing it.
    """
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
    assert out["entry"]["capabilities"] == {}, \
        "A claims tools and B has never been asked, so the pool promises nothing (#800)"
    assert out["entry"]["context_length"] == 4096, "the pool's smallest window is the honest one"
    assert out["entry"]["architecture"] is None, "neither member publishes a modality list"
    assert out["got"]["capabilities"] == out["entry"]["capabilities"], \
        "listing and retrieve are the same read, on a pool as on a concrete id"
    assert out["got"]["context_length"] == 4096
    assert out["listed_on_anthropic"] is False, "profiles are router constructs, not engine models"
    assert out["cross"] == (404, "not_found_error"), "and the door cannot reach what it never lists"


def test_a_pool_advertises_only_the_modalities_every_member_offers():
    """Three pools, three answers, and the two "no" are not the same word (#800).

    The maintainer's rule for a shared id is that a feature some member lacks is not advertised. For
    modality lists that means the intersection, and this test is mostly about keeping its two failure
    shapes apart: **absent** when a member never answered (a machine that was not asked is not a
    machine that agreed, and not one that refused either), and **`[]`** when members did speak and
    share nothing — an answer a client can act on, in the spelling `[]` that already means "empty
    list" rather than "unknown" on this wire. The order of the first publisher survives, because a
    client reading `["text", "image"]` is reading a list, not a set.
    """
    shared_a = f"modA-{uuid.uuid4().hex[:8]}"
    shared_b = f"modB-{uuid.uuid4().hex[:8]}"
    apart_a = f"modC-{uuid.uuid4().hex[:8]}"
    apart_b = f"modD-{uuid.uuid4().hex[:8]}"
    told = f"modE-{uuid.uuid4().hex[:8]}"
    untold = f"modF-{uuid.uuid4().hex[:8]}"
    name_m, name_n = f"sfmM-{uuid.uuid4().hex[:8]}", f"sfmN-{uuid.uuid4().hex[:8]}"
    pooled, apart, half_silent = (f"sfm1-{uuid.uuid4().hex[:8]}", f"sfm2-{uuid.uuid4().hex[:8]}",
                                  f"sfm3-{uuid.uuid4().hex[:8]}")

    async def _prepare(_sids: dict[str, int]) -> None:
        owner = await _admin_id()
        # A pool contributes one model per server (pool order picks it), so a two-member pool has to
        # span two machines to be a two-member pool for any of these reads.
        await _profile(owner, pooled, [public_id(name_m, shared_a), public_id(name_n, shared_b)])
        await _profile(owner, apart, [public_id(name_m, apart_a), public_id(name_n, apart_b)])
        await _profile(owner, half_silent, [public_id(name_m, told), public_id(name_n, untold)])

    async def _body(c: httpx.AsyncClient) -> dict:
        listed = {e["id"]: e for e in (await c.get("/v1/models")).json()["data"]}
        return {
            "listed": {p: listed[public_id(ADMIN_USER, p)]["architecture"]
                       for p in (pooled, apart, half_silent)},
            "got": {p: (await c.get(f"/v1/models/{public_id(ADMIN_USER, p)}")).json()["architecture"]
                    for p in (pooled, apart, half_silent)},
        }

    out = asyncio.run(_fleet([
        (name_m, "M", {
            shared_a: {"architecture": {"input_modalities": ["text", "image"],
                                        "output_modalities": ["text"]}},
            apart_a: {"architecture": {"input_modalities": ["image"],
                                       "output_modalities": ["text"]}},
            told: {"architecture": {"input_modalities": ["text", "image"],
                                    "output_modalities": ["text"]}},
        }, False),
        (name_n, "N", {
            shared_b: {"architecture": {"input_modalities": ["image", "text"],
                                        "output_modalities": ["text"]}},
            apart_b: {"architecture": {"input_modalities": ["text"],
                                       "output_modalities": ["text"]}},
            untold: {},
        }, False),
    ], _body, prepare=_prepare))

    assert out["listed"][pooled] == {"input_modalities": ["text", "image"],
                                     "output_modalities": ["text"]}, \
        "both members offer both, so the pool keeps the first member's order"
    assert out["listed"][apart] == {"input_modalities": [], "output_modalities": ["text"]}, \
        "an image-only member and a text-only member share no input — that is an answer, not a shrug"
    assert out["listed"][half_silent] is None, \
        "the member that published nothing has not agreed, so the set has not answered at all"
    assert out["got"] == out["listed"], "retrieve says the same as the listing for all three pools"


# --------------------------------------------------------------------- the unit behind that rule
def test_a_member_that_published_a_non_list_has_not_answered():
    """The intersection reads lists, and says it by omitting the key (#891's guard).

    `advertised_architecture` is the unit the three-fleet test above reaches through, and this is the
    one shape that test cannot build without a fake engine lying about its own architecture: a member
    with a **non-list** under a modality key — `"input_modalities": "text"`, the kind of thing an
    engine reading the spec loosely puts in that slot. A string is iterable, so a guard written as a
    truthiness test would intersect it character by character and advertise `[]` for a pool whose
    members never agreed on anything. So two things are pinned: the key is omitted, because the set has
    not answered; and a key the whole set *did* answer for still merges beside it, because refusing one
    member's shape is not a reason to silence the other's answer.

    Direct on the function, with unsaved rows: it reads `meta_json` and nothing else, so neither a
    database nor an engine is needed to ask it.
    """
    def row(meta: dict[str, object]) -> ServerModel:
        return ServerModel(server_id=1, model_id="m", meta_json=json.dumps(meta))

    spoke = {"architecture": {"input_modalities": ["text", "image"], "output_modalities": ["text"]}}
    loose = {"architecture": {"input_modalities": "text", "output_modalities": ["text"]}}
    quiet = {"architecture": {"output_modalities": ["text"]}}

    merged = advertised_architecture([row(spoke), row(loose)])
    assert merged == {"output_modalities": ["text"]}, (
        "a member holding a string where a modality list belongs has not answered; intersecting it "
        "character by character would advertise a fact no machine offered"
    )
    assert advertised_architecture([row(spoke), row(quiet)]) == {"output_modalities": ["text"]}, \
        "a member that named no key at all says the same thing, for the same reason"
    assert advertised_architecture([row(spoke)]) == spoke["architecture"], \
        "one member answers for itself, unchanged"
