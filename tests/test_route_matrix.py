"""The route matrix (#197): which of the router's routed surfaces an engine actually mounts.

#192 answered one question per server — "does this origin speak the Anthropic wire" — and #197 gives
the same registry shape to the router's *other* routed surfaces: `/v1/completions`, `/v1/responses`,
`/v1/embeddings`, `/v1/images/generations`, the three `/v1/audio` routes, `/v1/moderations`,
`/v1/messages/count_tokens` and the two structured-decision doors (#913). Each answers one of three verdicts — `supported`, `unsupported`,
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
* **the probe body and LM Studio's answers (#310)** — `{"model": <one id the engine reports loaded>}`,
  or #197's empty body when nothing is resident, and nothing that could generate, on the routes *and*
  on the control path; a reply that refuses the model is not a route verdict in either direction; and a
  200 whose error body quotes the requested path back, with the control path quoting its own, is a
  proven negative. The cold case is asserted at discovery level, because naming a cold id loads it.
* **the cadence** — the battery rides the fingerprint gate, so an ordinary health cycle leaves the stored
  matrix alone and only a re-probe replaces it. No TTL, no clock.
* **the storage** — one row per (server, route) (#332, answering #308), key-stable when reassembled, no
  rows meaning never probed, with the evidence names, the probe stamp and the key caveat readable beside the
  verdicts. Discovery is the only writer, through `store_matrix`; there is no size bound to refuse a
  verdict, because a row cannot outgrow its own signal cap.
* **the read surfaces** — `route_matrix` and its three qualifiers on every server response, refused as an
  input on create and PATCH (#239's no-pin rule), ignored with a warning on a config document, and
  absent from an export.

Routing now reads the matrix in one narrow place (#311) — enough to stop paying for a load or a warm-up
on a route the origin proved absent — so this file asserts that reader's rules, and
`tests/test_matrix_dispatch_skip.py` asserts what it does to a live candidate walk. #233's in-process
memory is still the authority for what an engine refused on a real request.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.testclient import TestClient
from sqlalchemy import Column, Integer, MetaData, String, Table, Text
from sqlalchemy.schema import CreateTable
from sqlmodel import SQLModel, select
from structlog.testing import capture_logs

import live_uvicorn
import test_nested_router as nr  # #139's router-shaped upstream mock is the contract here
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.engine_keys import encrypt_engine_key
from buncha_ai.main import app as router_app
from buncha_ai.models import ConnectMode, EngineType, RouteVerdict, Server, ShareScope, User
from buncha_ai.proxy.engines import KnownBand, RouteClaim
from buncha_ai.proxy.protocols import ANTHROPIC, OPENAI, PROBE_CONTROL_PATH
from buncha_ai.proxy.route_matrix import (
    GENERATION_FIELDS,
    MATRIX_VERDICTS,
    MAX_NOTE_CHARS,
    PROBE_MODEL_FIELD,
    ROUTE_BY_PATH,
    ROUTE_LABELS,
    ROUTE_NAMES,
    ROUTES,
    ROUTING_TRUSTED_SOURCES,
    SOURCE_KNOWN_BY_VERSION,
    SOURCE_NATIVE_READ,
    SOURCE_ORIGIN_ANSWER,
    SUPPORTED,
    UNMEASURED,
    UNSUPPORTED,
    VerdictRow,
    absent_route_refusal,
    detect_routes,
    document_from_rows,
    load_matrices,
    load_matrix,
    logprobs_complaint,
    matrix_authenticated,
    matrix_badges,
    matrix_evidence,
    matrix_explanation,
    matrix_json,
    matrix_notes,
    matrix_pending_note,
    matrix_probed_at,
    matrix_source_map,
    matrix_sources,
    matrix_summary,
    matrix_view,
    probed_rows,
    record_route_note,
    route_absence_source,
    route_proven_absent,
    settled_rows,
    store_matrix,
    stored_matrix,
)
from buncha_ai.proxy.transport import build_client
from buncha_ai.security import hash_password

# Long set (#354): 7.3 s measured — each test pays real argon2 hashes and waits on real router timers.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
REPO = Path(__file__).resolve().parents[1]
# Aware UTC: #332 stores the stamp as a column, and SQLModel's UTCDateTime refuses a naive datetime rather
# than guessing which zone it meant. The stamp the card prints therefore carries the offset, and the
# assertions below match on the date-time part, which is what an operator reads.
PROBED = datetime(2026, 11, 2, 0, 0, 0, tzinfo=UTC)
STAMP = PROBED.isoformat()
# The revision that moved the matrix to rows, driven by its own `upgrade()`/`downgrade()` below. The id is
# guarded for chain position in `tests/test_warm_gate_ledger.py`; here it is the file's name, because the
# test imports the revision itself rather than trusting the app's model of it.
VERDICT_REVISION_FILE = "c7e2b9d5a8f3_route_verdict_rows.py"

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
    quote_path: bool = False,
    captured: list[tuple[str, dict]] | None = None,
    load_state: str | None = None,
) -> FastAPI:
    """A mock origin that answers the battery the way real frameworks do.

    `quote_path` makes `default_post` a template — `{path}` becomes the requested path — which is LM
    Studio's shape (#310): the catch-all sentence quotes the path it refused. Literal braces in such a
    template are doubled, because it is expanded with `str.format`. `captured` records every POST body
    it was sent, so a test can assert the request shape rather than only the reply. `load_state` adds
    LM Studio's native `/api/v0/models`, carrying `demo-model` with that state and the keys its adapter
    detects — what makes a discovery cycle able to say "this one is resident" (#310).
    """
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "demo-model", "object": "model", "owned_by": "one"}]}

    if load_state is not None:
        @app.get("/api/v0/models")
        async def native_models():
            # LM Studio-rich objects: the adapter's detection keys, and the per-model `state` its
            # load-state read is built from (#103's Tier 1).
            return {"version": "0.9.0", "data": [{
                "id": "demo-model", "object": "model", "type": "llm", "publisher": "mock",
                "max_context_length": 4096, "state": load_state,
            }]}

    @app.api_route("/{path:path}", methods=["GET", "POST", "OPTIONS"])
    async def catch_all(request: Request, path: str):
        full = f"/{path}"
        if require_key and not (
            request.headers.get("authorization") or request.headers.get("x-api-key")
        ):
            return JSONResponse(status_code=401, content={"error": {"message": "API key required"}})
        if request.method == "OPTIONS":
            return JSONResponse(status_code=default_options, content={})
        if captured is not None and request.method == "POST":
            try:
                body = await request.json()
            except Exception:  # a probe that sent no JSON at all is itself the finding
                body = {}
            captured.append((full, body if isinstance(body, dict) else {}))
        status, text = posts.get(full, default_post)
        if quote_path and full not in posts:
            text = text.format(path=full)
        return PlainTextResponse(text, status_code=status)

    return app


def _validating_origin(
    captured: list[tuple[str, dict]] | None = None,
    *,
    load_state: str | None = None,
) -> FastAPI:
    """Every routed surface answers the probe by naming its own required field: the conclusive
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
    return _engine_app(posts, default_post=(404, CONTROL_BODY), default_options=405, captured=captured,
                       load_state=load_state)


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
# Aliased to the helper that reads the port back from the socket uvicorn bound (#939): the battery and
# the origin behind it are started there, and `test_route_knowledge` builds its origins through `_serve`.
_start = live_uvicorn.start
_shutdown = live_uvicorn.stop


async def _battery(
    app: FastAPI,
    *,
    authenticated_clients: bool = False,
    doors: tuple[str, ...] = (OPENAI, ANTHROPIC),
    probe_model: str | None = None,
):
    """Run the battery against a mock origin, unkeyed by default. Returns (verdicts, signals).

    `authenticated_clients` stands in for a server with a stored engine key: the clients are built the
    way discovery builds them, through the transport, so each door carries its own credential shape.
    """
    live = await _start(app)
    port = live.port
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
            return await detect_routes(clients, authenticated=authenticated_clients,
                                       probe_model=probe_model)
        finally:
            for client in clients.values():
                await client.aclose()
    finally:
        await _shutdown(live)


def test_the_registry_is_the_routers_own_route_table():
    """The vocabulary is the router's route table, and every absence from it is recorded as an absence.

    Comment 8074 settled option (a): a badge means *the router can serve this here*. So every entry's
    path is one the proxy actually routes, and an engine-side capability with no route of its own is not
    in the registry at all. Two absences stay absences, each for its own reason: realtime, because a
    WebSocket needs its own probe shape rather than this JSON one; `chat`, because discovery only runs on
    a cycle whose `/v1/models` answered and the floor is therefore proven by construction. The two
    decision doors are **in** the battery (#913, maintainer's ruling of 2026-12-22: low traffic is the
    record of poor support, not of a surface nobody wants, so both doors get first-class treatment and
    two more `POST`s per engine per fingerprint cycle is the price of that).
    """
    assert len(set(ROUTE_NAMES)) == len(ROUTE_NAMES), "a duplicated name would collide in the stored blob"
    assert set(ROUTE_LABELS) == set(ROUTE_NAMES), "a badge nobody can explain"
    assert [r.path for r in ROUTES] == list(ROUTE_BY_PATH), "the path view must agree with the registry"
    for route in ROUTES:
        assert route.path.startswith("/v1/"), f"{route.name} is not a routed surface"
        assert route.door in (OPENAI, ANTHROPIC)
        assert route.required_field, f"{route.name} needs a field to make a claim conclusive"
        assert route.path in ROUTE_LABELS[route.name], "the tooltip has to name the path it measured"

    assert "chat" not in ROUTE_NAMES, "the chat floor is proven by construction, not probed"
    assert {"systemone", "decisions"} <= set(ROUTE_NAMES), (
        "#913's ruling is that both decision doors are dialled, not merely routed: a machine's card says "
        "whether it mounts them before a caller has to find out"
    )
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



# --------------------------------------------------------------------------- #310: the probe body and LM Studio's shapes
PROBE_MODEL = "demo-model"  # the id every mock origin above advertises on /v1/models
LMS_CATCH_ALL = '{{"error":"Unexpected endpoint or method. (POST {path})"}}'


def _lm_studio_origin(captured: list | None = None) -> FastAPI:
    """#310's measured shapes from `box-d-lms`, quoted as the engine actually answers.

    The three chat-adjacent surfaces answer the probe with their own schema error once a model is
    named; every surface it does not mount answers 200 with a sentence quoting the requested path
    back; `OPTIONS` is the method listing that proves nothing (#139's lying-OPTIONS evidence).
    """
    posts = {
        "/v1/completions": (400, "'prompt' field is required"),
        "/v1/responses": (400, "Invalid type for 'input' : expected string or array of strings"),
        "/v1/embeddings": (400, "'input' field is required"),
    }
    return _engine_app(posts, default_post=(200, LMS_CATCH_ALL), default_options=200,
                       quote_path=True, captured=captured)


def _bodies(seen: list[tuple[str, dict]], path: str) -> list[dict]:
    """Every body the mock origin was posted at one path, in the order they arrived."""
    return [body for asked, body in seen if asked == path]


def test_the_probe_body_names_one_advertised_model_and_nothing_that_generates():
    """`{"model": id}` and nothing else, on every route *and* on its control path (#310).

    Naming a model is what turns LM Studio's `Missing required parameter: 'model'` into the route's own
    schema answer. The control path gets the identical body because the claim rules compare the two
    replies — two different bodies would be two different questions, and then the control would be
    corroborating nothing.
    """
    async def _run():
        seen: list[tuple[str, dict]] = []
        verdicts, _ = await _battery(_validating_origin(seen), probe_model=PROBE_MODEL)
        assert verdicts == dict.fromkeys(ROUTE_NAMES, SUPPORTED), verdicts
        for route in ROUTES:
            assert _bodies(seen, route.path) == [{PROBE_MODEL_FIELD: PROBE_MODEL}], route.name
        # One control call per door (POSTs are not cached between the two clients), each asked the
        # *same* question as the routes: two different bodies would be two different questions, and the
        # comparison between them is the whole point of the control.
        assert _bodies(seen, PROBE_CONTROL_PATH) == \
            [{PROBE_MODEL_FIELD: PROBE_MODEL}] * 2, \
            "the control path must be asked the same question the routes are, once per door"
        assert "/v1/chat/completions" not in [path for path, _ in seen], "the battery asked a generating path"
        fields = {key for _path, body in seen for key in body}
        assert fields == {PROBE_MODEL_FIELD}, fields
        assert not fields & GENERATION_FIELDS, "a probe body that can generate is not a probe"

    asyncio.run(_run())


def test_a_battery_with_nothing_to_name_keeps_the_empty_body():
    """`/v1/models` refused means no advertised id: #197's empty body, not an invented model name."""
    async def _run():
        seen: list[tuple[str, dict]] = []
        await _battery(_validating_origin(seen), probe_model=None)
        assert seen, "nothing was recorded, so this assertion proves nothing"
        assert all(body == {} for _path, body in seen), seen[:3]

    asyncio.run(_run())


def test_naming_the_model_makes_lms_routes_readable_and_its_absent_paths_refused():
    """The card this fixes: eleven grey badges on `box-d-lms` become three claims and eight refusals,
    #913's two doors among them — LM Studio quotes the path it refused on those exactly as on `images`."""
    async def _run():
        verdicts, signals = await _battery(_lm_studio_origin(), probe_model=PROBE_MODEL)
        required = {"completions": "prompt", "responses": "input", "embeddings": "input"}
        for name, field in required.items():
            assert verdicts[name] == SUPPORTED, verdicts
            assert f"validation_names_{field}" in signals[name], signals[name]
        for name in ("images", "audio_speech", "audio_transcriptions", "audio_translations",
                     "moderations", "count_tokens", "systemone", "decisions"):
            assert verdicts[name] == UNSUPPORTED, verdicts
            assert "self_naming_200_rejection" in signals[name], signals[name]

    asyncio.run(_run())


def test_a_catch_all_200_that_quotes_no_path_still_proves_nothing():
    """A generic 200 error body is not a negative: the path-quoting rule must not fire on it."""
    async def _run():
        verdicts, signals = await _battery(_catch_all_origin(), probe_model=PROBE_MODEL)
        assert verdicts == dict.fromkeys(ROUTE_NAMES, UNMEASURED), verdicts
        assert all("catch_all_200" in s for s in signals.values()), signals

    asyncio.run(_run())


def test_a_200_the_control_path_does_not_agree_with_is_not_a_refusal():
    """Corroboration is the whole difference between LM Studio's sentence and a gateway's."""
    async def _run():
        origin = _engine_app({PROBE_CONTROL_PATH: (200, "gateway index page")},
                             default_post=(200, LMS_CATCH_ALL), default_options=200, quote_path=True)
        verdicts, signals = await _battery(origin, probe_model=PROBE_MODEL)
        assert verdicts == dict.fromkeys(ROUTE_NAMES, UNMEASURED), verdicts
        assert all("catch_all_200" in s for s in signals.values()), signals

    asyncio.run(_run())


def test_a_200_that_blames_the_model_is_never_read_as_a_refusal():
    """Nothing loaded answers `No models loaded … (POST /v1/embeddings)`: a model problem, quoted path and all."""
    async def _run():
        origin = _engine_app(
            {}, default_post=(200, '{{"error":"No models loaded. Load a model first (POST {path})"}}'),
            default_options=200, quote_path=True,
        )
        verdicts, signals = await _battery(origin, probe_model=PROBE_MODEL)
        assert verdicts == dict.fromkeys(ROUTE_NAMES, UNMEASURED), verdicts
        assert all("reply_blames_model" in s for s in signals.values()), signals
        assert all("self_naming_200_rejection" not in s for s in signals.values())

    asyncio.run(_run())


def test_a_model_refusal_does_not_corroborate_a_support_claim():
    """OPTIONS 405 beside `No models loaded` says the model is missing, not that the route exists."""
    async def _run():
        origin = _engine_app({}, default_post=(400, "No models loaded. Please load a model first."),
                             default_options=405)
        verdicts, signals = await _battery(origin, probe_model=PROBE_MODEL)
        assert verdicts == dict.fromkeys(ROUTE_NAMES, UNMEASURED), verdicts
        assert all("reply_blames_model" in s for s in signals.values()), signals
        assert all("corroborated_options_and_validation" not in s for s in signals.values())

    asyncio.run(_run())


def test_a_validation_reply_that_echoes_the_probed_model_is_still_conclusive():
    """A framework's 422 echoes `{"model": …}`; our own field name is not the engine blaming a model.

    This is the regression #310 would otherwise introduce: the echo contains the word `model`, and a
    loose reading of it would collapse every conclusive claim back into `unmeasured` — which is the
    exact state this ticket was filed to end.
    """
    async def _run():
        posts = {
            route.path: (422, json.dumps({"detail": [{
                "type": "missing", "loc": ["body", route.required_field],
                "msg": "Field required", "input": {PROBE_MODEL_FIELD: PROBE_MODEL},
            }]}))
            for route in ROUTES
        }
        verdicts, signals = await _battery(_engine_app(posts, default_options=405),
                                          probe_model=PROBE_MODEL)
        assert verdicts == dict.fromkeys(ROUTE_NAMES, SUPPORTED), verdicts
        for route in ROUTES:
            assert f"validation_names_{route.required_field}" in signals[route.name], signals[route.name]
            assert "reply_blames_model" not in signals[route.name], signals[route.name]

    asyncio.run(_run())


# --------------------------------------------------------------------------- #310's safety rule
def _cold_origin(captured: list[tuple[str, dict]] | None = None) -> FastAPI:
    """An LM Studio-like origin that advertises one model and has it **not loaded**.

    The fingerprint cycle reads this shape natively (`/api/v0/models` is what LM Studio's adapter
    detects and what `load_state_from` reads), so it is the case #310 has to get right: naming an
    advertised-but-cold id makes LM Studio load it, and a probe may not spend a load.
    """
    return _validating_origin(captured, load_state="not-loaded")


def test_discovery_names_a_loaded_model_and_never_a_cold_one():
    """Nothing is resident, so every probe body stays empty — measured, not assumed (#310).

    On `box-d-lms` the first advertised id went `not loaded` → `loaded` while the battery ran: LM
    Studio loads whatever a request names. The body therefore carries an id only when the engine's
    own load-state read reports it loaded, and #197's empty body otherwise.
    """
    from buncha_ai.proxy.discovery import discover_server

    async def _run():
        seen: list[tuple[str, dict]] = []
        live, sid, calls = await _serve(_cold_origin(seen))
        try:
            with capture_logs() as events:
                assert await discover_server(sid)
            assert seen, "nothing was recorded, so this assertion proves nothing"
            assert all(body == {} for _path, body in seen), seen[:4]
            assert not {key for _path, body in seen for key in body}, seen[:4]
            probe = [e for e in events if e.get("event") == "discovery_route_matrix"]
            assert len(probe) == 1
            assert probe[0]["probe_model"] is None, "a cold id was named, and naming it costs a load"
            assert calls.get("POST /v1/chat/completions", 0) == 0, calls
        finally:
            await _shutdown(live)

    asyncio.run(_run())


def test_a_404_that_blames_a_model_is_still_never_a_gap_with_the_body_named():
    """#64's shim rule survives the new body: Ollama 404s `model not found` on a route it serves."""
    async def _run():
        verdicts, signals = await _battery(_model_blaming_origin(), probe_model=PROBE_MODEL)
        assert verdicts == dict.fromkeys(ROUTE_NAMES, UNMEASURED), verdicts
        assert all("reply_blames_model" in s for s in signals.values()), signals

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
        held = live_uvicorn.hold_unused_port()  # nothing listens, and nothing can start listening here
        port = held.getsockname()[1]
        client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}")
        try:
            verdicts, signals = await detect_routes({OPENAI: client, ANTHROPIC: client}, authenticated=False)
        finally:
            await client.aclose()
            held.close()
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


