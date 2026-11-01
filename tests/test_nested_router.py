"""Nested-router enforcement (#139): a server whose engine_url points at another LLM Router
is detected from the router's own surface and refused — unless the server explicitly opts in.

A router upstream answers OpenAI ``/v1/models`` like any hosted engine, so the fingerprint
chain alone would fall through every engine probe to the ``openai`` floor and the outer
router would happily index the inner one's ``server/model`` ids — nested queues and
timeouts, doubled health checks, model-name collisions. A router gate therefore runs
*before* the engine chain inside ``fingerprint_engine``: the admin-API namespace (the one
conclusive signal), the unauthenticated admin gate, the exact ``/healthz``+``/readyz`` pair
and namespaced model ids — weak signals need a second to corroborate, so hosted engines
with HF-style ids are never refused. A refused server caches the ``llm_router`` badge (the
UI can say *why* it routes nothing), loses its cached models to tombstones, and is held
degraded; only ``allow_nested_router`` routes it, as advertised.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import threading
import time
import uuid
from pathlib import Path

import uvicorn
from fastapi import APIRouter, FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select
from structlog.testing import capture_logs

from llm_router.db import get_engine, get_session_factory
from llm_router.logging_config import configure_logging
from llm_router.main import app as router_app
from llm_router.models import (
    ConnectMode,
    EngineType,
    ModelStatus,
    Server,
    ServerModel,
    ServerStatus,
    ShareScope,
    User,
)
from llm_router.proxy.discovery import (
    NESTED_ALLOWED,
    NESTED_ALLOWED_NOTICE,
    NESTED_REFUSED,
    NESTED_REFUSED_NOTICE,
    discover_server,
    nested_router_notice,
    nested_router_verdict,
)
from llm_router.security import hash_password

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]


# --------------------------------------------------------------------------- mock upstreams
def _router_upstream_app() -> FastAPI:
    """An endpoint shaped like *this* router: the admin API with its 401 gate (also visible
    in the served OpenAPI schema), the exact liveness pair, and namespaced model ids whose
    ``owned_by`` values collide with real engine-family names — the trap that makes the
    detect-before-fingerprint order load-bearing."""
    app = FastAPI(title="LLM Router", version="0.1.0")

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [
            {"id": "gpu1/qwen3.5", "object": "model", "owned_by": "vllm"},
            {"id": "gpu2/tinyllama", "object": "model", "owned_by": "ollama"},
        ]}

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz():
        return {"status": "ready"}

    admin = APIRouter(prefix="/admin/api/v1")

    @admin.get("/me")
    async def me():
        return JSONResponse({"detail": "Authentication required"}, status_code=401)

    app.include_router(admin)
    return app


def _hidden_docs_router_app() -> FastAPI:
    """A router deployment with its FastAPI docs surface disabled and no admin route answered:
    the health pair — in its 503 ``draining`` spelling — and the namespaced ids must
    corroborate for the verdict (two weak signals, no conclusive one)."""
    app = FastAPI(title="Hidden Router", version="0.1.0", docs_url=None, redoc_url=None,
                  openapi_url=None)

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "edge/gemma", "object": "model", "owned_by": "edge"}]}

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz():
        return JSONResponse({"status": "draining"}, status_code=503)

    return app


def _key_gated_router_app() -> FastAPI:
    """The classic symptom: ``engine_url`` aims at a router whose OpenAI surface demands a
    client key (``sk-lr-…``), so ``/v1/models`` answers 401 to the keyless probe. The model
    probe fails, yet the fingerprint must still land on ``llm_router`` — "offline" alone
    would not explain why a perfectly reachable server never routes."""
    app = FastAPI(title="LLM Router", version="0.1.0")

    @app.get("/v1/models")
    async def models():
        return JSONResponse({"detail": "Invalid API key"}, status_code=401)

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz():
        return {"status": "ready"}

    admin = APIRouter(prefix="/admin/api/v1")

    @admin.get("/me")
    async def me():
        return JSONResponse({"detail": "Authentication required"}, status_code=401)

    app.include_router(admin)
    return app


def _hf_engine_app() -> FastAPI:
    """A hosted OpenAI-compatible engine advertising HF-style model ids: the namespaced-id
    signal alone must NOT be a verdict — one weak signal is exactly the false-positive shape
    #139 must tolerate."""
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [
            {"id": "microsoft/phi-3-mini", "object": "model", "owned_by": "hosted"},
            {"id": "openai/gpt-compat", "object": "model", "owned_by": "hosted"},
        ]}

    return app


def _health_pair_engine_app() -> FastAPI:
    """An engine that happens to expose ``/healthz``+``/readyz`` with exactly the router's
    payloads, but serves bare ids and has no admin namespace: the pair alone (one signal)
    keeps it an ordinary engine."""
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [
            {"id": "alpha", "object": "model", "owned_by": "custom"},
            {"id": "beta", "object": "model", "owned_by": "custom"},
        ]}

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz():
        return {"status": "ready"}

    return app


