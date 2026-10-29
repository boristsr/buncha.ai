"""Protocol dimension (#192): discovery records which wire-protocols the origin answers.

Routing is same-protocol pass-through: a client's request may only reach servers whose engine
speaks that client's dialect. ``Server.protocols_json`` stores the *probed* set, and an empty
value means nobody has probed it yet. That state is reported as unknown, while routing keeps the
OpenAI floor — the pre-#192 behavior, so existing fleets need no data migration. **#239 removed
the manual pin**: discovery's fingerprint cycle is the column's only writer, so a forced refresh
has nothing to overwrite and saving the settings form cannot wipe a probed answer. These tests
pin the four parts:

* the probe battery (``proxy/protocols.py``) — the claim rule (one conclusive Anthropic error
  envelope, or the OPTIONS-405 + validation-error corroborating pair), with every probe
  answered at the app's routing/validation layer, never a model run;
* the cadence — the battery runs only on the engine-fingerprint cycle, an ordinary health cycle
  leaves the stored answer alone, and a forced re-probe is the only thing that re-derives it;
* the two readings of the stored value — ``stored_protocols`` (what a probe recorded; empty means
  unknown) for read surfaces, ``parse_protocols`` (the OpenAI routing fallback) for the wire;
* the admin surface — ``protocols`` is *reported* on ``ServerOut`` and refused everywhere it used
  to be writable (create, PATCH, the web form, the config document), with a stale key in an older
  config export ignored with a warning rather than failing the import.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import uuid

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel
from sqlmodel import SQLModel, select

from llm_router.db import get_engine, get_session_factory
from llm_router.models import ConnectMode, Server, ShareScope, User
from llm_router.proxy.discovery import discover_server
from llm_router.proxy.protocols import (
    ANTHROPIC,
    OPENAI,
    detect_protocols,
    parse_protocols,
    stored_protocols,
)

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]


# --------------------------------------------------------------------------- mock engines
# Every mock answers the battery probes the way real frameworks do — a routed path replies 405
# to OPTIONS, an incomplete POST fails validation before any model resolves — and none of them
# ever generate: the chat-completions routes are counter-traps asserting discovery never posts
# there.
class _MessagesBody(BaseModel):
    model: str
    max_tokens: int
    messages: list[dict]


def _models(app: FastAPI) -> None:
    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "demo-model", "object": "model", "owned_by": "someone"}]}

    @app.post("/v1/chat/completions")
    async def completions():  # counter-trap: protocol probes must never reach an inference route
        return {"id": "x", "object": "chat.completion", "choices": []}


def _messages_fastapi_app() -> FastAPI:
    """LM-Studio-style: same-origin POST-only /v1/messages. FastAPI answers OPTIONS on a
    POST-only route with 405 (the path IS routed) and POST {} with 422 detail — the
    corroborating pair."""
    app = FastAPI()
    _models(app)

    @app.post("/v1/messages")
    async def messages(body: _MessagesBody):
        return {"id": "msg_1", "type": "message", "role": "assistant", "content": [],
                "usage": {"input_tokens": 1, "output_tokens": 1}}

    return app


def _plain_openai_app() -> FastAPI:
    """No Messages route at all: OPTIONS 404 and POST 404 like any unknown path."""
    app = FastAPI()
    _models(app)
    return app


def _envelope_app() -> FastAPI:
    """Express-style deployment: a CORS handler answers OPTIONS with 200 (the 405 signal is
    never observed), and the Messages route answers invalid bodies with Anthropic's own error
    envelope — conclusive on its own."""
    app = FastAPI()
    _models(app)

    @app.options("/v1/messages")
    async def messages_options():
        return JSONResponse(status_code=200, content={})

    @app.post("/v1/messages")
    async def messages(request: Request):
        body = await request.json()
        if not body.get("model") or not body.get("messages"):
            return JSONResponse(
                status_code=400,
                content={"type": "error",
                         "error": {"type": "invalid_request_error", "message": "missing required fields"}},
            )
        return {"type": "message", "role": "assistant", "content": []}

    return app


def _get_only_messages_app() -> FastAPI:
    """A GET-only /v1/messages (an info page at that path, not the Messages API): Starlette's
    partial match answers 405 to BOTH OPTIONS and POST — the two signals never corroborate
    each other (405 twice is not validation), so nothing is claimed."""
    app = FastAPI()
    _models(app)

    @app.get("/v1/messages")
    async def messages_info():
        return {"routes": ["POST to this path with a Messages body"]}

    return app


def _nonjson_400_app() -> FastAPI:
    """A gateway that answers OPTIONS with 200 and POST with a non-JSON 400: a single
    validation signal is deliberately NOT claimable — a catch-all proxy false-positives on
    it. Such engines reach Anthropic routing via the admin pin instead."""
    app = FastAPI()
    _models(app)

    @app.options("/v1/messages")
    async def messages_options():
        return JSONResponse(status_code=200, content={})

    @app.post("/v1/messages")
    async def messages():
        return PlainTextResponse("Bad Request", status_code=400)

    return app


# --------------------------------------------------------------------------- battery unit tests
async def _battery(app: FastAPI) -> tuple[frozenset[str], list[str]]:
    """Run the probe battery directly against a mock app (ASGI transport — the 404/405 answers
    are the framework's own routing layer, no sockets or DB needed for the claim rule)."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://engine.test") as client:
        return await detect_protocols(client)


def test_pair_of_routing_signals_claims_anthropic():
    protocols, signals = asyncio.run(_battery(_messages_fastapi_app()))
    assert protocols == {OPENAI, ANTHROPIC}
    assert signals == ["messages_options_405", "messages_validation_error"]


def test_absent_messages_route_stays_openai_only():
    protocols, signals = asyncio.run(_battery(_plain_openai_app()))
    assert protocols == {OPENAI}
    assert signals == []


def test_anthropic_error_envelope_claims_alone():
    """OPTIONS answered 200 (no 405 signal) — the engine's own error dialect is conclusive."""
    protocols, signals = asyncio.run(_battery(_envelope_app()))
    assert protocols == {OPENAI, ANTHROPIC}
    assert "anthropic_error_envelope" in signals
    assert "messages_options_405" not in signals


def test_options_405_alone_does_not_claim():
    """A GET-only path at /v1/messages: 405 on OPTIONS AND 405 on POST — routed, but not for
    Messages requests."""
    protocols, signals = asyncio.run(_battery(_get_only_messages_app()))
    assert protocols == {OPENAI}
    assert signals == ["messages_options_405"]


def test_single_validation_signal_does_not_claim():
    """400 without the 405 corroboration is what a catch-all gateway answers for any unknown
    POST; only the envelope (absent here) would override that."""
    protocols, signals = asyncio.run(_battery(_nonjson_400_app()))
    assert protocols == {OPENAI}
    assert signals == ["messages_validation_error"]


def test_parse_protocols_semantics():
    """The **routing** reading of the stored column: missing / empty / corrupt JSON is the OpenAI
    floor (pre-#192 behavior, no data migration), so a server whose battery has not run keeps
    serving the dialect discovery proved it has. A stored list is taken literally — anthropic-only
    expressible, names normalized, unknown stored names kept (inert for routing; nothing writes
    unknown names any more, since the probe vocabulary is the only source)."""
    assert parse_protocols(None) == {OPENAI}
    assert parse_protocols("") == {OPENAI}
    assert parse_protocols("[]") == {OPENAI}
    assert parse_protocols("not json") == {OPENAI}
    assert parse_protocols('{"openai": true}') == {OPENAI}
    assert parse_protocols('["anthropic"]') == {ANTHROPIC}
    assert parse_protocols('["OpenAI ", "anthropic", "openai"]') == {OPENAI, ANTHROPIC}
    assert parse_protocols('["gemini"]') == {"gemini"}


def test_stored_protocols_reports_unknown_without_the_routing_fallback():
    """#239's honest half: what a *read* surface reports must not borrow routing's fallback. An
    empty column means nobody has asked, so it reports the empty set — presenting `{openai}` there
    would read as "we know it cannot speak Anthropic". A probed value is reported literally, so
    `["openai"]` (a probe that found no second dialect) stays distinguishable from unknown."""
    assert stored_protocols(None) == frozenset()
    assert stored_protocols("") == frozenset()
    assert stored_protocols("[]") == frozenset()
    assert stored_protocols("not json") == frozenset()
    assert stored_protocols('{"openai": true}') == frozenset()
    assert stored_protocols('["openai"]') == {OPENAI}
    assert stored_protocols('["anthropic"]') == {ANTHROPIC}
    assert stored_protocols('["OpenAI ", "anthropic", "openai"]') == {OPENAI, ANTHROPIC}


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


async def _shutdown(*pairs) -> None:
    for server, task in pairs:
        if server is not None:
            server.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5)
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass


async def _owner_id() -> int:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        if admin is not None and admin.id is not None:
            return admin.id
        user = User(username=f"proto-owner-{uuid.uuid4().hex[:8]}", password_hash="x", is_admin=True)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user.id


async def _serve(app: FastAPI):
    """Start a counting mock engine and seed a direct server pointing at it. Count keys are
    method + path so an OPTIONS and a POST probe to /v1/messages are told apart."""
    calls: dict[str, int] = {}

    async def _counting(request: Request, call_next):
        key = f"{request.method} {request.url.path}"
        calls[key] = calls.get(key, 0) + 1
        return await call_next(request)

    app.middleware("http")(_counting)
    port = _free_port()
    server, task = await _start(app, port)
    owner_id = await _owner_id()
    factory = get_session_factory()
    async with factory() as session:
        srv = Server(
            owner_id=owner_id, name=f"proto-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{port}", share_scope=ShareScope.owner,
        )
        session.add(srv)
        await session.commit()
        await session.refresh(srv)
    return server, task, srv.id, calls


async def _stored(server_id: int) -> tuple[str | None, str]:
    factory = get_session_factory()
    async with factory() as session:
        s = await session.get(Server, server_id)
        return s.engine_type, s.protocols_json


def test_discovery_records_the_anthropic_claim_with_inference_free_probes():
    """End-to-end: the battery ran once per probe path (no repeats), the claim was stored, and
    no request ever reached an inference route."""

    async def _run():
        server, task, sid, calls = await _serve(_messages_fastapi_app())
        try:
            assert await discover_server(sid)
            engine_type, stored = await _stored(sid)
            assert engine_type == "openai"  # the fingerprint floor — no distinctive native probe
            assert json.loads(stored) == [ANTHROPIC, OPENAI]  # sorted, so the JSON is stable
            assert calls.get("OPTIONS /v1/messages", 0) == 1
            assert calls.get("POST /v1/messages", 0) == 1
            assert calls.get("POST /v1/chat/completions", 0) == 0  # the probes cost zero inference
        finally:
            await _shutdown((server, task))

    asyncio.run(_run())