def test_a_widened_vocabulary_is_no_longer_refused_by_a_size_bound():
    """#332 removed `MAX_MATRIX_JSON_CHARS` with the stored blob it bounded (#308's answer).

    The bound's failure mode was the reason: over it the serializer raised, discovery logged
    `discovery_route_matrix_rejected` and wrote **nothing**, so widening the vocabulary silently cost a
    machine its whole matrix — and after #330 that is a machine losing its load skips and its candidate
    exclusions. Rows cannot grow past `MAX_SIGNALS_PER_ROUTE`, so nothing refuses a document any more.
    """
    wide = matrix_json(
        dict.fromkeys(ROUTE_NAMES, SUPPORTED),
        {name: [f"signal_{name}_{i}" * 40 for i in range(9)] for name in ROUTE_NAMES},
        authenticated=True, probed_at=PROBED,
    )
    assert len(wide) > 4096, "the old bound is gone, not merely unenforced"
    assert stored_matrix(wide) == dict.fromkeys(ROUTE_NAMES, SUPPORTED)
    # Evidence is still capped per route — that bound is #197's and survives, because it bounds one row.
    assert len(matrix_evidence(wide)["embeddings"]) == 3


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
    assert matrix_summary(stored_matrix(blob)) == "1 supported · 1 refused · 9 not measured"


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
    assert probed["summary"] == "1 supported · 1 refused · 9 not measured"
    assert "1 supported · 1 refused · 9 not measured" in probed["note"]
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