def _plain_engine_app() -> FastAPI:
    """The fixed endpoint: a plain OpenAI-compatible engine, bare ids, no router surface."""
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "phi", "object": "model", "owned_by": "custom"}]}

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
    raise RuntimeError(f"upstream on port {port} failed to start")


async def _shutdown(*pairs) -> None:
    for server, task in pairs:
        if server is not None:
            server.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5)
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass


async def _ensure_tables() -> None:
    """Create the schema for tests that use the DB without starting the router app."""
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)


async def _owner_id() -> int:
    """Ensure a user exists to own test servers (the bootstrap admin only exists once the
    router app has run, which these direct-DB tests skip). Seed the real bootstrap admin —
    `bootstrap_admin` skips creation once *any* user exists, so an ad-hoc placeholder here
    would leave server tests that start the app later in the session without an admin to
    log in as (their logins 401)."""
    await _ensure_tables()
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        if admin is not None and admin.id is not None:
            return admin.id
        user = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user.id


async def _mk_server(engine_url: str, *, allow_nested: bool = False,
                     seed_models: list[str] | None = None,
                     status: ServerStatus = ServerStatus.offline) -> int:
    """A fresh direct server pointed at ``engine_url``, optionally with cached models — the
    shape of a fleet that was already misconfigured (and possibly routing) before #139."""
    owner_id = await _owner_id()
    factory = get_session_factory()
    async with factory() as session:
        srv = Server(
            owner_id=owner_id, name=f"nested-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
            engine_url=engine_url, share_scope=ShareScope.owner, status=status,
            allow_nested_router=allow_nested,
        )
        session.add(srv)
        await session.commit()
        await session.refresh(srv)
        sid = srv.id
        for mid in seed_models or []:
            session.add(ServerModel(server_id=sid, model_id=mid, status=ModelStatus.ready))
        await session.commit()
    return sid


async def _facts(sid: int) -> dict:
    """The verdict facts: badge, version, status, and which model rows are live vs tombstoned."""
    factory = get_session_factory()
    async with factory() as session:
        s = await session.get(Server, sid)
        rows = (await session.exec(select(ServerModel).where(ServerModel.server_id == sid))).all()
        return {
            "status": s.status, "engine": s.engine_type, "version": s.engine_version,
            "live": sorted(r.model_id for r in rows if r.deleted_at is None),
            "tombstoned": sorted(r.model_id for r in rows if r.deleted_at is not None),
        }


async def _refuse(app: FastAPI, **mk_kw) -> dict:
    """Point a fresh server at ``app``, run discovery twice — the second cycle decides from
    the cached fingerprint without re-probing — and return both verdicts plus the facts."""
    port = _free_port()
    server, task = await _start(app, port)
    try:
        sid = await _mk_server(f"http://127.0.0.1:{port}", **mk_kw)
        ok = await discover_server(sid)
        ok_cached = await discover_server(sid)
        return {"ok": ok, "ok_cached": ok_cached, **await _facts(sid)}
    finally:
        await _shutdown((server, task))


# --------------------------------------------------------------------------- enforcement
def test_router_upstream_is_refused_and_badged():
    """A healthy router upstream is still refused: nesting is unsupported, not a fault."""
    out = asyncio.run(_refuse(_router_upstream_app()))
    assert out["ok"] is False
    assert out["ok_cached"] is False  # later cycles refuse from the cache, without the probes
    assert out["engine"] == EngineType.llm_router.value
    assert out["version"] == "0.1.0"  # the upstream's own info.version doubles as the version
    assert out["status"] == ServerStatus.degraded  # held out of rotation, not flapping online
    assert out["live"] == []  # the nested server/model ids are never offered for routing
    assert out["tombstoned"] == []


def test_refusal_tombstones_models_cached_before_the_fix():
    """A server that was already routing the nesting when #139 landed: discovery tombs its
    cached rows (#88 semantics — kept for analytics) so the nesting stops being routable,
    and the degraded hold keeps it out of rotation."""
    out = asyncio.run(_refuse(
        _router_upstream_app(), seed_models=["gpu1/qwen3.5", "legacy/model"], status=ServerStatus.online,
    ))
    assert out["ok"] is False
    assert out["tombstoned"] == ["gpu1/qwen3.5", "legacy/model"]
    assert out["live"] == []
    assert out["status"] == ServerStatus.degraded
    assert out["engine"] == EngineType.llm_router.value


def test_composite_signals_detect_a_schema_hidden_router():
    """No OpenAPI schema, no answered admin route: the exact health pair (draining spelling)
    and namespaced ids corroborate each other — two weak signals are a verdict."""
    out = asyncio.run(_refuse(_hidden_docs_router_app()))
    assert out["ok"] is False
    assert out["engine"] == EngineType.llm_router.value
    assert out["status"] == ServerStatus.degraded


def test_router_upstream_without_a_client_key_is_still_flagged():
    """The classic symptom — the upstream refuses ``/v1/models`` because it wants its own
    client key — must still produce the ``llm_router`` badge and the degraded hold, even
    though the probe never got a model list."""
    out = asyncio.run(_refuse(_key_gated_router_app()))
    assert out["ok"] is False
    assert out["engine"] == EngineType.llm_router.value
    assert out["version"] == "0.1.0"
    assert out["status"] == ServerStatus.degraded
    assert out["live"] == []