def test_discovery_without_a_messages_route_stores_the_floor():
    async def _run():
        server, task, sid, calls = await _serve(_plain_openai_app())
        try:
            assert await discover_server(sid)
            _, stored = await _stored(sid)
            assert json.loads(stored) == [OPENAI]
            assert calls.get("OPTIONS /v1/messages", 0) == 1  # probed, and only once
            assert calls.get("POST /v1/messages", 0) == 1
            assert calls.get("POST /v1/chat/completions", 0) == 0
        finally:
            await _shutdown((server, task))

    asyncio.run(_run())


def test_protocols_are_rewritten_only_on_the_fingerprint_cadence():
    """The cadence contract #239 leaves behind: an ordinary health cycle never runs the battery,
    so the answer a probe recorded survives it; a forced re-probe — what an engine URL change or
    Refresh models triggers — is the only thing that re-derives it from the engine's own answers.
    The stored value is written directly here because that is what a probe cycle writes: there is
    no admin pin left to write it with, which is exactly why nothing can be overwritten silently.
    """

    async def _run():
        server, task, sid, calls = await _serve(_plain_openai_app())
        try:
            assert await discover_server(sid)  # first probe: fingerprint cadence
            _, stored = await _stored(sid)
            assert json.loads(stored) == [OPENAI]

            # Stand in for an earlier cycle that found a second dialect on this origin.
            factory = get_session_factory()
            async with factory() as session:
                s = await session.get(Server, sid)
                s.protocols_json = json.dumps([ANTHROPIC])
                session.add(s)
                await session.commit()

            before = calls.get("OPTIONS /v1/messages", 0)
            assert await discover_server(sid)  # ordinary cycle: engine known → no battery
            assert calls.get("OPTIONS /v1/messages", 0) == before  # the probes did not re-run
            _, stored = await _stored(sid)
            assert json.loads(stored) == [ANTHROPIC]  # the recorded answer survived the cadence

            assert await discover_server(sid, force_reprobe=True)  # ask the engine again
            assert calls.get("OPTIONS /v1/messages", 0) == before + 1  # the battery ran again
            _, stored = await _stored(sid)
            assert json.loads(stored) == [OPENAI]  # the engine's answer replaces it
        finally:
            await _shutdown((server, task))

    asyncio.run(_run())