async def _serve(app: FastAPI, *, engine_key: str | None = None):
    """Count every request by method + path, and seed a direct server pointed at the mock origin.

    `engine_key` stores a credential on the row, which is what makes discovery's battery run keyed —
    the condition #311 requires before a stored `unsupported` may stop a spend, and the only difference
    between "a shipped verdict is ignored by routing" and "an unkeyed one is" (#329 vs #319).
    """
    calls: dict[str, int] = {}

    async def _counting(request: Request, call_next):
        key = f"{request.method} {request.url.path}"
        calls[key] = calls.get(key, 0) + 1
        return await call_next(request)

    app.middleware("http")(_counting)
    live = await _start(app)
    port = live.port
    owner_id = await _owner_id()
    factory = get_session_factory()
    async with factory() as session:
        srv = Server(
            owner_id=owner_id, name=f"matrix-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{port}", share_scope=ShareScope.owner,
            engine_api_key_enc=None if engine_key is None else encrypt_engine_key(engine_key),
        )
        session.add(srv)
        await session.commit()
        await session.refresh(srv)
    return live, srv.id, calls


async def _row(server_id: int) -> Server:
    factory = get_session_factory()
    async with factory() as session:
        return await session.get(Server, server_id)


# --------------------------------------------------------------------------- the rows (#332)
async def _bare_server() -> int:
    """A server row with no engine behind it: enough to hold verdict rows for the storage tests."""
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    factory = get_session_factory()
    async with factory() as session:
        srv = Server(
            owner_id=await _owner_id(), name=f"rows-{uuid.uuid4().hex[:8]}",
            connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:59996",
            share_scope=ShareScope.owner,
        )
        session.add(srv)
        await session.commit()
        await session.refresh(srv)
        return srv.id


async def _store(server_id: int, verdicts: dict[str, str], signals: dict[str, list[str]],
                 *, authenticated: bool, probed_at: datetime = PROBED) -> str:
    """Write through the matrix's only writer and return what it assembled — the same value discovery
    hands to the cycle's log line without reading the rows back.

    #329 moved the writer's input to a row set, and a battery *that ran* asked every route in the registry,
    so a verdict not named here is an `unmeasured` answer to a question that was asked rather than a route
    nobody dialled: padding is what keeps these helpers a full battery, which is what #332's byte-identity
    test needs to be comparing.
    """
    asked = {**dict.fromkeys(ROUTE_NAMES, UNMEASURED), **verdicts}
    factory = get_session_factory()
    async with factory() as session:
        document = await store_matrix(
            session, server_id,
            probed_rows(asked, signals, authenticated=authenticated, probed_at=probed_at),
        )
        await session.commit()
    return document


async def _load(server_id: int) -> str:
    factory = get_session_factory()
    async with factory() as session:
        return await load_matrix(session, server_id)


# --------------------------------------------------------------------------- a caller's note (#913)
def test_a_logprobs_complaint_is_matched_on_the_engines_own_word():
    """#913's matcher is a literal, not a paraphrase detector: every vLLM phrasing contains `logprob`.

    Nothing downstream infers a capability from this — the matcher only decides whether a sentence is
    recorded — so the risk is a *false* match putting a misleading line on a card. Asserted against the
    two ways an engine says it, the byte form the dispatch path actually holds, and the near-misses that
    are somebody's sampling parameter rather than a fact about a surface.
    """
    assert logprobs_complaint(b"Current `logprobs_mode` `raw_logprobs` does not support decision outputs")
    assert logprobs_complaint('{"message": "This model does not support log_probs with top_k=0"}')
    assert logprobs_complaint("LOGPROBS_MODE is unset")
    assert not logprobs_complaint(None)
    assert not logprobs_complaint(b"")
    assert not logprobs_complaint(b'{"message": "Extra inputs are not permitted: temperature"}')
    assert not logprobs_complaint(b"no such route"), "a 404 is a route answer, not a logprobs complaint"


async def _note(server_id: int, route: str, text: str) -> bool:
    """Write through #913's writer, in its own session, exactly as the dispatch path does."""
    return await record_route_note(server_id, route, text)


def test_a_callers_note_rides_the_document_without_becoming_a_verdict():
    """The row a caller's complaint creates says *nothing was measured*, from the source routing ignores.

    #913's ruling is that this record may explain a failure and may never exclude a host, and the
    mechanism for that is not a flag on the note: the row stays `unmeasured` with `source: native-read`,
    which is #317's tier rule and the one source outside `ROUTING_TRUSTED_SOURCES` (#330). Asserting the
    two together is what catches a future writer that records a note as `unsupported`.
    """
    async def _run() -> None:
        sid = await _bare_server()
        assert await _note(sid, "systemone", "the engine refused a caller's request over its logprobs mode")
        raw = await _load(sid)
        assert matrix_notes(raw) == {
            "systemone": "the engine refused a caller's request over its logprobs mode"
        }
        assert stored_matrix(raw) == {"systemone": UNMEASURED}, "a note is not a verdict"
        assert matrix_sources(raw) == {"systemone": SOURCE_NATIVE_READ}
        assert SOURCE_NATIVE_READ not in ROUTING_TRUSTED_SOURCES

        # The reader eligibility acts on refuses it in both directions: not as proof the door is absent,
        # and not as proof it is mounted.
        assert route_proven_absent(raw, "/v1/systemone") is False
        assert route_absence_source(raw, "/v1/systemone") is None
        assert matrix_view(raw)["pending"] is not None, "unmeasured is still not measured (#239)"
        assert matrix_view(raw)["badges"] == [], "a note is not a badge (#814's badge rule)"
        assert len(matrix_view(raw)["notices"]) == 1
        assert "/v1/systemone" in matrix_view(raw)["notices"][0]
        assert "never takes a host out of candidacy" in matrix_view(raw)["notices"][0]

    asyncio.run(_run())