def test_namespaced_ids_alone_are_not_a_verdict():
    """A hosted engine with legitimate HF-style model ids stays an engine: the router never
    advertises a bare id, but HF-style ids are not evidence of a router by themselves."""
    out = asyncio.run(_refuse(_hf_engine_app()))
    assert out["ok"] is True
    assert out["engine"] == EngineType.openai.value
    assert out["status"] == ServerStatus.online
    assert out["live"] == ["microsoft/phi-3-mini", "openai/gpt-compat"]


def test_health_pair_alone_is_not_a_verdict():
    """An engine copying the router's liveness pair verbatim stays an engine: one corroborating
    signal is not a verdict."""
    out = asyncio.run(_refuse(_health_pair_engine_app()))
    assert out["ok"] is True
    assert out["engine"] == EngineType.openai.value
    assert out["status"] == ServerStatus.online
    assert out["live"] == ["alpha", "beta"]


def test_explicit_override_routes_the_nesting():
    """``allow_nested_router`` is the operator's explicit word: the fingerprint is still
    ``llm_router`` (and the allowed nesting is logged), but the nested ids are recorded and
    the server goes online."""
    out = asyncio.run(_refuse(_router_upstream_app(), allow_nested=True))
    assert out["ok"] is True
    assert out["ok_cached"] is True
    assert out["engine"] == EngineType.llm_router.value
    assert out["status"] == ServerStatus.online
    assert out["live"] == ["gpu1/qwen3.5", "gpu2/tinyllama"]  # recorded exactly as advertised


def test_override_lifts_a_prior_refusal():
    """The operator path through the settings surface: a refused server starts routing as soon
    as the override is set on the row — the cached ``llm_router`` verdict stands, it is now
    honored instead of enforced."""
    async def flow() -> dict:
        port = _free_port()
        server, task = await _start(_router_upstream_app(), port)
        try:
            sid = await _mk_server(f"http://127.0.0.1:{port}")
            refused = not await discover_server(sid)
            factory = get_session_factory()
            async with factory() as session:
                srv = await session.get(Server, sid)
                srv.allow_nested_router = True  # what the settings form / REST PATCH applies
                session.add(srv)
                await session.commit()
            lifted = await discover_server(sid)
            return {"refused": refused, "lifted": lifted, **await _facts(sid)}
        finally:
            await _shutdown((server, task))

    out = asyncio.run(flow())
    assert out["refused"] is True
    assert out["lifted"] is True
    assert out["engine"] == EngineType.llm_router.value
    assert out["status"] == ServerStatus.online
    assert out["live"] == ["gpu1/qwen3.5", "gpu2/tinyllama"]


def test_url_fix_recovers_on_forced_reprobe():
    """Fixing the engine URL is the other operator path: the admin surface re-discovers with
    ``force_reprobe=True`` on a URL change (#139), which re-runs the router gate against the
    new endpoint, overwrites the stale ``llm_router`` cache, and restores normal flow."""
    async def flow() -> dict:
        bad_port, good_port = _free_port(), _free_port()
        srv1, t1 = await _start(_router_upstream_app(), bad_port)
        srv2, t2 = await _start(_plain_engine_app(), good_port)
        try:
            sid = await _mk_server(f"http://127.0.0.1:{bad_port}")
            refused = not await discover_server(sid)
            factory = get_session_factory()
            async with factory() as session:
                srv = await session.get(Server, sid)
                srv.engine_url = f"http://127.0.0.1:{good_port}"
                session.add(srv)
                await session.commit()
            ok = await discover_server(sid, force_reprobe=True)
            return {"refused": refused, "ok": ok, **await _facts(sid)}
        finally:
            await _shutdown((srv1, t1), (srv2, t2))

    out = asyncio.run(flow())
    assert out["refused"] is True
    assert out["ok"] is True
    assert out["engine"] == EngineType.openai.value  # the stale fingerprint is overwritten
    assert out["status"] == ServerStatus.online
    assert out["live"] == ["phi"]


# --------------------------------------------------------------------------- admin surfaces
# The operator half of #139: the override is a normal admin field everywhere — REST
# create/PATCH/GET, the servers page (engine badge + nesting verdict + the Connection
# settings checkbox), the register form, and the declarative config document. A flip on a
# *direct* server re-probes inside the same request (models back, status back), so the
# refused → allowed → refused round trip is visible in the very next response — and an
# edit that does not mention the flag never touches the verdict.

def _free_upstream(upstream_app: FastAPI) -> tuple[int, uvicorn.Server]:
    """Serve a mock upstream on a daemon thread: the admin tests drive the router with a
    synchronous TestClient, which owns its own event loop, so the upstream cannot reuse the
    task-based `_start` above."""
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
    """Cookie-session admin, same shape as the other page tests (the CSRF cookie arrives with
    the login page; the bootstrap admin itself is created on app startup / `_owner_id`)."""
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text