# --------------------------------------------------------------------------- REST surface
def _login(client, username: str, password: str) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": username, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303


def test_rest_api_reports_protocols_and_refuses_to_set_them():
    """`ServerOut.protocols` is what a probe has reported, so a never-probed server reports `[]`
    — not `["openai"]`, which would present routing's fallback as a finding (#239). `protocols` is
    refused on create and on PATCH with 422 rather than accepted and dropped: Pydantic discards
    unknown keys, so a 200 there would report success for a write that never happened. The refusal
    message says what replaced it. Other fields still edit normally, and the stored answer is
    untouched by any of it."""
    from fastapi.testclient import TestClient

    from llm_router.main import app
    from llm_router.security import hash_password

    owner_name = f"protoapi-owner-{uuid.uuid4().hex[:8]}"
    owner_pass = "ownerpass123"

    async def _seed() -> int:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            owner = User(username=owner_name, password_hash=hash_password(owner_pass), is_admin=True)
            session.add(owner)
            await session.commit()
            await session.refresh(owner)
            srv = Server(
                owner_id=owner.id, name=f"protoapi-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
                engine_url="http://127.0.0.1:59999", share_scope=ShareScope.owner,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            return srv.id

    sid = asyncio.run(_seed())

    with TestClient(app) as c:
        _login(c, owner_name, owner_pass)

        body = c.get(f"/admin/api/v1/servers/{sid}").json()
        assert body["protocols"] == []  # unknown: nobody has protocol-probed this engine

        r = c.patch(f"/admin/api/v1/servers/{sid}", json={"protocols": [ANTHROPIC, OPENAI]})
        assert r.status_code == 422
        assert "protocols" in json.dumps(r.json())

        # The refused field is not written either: the row still reports unknown.
        assert c.get(f"/admin/api/v1/servers/{sid}").json()["protocols"] == []

        # A request naming no removed field still edits, and still leaves the probe's column alone.
        r = c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 3})
        assert r.status_code == 200
        assert r.json()["max_concurrent"] == 3
        assert r.json()["protocols"] == []

        # Create-time pinning is refused the same way, so a new server starts out unknown.
        r = c.post(
            "/admin/api/v1/servers",
            json={"name": f"protoapi-pin-{uuid.uuid4().hex[:8]}", "connect_mode": "direct",
                  "engine_url": "http://127.0.0.1:59999", "protocols": [ANTHROPIC]},
        )
        assert r.status_code == 422
        r = c.post(
            "/admin/api/v1/servers",
            json={"name": f"protoapi-plain-{uuid.uuid4().hex[:8]}", "connect_mode": "direct",
                  "engine_url": "http://127.0.0.1:59999"},
        )
        assert r.status_code == 201
        assert r.json()["protocols"] == []