def test_a_note_on_an_answered_route_leaves_the_verdict_and_its_source_alone():
    """A door the battery settled can still gain the sentence: the note is a sixth fact, not a verdict.

    This is the case that would go wrong quietly — a writer that overwrote `verdict` or `source` when it
    wrote a note would turn #913's record into #233's memory, and a host would stop being a candidate on
    the strength of one caller's error text.
    """
    async def _run() -> None:
        sid = await _bare_server()
        await _store(sid, {"systemone": SUPPORTED}, {"systemone": ["post_200"]},
                     authenticated=True)
        before = json.loads(await _load(sid))
        assert await _note(sid, "decisions", "the engine refused a caller's request over its logprobs mode")
        after = json.loads(await _load(sid))
        assert after["verdicts"]["systemone"] == before["verdicts"]["systemone"] == SUPPORTED
        assert after.get("sources", {}) == before.get("sources", {}), \
            "an all-origin-answer row set carries no sources map either side of the note (#329)"
        assert after["probed_at"] == before["probed_at"], "a note is not a probe stamp"
        assert matrix_notes(after and json.dumps(after)) == {
            "decisions": "the engine refused a caller's request over its logprobs mode"
        }
        assert route_proven_absent(json.dumps(after), "/v1/systemone") is False

    asyncio.run(_run())


def test_a_fingerprint_cycle_keeps_a_note_it_never_wrote():
    """`store_matrix` deletes every row, so a note has to survive that delete on purpose (#913).

    A cycle five minutes after a caller saw the complaint is not a new answer about it, and losing the
    sentence then would make the record depend on whether nothing re-probed the machine in between.
    """
    async def _run() -> None:
        sid = await _bare_server()
        assert await _note(sid, "systemone", "the engine refused a caller's request over its logprobs mode")
        await _store(sid, {"systemone": UNSUPPORTED, "embeddings": SUPPORTED},
                     {"systemone": ["post_404"], "embeddings": ["post_400"]}, authenticated=True)
        raw = await _load(sid)
        assert stored_matrix(raw)["systemone"] == UNSUPPORTED, "the battery's answer still replaces"
        assert matrix_notes(raw) == {
            "systemone": "the engine refused a caller's request over its logprobs mode"
        }, "the cycle erased a fact it never asked about"

    asyncio.run(_run())


def test_a_note_is_written_once_and_a_blank_says_nothing():
    """A second complaint from the same door rewrites the same sentence rather than growing a record.

    The return value is what the dispatch path logs on, so a repeat must answer False: otherwise a door
    that is permanently misconfigured logs a line per request, which is #924's rule against burying the log.
    """
    async def _run() -> None:
        sid = await _bare_server()
        assert await _note(sid, "decisions", "first complaint") is True
        assert await _note(sid, "decisions", "first complaint") is False
        assert await _note(sid, "decisions", "  first   complaint  ") is False, "one sentence, folded"
        assert await _note(sid, "decisions", "") is False, "an absence writes nothing"
        assert await _note(sid, "not_a_route", "something") is False, "the registry is closed (#66)"
        assert await _note(sid, "decisions", "x" * 900) is True
        assert len(matrix_notes(await _load(sid))["decisions"]) == MAX_NOTE_CHARS

    asyncio.run(_run())


def test_rows_read_back_as_the_document_the_column_used_to_hold():
    """#332's behaviour guarantee, stated as byte-identity.

    Every reader downstream — the card's view, the REST payload, dispatch's skip — parses text, so the
    document reassembled from rows must be the document the column held for the same inputs. If this drifts,
    the storage refactor has changed what an operator and a client see, which would make it a different
    ticket.
    """
    verdicts = {"embeddings": SUPPORTED, "images": UNSUPPORTED, "responses": UNMEASURED}
    signals = {
        "embeddings": ["post_400", "options_405", "validation_names_input"],
        "images": ["post_404", "route_absent_agreed_by_control"],
    }
    expected = matrix_json(verdicts, signals, authenticated=True, probed_at=PROBED)

    async def _run():
        sid = await _bare_server()
        written = await _store(sid, verdicts, signals, authenticated=True)
        assert written == expected, "store returns the document it wrote, without a read-back"
        assert await _load(sid) == expected

    asyncio.run(_run())


def test_a_server_with_no_rows_reads_as_never_probed_and_the_batch_answers_every_id():
    """No rows is an *absence*: an `unmeasured` row per surface would be eleven claims nobody measured
    (#239's rule, which is why an empty document and an empty row set have to read the same way)."""
    async def _run():
        probed = await _bare_server()
        blank = await _bare_server()
        await _store(probed, {"embeddings": SUPPORTED}, {"embeddings": ["post_400"]},
                     authenticated=True)
        factory = get_session_factory()
        async with factory() as session:
            assert await load_matrix(session, blank) == "{}"
            assert matrix_authenticated(await load_matrix(session, blank)) is None
            docs = await load_matrices(session, [probed, blank])
            assert set(docs) == {probed, blank}, "dispatch looks up a candidate without a KeyError branch"
            assert stored_matrix(docs[blank]) == {}
            assert stored_matrix(docs[probed])["embeddings"] == SUPPORTED
            assert await load_matrices(session, []) == {}

    asyncio.run(_run())


def test_storing_replaces_every_row_so_a_dropped_route_cannot_keep_a_stale_supported():
    """#197's "the battery's answer replaces the whole document" rule, carried onto rows: the second write
    deletes rather than merges, so a surface the origin has since stopped mounting cannot keep a verdict
    from an earlier cycle and there is no pin to preserve (#239)."""
    async def _run():
        sid = await _bare_server()
        await _store(sid, {"embeddings": SUPPORTED, "images": SUPPORTED}, {}, authenticated=True)
        await _store(sid, {"embeddings": SUPPORTED}, {}, authenticated=True)
        factory = get_session_factory()
        async with factory() as session:
            rows = (
                await session.exec(select(RouteVerdict).where(RouteVerdict.server_id == sid))
            ).all()
            assert len(rows) == len(ROUTE_NAMES), "one row per route, always — no half-written matrix"
            assert {r.route for r in rows} == set(ROUTE_NAMES)
            assert stored_matrix(await load_matrix(session, sid))["images"] == UNMEASURED
            assert {r.source for r in rows} == {SOURCE_ORIGIN_ANSWER}, "#329's column, filled today"

    asyncio.run(_run())


def test_the_assembly_rules_the_readers_depend_on():
    """The two facts that were per-document are per-row now, and the reassembly is what dispatch and the
    card actually read (#332): any unkeyed row makes the whole matrix read as unauthenticated — since #319
    that is the card's provenance rather than a gate on dispatch, and a majority vote would still misstate
    which battery asked. The stamp is the **latest**, which is the honest answer to "when was this machine
    last asked" once #329 lets one route's verdict come from the shipped table and another from the origin;
    and a row naming a route this build does not know is dropped rather than reported (#66)."""
    keyed = RouteVerdict(
        server_id=1, route="embeddings", verdict=SUPPORTED, signals_json='["post_400"]',
        probed_at=PROBED, authenticated=True,
    )
    unkeyed = RouteVerdict(
        server_id=1, route="images", verdict=UNSUPPORTED, signals_json="[]",
        probed_at=PROBED.replace(hour=9), authenticated=False,
    )
    assert matrix_authenticated(document_from_rows([keyed])) is True
    assert matrix_authenticated(document_from_rows([keyed, unkeyed])) is False
    assert matrix_probed_at(document_from_rows([keyed, unkeyed])) == PROBED.replace(hour=9).isoformat()
    assert route_proven_absent(document_from_rows([unkeyed]), "/v1/images/generations") is True, \
        "#319: the aggregate flag is the card's provenance, not a gate on dispatch — a row's own " \
        "agreeing 404 is a statement about the engine as configured"

    stranger = RouteVerdict(server_id=1, route="not_a_route", verdict=SUPPORTED, signals_json="[]")
    assert stored_matrix(document_from_rows([keyed, unkeyed, stranger])) == {
        "embeddings": SUPPORTED, "images": UNSUPPORTED
    }, "an unknown route name is not a fact about the engine, and nothing pads the registry"
    assert document_from_rows([]) == "{}"


# --------------------------------------------------------------------------- who decided each verdict (#329)
def _probed(verdicts: dict[str, str], signals: dict[str, list[str]] | None = None) -> dict[str, VerdictRow]:
    """The battery's side of a cycle, as the writer wants it: every route asked, stamped, origin-sourced."""
    return probed_rows(verdicts, signals or {}, authenticated=True, probed_at=PROBED)


def _mock_band() -> KnownBand:
    """A band shaped like the ones the router ships: one exact version, an answer for every surface, and
    provenance in place of signal names. It refuses `images` and `moderations` and mounts the rest, so a
    test can tell a shipped refusal from a shipped proof in either direction. `9.9.9` so no real engine can
    ever match it."""
    return KnownBand(
        since="9.9.9", until="9.9.9", evidence=("battery on mock-host, 9.9.9, 2026-11-03",),
        routes={
            route: RouteClaim(
                route not in ("images", "moderations"),
                "options 405, post 422 naming the route's field"
                if route not in ("images", "moderations") else "post 404, control path 404 too",
            )
            for route in ROUTE_NAMES
        },
    )


