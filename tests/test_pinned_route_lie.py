"""#340: a caller-named machine that answers a route it lacks with a 200 is marked and remembered.

The maintainer's answer on #323 (comment 8962) was prevention first, and #327/#330 built it: a host a
trusted verdict rules out for a surface is not a candidate for that request. Prevention has exactly one
hole, and this file is the guard on it — a request whose model string *names the machine*
(`speech-liar/model`) is a caller choosing that host, and #327 exempts such a request from the route axis
because the caller asked for this machine rather than for a machine that supports the surface. So the
router forwards, the engine lies with `HTTP 200` and a top-level `error` body — what LM Studio answers
`2080ti/qwen3.5-0.8b` with, recorded on #323 as ledger row 438120, booked as a served request — and the
client gets that body as §7 requires.

What option 3 changes is what the router *keeps*: the row carries `unsupported_error_body` beside the
engine's real 200 (so Analytics counts it as that server's `unsupported` figure, not its `errors`, and
not as served), and the gap is remembered like an engine's own `404` is (#233), so that route stops
being offered on that machine until something re-asks it.

Two bounds are asserted here as deliberately as the behaviour:

* **the response is untouched** — the engine's body rides out with only the model-field re-render
  routing always makes (§7). Option 2 versus option 3 was about the ledger and the memory, not the wire;
* **an unnamed caller is not marked** — a bare model id hitting the same lie is still booked as served.
  A transient error body in a 200 must not take a working route away from every caller; that fleet is
  #327's job, and the lied-200 on the count route keeps its own older rule (#231).

The mocks answer #327's control path with a plain 200, exactly as in `tests/test_endpoint_gap_walk.py`:
an uncorroborated answer keeps the host a candidate, which is the fleet state where the lie is reachable
at all.
"""
from __future__ import annotations

import asyncio
import os
import socket
import uuid

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlmodel import select

from llm_router.auth.tokens import generate_client_key, hash_token
from llm_router.db import get_session_factory
from llm_router.main import app as router_app
from llm_router.models import ClientKey, ConnectMode, KeyPriority, RequestLog, Server, ShareScope, User
from llm_router.proxy.discovery import discover_server
from llm_router.proxy.protocols import PROBE_CONTROL_PATH
from llm_router.proxy.route_gaps import GAP_NEVER_TRIED, route_gaps
from llm_router.routing.log_writer import flush_logs
from llm_router.routing.metrics import metrics_registry

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
SPEECH = "/v1/audio/speech"
CHAT = "/v1/chat/completions"

# LM Studio's wording, from #323's live measurement. The router matches the *shape*, never this text;
# it is here so a test failure says what the engine actually said.
LIE_TEXT = "Unexpected endpoint or method. (POST /v1/audio/speech)"

ADVERTISED: list[str] = []
# Per-engine counters, so "the remembered gap cost no round trip" is observable rather than inferred.
HITS: dict[str, int] = {}


def _advertise() -> dict:
    return {"object": "list",
            "data": [{"id": m, "object": "model", "owned_by": "mock"} for m in ADVERTISED]}


def _model(tag: str) -> str:
    """A model id every engine in the test advertises, unique to this test."""
    model = f"lie340-{tag}-{uuid.uuid4().hex[:6]}"
    ADVERTISED.append(model)
    return model


def _name(tag: str) -> str:
    return f"lie340-{tag}-{uuid.uuid4().hex[:6]}"


# --------------------------------------------------------------------------- engines
# An engine that advertises the model and answers the speech route with a success status and an error
# object: #323's measured lie. It answers the control path with a 200, so #327's battery cannot decide
# this pair and the host stays a candidate — the only fleet state in which the lie is reachable.
def _liar_app() -> FastAPI:
    app = FastAPI()

    @app.get("/v1/models")
    async def _models():
        return _advertise()

    @app.post(SPEECH)
    async def _speech(request: Request):
        body = await request.json()
        if "input" in body:  # the route battery's probe posts no `input` (#197), so only real asks count
            HITS["liar-speech"] = HITS.get("liar-speech", 0) + 1
        return JSONResponse({"error": LIE_TEXT, "model": "engine-copy"}, status_code=200)

    @app.post(CHAT)
    async def _chat(request: Request):
        body = await request.json()
        if body.get("stream"):
            HITS["liar-chat-stream"] = HITS.get("liar-chat-stream", 0) + 1
        # The same shape on the generation route: a lied 200 for a surface this engine does not serve.
        return JSONResponse({"error": "Unexpected endpoint or method. (POST /v1/chat/completions)",
                             "model": "engine-copy"}, status_code=200)

    @app.post(PROBE_CONTROL_PATH)
    async def _control():
        return {"ok": True}

    return app


