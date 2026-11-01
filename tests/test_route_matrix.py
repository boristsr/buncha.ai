"""The route matrix (#197): which of the router's routed surfaces an engine actually mounts.

#192 answered one question per server — "does this origin speak the Anthropic wire" — and #197 gives
the same registry shape to the router's *other* routed surfaces: `/v1/completions`, `/v1/responses`,
`/v1/embeddings`, `/v1/images/generations`, the three `/v1/audio` routes, `/v1/moderations` and
`/v1/messages/count_tokens`. Each answers one of three verdicts — `supported`, `unsupported`,
`unmeasured` — and the third is the load-bearing one: an engine nobody has asked, or a probe that could
not decide, must read as *unknown* rather than as a refusal (#239's rule for protocols, #66's rule for
absent facts). A wrong `unsupported` takes a working host out of routing.

Five things these tests pin:

* **the claim rules** — a validation reply naming the route's own required field is conclusive; an
  OPTIONS 405 plus a generic validation reply corroborates; a 404 is a refusal only when the origin's
  own control path 404s too and neither body blames a model. Everything else is `unmeasured`: a catch-all
  200, an auth refusal (comment 4925's keyed engine), a 404 the control path disagrees with, a transport
  failure.
* **the credential shape** — each door is probed with the header that door expects, because a keyed
  origin answers 401 to the wrong one and a 401 is deliberately not a verdict.
* **the cadence** — the battery rides the fingerprint gate, so an ordinary health cycle leaves the stored
  matrix alone and only a re-probe replaces it. No TTL, no clock.
* **the storage** — one size-bounded JSON document, key-stable, `{}` meaning never probed, with the
  evidence names, the probe stamp and the key caveat readable beside the verdicts. Discovery is the only
  writer: a blob over the bound is logged and dropped, never written, and never fails the cycle.
* **the read surfaces** — `route_matrix` and its three qualifiers on every server response, refused as an
  input on create and PATCH (#239's no-pin rule), ignored with a warning on a config document, and
  absent from an export.

Routing does not read the matrix yet — #233's in-process memory still decides dispatch — so nothing here
asserts a dispatch behaviour.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select
from structlog.testing import capture_logs

import test_nested_router as nr  # #139's router-shaped upstream mock is the contract here
from llm_router.db import get_engine, get_session_factory
from llm_router.engine_keys import encrypt_engine_key
from llm_router.main import app as router_app
from llm_router.models import ConnectMode, EngineType, Server, ShareScope, User
from llm_router.proxy.protocols import ANTHROPIC, OPENAI, PROBE_CONTROL_PATH
from llm_router.proxy.route_matrix import (
    MATRIX_VERDICTS,
    ROUTE_BY_PATH,
    ROUTE_LABELS,
    ROUTE_NAMES,
    ROUTES,
    SUPPORTED,
    UNMEASURED,
    UNSUPPORTED,
    detect_routes,
    matrix_authenticated,
    matrix_badges,
    matrix_evidence,
    matrix_explanation,
    matrix_json,
    matrix_pending_note,
    matrix_probed_at,
    matrix_summary,
    matrix_view,
    stored_matrix,
)
from llm_router.proxy.transport import build_client
from llm_router.security import hash_password

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
REPO = Path(__file__).resolve().parents[1]
PROBED = datetime(2026, 11, 2, 0, 0, 0)
STAMP = PROBED.isoformat()

CONTROL_BODY = "no such route"


# --------------------------------------------------------------------------- mock origins
# A mock answers the battery the way real frameworks do: a routed path 405s OPTIONS and answers an
# empty POST with its own validation sentence, an unrouted one 404s, and `/v1/chat/completions` is a
# counter-trap asserting the battery never posts to an inference route.
def _engine_app(
    posts: dict[str, tuple[int, str]],
    *,
    default_post: tuple[int, str] = (404, CONTROL_BODY),
    default_options: int = 404,
    require_key: bool = False,
) -> FastAPI:
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "demo-model", "object": "model", "owned_by": "one"}]}

    @app.api_route("/{path:path}", methods=["GET", "POST", "OPTIONS"])
    async def catch_all(request: Request, path: str):
        full = f"/{path}"
        if require_key and not (
            request.headers.get("authorization") or request.headers.get("x-api-key")
        ):
            return JSONResponse(status_code=401, content={"error": {"message": "API key required"}})
        if request.method == "OPTIONS":
            return JSONResponse(status_code=default_options, content={})
        status, text = posts.get(full, default_post)
        return PlainTextResponse(text, status_code=status)

    return app


def _validating_origin() -> FastAPI:
    """Every routed surface answers an empty POST by naming its own required field: the conclusive
    signal, the shape a real vLLM/LM Studio deployment produces before any model resolves."""
    posts = {
        r.path: (400, f"missing required field: {r.required_field}")
        for r in ROUTES
        if r.path != "/v1/audio/transcriptions"
    }
    # One route reached by multipart, so the schema complains about the content type instead: still
    # names `file`, which is what makes the claim conclusive.
    posts["/v1/audio/transcriptions"] = (415, "expected multipart/form-data with a file part")
    # The Messages door counts tokens, and its schema demands `messages`.
    return _engine_app(posts, default_post=(404, CONTROL_BODY), default_options=405)


def _catch_all_origin() -> FastAPI:
    """LM Studio's shape: HTTP 200 with an error body for a path it does not mount."""
    return _engine_app({}, default_post=(200, '{"error":"Unexpected endpoint or method."}'))