def test_the_document_names_a_source_only_when_something_other_than_the_origin_decided():
    """#332's byte-identity contract survives #329: a matrix the origin answered is the same text it was
    before the source column existed, so reassembling an old row set is still the document that build
    wrote. A second source is what makes the key appear, and then only for the routes it decided."""
    answered = matrix_json({"embeddings": SUPPORTED}, {"embeddings": ["post_400"]},
                           authenticated=True, probed_at=PROBED)
    assert "sources" not in json.loads(answered)
    assert matrix_sources(answered) == {}
    assert matrix_source_map(answered) == dict.fromkeys(ROUTE_NAMES, SOURCE_ORIGIN_ANSWER), \
        "the two maps the payload reports have to cover the same routes"

    settled = matrix_json({"embeddings": SUPPORTED, "images": UNSUPPORTED}, {},
                          authenticated=True, probed_at=PROBED,
                          sources={"embeddings": SOURCE_ORIGIN_ANSWER,
                                   "images": SOURCE_KNOWN_BY_VERSION})
    assert json.loads(settled)["sources"] == {"images": SOURCE_KNOWN_BY_VERSION}
    assert matrix_sources(settled) == {"images": SOURCE_KNOWN_BY_VERSION}
    assert matrix_source_map(settled)["embeddings"] == SOURCE_ORIGIN_ANSWER
    assert matrix_source_map(settled)["images"] == SOURCE_KNOWN_BY_VERSION


def test_the_origin_s_own_recorded_answer_outranks_the_shipped_table():
    """#329's precedence, stated as the three outcomes one fingerprint cycle can produce. The engine's word
    first (#318's fill-only rule, and the reason a wrong shipped claim can never bury a real answer), the
    table second, silence last — and a route the battery asked this cycle is the battery's, whatever the
    table says."""
    band = _mock_band()
    answered = [
        # A route this origin answered on an earlier cycle: the table says the family refuses it, and that
        # assumption has to lose.
        RouteVerdict(
            server_id=1, route="embeddings", verdict=SUPPORTED, signals_json='["post_400"]',
            probed_at=PROBED, authenticated=True, source=SOURCE_ORIGIN_ANSWER,
        ),
        # A route an earlier cycle settled from the table: nothing about it outranks a fresh claim, so the
        # table's newer provenance replaces it.
        RouteVerdict(
            server_id=1, route="images", verdict=SUPPORTED, signals_json="[]",
            probed_at=None, authenticated=True, source=SOURCE_KNOWN_BY_VERSION,
        ),
    ]

    rows = settled_rows(answered, _probed({"responses": UNSUPPORTED}), band, authenticated=True)

    assert rows["responses"].source == SOURCE_ORIGIN_ANSWER, "asked this cycle: the battery's answer"
    assert rows["responses"].verdict == UNSUPPORTED and rows["responses"].probed_at == PROBED
    assert rows["embeddings"].source == SOURCE_ORIGIN_ANSWER, "the origin answered this one before"
    assert rows["embeddings"].verdict == SUPPORTED and rows["embeddings"].probed_at == PROBED
    assert rows["embeddings"].signals == ("post_400",), "its evidence survives too"
    assert rows["images"].verdict == UNSUPPORTED and rows["images"].source == SOURCE_KNOWN_BY_VERSION
    assert rows["images"].probed_at is None, "the battery never answered this route on this engine"
    assert rows["images"].signals == ("battery on mock-host, 9.9.9, 2026-11-03",
                                     "post 404, control path 404 too"), \
        "a shipped verdict carries where it came from, not signal names it never saw"


def test_a_route_neither_asked_nor_settled_gets_no_row_rather_than_a_claim():
    """An `unmeasured` row for a question nobody asked would be a fact the router invented (#239's rule),
    so the merge leaves those surfaces absent — and the card still says which routes are open."""
    band = _mock_band()
    everything = dict.fromkeys(ROUTE_NAMES, SUPPORTED)
    assert set(settled_rows([], _probed(everything), None, authenticated=False)) \
        == set(ROUTE_NAMES), "a battery that asked everything leaves no gap"
    assert set(settled_rows([], _probed({"embeddings": SUPPORTED}), band, authenticated=True)) \
        == set(ROUTE_NAMES), "the battery plus the table cover the registry between them"
    assert set(settled_rows([], {}, band, authenticated=True)) == set(band.settled()), \
        "a cycle that settled everything from the table still writes no filler"
    assert settled_rows([], {}, None, authenticated=False) == {}, \
        "nothing asked and nothing settled is an absence, not a verdict"
    assert matrix_pending_note({"embeddings": SUPPORTED}, authenticated=True, probed_at=None) is not None, \
        "the routes nobody settled are named on the card rather than left blank"


def test_the_writer_stores_exactly_the_rows_it_is_given():
    """#329 moved the writer's input from three parallel dicts to a row set, because a cycle now has two
    kinds of verdict: a stamped `origin-answer` one and an unstamped `known-by-version` one. The writer
    stamps nothing of its own."""
    async def _run():
        sid = await _bare_server()
        rows = _probed({"embeddings": SUPPORTED})
        rows["images"] = VerdictRow(
            verdict=UNSUPPORTED, signals=("battery on mock-host, 9.9.9, 2026-11-03",),
            source=SOURCE_KNOWN_BY_VERSION, probed_at=None, authenticated=False,
        )
        factory = get_session_factory()
        async with factory() as session:
            written = await store_matrix(session, sid, rows)
            await session.commit()
            stored = (await session.exec(select(RouteVerdict).where(RouteVerdict.server_id == sid))).all()
            by_route = {r.route: r for r in stored}
            assert len(stored) == len(rows), "one row per route the cycle settled, and no more"
            assert by_route["images"].source == SOURCE_KNOWN_BY_VERSION
            assert by_route["images"].probed_at is None
            assert by_route["images"].authenticated is False
            assert by_route["embeddings"].source == SOURCE_ORIGIN_ANSWER
            assert by_route["embeddings"].probed_at == PROBED
            assert json.loads(written)["sources"] == {"images": SOURCE_KNOWN_BY_VERSION}
            assert await load_matrix(session, sid) == written

    asyncio.run(_run())


def test_a_shipped_verdict_carries_the_same_routing_authority_as_the_origin_s_word():
    """#330, maintainer's answer of 2026-11-04: "the point of the compatibility matrix is the aid routing
    and queuing so requests are only dispatched to what can handle it." A `known-by-version` `unsupported`
    therefore rules its host out exactly as an `origin-answer` one does — the table is scoped to the family
    *and* the version band it was measured at, and *Refresh models* ignores it and asks (#329's scope 6).
    The source is still reported, because the two facts need different next actions from an operator."""
    shipped = matrix_json({"embeddings": UNSUPPORTED}, {}, authenticated=True, probed_at=None,
                          sources={"embeddings": SOURCE_KNOWN_BY_VERSION})
    assert route_proven_absent(shipped, "/v1/embeddings") is True, \
        "a shipped claim is a claim about routing now (#330)"
    assert route_absence_source(shipped, "/v1/embeddings") == SOURCE_KNOWN_BY_VERSION, \
        "the refusal has to be able to say who said it (#330's scope 7)"
    answered = matrix_json({"embeddings": UNSUPPORTED}, {"embeddings": ["post_404"]},
                           authenticated=True, probed_at=None,
                           sources={"embeddings": SOURCE_ORIGIN_ANSWER})
    assert route_proven_absent(answered, "/v1/embeddings") is True, "the origin's own word rules out too"
    assert route_absence_source(answered, "/v1/embeddings") == SOURCE_ORIGIN_ANSWER


def test_a_native_read_inference_still_stops_nothing():
    """#317's tier rule, which #330 kept for native reads: an inference read off a native endpoint is a
    fact about *this* machine's models, not about a route, so it may cancel a probe and rank a candidate
    but never removes a host. Nothing writes this source yet — that is why the authority list is written
    against the source name rather than inferred from the verdict word."""
    inferred = matrix_json({"embeddings": UNSUPPORTED}, {"embeddings": ["native_capabilities"]},
                           authenticated=True, probed_at=None,
                           sources={"embeddings": "native-read"})
    assert route_proven_absent(inferred, "/v1/embeddings") is False, \
        "tier 1 may cancel a probe and rank, never remove (#317, kept by #330)"
    assert route_absence_source(inferred, "/v1/embeddings") is None
    # A source this build does not name proves nothing either (#66's rule for an unknown value).
    unknown = matrix_json({"embeddings": UNSUPPORTED}, {}, authenticated=True, probed_at=None,
                          sources={"embeddings": "learned-from-somewhere-else"})
    assert route_proven_absent(unknown, "/v1/embeddings") is False
    # The word alone never rules anything out: `supported` and `unmeasured` are dispatched whatever
    # their source says.
    for verdict in (SUPPORTED, UNMEASURED):
        for source in (SOURCE_ORIGIN_ANSWER, SOURCE_KNOWN_BY_VERSION, "native-read"):
            blob = matrix_json({"embeddings": verdict}, {}, authenticated=True, probed_at=None,
                               sources={"embeddings": source})
            assert route_proven_absent(blob, "/v1/embeddings") is False, (verdict, source)


