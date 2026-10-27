"""#64: the per-door probe hook — what a fingerprint cycle learns about a door it cannot serve.

`protocols.probe_door_capabilities` rides #192's inference-free battery and answers one narrow
question per door: is there anything this origin demonstrably *cannot* do? Two kinds of answer are
recorded, and both are negative:

* the origin does not mount `/v1/embeddings` at all — proven only by a 404 that the probe's
  unrouted control path also gets, and that says nothing about a model. Engines disagree about an
  unknown path far too much to assume it (Strata 404s, LM Studio 200s `{"error": "Unexpected
  endpoint or method."}`), and an OpenAI-compatible gateway that validates `model` first answers
  404 "model not found" for an empty body while happily serving embeddings (Ollama's `/v1` shim is
  that shape);
* a wire that has no embeddings API in the first place — the Messages door, by rule rather than
  probe.

Everything else stays unknown on purpose: oMLX answers 405 to OPTIONS on *every* path and 401 without
its engine key, and LM Studio answers HTTP **200** with `{"error": "Unexpected endpoint or method."}`
for paths it does not mount — both observed live. #64's asymmetry is that only a proven `false`
excludes a candidate, so an undecidable probe must store nothing rather than guess: a wrong `false`
here would take a working embeddings host out of routing.

Also pinned: what the cycle may write. Observations live in the overlay's `protocols` scope, so
`declared` survives every cycle, an operator's own door words survive beside them (the probe owns only
`embedding`), a door that stops being answered loses its stale map, and an ordinary health cycle
touches none of it.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import uuid
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlmodel import SQLModel, select

from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.capabilities import merge_probe_observations, parse_overlay, stored_capabilities
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app as router_app
from llm_router.models import (
    ClientKey,
    ConnectMode,
    EngineType,
    KeyPriority,
    RequestLog,
    Server,
    ServerModel,
    ShareScope,
    User,
    utcnow,
)
from llm_router.names import public_id
from llm_router.proxy.discovery import discover_server
from llm_router.proxy.protocols import (
    ANTHROPIC,
    OPENAI,
    PROBE_CONTROL_PATH,
    probe_door_capabilities,
)
from llm_router.routing.log_writer import flush_logs

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]


# --------------------------------------------------------------------------- battery mocks
# Every mock answers at the app's routing/validation layer — the probes never reach a route that
# could resolve or load a model.
def _embeddings_variant(kind: str, model: str = "m1") -> FastAPI:
    """An origin whose `/v1/embeddings` **and** the probe's control path answer like each engine
    observed live. Answering both is the point: the pair, not one status code, is what decides
    whether a 404 means "this origin routes nothing at that path"."""
    app = FastAPI(openapi_version=None)

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": model, "object": "model", "owned_by": "someone"}]}

    if kind == "absent":  # Strata: a routed path for chat only, 404 "not found" for everything else
        @app.post("/v1/nothing")
        async def _other():
            return {"ok": True}

    elif kind == "mounted":  # LM Studio / vLLM: the route exists and validates before any model
        @app.post("/v1/embeddings")
        async def embeddings(request: Request):
            body = await request.json()
            if not body.get("input"):
                return JSONResponse({"error": "'input' field is required"}, status_code=400)
            return {"object": "list", "data": [{"object": "embedding", "embedding": [0.0], "index": 0}]}

    elif kind == "model_not_found":  # an Ollama-shaped shim: 404, but about the *model*
        @app.post("/v1/embeddings")
        async def embeddings():
            return JSONResponse(
                {"error": {"message": "the model  does not exist", "type": "not_found_error"}},
                status_code=404)

    elif kind == "catchall":  # LM Studio's catch-all: HTTP 200 carrying an error body, on *every*
        # path — which is exactly why its 404 (never seen here) would be meaningless to read
        CATCH_ALL = {"error": "Unexpected endpoint or method."}

        @app.post("/v1/embeddings")
        async def embeddings():
            return JSONResponse({**CATCH_ALL, "detail": "POST /v1/embeddings"}, status_code=200)

        @app.post(PROBE_CONTROL_PATH)
        async def control():
            return JSONResponse({**CATCH_ALL, "detail": "POST unrouted"}, status_code=200)

    elif kind == "auth":  # oMLX without its engine key: every path answers 401, so nothing is known
        @app.post("/v1/embeddings")
        async def embeddings():
            return JSONResponse(
                {"error": {"message": "API key required", "type": "authentication_error"}},
                status_code=401)

        @app.post(PROBE_CONTROL_PATH)
        async def control():
            return JSONResponse(
                {"error": {"message": "API key required", "type": "authentication_error"}},
                status_code=401)

    elif kind == "disagreed":  # a gateway whose unknown-path default is a catch-all but which 404s
        # specifically at /v1/embeddings: the two answers are different *kinds* of answer, so the
        # 404 is not this origin's way of saying "nothing is routed here" and stays undecided.
        @app.post("/v1/embeddings")
        async def embeddings():
            return JSONResponse({"error": {"message": "not found"}}, status_code=404)

        @app.post(PROBE_CONTROL_PATH)
        async def control():
            return JSONResponse({"error": "Unexpected endpoint or method."}, status_code=200)

    @app.post("/v1/chat/completions")
    async def completions():  # counter-trap: probes must not reach an inference route
        return {"id": "x", "object": "chat.completion", "choices": []}

    return app


async def _battery(app: FastAPI, doors: frozenset[str] = frozenset({OPENAI})) -> tuple[dict, list[str]]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://engine.test") as client:
        return await probe_door_capabilities(client, doors)


def test_a_404_agreed_by_the_control_path_is_the_only_conclusive_absence():
    """Strata's answer: `/v1/embeddings` and the unrouted control path both get a plain 404 that
    blames no model — that pair is this origin's own way of saying nothing is routed there, for any
    model, on any door."""
    observations, signals = asyncio.run(_battery(_embeddings_variant("absent")))
    assert observations == {OPENAI: {"embedding": False}}
    assert signals == ["embeddings_route_absent"]


def test_a_404_the_control_path_does_not_agree_with_is_not_absence():
    """The other half of the pair rule: a gateway that catch-alls 200 on unknown paths and 404s at
    `/v1/embeddings` is making a different kind of statement, and reading it as absence would decide
    a server cannot embed on evidence the origin itself never gives for an unrouted path."""
    observations, signals = asyncio.run(_battery(_embeddings_variant("disagreed")))
    assert observations == {OPENAI: {}}
    assert signals == ["embeddings_404_not_agreed_by_control"]


def test_a_mounted_embeddings_route_records_nothing():
    """A validation reply proves the route exists; whether *this model* embeds is the engine's
    per-model answer (or the operator's), so the probe adds no fact to the overlay."""
    observations, signals = asyncio.run(_battery(_embeddings_variant("mounted")))
    assert observations == {OPENAI: {}}
    assert signals == ["embeddings_route_mounted"]


def test_a_404_about_a_model_is_not_read_as_an_absent_route():
    """The false negative this rule exists to avoid: a shim that validates `model` before anything
    else 404s an empty body while serving embeddings fine. Reading it as absence would exclude a
    host that would have answered the request."""
    observations, signals = asyncio.run(_battery(_embeddings_variant("model_not_found")))
    assert observations == {OPENAI: {}}
    assert signals == ["embeddings_probe_names_a_model"]


def test_a_catchall_answer_is_undecidable():
    """LM Studio answers HTTP 200 with an error body for paths it does not mount, embeddings and
    unrouted alike; the status is what it is, so no negative may be drawn from it."""
    observations, signals = asyncio.run(_battery(_embeddings_variant("catchall")))
    assert observations == {OPENAI: {}}
    assert signals == ["embeddings_route_undecidable_200"]


def test_an_auth_refusal_is_undecidable():
    """oMLX 401s an unkeyed probe on every path. The battery runs with the server's engine key when
    there is one, and a refusal without it must still not look like absence."""
    observations, signals = asyncio.run(_battery(_embeddings_variant("auth")))
    assert observations == {OPENAI: {}}
    assert signals == ["embeddings_route_undecidable_401"]


def test_a_dead_origin_records_nothing():
    """Transport failure is not "the route is absent": a cycle that cannot reach the engine has no
    opinion to write, or a server going briefly quiet would be told its models cannot embed."""
    async def _unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host")

    async def _go() -> tuple[dict, list[str]]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(_unreachable),
                                     base_url="http://engine.test") as client:
            return await probe_door_capabilities(client, frozenset({OPENAI}))

    observations, signals = asyncio.run(_go())
    assert observations == {OPENAI: {}}
    assert signals == ["embeddings_probe_offline"]