def _absent_everywhere_origin() -> FastAPI:
    """404 for the route *and* for the control path: the origin agrees nothing listens here."""
    return _engine_app({}, default_post=(404, CONTROL_BODY), default_options=404)


def _404_but_mounted_origin() -> FastAPI:
    """404 on every surface, but the control path answers 200 — a gateway that 404s routes it serves.

    The control is asked with a POST, so its answer is a `posts` rule, not an OPTIONS one: that is the
    whole disagreement the rule is built to catch.
    """
    return _engine_app({PROBE_CONTROL_PATH: (200, "gateway index")},
                       default_post=(404, CONTROL_BODY), default_options=404)


def _model_blaming_origin() -> FastAPI:
    """Ollama's /v1 shim: a 404 that blames a model came from a route that validated first."""
    return _engine_app({}, default_post=(404, "model not found"))


def _gateway_origin() -> FastAPI:
    """A generic gateway: OPTIONS says nothing (200 method listing), POST answers a default 422 that
    names no route's field. Either signal alone is a maybe, so nothing is claimed."""
    return _engine_app({}, default_post=(422, "request failed validation"), default_options=200)


def _keyed_origin() -> FastAPI:
    """Comment 4925's oMLX shape: every path refuses an unkeyed request, mounted routes included."""
    return _engine_app(
        {r.path: (400, f"missing required field: {r.required_field}") for r in ROUTES},
        default_options=405, require_key=True,
    )


# --------------------------------------------------------------------------- battery helpers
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
    raise RuntimeError(f"origin on port {port} failed to start")


async def _shutdown(*pairs) -> None:
    for server, task in pairs:
        if server is not None:
            server.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5)
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass


async def _battery(
    app: FastAPI,
    *,
    authenticated_clients: bool = False,
    doors: tuple[str, ...] = (OPENAI, ANTHROPIC),
):
    """Run the battery against a mock origin, unkeyed by default. Returns (verdicts, signals).

    `authenticated_clients` stands in for a server with a stored engine key: the clients are built the
    way discovery builds them, through the transport, so each door carries its own credential shape.
    """
    port = _free_port()
    server, task = await _start(app, port)
    try:
        if authenticated_clients:
            row = Server(
                owner_id=1, name="keyed-row", connect_mode=ConnectMode.direct,
                engine_url=f"http://127.0.0.1:{port}",
                engine_api_key_enc=encrypt_engine_key("sk-engine-secret"),
            )
            clients = {door: build_client(row, door) for door in doors}
        else:
            clients = {door: httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") for door in doors}
        try:
            return await detect_routes(clients, authenticated=authenticated_clients)
        finally:
            for client in clients.values():
                await client.aclose()
    finally:
        await _shutdown((server, task))


def test_the_registry_is_the_routers_own_route_table():
    """The vocabulary is the router's route table, and the two exclusions are recorded as exclusions.

    Comment 8074 settled option (a): a badge means *the router can serve this here*. So every entry's
    path is one the proxy actually routes, and an engine-side capability with no route of its own is not
    in the registry at all — System One (#196, no route yet) and realtime (a WebSocket needing its own
    probe shape) are absent by decision, and read as `unmeasured` rather than as a refusal. `chat` is
    absent because discovery only runs on a cycle whose `/v1/models` answered: the floor is proven by
    construction.
    """
    assert len(set(ROUTE_NAMES)) == len(ROUTE_NAMES), "a duplicated name would collide in the stored blob"
    assert set(ROUTE_LABELS) == set(ROUTE_NAMES), "a badge nobody can explain"
    assert [r.path for r in ROUTES] == list(ROUTE_BY_PATH), "the path view must agree with the registry"
    for route in ROUTES:
        assert route.path.startswith("/v1/"), f"{route.name} is not a routed surface"
        assert route.door in (OPENAI, ANTHROPIC)
        assert route.required_field, f"{route.name} needs a field to make a claim conclusive"
        assert route.path in ROUTE_LABELS[route.name], "the tooltip has to name the path it measured"

    assert "chat" not in ROUTE_NAMES and "systemone" not in ROUTE_NAMES
    assert not any("realtime" in n or "websocket" in n for n in ROUTE_NAMES)


def test_a_conclusive_validation_reply_claims_every_surface():
    async def _run():
        verdicts, signals = await _battery(_validating_origin())
        assert verdicts == dict.fromkeys(ROUTE_NAMES, SUPPORTED), verdicts
        for route in ROUTES:
            assert f"validation_names_{route.required_field}" in signals[route.name], signals[route.name]

    asyncio.run(_run())


def test_a_catch_all_reply_claims_nothing():
    """LM Studio answers 200 with an error body on paths it does not mount; a 200 proves nothing."""
    async def _run():
        verdicts, signals = await _battery(_catch_all_origin())
        assert verdicts == dict.fromkeys(ROUTE_NAMES, UNMEASURED), verdicts
        assert all("catch_all_200" in s for s in signals.values())

    asyncio.run(_run())


def test_a_route_is_refused_only_when_the_origin_agrees_it_is_absent():
    """Two 404s make a refusal; a 404 the control path disagrees with is a gateway quirk, not a gap."""
    async def _run():
        agreed, agreed_signals = await _battery(_absent_everywhere_origin())
        assert agreed == dict.fromkeys(ROUTE_NAMES, UNSUPPORTED), agreed
        assert all("route_absent_agreed_by_control" in s for s in agreed_signals.values())

        disagreed, disagreed_signals = await _battery(_404_but_mounted_origin())
        assert disagreed == dict.fromkeys(ROUTE_NAMES, UNMEASURED), disagreed
        assert all("404_not_agreed_by_control" in s for s in disagreed_signals.values())

    asyncio.run(_run())


def test_a_404_that_blames_a_model_is_never_a_gap():
    """#64's embeddings rule carried over: Ollama's shim 404s "model not found" on a route it serves."""
    async def _run():
        verdicts, signals = await _battery(_model_blaming_origin())
        assert verdicts == dict.fromkeys(ROUTE_NAMES, UNMEASURED), verdicts
        assert all("reply_blames_model" in s for s in signals.values())

    asyncio.run(_run())


def test_the_corroborating_pair_and_the_three_maybes_that_do_not_claim():
    async def _run():
        # OPTIONS 405 (the path is routed for POST) *and* a validation reply: corroborated.
        pair = _engine_app({}, default_post=(400, "body is not acceptable"), default_options=405)
        verdicts, signals = await _battery(pair)
        assert verdicts == dict.fromkeys(ROUTE_NAMES, SUPPORTED)
        assert all("corroborated_options_and_validation" in s for s in signals.values())

        # A validation reply with a lying OPTIONS (200 on everything): one maybe, no claim.
        gateway_verdicts, gateway_signals = await _battery(_gateway_origin())
        assert gateway_verdicts == dict.fromkeys(ROUTE_NAMES, UNMEASURED)
        assert all("validation_unconfirmed" in s for s in gateway_signals.values())

        # OPTIONS 405 alone — a GET-only info page at that path 405s both methods, and 405 twice
        # is not validation.
        get_only = _engine_app({}, default_post=(405, "method not allowed"), default_options=405)
        only_verdicts, only_signals = await _battery(get_only)
        assert only_verdicts == dict.fromkeys(ROUTE_NAMES, UNMEASURED)
        assert all("undecidable_405" in s for s in only_signals.values())

        # Anything the rules do not recognise (a 500 from a half-up engine) is admitted as undecided.
        broken = _engine_app({}, default_post=(500, "internal error"), default_options=405)
        broken_verdicts, broken_signals = await _battery(broken)
        assert broken_verdicts == dict.fromkeys(ROUTE_NAMES, UNMEASURED)
        assert all("undecidable_500" in s for s in broken_signals.values())

    asyncio.run(_run())


def test_an_auth_refusal_is_not_a_verdict():
    """Comment 4925's live lesson: oMLX answers `401 API key required` to a route it really mounts."""
    async def _run():
        verdicts, signals = await _battery(_keyed_origin())
        assert verdicts == dict.fromkeys(ROUTE_NAMES, UNMEASURED), verdicts
        assert all("auth_refused" in s for s in signals.values()), signals

    asyncio.run(_run())


def test_each_door_is_asked_with_its_own_credential_shape():
    """The same keyed origin is claimed by a keyed battery and under-reported by an unkeyed one.

    A single client with a single header set cannot do this: the OpenAI door expects `Authorization`
    and the Messages door expects `x-api-key`, and discovery builds both through the transport. The
    stored `authenticated` flag is what then tells a reader which of the two batteries produced the
    verdicts they are looking at.
    """
    async def _run():
        keyed_verdicts, _ = await _battery(_keyed_origin(), authenticated_clients=True)
        assert keyed_verdicts == dict.fromkeys(ROUTE_NAMES, SUPPORTED), keyed_verdicts

        unkeyed_verdicts, unkeyed_signals = await _battery(_keyed_origin())
        assert unkeyed_verdicts == dict.fromkeys(ROUTE_NAMES, UNMEASURED)
        assert all("auth_refused" in s for s in unkeyed_signals.values())

    asyncio.run(_run())


def test_a_door_that_was_not_probed_leaves_its_routes_unmeasured():
    """`count_tokens` lives on the Anthropic door; a battery that only had the OpenAI client says so."""
    async def _run():
        verdicts, signals = await _battery(_validating_origin(), doors=(OPENAI,))
        assert verdicts["count_tokens"] == UNMEASURED
        assert signals["count_tokens"] == ["door_not_probed"]
        assert verdicts["embeddings"] == SUPPORTED

    asyncio.run(_run())


def test_a_transport_failure_leaves_every_route_unmeasured():
    async def _run():
        port = _free_port()  # nothing listens
        client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}")
        try:
            verdicts, signals = await detect_routes({OPENAI: client, ANTHROPIC: client}, authenticated=False)
        finally:
            await client.aclose()
        assert verdicts == dict.fromkeys(ROUTE_NAMES, UNMEASURED)
        assert all("transport_offline" in s for s in signals.values())

    asyncio.run(_run())