def test_a_shipped_verdict_is_labelled_as_one_where_an_operator_reads_it():
    """Scope 6: an assumption is visibly an assumption. The suffix, the tooltip's first sentence, and the
    settings sentence naming the routes have to say *this was not measured here* — the two verdict words
    are the same, so the only difference an operator can see is the wording."""
    document = matrix_json(
        {"images": UNSUPPORTED, "embeddings": SUPPORTED},
        {"embeddings": ["post_400"]},
        authenticated=True, probed_at=PROBED,
        sources={"images": SOURCE_KNOWN_BY_VERSION, "embeddings": SOURCE_ORIGIN_ANSWER},
    )
    view = matrix_view(document)
    labels = {b["label"]: b["title"] for b in view["badges"]}
    assert "no images (known)" in labels and "embeddings" in labels, labels.keys()
    assert "Nothing was asked of this engine" in labels["no images (known)"]
    assert "#330" in labels["no images (known)"], \
        "the tooltip has to say this verdict decides routing, not only that it was never asked"
    assert "routing does act on it" in " ".join(labels["no images (known)"].split())
    assert "battery on mock-host" not in labels["embeddings"], "an origin's verdict keeps its own evidence"
    assert view["sources"]["images"] == SOURCE_KNOWN_BY_VERSION
    assert view["sources"]["embeddings"] == SOURCE_ORIGIN_ANSWER
    assert "support matrix shipped with this router" in view["note"] and "images" in view["note"]
    assert "routing does act on them" in " ".join(view["note"].split()), \
        "#330 gave these verdicts authority, so the settings copy must say so beside the refresh that " \
        "replaces them"


def test_the_payload_says_who_decided_each_verdict_of_a_shared_server():
    """A caller reading `route_matrix` cannot tell an engine's refusal from a shipped assumption, so the
    payload reports both maps over the same keys (#329) — including on a shared server's detail read.

    The cycle here is the shape #329 actually produces: the battery asked eight surfaces and the shipped
    table settled the ninth, so eight rows say `origin-answer` and one says `known-by-version`.
    """
    async def _run():
        sid = await _bare_server()
        rows = _probed({name: SUPPORTED for name in ROUTE_NAMES if name != "images"})
        rows["images"] = VerdictRow(
            verdict=UNSUPPORTED, signals=("battery on mock-host, 9.9.9, 2026-11-03",),
            source=SOURCE_KNOWN_BY_VERSION, probed_at=None, authenticated=True,
        )
        factory = get_session_factory()
        async with factory() as session:
            await store_matrix(session, sid, rows)
            await session.commit()
        return sid

    sid = asyncio.run(_run())
    with TestClient(router_app) as client:
        _login(client)
        body = client.get(f"/admin/api/v1/servers/{sid}").json()
        assert body["route_matrix"]["images"] == UNSUPPORTED
        assert body["route_matrix_sources"] == dict(
            dict.fromkeys(ROUTE_NAMES, SOURCE_ORIGIN_ANSWER), images=SOURCE_KNOWN_BY_VERSION
        )
        assert set(body["route_matrix_sources"]) == set(body["route_matrix"]), \
            "the two maps a caller reads together have to name the same routes"


def test_the_battery_dials_only_the_routes_the_table_has_settled():
    """#329's saving, measured against the origin rather than asserted about it: a settled route gets no
    `OPTIONS`, no `POST`, and no control `POST` on a door whose every surface is settled, so a family the
    table answers completely costs this battery nothing at all."""
    async def _run():
        calls: dict[str, int] = {}
        app = _validating_origin()

        async def _counting(request: Request, call_next):
            key = f"{request.method} {request.url.path}"
            calls[key] = calls.get(key, 0) + 1
            return await call_next(request)

        app.middleware("http")(_counting)
        live = await _start(app)
        port = live.port
        try:
            clients = {door: httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}")
                       for door in (OPENAI, ANTHROPIC)}
            try:
                settled = await detect_routes(
                    clients, authenticated=False, skip_routes=ROUTE_NAMES)
                assert settled == ({} or {}, {}), "a settled route gets no entry, not `unmeasured`"
                assert settled[0] == {} and settled[1] == {}
                assert calls == {}, f"the whole battery spent {calls}"

                calls.clear()
                verdicts, signals = await detect_routes(
                    clients, authenticated=False, skip_routes=("images", "moderations"))
                assert set(verdicts) == set(ROUTE_NAMES) - {"images", "moderations"}
                assert set(signals) == set(verdicts)
                assert calls.get("OPTIONS /v1/images/generations", 0) == 0
                assert calls.get("POST /v1/images/generations", 0) == 0
                assert calls.get("POST /v1/completions", 0) == 1 and \
                    calls.get("OPTIONS /v1/completions", 0) == 1
                assert calls.get(f"POST {PROBE_CONTROL_PATH}", 0) == 2, "both doors still corroborated"
            finally:
                for client in clients.values():
                    await client.aclose()
        finally:
            await _shutdown(live)

    asyncio.run(_run())


# --------------------------------------------------------------------------- the revision (#332)
def _verdict_revision():
    """The #332 revision as a module, so its own `upgrade()`/`downgrade()` can run over a real file."""
    spec = importlib.util.spec_from_file_location(
        "route_verdict_migration",
        str(REPO / "packages" / "router" / "alembic" / "versions" / VERDICT_REVISION_FILE),
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _columns(engine, table: str) -> set[str]:
    with engine.connect() as conn:
        return {c["name"] for c in sa.inspect(conn).get_columns(table)}


def _indexes(engine, table: str) -> set[str]:
    with engine.connect() as conn:
        return {i["name"] for i in sa.inspect(conn).get_indexes(table)}


def _tables(engine) -> set[str]:
    with engine.connect() as conn:
        return {n.lower() for n in sa.inspect(conn).get_table_names()}


def _stamp_of(value: str) -> datetime:
    """A stored DATETIME read back as UTC: SQLite holds no offset, and `models.utcnow` documents that
    a naive column value means UTC."""
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _rows(engine) -> list[tuple]:
    with engine.connect() as conn:
        return list(conn.execute(sa.text(
            "SELECT server_id, route, verdict, signals_json, probed_at, authenticated, source "
            "FROM route_verdict ORDER BY server_id, route"
        )))


def _documents(engine) -> dict[int, str]:
    with engine.connect() as conn:
        return {
            int(row[0]): str(row[1])
            for row in conn.execute(sa.text("SELECT id, route_matrix_json FROM server ORDER BY id"))
        }


def test_the_revision_backfills_rows_from_the_document_and_a_downgrade_rebuilds_it(tmp_path):
    """The data half of #332, driven through Alembic's own operations over a real SQLite file.

    Three servers, because each is a different claim the upgrade has to get right:

    * a probed matrix becomes one row per route and comes back **byte-identical** on the way down — the
      document is what the card, the REST payload and dispatch parse, so a round trip that rewrites it
      would change what an operator sees without any code changing;
    * an empty document is *never probed*: it produces no rows and, on the way down, `{}` again, so an
      unprobed engine is not upgraded into a row of `unmeasured` claims (#239's rule for protocols);
    * a corrupt document produces nothing rather than a guessed set (#66's rule for a fact that cannot
      be read), and the server keeps its other columns — the batched ALTER copies the table.

    The upgrade then runs a second time over the downgraded file, because #257's helpers exist to make
    that repeat safe rather than fatal.
    """
    probed = matrix_json(
        {"embeddings": SUPPORTED, "images": UNSUPPORTED},
        {"embeddings": ["post_400", "options_405", "extra_name", "another"]},
        authenticated=False,
        probed_at=PROBED,
    )
    legacy = Table(
        "server", MetaData(),
        Column("id", Integer, primary_key=True),
        Column("name", String, nullable=False),
        Column("route_matrix_json", Text, nullable=False),
    )
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'verdicts.db'}")
    with engine.begin() as conn:
        conn.execute(CreateTable(legacy))
        conn.execute(legacy.insert().values([
            {"id": 1, "name": "probed", "route_matrix_json": probed},
            {"id": 2, "name": "never-probed", "route_matrix_json": "{}"},
            {"id": 3, "name": "corrupt", "route_matrix_json": "not json"},
        ]))

    module = _verdict_revision()
    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()

    assert "route_matrix_json" not in _columns(engine, "server"), "the column the rows came from survived"
    assert _columns(engine, "server") >= {"id", "name"}, "the batched copy lost another column"
    assert "ix_route_verdict_route_server" in _indexes(engine, "route_verdict"), \
        "dispatch's read (#332 scope 4) needs route first, then server"

    rows = _rows(engine)
    assert {r[0] for r in rows} == {1}, "an empty or unreadable document must create no rows"
    assert len(rows) == len(ROUTE_NAMES), "one row per route the document held"
    by_route = {str(r[1]): r for r in rows}
    assert by_route["embeddings"][2] == SUPPORTED and by_route["images"][2] == UNSUPPORTED
    assert json.loads(by_route["embeddings"][3]) == ["another", "extra_name", "options_405"], \
        "evidence names are stored sorted, as the module writes them — and the document was already " \
        "capped at MAX_SIGNALS_PER_ROUTE, which the backfill carries rather than re-widening"
    assert all(int(r[5]) == 0 for r in rows), "the document said unkeyed, so every row says so"
    assert json.loads(by_route["images"][3]) == [], "a route the document gave no evidence for keeps none"
    assert all(str(r[6]) == SOURCE_ORIGIN_ANSWER for r in rows), "#329's column, prefilled today"
    assert _stamp_of(str(by_route["embeddings"][4])) == PROBED, "the probe stamp reached the rows"

    # The reverse: a real reversal, not data loss.
    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        conn.commit()

    documents = _documents(engine)
    assert documents[1] == probed, "the document rebuilt from rows is not the one the column held"
    assert documents[2] == "{}" and documents[3] == "{}", "never-probed came back as never-probed"
    assert "route_verdict" not in _tables(engine), "the downgrade left the table behind"

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()
    assert len(_rows(engine)) == len(ROUTE_NAMES), "the same climb a second time does not carry the rows"
    engine.dispose()