def _card_window(html: str, server_name: str) -> str:
    """Slice one live card out of the shared servers page (name → next card), like the page
    tests do, so assertions see *this* server's badges."""
    start = html.find(f"<strong>{server_name}</strong>")
    assert start != -1, f"{server_name} card missing"
    nxt = html.find('class="card server-card server-row"', start + 1)
    tomb = html.find('class="card server-card server-deleted"', start + 1)
    ends = [e for e in (nxt, tomb) if e != -1]
    return html[start:min(ends)] if ends else html[start:]


def _settings_form(name: str, engine_url: str, client: TestClient, **extra) -> dict:
    """The settings form's full contract (replace semantics), plus the #139 checkbox."""
    data = {
        "name": name, "engine_url": engine_url, "max_concurrent": "2",
        "node_type": "auto", "share_scope": "owner", "csrf_token": client.cookies.get("lr_csrf"),
    }
    data.update(extra)
    return data


def test_rest_override_round_trip_refused_allowed_refused():
    """The whole #139 REST contract in one pass: the create's eager probe refuses the nesting
    (badge + version + held degraded + zero models, `allow_nested_router: false`), opening
    the gate re-probes *in the PATCH* (models back exactly as advertised, online, routable),
    an unrelated PATCH leaves the flag standing, and closing it re-refuses in the PATCH."""
    port, upstream = _free_upstream(_router_upstream_app())
    name = f"nest-rest-{uuid.uuid4().hex[:8]}"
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
            sid = body["id"]
            assert body["allow_nested_router"] is False
            assert body["engine_type"] == EngineType.llm_router.value
            assert body["engine_version"] == "0.1.0"
            assert body["status"] == ServerStatus.degraded.value
            assert body["model_count"] == 0
            assert body["routable"] is False

            opened = client.patch(
                f"/admin/api/v1/servers/{sid}", json={"allow_nested_router": True}
            )
            assert opened.status_code == 200, opened.text
            body = opened.json()
            assert body["allow_nested_router"] is True
            assert body["engine_type"] == EngineType.llm_router.value  # the verdict stands — honored now
            assert body["status"] == ServerStatus.online.value
            assert body["model_count"] == 2  # gpu1/qwen3.5 + gpu2/tinyllama, exactly as advertised
            assert body["routable"] is True

            untouched = client.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 3})
            assert untouched.status_code == 200, untouched.text
            assert untouched.json()["allow_nested_router"] is True
            assert untouched.json()["status"] == ServerStatus.online.value

            closed = client.patch(
                f"/admin/api/v1/servers/{sid}", json={"allow_nested_router": False}
            )
            assert closed.status_code == 200, closed.text
            body = closed.json()
            assert body["allow_nested_router"] is False
            assert body["status"] == ServerStatus.degraded.value
            assert body["model_count"] == 0  # the nested ids are tombstoned again
            assert body["routable"] is False
    finally:
        upstream.should_exit = True


def test_servers_page_badges_the_refusal_and_the_settings_checkbox_lifts_it():
    """The card says *why* a server routes nothing (`engine: LLM Router` + verdict tag +
    unreachable status), and the Connection settings checkbox decides the verdict: checked
    saves re-probe the direct server to online (and the box renders checked); a save without
    the box re-closes the gate — replace semantics like the #98 box."""
    port, upstream = _free_upstream(_router_upstream_app())
    name = f"nest-page-{uuid.uuid4().hex[:8]}"
    try:
        with TestClient(router_app) as client:
            _login(client)
            created = client.post(
                "/admin/api/v1/servers",
                json={"name": name, "connect_mode": "direct",
                      "engine_url": f"http://127.0.0.1:{port}", "max_concurrent": 2},
            )
            assert created.status_code == 201, created.text
            sid = created.json()["id"]
            engine_url = created.json()["engine_url"]

            card = _card_window(client.get("/servers").text, name)
            assert "engine: LLM Router" in card
            assert "nested router: refused" in card
            assert 'class="status status-degraded"' in card
            assert "0 model(s)" in card  # the refusal is self-explaining at a glance
            assert 'name="allow_nested_router"' in card  # the opt-in lives in Connection
            assert not re.search(r'name="allow_nested_router"[^>]*checked', card)

            client.get("/servers")  # land the CSRF cookie
            saved = client.post(
                f"/servers/{sid}",
                data=_settings_form(name, engine_url, client, allow_nested_router="true"),
                follow_redirects=False,
            )
            assert saved.status_code == 303, saved.text

            card = _card_window(client.get("/servers").text, name)
            assert "nested router: allowed" in card
            assert 'class="status status-online"' in card  # the flip re-probed on the spot
            assert "2 model(s)" in card
            checked = re.search(r'name="allow_nested_router"[^>]*checked', card)
            assert checked, "the settings checkbox did not render checked"

            client.get("/servers")
            saved = client.post(
                f"/servers/{sid}", data=_settings_form(name, engine_url, client),
                follow_redirects=False,
            )
            assert saved.status_code == 303, saved.text
            card = _card_window(client.get("/servers").text, name)
            assert "nested router: refused" in card
            assert 'class="status status-degraded"' in card
            assert "0 model(s)" in card
    finally:
        upstream.should_exit = True