def test_the_messages_door_never_carries_embeddings():
    """A wire rule, not a probe: the Anthropic Messages API has no embeddings endpoint, so a model
    cannot embed on that door however its engine reports the capability. Probing is still what
    decides the OpenAI door beside it."""
    observations, signals = asyncio.run(
        _battery(_embeddings_variant("mounted"), frozenset({OPENAI, ANTHROPIC})))
    assert observations[ANTHROPIC] == {"embedding": False}
    assert observations[OPENAI] == {}
    assert signals == ["embeddings_route_mounted"]


# --------------------------------------------------------------------------- the merge rule
def test_the_merge_keeps_what_the_probe_does_not_own():
    """`declared` and the operator's door words survive every cycle; `embedding` is the probe's key
    inside `protocols`, so a fresh verdict replaces it — including a claim the operator put there."""
    stored = json.dumps({
        "declared": {"tools": True},
        "protocols": {"anthropic": {"tools": False},
                      "openai": {"vision": True, "embedding": True}},
    })
    merged = parse_overlay(merge_probe_observations(
        stored, {OPENAI: {"embedding": False}, ANTHROPIC: {"embedding": False}}))
    assert merged.declared == {"tools": True}, "the operator's word survives a probe cycle"
    assert merged.protocols["anthropic"] == {"tools": False, "embedding": False}
    assert merged.protocols["openai"] == {"vision": True, "embedding": False}, \
        "a proven absence replaces an operator's stale claim about that door"

    # An unprobed door loses the probe's verdict and keeps the operator's words: a `false` from a
    # deployment this cycle could not check must not go on excluding a door the server regained.
    unprobed = parse_overlay(merge_probe_observations(stored, {ANTHROPIC: {"embedding": False}}))
    assert unprobed.protocols == {"anthropic": {"tools": False, "embedding": False},
                                  "openai": {"vision": True}}

    mounted = parse_overlay(merge_probe_observations(stored, {OPENAI: {}}))
    assert mounted.protocols["openai"] == {"vision": True}, \
        "a route that turned up after an earlier absence stops excluding the server"