# --------------------------------------------------------------------------- the stored document
def test_the_document_is_key_stable_and_covers_every_route():
    blob = matrix_json({"embeddings": SUPPORTED}, {"embeddings": ["post_400"]},
                       authenticated=False, probed_at=None)
    assert blob == matrix_json({"embeddings": SUPPORTED}, {"embeddings": ["post_400"]},
                               authenticated=False, probed_at=None), \
        "a re-probe that decides nothing new must not churn the row"
    data = json.loads(blob)
    assert data["verdicts"] == {**dict.fromkeys(ROUTE_NAMES, UNMEASURED), "embeddings": SUPPORTED}
    assert set(data["verdicts"]) == set(ROUTE_NAMES), "a stored matrix must leave no route missing"
    assert data["signals"] == {"embeddings": ["post_400"]}
    assert data["authenticated"] is False and data["probed_at"] is None


def test_the_bound_is_enforced_rather_than_trusted():
    """The registry is closed and small, so the bound is unreachable today — it exists so widening the
    vocabulary cannot silently grow a blob that `eligibility` will one day parse per candidate."""
    import llm_router.proxy.route_matrix as module

    real = module.MAX_MATRIX_JSON_CHARS
    module.MAX_MATRIX_JSON_CHARS = 40
    try:
        with pytest.raises(ValueError, match="over the 40 char bound"):
            matrix_json(dict.fromkeys(ROUTE_NAMES, SUPPORTED), {},
                        authenticated=True, probed_at=None)
    finally:
        module.MAX_MATRIX_JSON_CHARS = real


def test_an_unprobed_server_reads_as_unknown_and_not_as_a_row_of_refusals():
    assert stored_matrix(None) == {} and stored_matrix("") == {} and stored_matrix("{}") == {}
    assert stored_matrix("not json") == {} and stored_matrix("[1,2]") == {}
    assert matrix_evidence(None) == {}
    assert matrix_probed_at(None) is None
    assert matrix_authenticated(None) is None, "an absence, not False: nothing ran to be unkeyed"
    assert matrix_summary({}) == f"0 supported · 0 refused · {len(ROUTE_NAMES)} not measured"


def test_a_stored_document_reads_back_with_its_qualifiers():
    blob = matrix_json({"embeddings": SUPPORTED, "images": UNSUPPORTED, "responses": UNMEASURED},
                       {"embeddings": ["post_400", "options_405"], "images": ["post_404"]},
                       authenticated=True, probed_at=None)
    assert stored_matrix(blob) == {
        **dict.fromkeys(ROUTE_NAMES, UNMEASURED), "embeddings": SUPPORTED, "images": UNSUPPORTED
    }
    assert matrix_evidence(blob) == {"embeddings": ["options_405", "post_400"], "images": ["post_404"]}
    assert matrix_authenticated(blob) is True
    assert matrix_summary(stored_matrix(blob)) == "1 supported · 1 refused · 7 not measured"


def test_a_stored_document_may_not_invent_a_verdict_or_a_route():
    """A hand-written or corrupt document reads as the subset of facts it actually holds (#66)."""
    blob = json.dumps({"verdicts": {"embeddings": "yes", "not_a_route": SUPPORTED, "images": UNSUPPORTED}})
    assert stored_matrix(blob) == {"images": UNSUPPORTED}
    assert set(stored_matrix(blob)) <= set(ROUTE_NAMES)
    assert all(v in MATRIX_VERDICTS for v in stored_matrix(blob).values())
    assert matrix_evidence(json.dumps({"signals": {"embeddings": "post_400"}})) == {}


def test_the_explanation_names_the_path_the_evidence_and_the_key_caveat():
    supported = matrix_explanation("embeddings", SUPPORTED, ["post_400"], authenticated=True,
                                   probed_at=STAMP)
    assert "/v1/embeddings" in supported and "post_400" in supported and "2026-11-02T00:00:00" in supported
    assert "no stored engine key" not in supported

    refused = matrix_explanation("images", UNSUPPORTED, ["post_404"], authenticated=True,
                                 probed_at=STAMP)
    assert "/v1/images/generations" in refused

    unkeyed = matrix_explanation("audio_speech", UNMEASURED, ["auth_refused"], authenticated=False,
                                 probed_at=None)
    assert "no stored engine key" in unkeyed and "never run" in unkeyed
    assert "/v1/audio/speech" in unkeyed