# The capable one, for the second half: a remembered gap must cost the *other* server nothing, and the
# lie must not become the reason a fleet cannot serve the route.
def _tts_app() -> FastAPI:
    app = FastAPI()

    @app.get("/v1/models")
    async def _models():
        return _advertise()

    @app.post(SPEECH)
    async def _speech(request: Request):
        body = await request.json()
        if "input" in body:  # the battery's probe posts no `input` (#197), so only real asks count
            HITS["tts-speech"] = HITS.get("tts-speech", 0) + 1
        return {"audio": "ok"}

    @app.post(PROBE_CONTROL_PATH)
    async def _control():
        return {"ok": True}

    return app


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
    async with get_session_factory()() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return admin.id


async def _create_key(user_id: int) -> str:
    """A fresh key: a successful serve pins (key, model) to the serving server (§6.4), so reusing one
    key across a test would measure the pin rather than the routing decision."""
    raw = generate_client_key()
    async with get_session_factory()() as session:
        session.add(ClientKey(
            user_id=user_id, name=f"lie340-key-{uuid.uuid4().hex[:6]}", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium,
        ))
        await session.commit()
    return raw


async def _create_server(owner_id: int, engine_port: int, name: str) -> int:
    async with get_session_factory()() as session:
        server = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", share_scope=ShareScope.all,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    await discover_server(server_id)  # first health check doubles as discovery (§6.6)
    return server_id


async def _rows(model: str) -> list[RequestLog]:
    await flush_logs()
    async with get_session_factory()() as session:
        return sorted((await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model)
        )).all(), key=lambda r: r.id or 0)


async def _ask(router_port: int, key: str, model: str, path: str = SPEECH,
               stream: bool = False) -> httpx.Response:
    payload: dict = ({"model": model, "input": "say this", "voice": "alloy"} if path == SPEECH
                     else {"model": model, "messages": [{"role": "user", "content": "hi"}],
                           "max_tokens": 8, "stream": stream})
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                 headers={"Authorization": f"Bearer {key}"}, timeout=30.0) as c:
        return await c.post(path, json=payload)


# --------------------------------------------------------------------------- the marked row
async def test_a_named_machine_that_lies_about_a_route_is_marked_not_booked_as_served():
    """The blind spot #323 measured: the row used to read `200` with no error class, so Analytics booked
    the lie as a served request. It now carries #231's gap class beside the engine's real 200, and the
    gap is remembered (#233) — while the client's response stays the engine's own body."""
    liar_port, router_port = _free_port(), _free_port()
    engines = [await _start(_liar_app(), liar_port)]
    router = await _start(router_app, router_port)
    model, name = _model("mark"), _name("liar")
    route_gaps.clear()
    HITS.clear()  # counters are module-wide, so each test measures its own asks
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        sid = await _create_server(admin_id, liar_port, name)

        resp = await _ask(router_port, key, f"{name}/{model}")
        assert resp.status_code == 200, resp.text  # §7: the engine's status rides through
        # Byte-for-byte except the one edit routing always makes on this door (§5).
        assert resp.json() == {"error": LIE_TEXT, "model": model}, resp.text

        rows = await _rows(f"{name}/{model}")
        assert len(rows) == 1, rows
        row = rows[0]
        assert row.status == 200 and row.error_class == "unsupported_error_body"
        assert row.server_id == sid, "an engine attempt, attributed to the engine that lied (#133)"
        assert row.gap_reason == GAP_NEVER_TRIED, "#234 Part 2: this ask taught the router the route"
        assert row.completion_tokens is None and row.prompt_tokens is None, "a lie credits no tokens"

        # Remembered, exactly as an engine's own 404 would be.
        assert route_gaps.paths(sid) == [SPEECH]
        # And not a health signal (§7): the server answered, it answered about nothing. `count_error=False`
        # never touches the outcome list, so there is no success *or* failure verdict to feed
        # `max_consecutive_failures` — and no runtime object worth having yet (#66).
        runtime = metrics_registry.peek(sid)
        assert runtime is None or runtime.outcomes == [], "count_error=False records no verdict"
    finally:
        route_gaps.clear()
        await _shutdown(*engines, router)