def test_the_revision_is_safe_on_a_database_that_never_held_the_column(tmp_path):
    """A file that never went through #197 — a hand-made schema, or one `create_all` forward-filled —
    upgrades to an empty table rather than failing on a SELECT of a column that is not there (#257)."""
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'no-column.db'}")
    minimal = Table(
        "server", MetaData(),
        Column("id", Integer, primary_key=True),
        Column("name", String, nullable=False),
    )
    with engine.begin() as conn:
        conn.execute(CreateTable(minimal))
        conn.execute(minimal.insert().values(id=7, name="never-had-it"))

    module = _verdict_revision()
    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()

    assert _rows(engine) == []
    assert "ix_route_verdict_route_server" in _indexes(engine, "route_verdict")
    engine.dispose()


def test_discovery_proves_the_matrix_without_touching_a_model():
    """The whole battery on a real fingerprint cycle: every route answered, one request per probe path,
    and `/v1/chat/completions` never posted to (#192's inference-free rule, one dimension wider)."""
    from buncha_ai.proxy.discovery import discover_server

    async def _run():
        seen: list[tuple[str, dict]] = []
        live, sid, calls = await _serve(_validating_origin(seen, load_state="loaded"))
        try:
            with capture_logs() as events:
                assert await discover_server(sid)
            raw = await _load(sid)
            assert stored_matrix(raw) == dict.fromkeys(ROUTE_NAMES, SUPPORTED), stored_matrix(raw)
            assert matrix_authenticated(raw) is False and matrix_probed_at(raw) is not None
            assert calls.get("POST /v1/chat/completions", 0) == 0, calls
            for route in ROUTES:
                # `/v1/embeddings` is also asked by #64's door-capability probe, so that one path
                # legitimately carries a second POST. Nothing else is asked twice.
                expected = 2 if route.path == "/v1/embeddings" else 1
                assert calls.get(f"POST {route.path}", 0) == expected, calls
            # #310: this cycle's native load-state read reports `demo-model` loaded, so the battery
            # names it and the reply comes from the route's schema instead of from model resolution.
            # Naming a *resident* id is the whole rule — a cold one would be loaded by the act of
            # naming it — and #64's door-capability probe keeps its empty body on purpose, which is
            # why `/v1/embeddings` and the control path each carry one body of each shape.
            named = {PROBE_MODEL_FIELD: PROBE_MODEL}
            for route in ROUTES:
                bodies = _bodies(seen, route.path)
                assert named in bodies, (route.path, bodies)
            assert named in _bodies(seen, PROBE_CONTROL_PATH), _bodies(seen, PROBE_CONTROL_PATH)
            assert _bodies(seen, "/v1/embeddings").count({}) == 1, _bodies(seen, "/v1/embeddings")
            assert all(body == {} for path, body in seen
                       if path not in {r.path for r in ROUTES} | {PROBE_CONTROL_PATH}), seen[:4]
            assert not {key for _p, body in seen for key in body} - {PROBE_MODEL_FIELD}, seen[:4]
            probe = [e for e in events if e.get("event") == "discovery_route_matrix"]
            assert len(probe) == 1
            assert probe[0]["verdicts"] == dict.fromkeys(ROUTE_NAMES, SUPPORTED)
            assert probe[0]["authenticated"] is False
            assert probe[0]["probe_model"] == PROBE_MODEL, "the log has to say what it named"
            assert probe[0]["signals"]["embeddings"], "the log has to carry the evidence too"
        finally:
            await _shutdown(live)

    asyncio.run(_run())


def test_an_ordinary_health_cycle_leaves_the_matrix_alone():
    """The cadence contract, copied from #192: the battery rides the fingerprint gate, so a steady
    server keeps its verdicts and no badge flickers between two health cycles. No TTL is involved."""
    from buncha_ai.proxy.discovery import discover_server

    async def _run():
        live, sid, calls = await _serve(_validating_origin())
        speech = "/v1/audio/speech"  # a path only this battery asks about
        try:
            assert await discover_server(sid)
            probed = calls.get(f"POST {speech}", 0)
            assert probed == 1

            # A sentinel written through the matrix's own writer, standing in for a stored answer: an
            # ordinary health cycle must leave the rows exactly as they are, including their stamp.
            await _store(sid, {"embeddings": UNSUPPORTED}, {}, authenticated=True, probed_at=PROBED)

            assert await discover_server(sid)
            assert calls.get(f"POST {speech}", 0) == probed, "the battery did not run again"
            sentinel = await _load(sid)
            assert stored_matrix(sentinel)["embeddings"] == UNSUPPORTED, \
                "the sentinel stands in for a stored answer and an ordinary cycle must not rewrite it"
            assert matrix_probed_at(sentinel) == PROBED.isoformat(), "and it must not re-stamp it either"

            # A forced re-probe is the only thing that re-derives it — and it replaces every row, so a
            # route the origin has since dropped cannot keep a stale `supported`.
            assert await discover_server(sid, force_reprobe=True)
            assert calls.get(f"POST {speech}", 0) == probed + 1
            assert stored_matrix(await _load(sid)) == dict.fromkeys(ROUTE_NAMES, SUPPORTED)
            assert matrix_authenticated(await _load(sid)) is False
        finally:
            await _shutdown(live)

    asyncio.run(_run())


def test_a_nested_router_is_never_probed_for_routes():
    """#139's skip applies to this battery too: a nested router's models route through the outer
    router's OpenAI surface, so probing its other paths would claim routes nobody dispatches to.

    The upstream is #139's own mock, imported rather than re-approximated: the fingerprint signals are
    the contract between the two tests, and a second hand-written router shape would drift.
    """
    from buncha_ai.proxy.discovery import discover_server

    async def _run():
        live, sid, calls = await _serve(nr._router_upstream_app())
        try:
            with capture_logs() as events:
                assert not await discover_server(sid), "a refused nesting reports a failed discovery"
            assert (await _row(sid)).engine_type == EngineType.llm_router.value
            assert [e for e in events if e.get("event") == "discovery_nested_router"]
            assert await _load(sid) == "{}", "the battery must not have run"
            assert calls.get("POST /v1/embeddings", 0) == 0, calls
            assert not [e for e in events if e.get("event") == "discovery_route_matrix"]
        finally:
            await _shutdown(live)

    asyncio.run(_run())


# --------------------------------------------------------------------------- the admin surface
def _free_upstream(upstream_app: FastAPI) -> live_uvicorn.Live:
    """The upstream on its own daemon-thread loop, for a test whose surface is the synchronous
    `TestClient`. The port is the one uvicorn bound (#939)."""
    return live_uvicorn.start_blocking(upstream_app)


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
    upstream = _free_upstream(_validating_origin())
    port = upstream.port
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
        live_uvicorn.stop_blocking(upstream)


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
    upstream = _free_upstream(_absent_everywhere_origin())
    port = upstream.port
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
        live_uvicorn.stop_blocking(upstream)