def test_register_form_checkbox_creates_an_allowed_nested_server():
    """The opt-in also exists at registration: with the box ticked, the create-time eager
    probe records the nested ids exactly as advertised and the server comes up online and
    routable instead of refused."""
    port, upstream = _free_upstream(_router_upstream_app())
    name = f"nest-reg-{uuid.uuid4().hex[:8]}"
    try:
        with TestClient(router_app) as client:
            _login(client)
            client.get("/servers")  # CSRF cookie
            registered = client.post(
                "/servers",
                data={"name": name, "connect_mode": "direct",
                      "engine_url": f"http://127.0.0.1:{port}",
                      "allow_nested_router": "true",
                      "csrf_token": client.cookies.get("lr_csrf")},
                follow_redirects=False,
            )
            assert registered.status_code in (200, 303), registered.text

            html = client.get("/servers").text
            card = _card_window(html, name)
            assert "engine: LLM Router" in card
            assert "nested router: allowed" in card
            assert 'class="status status-online"' in card
            assert "2 model(s)" in card  # the eager probe recorded both advertised ids
            assert "gpu1/qwen3.5" in card
    finally:
        upstream.should_exit = True


def test_config_document_round_trips_the_nested_override():
    """`allow_nested_router` is part of what a declared fleet means: the export always carries
    it, an import applies a present key declaratively (the flag then honors on the next
    discovery cycle), and a pre-#139 entry without the key leaves the server's flag untouched."""
    name = f"nest-cfg-{uuid.uuid4().hex[:8]}"
    with TestClient(router_app) as client:
        _login(client)
        created = client.post(
            "/admin/api/v1/servers",
            json={"name": name, "connect_mode": "tunnel",
                  "engine_url": "http://127.0.0.1:8000", "max_concurrent": 2},
        )
        assert created.status_code == 201, created.text
        sid = created.json()["id"]
        assert created.json()["allow_nested_router"] is False

        exported = client.get("/admin/api/v1/config").json()
        entry = next(e for e in exported["servers"] if e["name"] == name)
        assert entry["allow_nested_router"] is False  # export always includes the flag

        opened_entry = dict(entry, allow_nested_router=True)
        imported = client.post("/admin/api/v1/config", json={"servers": [opened_entry]})
        assert imported.status_code == 200, imported.text
        got = client.get(f"/admin/api/v1/servers/{sid}").json()
        assert got["allow_nested_router"] is True

        legacy = {k: v for k, v in entry.items() if k != "allow_nested_router"}
        imported = client.post("/admin/api/v1/config", json={"servers": [legacy]})
        assert imported.status_code == 200, imported.text
        assert client.get(f"/admin/api/v1/servers/{sid}").json()["allow_nested_router"] is True

        exported = client.get("/admin/api/v1/config").json()
        entry = next(e for e in exported["servers"] if e["name"] == name)
        assert entry["allow_nested_router"] is True  # and the export round-trips the opened gate


# --------------------------------------------------------------------------- saying the verdict at the action (#296)
# #139 always *decided* the verdict and always *showed* it three minutes later, as a tag on the card.
# Three surfaces described one refusal differently: the card's tag said it, `ServerOut` echoed two
# inputs (`engine_type` + `allow_nested_router`) and left the caller to derive the outcome, and the
# config import said nothing at all. These tests pin the announcement surfaces — the derived field on
# every server response, the two web forms, the import's counters — and the one case that must stay
# unsaid: an endpoint nobody has fingerprinted.

REPO = Path(__file__).resolve().parents[1]


def _row(**kw) -> Server:
    """An unsaved row: the verdict is derived from the stored columns, so no database is needed."""
    return Server(owner_id=1, name="derived-row", connect_mode=ConnectMode.direct,
                  engine_url="http://127.0.0.1:9", **kw)


def test_the_verdict_is_derived_and_unknown_is_never_read_as_a_pass():
    """`refused` / `allowed` / None, and None stays None even when the gate is open.

    Absence is reported rather than folded into `allowed` for the same reason an empty `protocols`
    list means "never probed" rather than "OpenAI only" (#239): a caller scripting a fleet that reads
    "no refusal" as "this routes" ships rows that route nothing. Deriving it from the row instead of
    storing it is what keeps the announcement from ever disagreeing with the discovery cycle.
    """
    assert nested_router_verdict(_row()) is None
    assert nested_router_verdict(_row(allow_nested_router=True)) is None, \
        "an opt-in with no fingerprint is a request, not a verdict"
    assert nested_router_verdict(
        _row(engine_type=EngineType.openai.value, allow_nested_router=True)
    ) is None, "an ordinary engine has no nested-router story to tell"
    assert nested_router_verdict(_row(engine_type=EngineType.llm_router.value)) == NESTED_REFUSED
    assert nested_router_verdict(
        _row(engine_type=EngineType.llm_router.value, allow_nested_router=True)
    ) == NESTED_ALLOWED

    assert nested_router_notice(None) is None, "nothing to say where there is no verdict"
    assert nested_router_notice(NESTED_ALLOWED) == NESTED_ALLOWED_NOTICE
    refused_notice = nested_router_notice(NESTED_REFUSED)
    assert refused_notice == NESTED_REFUSED_NOTICE
    assert "another LLM Router" in refused_notice and "“Allow nested router”" in refused_notice, \
        "the sentence has to name what was found and the fix, or the operator has to go look"