def test_merging_an_unchanged_verdict_does_not_churn_the_row():
    """Discovery writes this column every fingerprint cycle; stable serialization is what keeps a
    steady fleet from rewriting rows it has nothing new to say about."""
    once = merge_probe_observations(None, {OPENAI: {"embedding": False}, ANTHROPIC: {"embedding": False}})
    twice = merge_probe_observations(once, {OPENAI: {"embedding": False}, ANTHROPIC: {"embedding": False}})
    assert once == twice == json.dumps(
        {"protocols": {"anthropic": {"embedding": False}, "openai": {"embedding": False}}})


# --------------------------------------------------------------------------- discovery wiring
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
    raise RuntimeError(f"engine on port {port} failed to start")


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
    async with get_engine().begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    async with get_session_factory()() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return admin.id


async def _serve(app: FastAPI, name: str, *, protocols: tuple[str, ...] = (OPENAI,)) -> tuple[int, Any]:
    """A direct server with a *cached* engine verdict, so the battery runs only when the cycle is a
    fingerprint cycle (`force_reprobe`) — exactly the cadence an admin's pin survives on."""
    owner = await _admin_id()
    port = _free_port()
    engine = await _start(app, port)
    async with get_session_factory()() as session:
        session.add(Server(
            owner_id=owner, name=name, connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{port}", share_scope=ShareScope.all,
            engine_type=EngineType.lmstudio.value, engine_detected_at=utcnow(),
            protocols_json=json.dumps(list(protocols)),
        ))
        await session.commit()
        sid = (await session.exec(select(Server).where(Server.name == name))).first().id
    return sid, engine