# --------------------------------------------------------------------------- the card's view
def test_a_badge_appears_only_for_a_decided_route_and_spells_a_refusal_as_one():
    """Two badges for a decided pair, no badge for the seven the probe could not decide.

    Nine tags would turn the card's tag line into a second table; the row answers "can this host do
    speech?" at a glance. A refusal is spelled `no images` as well as coloured grey, because the colour
    alone is information a reader may not have — a grey tablet or colour-blindness keeps the word.
    """
    blob = matrix_json({"embeddings": SUPPORTED, "images": UNSUPPORTED},
                       {"embeddings": ["post_400", "options_405", "validation_names_input"],
                        "images": ["post_404", "route_absent_agreed_by_control"]},
                       authenticated=True, probed_at=PROBED)
    badges = matrix_badges(stored_matrix(blob), matrix_evidence(blob),
                           authenticated=True, probed_at=STAMP)
    assert [b["label"] for b in badges] == ["embeddings", "no images"], badges
    assert [b["verdict"] for b in badges] == [SUPPORTED, UNSUPPORTED]
    # Each badge carries its own evidence, so a tooltip can answer "how do you know?" per route.
    assert "validation_names_input" in badges[0]["title"]
    assert "route_absent_agreed_by_control" in badges[1]["title"]
    assert "2026-11-02T00:00:00" in badges[0]["title"]
    assert "no stored engine key" not in badges[0]["title"]


def test_the_pending_tag_names_the_open_routes_and_says_what_to_do():
    """The undecided routes are listed, not counted, because the count invites the wrong fix."""
    blob = matrix_json({"embeddings": SUPPORTED}, {"embeddings": ["post_400"]},
                       authenticated=False, probed_at=PROBED)
    note = matrix_pending_note(stored_matrix(blob), authenticated=False, probed_at=STAMP)
    assert note is not None
    assert "audio_speech" in note and "count_tokens" in note and "embeddings," not in note
    assert "no stored engine key" in note and "2026-11-02T00:00:00" in note
    assert "not a refusal" in note

    # A battery that decided everything leaves no tag at all — `0 not measured` would only be noise.
    everything = matrix_json(dict.fromkeys(ROUTE_NAMES, SUPPORTED), {},
                             authenticated=True, probed_at=PROBED)
    assert matrix_pending_note(stored_matrix(everything), authenticated=True,
                               probed_at=STAMP) is None


def test_the_cards_view_reports_a_never_probed_engine_as_unknown_in_one_sentence():
    view = matrix_view("{}")
    assert view["probed"] is False and view["badges"] == []
    assert "never run" in view["note"] and "not a refusal" in view["note"]
    assert view["summary"] == f"0 supported · 0 refused · {len(ROUTE_NAMES)} not measured"
    assert matrix_view(None)["probed"] is False, "a row predating #197 reads as never probed"

    blob = matrix_json({"embeddings": SUPPORTED, "images": UNSUPPORTED}, {},
                       authenticated=False, probed_at=PROBED)
    probed = matrix_view(blob)
    assert probed["probed"] is True
    assert probed["summary"] == "1 supported · 1 refused · 7 not measured"
    assert "1 supported · 1 refused · 7 not measured" in probed["note"]
    assert "2026-11-02T00:00:00" in probed["note"]
    assert "without an engine key" in probed["note"]
    assert len(probed["badges"]) == 2 and probed["pending"] is not None


# --------------------------------------------------------------------------- discovery: cadence and the only writer
async def _owner_id() -> int:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        if admin is not None and admin.id is not None:
            return admin.id
        user = User(username=f"matrix-owner-{uuid.uuid4().hex[:8]}", password_hash="x", is_admin=True)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user.id


async def _serve(app: FastAPI):
    """Count every request by method + path, and seed a direct server pointed at the mock origin."""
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
            owner_id=owner_id, name=f"matrix-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{port}", share_scope=ShareScope.owner,
        )
        session.add(srv)
        await session.commit()
        await session.refresh(srv)
    return server, task, srv.id, calls


async def _row(server_id: int) -> Server:
    factory = get_session_factory()
    async with factory() as session:
        return await session.get(Server, server_id)


def test_discovery_proves_the_matrix_without_touching_a_model():
    """The whole battery on a real fingerprint cycle: every route answered, one request per probe path,
    and `/v1/chat/completions` never posted to (#192's inference-free rule, one dimension wider)."""
    from llm_router.proxy.discovery import discover_server

    async def _run():
        server, task, sid, calls = await _serve(_validating_origin())
        try:
            with capture_logs() as events:
                assert await discover_server(sid)
            raw = (await _row(sid)).route_matrix_json
            assert stored_matrix(raw) == dict.fromkeys(ROUTE_NAMES, SUPPORTED), stored_matrix(raw)
            assert matrix_authenticated(raw) is False and matrix_probed_at(raw) is not None
            assert calls.get("POST /v1/chat/completions", 0) == 0, calls
            for route in ROUTES:
                # `/v1/embeddings` is also asked by #64's door-capability probe, so that one path
                # legitimately carries a second POST. Nothing else is asked twice.
                expected = 2 if route.path == "/v1/embeddings" else 1
                assert calls.get(f"POST {route.path}", 0) == expected, calls
            probe = [e for e in events if e.get("event") == "discovery_route_matrix"]
            assert len(probe) == 1
            assert probe[0]["verdicts"] == dict.fromkeys(ROUTE_NAMES, SUPPORTED)
            assert probe[0]["authenticated"] is False
            assert probe[0]["signals"]["embeddings"], "the log has to carry the evidence too"
        finally:
            await _shutdown((server, task))

    asyncio.run(_run())