def test_the_guides_state_the_matrix_its_verdicts_and_the_no_pin_rule():
    guide = (REPO / "docs" / "admin-api.md").read_text()
    assert "`route_matrix`" in guide and "`route_matrix_evidence`" in guide
    assert "badge row" in guide, "the card's read-only view is undocumented"
    assert "unmeasured" in guide and "supported" in guide and "unsupported" in guide
    assert "`config_server_route_matrix_ignored`" in guide
    # #310's two signals: the guide has to name the body the probe sends and the reply it can read.
    # Sentences here wrap, so compare flat rather than line by line.
    flat = " ".join(guide.split())
    assert "<a loaded model>" in guide, "the guide still says the probe names any advertised model"
    assert "never spend a load" in flat, "the reason the probe names only a resident model is undocumented"
    assert "`self_naming_200_rejection`" in guide, "LM Studio's proven negative is undocumented"
    assert "No models loaded" in flat, "the model-refusal rule is undocumented"


    mcp = (REPO / "docs" / "mcp.md").read_text()
    assert "`route_matrix`" in mcp, "the agent-facing surface still lists only the protocol set"

    api = (REPO / "docs" / "api.md").read_text()
    assert "route matrix" in api.lower(), "the client guide never says who decides a route's support"
    # #311: dispatch now reads the column, so both guides have to carry the consequence — the admin guide
    # that a verdict can stop a spend, and the client guide the refusal it produces (servers named, and
    # the refresh that undoes a stale verdict). Wrapped prose, so compare flat.
    assert "#311" in guide, "the admin guide still says routing does not read the matrix"
    assert "Refresh models" in api, "the client guide omits the action that fixes a stale verdict"
    assert "route probe found no such route" in " ".join(api.split()), \
        "the refusal wording #311 answers with is undocumented"
    # #327 turned that read into an eligibility exclusion, and the half a reader most often gets wrong is
    # the exemption: naming a machine still sends the request there. Both guides have to carry the change
    # and the exemption, or the prose keeps describing #311's pass-over as the rule. Wrapped text, so
    # compare flat.
    api_flat = " ".join(api.split())
    assert "#327" in guide and "#327" in api_flat, "neither guide says a proven-absent route excludes"
    assert "names the machine" in api_flat, "the named-machine exemption is undocumented"
    assert "pin_ttl_s" in guide, "the guide does not say the router's own pin is not an exemption"

    security = (REPO / "docs" / "security.md").read_text()
    assert "route matrix" in security.lower() or "route_matrix" in security
    # #310 rewrote this guide's "no `model` key" claim: the body does carry one, and the safety promise
    # is that it names a model the engine has already loaded. Wrapped prose, so compare flat.
    assert "already loaded" in " ".join(security.split()), \
        "the security guide still claims the probe sends no model key"


# --------------------------------------------------------------------------- routing's read (#327)
def test_dispatch_reads_only_a_proven_absent_verdict_for_the_route_it_is_asking_for():
    """#311: routing's one question about the column, and the answers that all mean "not proven absent"."""
    absent = matrix_json({"embeddings": UNSUPPORTED}, {"embeddings": ["post_404"]},
                         authenticated=True, probed_at=None)
    assert route_proven_absent(absent, "/v1/embeddings") is True
    # A path the battery has no row for is not evidence of anything — the chat floor, the Messages route,
    # realtime, and anything outside the router's own route table. #197's registry is closed, and a chat
    # request is proven by construction (the battery only runs when `/v1/models` answered).
    for unrouted in ("/v1/chat/completions", "/v1/messages", "/v1/realtime", "/v1/batches"):
        assert route_proven_absent(absent, unrouted) is False, unrouted
    # The two other words are dispatched exactly as before: a supported route obviously stays eligible, and
    # an undecided one is not a refusal (#239's rule).
    for verdict in (SUPPORTED, UNMEASURED):
        blob = matrix_json({"embeddings": verdict}, {}, authenticated=True, probed_at=None)
        assert route_proven_absent(blob, "/v1/embeddings") is False, verdict


def test_a_verdict_recorded_without_the_engine_key_still_stops_a_dispatch_paying_for_it():
    """#319, maintainer's answer of 2026-11-04: trust follows how the server is configured, not what a
    credential could reveal. An engine reached with no key is the engine the router routes to, so its
    agreeing `404` pair is a true statement about the surface the router can use."""
    absent = matrix_json({"embeddings": UNSUPPORTED}, {"embeddings": ["post_404"]},
                         authenticated=False, probed_at=None)
    assert route_proven_absent(absent, "/v1/embeddings") is True, \
        "an unkeyed battery's proven absence is still an absence (#319)"
    assert matrix_authenticated(absent) is False, \
        "the flag keeps reporting the battery's shape, which is what the card needs (comment 4925)"
    # An unmeasured word stays inert whatever the key says (#239): a battery that could not read a route
    # has said nothing about it, keyed or not.
    for verdict in (SUPPORTED, UNMEASURED):
        blob = matrix_json({"embeddings": verdict}, {}, authenticated=False, probed_at=None)
        assert route_proven_absent(blob, "/v1/embeddings") is False, verdict
    # Nothing has ever run: `null` rather than False, and equally inert. So is a corrupt blob, which
    # reads as never-probed rather than as anything about the engine.
    for raw in (None, "", "{}", "not json", "[1,2]"):
        assert route_proven_absent(raw, "/v1/embeddings") is False, raw


def test_the_refusal_names_the_servers_the_probe_ruled_out_and_the_refresh_that_fixes_it():
    """A machine that stops taking a route with no explanation reads as a bug, so the message carries the
    verdict's source and the operator's fix (#311)."""
    message = absent_route_refusal("/v1/embeddings for model 'apoc/bge'", ["box-d-omlx"])
    assert message.startswith("No authorized server implements /v1/embeddings for model 'apoc/bge'.")
    assert "box-d-omlx" in message, "the operator has to know which server went quiet"
    assert "Refresh models" in message, "a stale verdict needs the action, not just the fact"
    # Names collapse and sort, so the same server twice reads as one, and the order is stable for a test
    # or a client config that compares messages.
    assert "box-d-omlx, strata" in absent_route_refusal("/v1/x", ["strata", "box-d-omlx", "strata"])
    # #330's second kind of exclusion says who ruled the host out, because a caller told the same sentence
    # as an engine's own refusal would go looking for an engine bug that was never asked about.
    shipped = absent_route_refusal("/v1/x", [], ["box-b"])
    assert "route probe found no such route" not in shipped
    assert "shipped support matrix" in shipped and "box-b" in shipped
    assert "rather than an answer from them" in shipped and "Refresh models" in shipped
    # A fleet with both kinds names both, in the two clauses, and still ends on the one action that fixes
    # either (#330's scope 7).
    both = absent_route_refusal("/v1/x", ["box-d-omlx"], ["box-b"])
    assert "The route probe found no such route on box-d-omlx" in both
    assert "shipped support matrix (#329) says no such route for box-b" in both
    assert both.count("Refresh models") == 1


def test_the_matrix_keeps_one_writer_now_that_routing_reads_it():
    """#311 adds a reader and must add no writer: `route_matrix.py` is the only place that constructs a
    verdict row, so a dispatch that skips a candidate cannot quietly rewrite a verdict (#239's rule, which
    #332's move to rows has to keep guarding).

    The guard used to grep for the column assignment. Now it greps for the row type, with two things it
    deliberately does not count: the class definition in `models.py`, and `admin/cascade.py`'s delete on a
    tombstone — a server that stops existing keeps no routing memory, which is a disappearance rather than
    a write. The second half of this test pins that the delete is still there, so the exclusion cannot be
    a blind spot for a writer that deletes and then writes.
    """
    def constructs(path: Path) -> bool:
        return any(
            "RouteVerdict(" in line and not line.lstrip().startswith("class ")
            for line in path.read_text().splitlines()
        )

    writers = sorted(
        str(path.relative_to(REPO))
        for path in (REPO / "packages" / "router" / "src" / "buncha_ai").rglob("*.py")
        if constructs(path)
    )
    assert writers == ["packages/router/src/buncha_ai/proxy/route_matrix.py"], writers
    cascade = (REPO / "packages" / "router" / "src" / "buncha_ai" / "admin" / "cascade.py").read_text()
    assert "RouteVerdict" in cascade, "a deleted server must keep no verdict rows (#299, #292)"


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
    verdicts = {"embeddings": SUPPORTED, "images": UNSUPPORTED}
    evidence = {
        "embeddings": ["post_400", "options_405", "validation_names_input"],
        "images": ["post_404", "route_absent_agreed_by_control"],
    }
    # What the card must render, stated as the document #332 reassembles from the rows the seed writes
    # below. Asserting against this rather than against the rows keeps the test about what an operator
    # sees, which is the point of scope 7: the same inputs, the same badge row, before and after the move.
    blob = matrix_json(verdicts, evidence, authenticated=False, probed_at=PROBED)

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
                engine_url=engine_url, share_scope=ShareScope.all,
            )
            blank = Server(
                owner_id=owner.id, name=blank_name, connect_mode=ConnectMode.direct,
                engine_url=engine_url, share_scope=ShareScope.all,
            )
            session.add(live)
            session.add(blank)
            await session.commit()
            await session.refresh(live)
            # Seeded through the matrix's own writer, because that is the only way verdict rows exist —
            # padded to the registry, because a battery that ran asked every route (#329).
            await store_matrix(
                session, live.id,
                probed_rows({**dict.fromkeys(ROUTE_NAMES, UNMEASURED), **verdicts}, evidence,
                            authenticated=False, probed_at=PROBED),
            )
            await session.commit()
            return live.id

    server_id = asyncio.run(_seed())

    async def _stored() -> str:
        factory = get_session_factory()
        async with factory() as session:
            return await load_matrix(session, server_id)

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
        assert "1 supported · 1 refused · 9 not measured" in probed
        assert "audio_speech" in probed and "count_tokens" in probed
        assert "not a refusal" in probed

        blank = _card(page, blank_name)
        assert ">routes not probed</span>" in blank
        assert "The route probe has never run" in blank
        assert 'class="tag tag-supported"' not in blank, "an absence must not badge as a verdict"

        # Nothing on the page writes the rows: no field, and a crafted POST binds to nothing (#239's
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