def test_the_server_response_states_the_verdict_at_create_edit_and_list():
    """The REST shape: a caller scripting a fleet learns from the response it already has.

    Same pass as #139's round trip, read through the new field: the create's eager probe answers
    `refused`, opening the gate answers `allowed` inside the PATCH, closing it answers `refused`
    again — and a tunnel row, which no create probes, answers None whatever its gate says.
    """
    port, upstream = _free_upstream(_router_upstream_app())
    name = f"nest-out-{uuid.uuid4().hex[:8]}"
    staged = f"nest-out-t-{uuid.uuid4().hex[:8]}"
    try:
        with TestClient(router_app) as client:
            _login(client)
            created = client.post(
                "/admin/api/v1/servers",
                json={"name": name, "connect_mode": "direct",
                      "engine_url": f"http://127.0.0.1:{port}", "max_concurrent": 2},
            )
            assert created.status_code == 201, created.text
            assert created.json()["nested_router"] == NESTED_REFUSED, \
                "a create that just refused the nesting must say so in its own response"
            sid = created.json()["id"]

            opened = client.patch(f"/admin/api/v1/servers/{sid}",
                                  json={"allow_nested_router": True})
            assert opened.json()["nested_router"] == NESTED_ALLOWED

            unrelated = client.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 3})
            assert unrelated.json()["nested_router"] == NESTED_ALLOWED, \
                "an edit that never mentions the gate leaves the verdict standing"

            closed = client.patch(f"/admin/api/v1/servers/{sid}",
                                  json={"allow_nested_router": False})
            assert closed.json()["nested_router"] == NESTED_REFUSED

            listed = client.get("/admin/api/v1/servers").json()
            row = next(r for r in listed if r["name"] == name)
            assert row["nested_router"] == NESTED_REFUSED

            staged_row = client.post(
                "/admin/api/v1/servers",
                json={"name": staged, "connect_mode": "tunnel",
                      "engine_url": "http://127.0.0.1:8000", "allow_nested_router": True},
            )
            assert staged_row.status_code == 201, staged_row.text
            assert staged_row.json()["allow_nested_router"] is True
            assert staged_row.json()["nested_router"] is None, \
                "nothing has dialled a tunnel endpoint yet: unknown, not allowed"
    finally:
        upstream.should_exit = True


def test_the_register_form_says_the_verdict_with_the_save():
    """The page's create half: a router-shaped `engine_url` is announced as it is refused.

    Before this the row simply appeared in the list, and the reason it routed nothing arrived with
    the next discovery cycle as a tag. Refusal renders as a warning — the row is real and the fix is
    the operator's to choose — and the explicit opt-in renders as information, so an operator who
    meant the nesting sees it applied rather than inferring it from a healthy-looking card.
    """
    port, upstream = _free_upstream(_router_upstream_app())
    refused_name = f"nest-form-{uuid.uuid4().hex[:8]}"
    allowed_name = f"nest-form-ok-{uuid.uuid4().hex[:8]}"
    try:
        with TestClient(router_app) as client:
            _login(client)
            client.get("/servers")  # CSRF cookie
            first = client.post(
                "/servers",
                data={"name": refused_name, "connect_mode": "direct",
                      "engine_url": f"http://127.0.0.1:{port}",
                      "csrf_token": client.cookies.get("lr_csrf")},
                follow_redirects=False,
            )
            assert first.status_code == 200, first.text
            assert NESTED_REFUSED_NOTICE in first.text
            assert 'class="flash flash-warn" role="status"' in first.text

            second = client.post(
                "/servers",
                data={"name": allowed_name, "connect_mode": "direct",
                      "engine_url": f"http://127.0.0.1:{port}",
                      "allow_nested_router": "true",
                      "csrf_token": client.cookies.get("lr_csrf")},
                follow_redirects=False,
            )
            assert second.status_code == 200, second.text
            assert NESTED_ALLOWED_NOTICE in second.text
            assert 'class="flash flash-info" role="status"' in second.text

            # A later, ordinary visit to the list has no banner of its own: the verdict belongs to
            # the save, and the card's tag is the standing statement.
            plain = client.get("/servers").text
            assert NESTED_REFUSED_NOTICE not in plain
    finally:
        upstream.should_exit = True