def test_an_ordinary_health_cycle_leaves_the_matrix_alone():
    """The cadence contract, copied from #192: the battery rides the fingerprint gate, so a steady
    server keeps its verdicts and no badge flickers between two health cycles. No TTL is involved."""
    from llm_router.proxy.discovery import discover_server

    async def _run():
        server, task, sid, calls = await _serve(_validating_origin())
        speech = "/v1/audio/speech"  # a path only this battery asks about
        try:
            assert await discover_server(sid)
            probed = calls.get(f"POST {speech}", 0)
            assert probed == 1

            factory = get_session_factory()
            async with factory() as session:
                s = await session.get(Server, sid)
                s.route_matrix_json = json.dumps({"verdicts": {"embeddings": UNSUPPORTED},
                                                  "authenticated": True, "probed_at": "earlier"})
                session.add(s)
                await session.commit()

            assert await discover_server(sid)
            assert calls.get(f"POST {speech}", 0) == probed, "the battery did not run again"
            assert stored_matrix((await _row(sid)).route_matrix_json) == {"embeddings": UNSUPPORTED}, \
                "the sentinel stands in for a stored answer and an ordinary cycle must not rewrite it"

            # A forced re-probe is the only thing that re-derives it — and it replaces the whole
            # document, so a route the origin has since dropped cannot keep a stale `supported`.
            assert await discover_server(sid, force_reprobe=True)
            assert calls.get(f"POST {speech}", 0) == probed + 1
            assert stored_matrix((await _row(sid)).route_matrix_json) == dict.fromkeys(ROUTE_NAMES, SUPPORTED)
            assert matrix_authenticated((await _row(sid)).route_matrix_json) is False
        finally:
            await _shutdown((server, task))

    asyncio.run(_run())


def test_a_matrix_over_the_bound_is_dropped_and_not_written():
    """#298's shape: refuse the artifact, keep the server. A blob the serializer will not accept must
    not become an exception that fails the cycle and degrades a healthy engine."""
    import llm_router.proxy.route_matrix as module
    from llm_router.proxy.discovery import discover_server

    async def _run():
        real = module.MAX_MATRIX_JSON_CHARS
        module.MAX_MATRIX_JSON_CHARS = 40
        server, task, sid, _ = await _serve(_validating_origin())
        try:
            with capture_logs() as events:
                assert await discover_server(sid, force_reprobe=True)
            assert (await _row(sid)).route_matrix_json == "{}"
            rejected = [e for e in events if e.get("event") == "discovery_route_matrix_rejected"]
            assert len(rejected) == 1 and "bound" in rejected[0]["error"]
        finally:
            module.MAX_MATRIX_JSON_CHARS = real
            await _shutdown((server, task))

    asyncio.run(_run())


def test_a_nested_router_is_never_probed_for_routes():
    """#139's skip applies to this battery too: a nested router's models route through the outer
    router's OpenAI surface, so probing its other paths would claim routes nobody dispatches to.

    The upstream is #139's own mock, imported rather than re-approximated: the fingerprint signals are
    the contract between the two tests, and a second hand-written router shape would drift.
    """
    from llm_router.proxy.discovery import discover_server

    async def _run():
        server, task, sid, calls = await _serve(nr._router_upstream_app())
        try:
            with capture_logs() as events:
                assert not await discover_server(sid), "a refused nesting reports a failed discovery"
            assert (await _row(sid)).engine_type == EngineType.llm_router.value
            assert [e for e in events if e.get("event") == "discovery_nested_router"]
            assert (await _row(sid)).route_matrix_json == "{}", "the battery must not have run"
            assert calls.get("POST /v1/embeddings", 0) == 0, calls
            assert not [e for e in events if e.get("event") == "discovery_route_matrix"]
        finally:
            await _shutdown((server, task))

    asyncio.run(_run())


# --------------------------------------------------------------------------- the admin surface
def _free_upstream(upstream_app: FastAPI) -> tuple[int, uvicorn.Server]:
    port = _free_port()
    config = uvicorn.Config(upstream_app, host="127.0.0.1", port=port, log_level="warning",
                            lifespan="on")
    server = uvicorn.Server(config)
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(200):
        if server.started:
            return port, server
        time.sleep(0.05)
    raise RuntimeError(f"upstream on port {port} failed to start")


def _login(client: TestClient) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text