def test_config_export_drops_protocols_and_a_stale_import_key_is_ignored(capfd):
    """`protocols` leaves the config document (#239): export stops carrying it, and an import cannot
    restate what a server speaks. A document written before the change must still import — the stale
    key is dropped and logged (`config_server_protocols_ignored`) rather than erroring or silently
    seeding a dialect the engine was never asked about."""
    from fastapi.testclient import TestClient

    from llm_router.main import app

    async def _seed() -> tuple[int, str]:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            name = f"protoconf-{uuid.uuid4().hex[:8]}"
            srv = Server(
                owner_id=admin.id, name=name, connect_mode=ConnectMode.tunnel,
                engine_url="http://127.0.0.1:8000", share_scope=ShareScope.owner,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            return srv.id, name

    sid, name = asyncio.run(_seed())

    with TestClient(app) as c:
        _login(c, ADMIN_USER, os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"])
        doc = c.get("/admin/api/v1/config?format=json").json()
        entry = next(s for s in doc["servers"] if s["name"] == name)
        assert "protocols" not in entry  # a probe finding is not configuration

        # An older export still carries the key: re-importing it succeeds and writes nothing.
        entry["protocols"] = ["anthropic"]
        r = c.post("/admin/api/v1/config?format=json", json=doc)
        assert r.status_code == 200
        assert r.json()["servers_updated"] >= 1

    async def _verify() -> str:
        factory = get_session_factory()
        async with factory() as session:
            s = await session.get(Server, sid)
            return s.protocols_json

    assert json.loads(asyncio.run(_verify())) == []  # never probed, and the import did not change it
    assert "config_server_protocols_ignored" in capfd.readouterr().out


# --------------------------------------------------------------------------- web settings form
def _card(page: str, name: str) -> str:
    """The card block for one server (cards are delimited by their container div, and a card is
    identified by the `<strong>` slug in its head). Scoping an assertion to a card keeps it
    independent of whatever other servers this session left behind on the page."""
    cards = page.split('<div class="card server-card server-row">')[1:]
    return next(card for card in cards if f"<strong>{name}</strong>" in card)


def test_web_settings_form_reports_protocols_and_never_writes_them():
    """The card says what a probe reported, or *not probed yet* when nobody has asked (#239). The
    checkboxes are gone: saving the settings form used to store whatever was ticked, and nothing
    ticked wiped a probed answer back to unknown. A crafted POST naming `protocols` binds to no
    form parameter, so it cannot reach the column either — the probe's answer survives a save."""
    from fastapi.testclient import TestClient

    from llm_router.main import app
    from llm_router.security import hash_password

    owner_name = f"protoweb-owner-{uuid.uuid4().hex[:8]}"
    owner_pass = "ownerpass123"
    engine_url = "http://127.0.0.1:59999"

    async def _seed() -> tuple[int, str, int, str]:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            owner = User(username=owner_name, password_hash=hash_password(owner_pass), is_admin=True)
            session.add(owner)
            await session.commit()
            await session.refresh(owner)
            live = Server(
                owner_id=owner.id, name=f"protoweb-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
                engine_url=engine_url, share_scope=ShareScope.owner,
                protocols_json=json.dumps([ANTHROPIC]),
            )
            unseen = Server(
                owner_id=owner.id, name=f"protoweb-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
                engine_url=engine_url, share_scope=ShareScope.owner,
            )
            session.add(live)
            session.add(unseen)
            await session.commit()
            await session.refresh(live)
            await session.refresh(unseen)
            return live.id, live.name, unseen.id, unseen.name

    probed_id, probed_name, unprobed_id, unprobed_name = asyncio.run(_seed())

    def _stored(server_id: int) -> str:
        async def _run() -> str:
            factory = get_session_factory()
            async with factory() as session:
                return (await session.get(Server, server_id)).protocols_json

        return asyncio.run(_run())

    def _form(csrf: str, server_name: str, **extra):
        data = {"name": server_name, "engine_url": engine_url, "max_concurrent": "4",
                "node_type": "auto", "share_scope": "owner", "csrf_token": csrf}
        data.update(extra)
        return data

    with TestClient(app) as c:
        _login(c, owner_name, owner_pass)
        csrf = c.cookies.get("lr_csrf")

        page = c.get("/servers").text
        assert _card(page, probed_name).count('name="protocols"') == 0  # no protocol input at all
        assert "Anthropic Messages" in _card(page, probed_name)
        assert ">anthropic</span>" in _card(page, probed_name)  # the card tag from a probe
        assert "not probed yet" in _card(page, unprobed_name)

        # A crafted POST naming protocols, plus a plain save: neither touches the column.
        r = c.post(f"/servers/{probed_id}", data=_form(csrf, probed_name, protocols=["bogus"]),
                   follow_redirects=False)
        assert r.status_code == 303
        assert json.loads(_stored(probed_id)) == [ANTHROPIC]

        r = c.post(f"/servers/{probed_id}", data=_form(csrf, probed_name), follow_redirects=False)
        assert r.status_code == 303
        assert json.loads(_stored(probed_id)) == [ANTHROPIC]

        # The unprobed server stays unknown through a save, and its card still says so.
        r = c.post(f"/servers/{unprobed_id}", data=_form(csrf, unprobed_name), follow_redirects=False)
        assert r.status_code == 303
        assert json.loads(_stored(unprobed_id)) == []
        assert "not probed yet" in _card(c.get("/servers").text, unprobed_name)