async def _overlay(sid: int, model_id: str = "m1") -> tuple[str, dict[str, bool]]:
    async with get_session_factory()() as session:
        row = (await session.exec(select(ServerModel).where(
            ServerModel.server_id == sid, ServerModel.model_id == model_id))).first()
        assert row is not None
        return row.capability_overlay_json, stored_capabilities(row, OPENAI)


async def _declare(sid: int, overlay: dict, model_id: str = "m1") -> None:
    async with get_session_factory()() as session:
        row = (await session.exec(select(ServerModel).where(
            ServerModel.server_id == sid, ServerModel.model_id == model_id))).first()
        assert row is not None
        row.capability_overlay_json = json.dumps(overlay)
        session.add(row)
        await session.commit()


def test_a_fingerprint_cycle_records_the_observation_and_keeps_the_operators_word():
    """The whole point of the hook, end to end through discovery: an origin that demonstrably cannot
    embed gets `false` on its rows — and the operator's declaration plus their own door words are
    still there afterwards."""
    name = f"probe-{uuid.uuid4().hex[:8]}"

    async def _go() -> tuple[dict, dict[str, bool]]:
        sid, engine = await _serve(_embeddings_variant("absent"), name)
        try:
            assert await discover_server(sid, force_reprobe=True)
            await _declare(sid, {"declared": {"tools": True},
                                 "protocols": {"anthropic": {"tools": False}}})
            assert await discover_server(sid, force_reprobe=True)  # the most aggressive cycle
            raw, view = await _overlay(sid)
            return json.loads(raw), view
        finally:
            await _stop(engine)

    overlay, view = asyncio.run(_go())
    assert overlay["protocols"]["openai"] == {"embedding": False}
    assert overlay["declared"] == {"tools": True}, "the operator's word survives a probe cycle"
    assert overlay["protocols"]["anthropic"] == {"tools": False}, "and their own door words too"
    assert view["tools"] is True and view["embedding"] is False


def test_an_ordinary_health_cycle_leaves_the_observation_alone():
    """The #192 cadence rule, kept for the capability hook: re-derivation happens when the engine
    verdict itself is re-derived, so a steady server is not re-probed — and a verdict it did learn is
    not quietly rewritten when the engine's answer changes between fingerprint cycles."""
    state = {"kind": "absent"}

    def _engine() -> FastAPI:
        return _embeddings_variant(state["kind"])

    async def _go() -> tuple[str, str]:
        sid, engine = await _serve(_engine(), f"quiet-{uuid.uuid4().hex[:8]}")
        try:
            assert await discover_server(sid, force_reprobe=True)
            first, _ = await _overlay(sid)
            state["kind"] = "mounted"
            assert await discover_server(sid)  # ordinary cycle: no battery
            second, _ = await _overlay(sid)
            return first, second
        finally:
            await _stop(engine)

    first, second = asyncio.run(_go())
    assert json.loads(first) == {"protocols": {"openai": {"embedding": False}}}
    assert second == first, "an ordinary cycle rewrites nothing"