async def test_a_remembered_lie_is_not_asked_again_by_anyone():
    """Option 3's other half: the gap is per server, not per caller. The next request for that route is
    served by the host that can do it, the liar is skipped before its slot is grabbed (#233) so it pays
    no queue time, no round trip and no row — and the caller who named the liar is told nobody
    implements the route instead of being sent into the same lie again."""
    liar_port, good_port, router_port = (_free_port() for _ in range(3))
    engines = [await _start(_liar_app(), liar_port), await _start(_tts_app(), good_port)]
    router = await _start(router_app, router_port)
    model, liar_name, good_name = _model("mem"), _name("liar"), _name("good")
    route_gaps.clear()
    HITS.clear()  # counters are module-wide, so each test measures its own asks
    try:
        admin_id = await _admin_id()
        first, second = await _create_key(admin_id), await _create_key(admin_id)
        liar_id = await _create_server(admin_id, liar_port, liar_name)  # lower id: ranked first
        good_id = await _create_server(admin_id, good_port, good_name)

        # The pinned ask that learns the lie.
        resp = await _ask(router_port, first, f"{liar_name}/{model}")
        assert resp.status_code == 200 and resp.json()["error"] == LIE_TEXT
        assert HITS.get("liar-speech") == 1

        # A different key, a bare model id: prevention has no proven verdict here, so the candidate list
        # still holds the liar — and #233's memory is what keeps it off the wire.
        resp = await _ask(router_port, second, model)
        assert resp.status_code == 200, resp.text
        assert resp.json()["audio"] == "ok"
        assert HITS.get("liar-speech") == 1, "the remembered gap cost no second round trip"
        assert HITS.get("tts-speech") == 1

        rows = await _rows(model)
        assert [(r.status, r.error_class, r.server_id) for r in rows] == [(200, None, good_id)], rows
        assert len(await _rows(f"{liar_name}/{model}")) == 1, "the one marked ask, unchanged"

        # The caller who named the liar now gets the router's own honest answer, with no engine asked.
        third = await _create_key(admin_id)
        resp = await _ask(router_port, third, f"{liar_name}/{model}")
        assert resp.status_code == 404, resp.text
        assert resp.json()["error"]["code"] == "endpoint_not_supported"
        assert HITS.get("liar-speech") == 1, "skipped before the slot, so nothing was dialled (#233)"
        assert len(await _rows(f"{liar_name}/{model}")) == 1, "a skipped candidate logs no row (#234)"
        assert route_gaps.paths(liar_id) == [SPEECH]
        assert not route_gaps.paths(good_id), "the capable host learned nothing"
    finally:
        route_gaps.clear()
        await _shutdown(*engines, router)


async def test_a_bare_model_id_hitting_the_same_lie_is_still_booked_as_served():
    """The bound option 3 chose not to cross: an unnamed caller is not marked, and nothing is remembered.
    That fleet is #327's job — a transient error body in a 200 must not take a working route away from
    every caller, and #323's answer was prevention first. #231's count-route rule keeps its own scope."""
    liar_port, router_port = _free_port(), _free_port()
    engines = [await _start(_liar_app(), liar_port)]
    router = await _start(router_app, router_port)
    model, name = _model("bare"), _name("liar")
    route_gaps.clear()
    HITS.clear()  # counters are module-wide, so each test measures its own asks
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        sid = await _create_server(admin_id, liar_port, name)

        resp = await _ask(router_port, key, model)  # no `<server>/` prefix: the caller named no machine
        assert resp.status_code == 200, resp.text
        assert resp.json()["error"] == LIE_TEXT, "§7 pass-through is unchanged for this caller"

        rows = await _rows(model)
        assert [(r.status, r.error_class, r.server_id) for r in rows] == [(200, None, sid)], rows
        assert not route_gaps.paths(sid), "an unnamed slip-through writes no memory (#340's bound)"
    finally:
        route_gaps.clear()
        await _shutdown(*engines, router)


async def test_a_streamed_answer_is_never_read_for_this_shape():
    """§7's streaming promise and #266's memory rule both survive: a stream-shaped request whose engine
    answers with a non-SSE body is relayed as it arrives, so there is no buffered body to inspect and
    the row stays a served one. Marking reads a body the router already has, nothing more."""
    liar_port, router_port = _free_port(), _free_port()
    engines = [await _start(_liar_app(), liar_port)]
    router = await _start(router_app, router_port)
    model, name = _model("stream"), _name("liar")
    route_gaps.clear()
    HITS.clear()  # counters are module-wide, so each test measures its own asks
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        sid = await _create_server(admin_id, liar_port, name)

        resp = await _ask(router_port, key, f"{name}/{model}", path=CHAT, stream=True)
        assert resp.status_code == 200, resp.text
        assert "Unexpected endpoint or method" in resp.text  # the engine's own bytes, unbuffered

        rows = await _rows(f"{name}/{model}")
        assert [(r.status, r.error_class, r.server_id) for r in rows] == [(200, None, sid)], rows
        assert not route_gaps.paths(sid), "the mark only runs where the body is already in hand"
    finally:
        route_gaps.clear()
        await _shutdown(*engines, router)