def test_the_settings_save_announces_the_verdict_it_just_re_probed():
    """The page's edit half: "Server updated." used to be the whole answer.

    A gate flip re-probes inside the save, so the outcome is known at that instant; the flash is
    where the operator is already looking. Opening the gate reads as success, closing it as a
    warning, and a server nobody has ever probed keeps the plain message — there is nothing to say.
    """
    port, upstream = _free_upstream(_router_upstream_app())
    name = f"nest-save-{uuid.uuid4().hex[:8]}"
    try:
        with TestClient(router_app) as client:
            _login(client)
            created = client.post(
                "/admin/api/v1/servers",
                json={"name": name, "connect_mode": "direct",
                      "engine_url": f"http://127.0.0.1:{port}", "max_concurrent": 2},
            )
            sid = created.json()["id"]
            engine_url = created.json()["engine_url"]

            client.get("/servers")
            opened = client.post(
                f"/servers/{sid}",
                data=_settings_form(name, engine_url, client, allow_nested_router="true"),
                follow_redirects=False,
            )
            assert opened.status_code == 303, opened.text
            page = client.get("/servers").text
            assert "Server updated." in page and NESTED_ALLOWED_NOTICE in page
            assert 'class="flash flash-success"' in page

            client.get("/servers")
            closed = client.post(
                f"/servers/{sid}", data=_settings_form(name, engine_url, client),
                follow_redirects=False,
            )
            assert closed.status_code == 303, closed.text
            page = client.get("/servers").text
            assert "Server updated." in page and NESTED_REFUSED_NOTICE in page
            assert 'class="flash flash-warn"' in page

            # A save that re-probes nothing keeps the plain message. A tunnel row is the honest
            # example: no create probe, no agent, so there is no verdict to announce — and inventing
            # one there is exactly what the field's None case exists to prevent.
            tunnel = client.post(
                "/admin/api/v1/servers",
                json={"name": f"nest-save-t-{uuid.uuid4().hex[:8]}", "connect_mode": "tunnel",
                      "engine_url": "http://127.0.0.1:8000", "max_concurrent": 2},
            )
            assert tunnel.json()["nested_router"] is None
            tid = tunnel.json()["id"]
            client.get("/servers")
            quiet = client.post(
                f"/servers/{tid}",
                data=_settings_form(tunnel.json()["name"], tunnel.json()["engine_url"], client),
                follow_redirects=False,
            )
            assert quiet.status_code == 303, quiet.text
            body = client.get("/servers").text
            assert "Server updated." in body
            assert NESTED_ALLOWED_NOTICE not in body and NESTED_REFUSED_NOTICE not in body, \
                "an unprobed row has no outcome to report, so the save says only that it saved"
    finally:
        upstream.should_exit = True


def test_the_config_import_reports_the_verdict_per_entry_it_applied():
    """The third surface, and the loudest one: a 20-entry document that applies 20 rows while two
    of them route nothing used to answer `servers_updated: 20` and nothing else.

    The verdict is read from the row, never invented: a fingerprinted server reports `refused`, the
    same entry with the gate open reports `allowed` (the import runs no probe, so the models come
    back on the next cycle — what the document decided is still the truth about the row), and a
    server the import *creates* is `pending`, because the importer never dials anything and a first
    boot must not block on unreachable engines. An ordinary engine entry that neither is probed nor
    asks for nesting is counted nowhere.
    """
    port, upstream = _free_upstream(_router_upstream_app())
    engine_port, engine_upstream = _free_upstream(_plain_engine_app())
    name = f"nest-cfg296-{uuid.uuid4().hex[:8]}"
    fresh = f"nest-cfg-new-{uuid.uuid4().hex[:8]}"
    plain = f"nest-cfg-plain-{uuid.uuid4().hex[:8]}"
    try:
        with TestClient(router_app) as client:
            _login(client)
            created = client.post(
                "/admin/api/v1/servers",
                json={"name": name, "connect_mode": "direct",
                      "engine_url": f"http://127.0.0.1:{port}", "max_concurrent": 2},
            )
            assert created.json()["nested_router"] == NESTED_REFUSED
            entry = next(e for e in client.get("/admin/api/v1/config").json()["servers"]
                         if e["name"] == name)

            with capture_logs() as events:
                refused = client.post("/admin/api/v1/config", json={"servers": [entry]})
            assert refused.status_code == 200, refused.text
            body = refused.json()
            assert body["servers_updated"] >= 1
            assert body["servers_nested_refused"] == 1
            assert body["servers_nested_allowed"] == 0
            assert body["servers_nested_pending"] == 0
            assert body["nested_servers"] == [{"server": name, "verdict": NESTED_REFUSED}], \
                "a count over a fleet document has to name the rows it is about"
            warned = [e for e in events if e.get("event") == "config_server_nested_router"]
            assert len(warned) == 1, [e.get("event") for e in events]
            assert warned[0]["name"] == name and warned[0]["verdict"] == NESTED_REFUSED
            assert warned[0]["reason"] == NESTED_REFUSED_NOTICE, \
                "one wording everywhere, or the surfaces start telling different stories"

            opened = client.post("/admin/api/v1/config",
                                 json={"servers": [dict(entry, allow_nested_router=True)]})
            assert opened.status_code == 200, opened.text
            assert opened.json()["servers_nested_allowed"] == 1, \
                "the gate is open on a row fingerprinted as a router: that is the opt-in in effect"
            assert opened.json()["servers_nested_refused"] == 0

            # Created by the document: nothing has been dialled, so the answer is pending.
            pending = client.post("/admin/api/v1/config", json={"servers": [{
                "name": fresh, "connect_mode": "direct",
                "engine_url": f"http://127.0.0.1:{engine_port}", "allow_nested_router": True}]})
            assert pending.status_code == 200, pending.text
            body = pending.json()
            assert body["servers_created"] >= 1
            assert body["servers_nested_pending"] == 1
            assert body["nested_servers"] == [{"server": fresh, "verdict": "pending"}]
            listed = client.get("/admin/api/v1/servers").json()
            row = next(r for r in listed if r["name"] == fresh)
            assert row["allow_nested_router"] is True and row["nested_router"] is None, \
                "the REST shape agrees with the import's counter: unknown, not allowed"

            plain_import = client.post("/admin/api/v1/config", json={"servers": [{
                "name": plain, "connect_mode": "direct",
                "engine_url": f"http://127.0.0.1:{engine_port}"}]})
            assert plain_import.status_code == 200, plain_import.text
            assert plain_import.json()["servers_nested_pending"] == 0, \
                "an ordinary engine nobody has probed and nobody opted in is counted nowhere"
            assert plain_import.json()["nested_servers"] == []
    finally:
        upstream.should_exit = True
        engine_upstream.should_exit = True