def test_a_door_that_stops_answering_loses_its_stale_observation():
    """A server that loses the Messages wire must not keep a `false` recorded *for that door* — it is
    a fact about a wire nobody offers, and a stale map would outlive the door it described."""
    state = {"messages": True}

    def _engine() -> FastAPI:
        """A CORS-style origin that answers the Messages door while `state["messages"]` holds, and
        404s that path afterwards — the 405 signal alone must not keep the door claimed."""
        app = _embeddings_variant("mounted")

        @app.options("/v1/messages")
        async def messages_options():
            return JSONResponse(status_code=200, content={})

        @app.post("/v1/messages")
        async def messages(request: Request):
            if not state["messages"]:
                return JSONResponse({"detail": "Not Found"}, status_code=404)
            body = await request.json()
            if not body.get("model") or not body.get("messages"):
                return JSONResponse({"type": "error", "error": {
                    "type": "invalid_request_error", "message": "missing required fields"}},
                    status_code=400)
            return {"type": "message", "role": "assistant", "content": []}

        return app

    async def _go() -> tuple[dict, dict]:
        sid, engine = await _serve(_engine(), f"dual-{uuid.uuid4().hex[:8]}")
        try:
            assert await discover_server(sid, force_reprobe=True)
            claimed, _ = await _overlay(sid)
            state["messages"] = False
            assert await discover_server(sid, force_reprobe=True)
            lost, _ = await _overlay(sid)
            async with get_session_factory()() as session:
                server = await session.get(Server, sid)
                assert server is not None
                return json.loads(claimed), {"overlay": json.loads(lost),
                                             "protocols": json.loads(server.protocols_json or "[]")}
        finally:
            await _stop(engine)

    claimed, after = asyncio.run(_go())
    assert claimed["protocols"] == {"anthropic": {"embedding": False}}, \
        "the Messages door's rule is written while that door is answered"
    assert after["protocols"] == [OPENAI], "and the protocol claim itself went away"
    assert after["overlay"] == {}, "so its observation goes away with it"


# --------------------------------------------------------------------------- what the fact is for
async def _create_key(user_id: int) -> str:
    raw = generate_client_key()
    async with get_session_factory()() as session:
        session.add(ClientKey(
            user_id=user_id, name="probe-key", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False,
        ))
        await session.commit()
    return raw


async def test_a_proven_absent_route_refuses_an_embeddings_request():
    """The observation's purpose on the hot path: the origin that does not mount `/v1/embeddings` is
    refused by the router — our own 400, logged as the router's decision with no server attributed —
    instead of the client meeting that engine's opaque 404. The origin beside it that does mount the
    route keeps serving, and a bare model id reaches it because the refusing origin is not a
    candidate at all."""
    model = f"probe-{uuid.uuid4().hex[:8]}"
    host_absent = f"pabs-{model}"
    host_mounted = f"pmnt-{model}"
    router_port = _free_port()
    owner = await _admin_id()
    sid_a, engine_a = await _serve(_embeddings_variant("absent", model), host_absent)
    sid_b, engine_b = await _serve(_embeddings_variant("mounted", model), host_mounted)
    assert await discover_server(sid_a, force_reprobe=True)
    assert await discover_server(sid_b, force_reprobe=True)
    key = await _create_key(owner)
    router = await _start(router_app, router_port)
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=20) as client:
            auth = {"Authorization": f"Bearer {key}"}

            async def embed(name: str) -> tuple[int, dict]:
                r = await client.post("/v1/embeddings", headers=auth,
                                      json={"model": name, "input": "hi"})
                return r.status_code, r.json()

            pinned = await embed(public_id(host_absent, model))
            assert pinned[0] == 400, pinned
            err = pinned[1]["error"]
            assert err["type"] == "invalid_request_error"
            assert err["code"] == "capability_not_supported"
            assert "embedding" in err["message"], err["message"]

            status, body = await embed(public_id(host_mounted, model))
            assert (status, body.get("object")) == (200, "list"), body

            # A bare id sees both origins: the refusing one is not a candidate, so the request is
            # served rather than refused.
            bare = await embed(model)
            assert bare[0] == 200, bare
    finally:
        await _stop(router, engine_a, engine_b)

    await flush_logs()
    async with get_session_factory()() as session:
        rows = (await session.exec(select(RequestLog).where(
            RequestLog.model_requested == public_id(host_absent, model),
            RequestLog.error_class == "capability_not_supported"))).all()
    assert [(r.status, r.server_id) for r in rows] == [(400, None)], \
        "the refusal is the router's own answer, attributed to no server (#133)"