def test_the_server_response_reports_the_matrix_with_its_qualifiers():
    """A direct create probes eagerly, so the matrix is in the response the caller already has; a
    tunnel row reports nothing, which is unknown rather than a clean bill of health."""
    port, upstream = _free_upstream(_validating_origin())
    name = f"matrix-out-{uuid.uuid4().hex[:8]}"
    staged = f"matrix-out-t-{uuid.uuid4().hex[:8]}"
    try:
        with TestClient(router_app) as client:
            _login(client)
            created = client.post(
                "/admin/api/v1/servers",
                json={"name": name, "connect_mode": "direct",
                      "engine_url": f"http://127.0.0.1:{port}", "max_concurrent": 2},
            )
            assert created.status_code == 201, created.text
            body = created.json()
            assert body["route_matrix"] == dict.fromkeys(ROUTE_NAMES, SUPPORTED), \
                body["route_matrix"]
            assert body["route_matrix_evidence"]["embeddings"] == [
                "options_405", "post_400", "validation_names_input"
            ]
            assert body["route_matrix_probed_at"], "a verdict with no stamp cannot be aged (#254)"
            assert body["route_matrix_authenticated"] is False

            listed = client.get("/admin/api/v1/servers").json()
            row = next(r for r in listed if r["name"] == name)
            assert row["route_matrix"] == body["route_matrix"], "the list and the detail agree"

            staged_row = client.post(
                "/admin/api/v1/servers",
                json={"name": staged, "connect_mode": "tunnel", "engine_url": "http://127.0.0.1:8000"},
            )
            assert staged_row.status_code == 201, staged_row.text
            assert staged_row.json()["route_matrix"] == {}
            assert staged_row.json()["route_matrix_probed_at"] is None
            assert staged_row.json()["route_matrix_authenticated"] is None, \
                "nobody has run a battery here, so `false` would be a finding nobody made"
    finally:
        upstream.should_exit = True


def test_the_matrix_is_refused_as_an_input_on_every_write_surface():
    """#239's no-pin rule, generalised: naming `route_matrix` answers 422 with the reason, because a
    hand-set verdict would be overwritten by the next probe and the caller would have been told it stuck."""
    with TestClient(router_app) as client:
        _login(client)
        created = client.post(
            "/admin/api/v1/servers",
            json={"name": f"matrix-pin-{uuid.uuid4().hex[:8]}", "connect_mode": "tunnel",
                  "engine_url": "http://127.0.0.1:8000",
                  "route_matrix": {"embeddings": "supported"}},
        )
        assert created.status_code == 422, created.text
        assert "route matrix" in created.text and "refresh" in created.text

        other = client.post(
            "/admin/api/v1/servers",
            json={"name": f"matrix-pin2-{uuid.uuid4().hex[:8]}", "connect_mode": "tunnel",
                  "engine_url": "http://127.0.0.1:8000"},
        )
        patched = client.patch(f"/admin/api/v1/servers/{other.json()['id']}",
                               json={"route_matrix": {"images": "unsupported"}})
        assert patched.status_code == 422, patched.text
        assert "discovery_route_matrix" in patched.text, "the answer has to name where the evidence lives"


def test_a_config_document_can_neither_seed_nor_replace_the_matrix():
    """The import is declarative for what an operator *decides* and never for what a probe *found*
    (#239 for protocols, #197 for routes): a stale key is ignored with a warning, and an export carries
    no matrix at all, so a round trip cannot launder a hand-written claim."""
    port, upstream = _free_upstream(_absent_everywhere_origin())
    name = f"matrix-cfg-{uuid.uuid4().hex[:8]}"
    try:
        with TestClient(router_app) as client:
            _login(client)
            created = client.post(
                "/admin/api/v1/servers",
                json={"name": name, "connect_mode": "direct",
                      "engine_url": f"http://127.0.0.1:{port}", "max_concurrent": 1},
            )
            assert created.status_code == 201, created.text
            probed = created.json()["route_matrix"]
            assert probed and all(v == UNSUPPORTED for v in probed.values()), probed

            export = client.get("/admin/api/v1/config").json()
            entry = next(e for e in export["servers"] if e["name"] == name)
            assert "route_matrix" not in entry, "an export must not carry a probe finding as config"

            with capture_logs() as events:
                imported = client.post(
                    "/admin/api/v1/config",
                    json={"servers": [dict(entry, route_matrix={"embeddings": SUPPORTED})]},
                )
            assert imported.status_code == 200, imported.text
            ignored = [e for e in events if e.get("event") == "config_server_route_matrix_ignored"]
            assert len(ignored) == 1 and ignored[0]["name"] == name

            after = client.get("/admin/api/v1/servers").json()
            row = next(r for r in after if r["name"] == name)
            assert row["route_matrix"] == probed, "the engine's answer is what stays"
    finally:
        upstream.should_exit = True


def test_the_guides_state_the_matrix_its_verdicts_and_the_no_pin_rule():
    guide = (REPO / "docs" / "admin-api.md").read_text()
    assert "`route_matrix`" in guide and "`route_matrix_evidence`" in guide
    assert "badge row" in guide, "the card's read-only view is undocumented"
    assert "unmeasured" in guide and "supported" in guide and "unsupported" in guide
    assert "`config_server_route_matrix_ignored`" in guide

    mcp = (REPO / "docs" / "mcp.md").read_text()
    assert "`route_matrix`" in mcp, "the agent-facing surface still lists only the protocol set"

    api = (REPO / "docs" / "api.md").read_text()
    assert "route matrix" in api.lower(), "the client guide never says who decides a route's support"

    security = (REPO / "docs" / "security.md").read_text()
    assert "route matrix" in security.lower() or "route_matrix" in security