def test_a_skipped_entry_declares_no_verdict():
    """Counters follow what the import applied, not what the document named.

    An entry skipped for a bad name, an unsafe URL or a refused field touched no row, so reporting a
    verdict for it would state a fact about a server the document never changed.
    """
    name = f"nest-cfg-skip-{uuid.uuid4().hex[:8]}"
    with TestClient(router_app) as client:
        _login(client)
        skipped = client.post("/admin/api/v1/config", json={"servers": [
            {"name": f"bad name/{name}", "connect_mode": "direct",
             "engine_url": "http://127.0.0.1:8000", "allow_nested_router": True},
            {"name": f"{name}-ssrf", "connect_mode": "direct",
             "engine_url": "http://169.254.169.254/", "allow_nested_router": True},
        ]})
        assert skipped.status_code == 200, skipped.text
        body = skipped.json()
        assert body["servers_skipped"] == 2, body
        assert body["servers_nested_pending"] == 0
        assert body["nested_servers"] == []


def test_the_guide_states_the_field_and_the_import_counters():
    """#109's doc-currency rule: the verdict is only useful where somebody is about to act on it."""
    guide = (REPO / "docs" / "admin-api.md").read_text()
    assert "**`nested_router`**" in guide, "4.4c still tells an agent to derive the verdict itself"
    assert "`null` when the endpoint has never been fingerprinted" in guide
    assert "servers_nested_refused" in guide and "servers_nested_allowed" in guide
    assert "servers_nested_pending" in guide and "`nested_servers`" in guide

    mcp = (REPO / "docs" / "mcp.md").read_text()
    assert "`nested_router`" in mcp, "the agent-facing surface still lists only the two inputs"


# --------------------------------------------------------------------------- credentials in a stored URL (#275)
def test_a_stored_engine_url_with_credentials_is_dialed_without_printing_them():
    """A row written before the guard refused userinfo still dials, and says nothing about the password.

    #275's measured leak was eleven discovery probes printed with the password in the URL — httpx's
    INFO request line, plus discovery's own `engine_url=` field on the nested-router refusal. The row
    is still dialled, because the credential check is a save-time rule and cannot retroactively
    un-write a row; what changed is that both streams keep the credential out. Measured against a real
    probe cycle, so the assertion that the upstream's fingerprint got cached proves the request went
    out over the credentials.
    """
    class _LineCapture(logging.Handler):
        """What the request-line logger actually writes — a level is not proof."""

        def __init__(self) -> None:
            super().__init__()
            self.lines: list[str] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.lines.append(record.getMessage())

    async def _go() -> tuple[bool, dict, list[dict], list[str], int]:
        configure_logging("INFO")  # what the lifespan does; this module starts no router app
        sink = _LineCapture()
        logger = logging.getLogger("httpx")
        logger.addHandler(sink)
        port = _free_port()
        upstream, task = await _start(_router_upstream_app(), port)
        sid = await _mk_server(f"http://enguser:url-pass-7Gm2@127.0.0.1:{port}")
        try:
            with capture_logs() as events:
                refused = await discover_server(sid)
            return refused, await _facts(sid), list(events), sink.lines, port
        finally:
            logger.removeHandler(sink)
            await _shutdown((upstream, task))

    refused, facts, events, lines, port = asyncio.run(_go())

    assert refused is False, "the nesting is still refused — credentials in the URL are not a pass"
    assert facts["engine"] == EngineType.llm_router.value, (
        "the probe reached the upstream over the credentials, so the stored row is still dialled"
    )

    rendered = json.dumps(events) + "\n" + "\n".join(lines)
    assert "url-pass-7Gm2" not in rendered, rendered
    assert "enguser" not in rendered, rendered

    warned = [e for e in events if e.get("event") == "discovery_nested_router"]
    assert len(warned) == 1, [e.get("event") for e in events]
    assert warned[0]["engine_url"] == f"http://127.0.0.1:{port}", warned[0]