# --------------------------------------------------------------------------- the card's badge row
def _card(page: str, name: str) -> str:
    """One server's card, sliced out of the page (#192's helper shape), so an assertion is about this
    card and not about whatever other servers this test database happens to hold."""
    cards = page.split('<div class="card server-card server-row">')[1:]
    return next(card for card in cards if f"<strong>{name}</strong>" in card)


def _login_as(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": username, "password": password,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text


def test_the_card_badges_the_routes_the_probe_decided_and_says_what_it_could_not():
    """The read-only badge row (#197 comment 8060's items 2-4), on a stored matrix rather than a live
    engine: what the card renders is the stored document, so this pins the rendering and the wording.

    Three things have to be legible at once — which routes were proved mounted, which were proved
    absent, and which the probe could not decide — and the third must not read as a refusal. The tooltip
    is part of the assertion because an operator has to be able to see the evidence, the probe stamp and
    the engine-key caveat without shell access.
    """
    owner_name = f"matrixweb-owner-{uuid.uuid4().hex[:8]}"
    owner_pass = "matrixpass123"
    viewer_name = f"matrixweb-viewer-{uuid.uuid4().hex[:8]}"
    engine_url = "http://127.0.0.1:59997"
    stamp = PROBED.isoformat()
    probed_name = f"matrixweb-probed-{uuid.uuid4().hex[:8]}"
    blank_name = f"matrixweb-blank-{uuid.uuid4().hex[:8]}"
    blob = matrix_json(
        {"embeddings": SUPPORTED, "images": UNSUPPORTED},
        {"embeddings": ["post_400", "options_405", "validation_names_input"],
         "images": ["post_404", "route_absent_agreed_by_control"]},
        authenticated=False,
        probed_at=PROBED,
    )

    async def _seed() -> int:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            owner = User(username=owner_name, password_hash=hash_password(owner_pass), is_admin=True)
            viewer = User(username=viewer_name, password_hash=hash_password("viewerpass123"))
            session.add(owner)
            session.add(viewer)
            await session.commit()
            await session.refresh(owner)
            # Shared with everyone: the viewer's card is the second half of this test, and #206's rule is
            # that a grantee sees the route nothing, not how someone else's engine is deployed.
            live = Server(
                owner_id=owner.id, name=probed_name, connect_mode=ConnectMode.direct,
                engine_url=engine_url, share_scope=ShareScope.all, route_matrix_json=blob,
            )
            blank = Server(
                owner_id=owner.id, name=blank_name, connect_mode=ConnectMode.direct,
                engine_url=engine_url, share_scope=ShareScope.all,
            )
            session.add(live)
            session.add(blank)
            await session.commit()
            await session.refresh(live)
            return live.id

    server_id = asyncio.run(_seed())

    async def _stored() -> str:
        factory = get_session_factory()
        async with factory() as session:
            return (await session.get(Server, server_id)).route_matrix_json

    with TestClient(router_app) as client:
        _login_as(client, owner_name, owner_pass)
        page = client.get("/servers").text

        probed = _card(page, probed_name)
        assert 'class="tag tag-supported"' in probed and ">embeddings</span>" in probed
        assert 'class="tag tag-refused"' in probed and ">no images</span>" in probed
        assert ">not measured</span>" in probed
        # Per-badge evidence, the stamp, and the caveat that changes what a reader should do next.
        assert "validation_names_input" in probed and stamp in probed
        assert "no stored engine key" in probed
        assert "route_absent_agreed_by_control" in probed
        # The undecided routes are named rather than counted, and the summary reads the same words.
        assert "1 supported · 1 refused · 7 not measured" in probed
        assert "audio_speech" in probed and "count_tokens" in probed
        assert "not a refusal" in probed

        blank = _card(page, blank_name)
        assert ">routes not probed</span>" in blank
        assert "The route probe has never run" in blank
        assert 'class="tag tag-supported"' not in blank, "an absence must not badge as a verdict"

        # Nothing on the page writes the column: no field, and a crafted POST binds to nothing (#239's
        # shape, generalised).
        assert 'name="route_matrix"' not in page
        csrf = client.cookies.get("lr_csrf")
        r = client.post(
            f"/servers/{server_id}",
            data={"name": probed_name, "engine_url": engine_url, "max_concurrent": "4",
                  "node_type": "auto", "share_scope": "all", "csrf_token": csrf,
                  "route_matrix": "supported"},
            follow_redirects=False,
        )
        assert r.status_code == 303, r.text
        assert asyncio.run(_stored()) == blob, "the card reports the probe's answer, and only that"

    with TestClient(router_app) as client:
        _login_as(client, viewer_name, "viewerpass123")
        shared = _card(client.get("/servers").text, probed_name)
        # #206: which routes a host mounts is how the owner deployed it, the same class of fact as the
        # per-model capabilities the grantee's model table already omits.
        assert "tag-supported" not in shared and "tag-refused" not in shared
        assert "Route matrix:" not in shared
        assert "no images" not in shared
