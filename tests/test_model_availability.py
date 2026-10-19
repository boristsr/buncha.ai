"""Per-server model availability control (#99).

Three availability modes per server — ``blocklist`` (all models except the selected),
``allowlist`` (only the selected), ``disabled`` (none) — without ever removing the server
or its models from the engine. The selection lives on the SERVER (bare engine ids), so a
re-discovery can never silently re-enable a deliberately blocked model.

Surfaces this suite locks:
- eligibility: ``model_is_available`` semantics + candidate filtering (the single choke point);
- client API: ``/v1/models`` visibility and blocked models 404 (never 503) on chat;
- selection survives re-discovery (the core acceptance criterion);
- admin REST: PATCH mode/selection, ``model_count``/``routable`` reflect availability,
  ``GET /servers/{id}/models`` flags each model, catalog excludes blocked ids;
- availability applies at REST create;
- web form flips mode/selection and the server page shows the blocked badge;
- config export/import round-trips mode + selection;
- a virtual profile whose only entry is blocked 404s but stays advertised;
- the MCP ``update_server`` tool advertises the two new fields.
"""
from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
import uuid

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlmodel import SQLModel

from llm_router.admin.model_capacity import _group_by_model
from llm_router.auth.keys import clear_key_cache
from llm_router.auth.tokens import generate_client_key, hash_token, key_prefix
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    ModelAccessMode,
    ModelStatus,
    Server,
    ServerModel,
    ShareScope,
    User,
    VirtualProfile,
    VirtualStrategy,
)
from llm_router.names import public_id
from llm_router.proxy.discovery import discover_server
from llm_router.proxy.eligibility import (
    candidates_for_model,
    model_is_available,
    selected_model_ids,
)
from llm_router.security import hash_password
from llm_router_mcp.client import RouterClient
from llm_router_mcp.server import build_server

DEAD_ENGINE = "http://127.0.0.1:59998"


# --------------------------------------------------------------------------- mock engine
# The mock engine answers /v1/models from this mutable list; its chat endpoint serves ANY model
# id, so a 404 on a blocked model is provably the router's decision, not the engine's.
_ADVERTISED: list[str] = []


def _engine_app() -> FastAPI:
    engine = FastAPI()

    @engine.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": m, "object": "model"} for m in _ADVERTISED]}

    @engine.post("/v1/chat/completions")
    async def chat(request: Request):
        body = await request.json()
        return {
            "id": "chatcmpl-avail", "object": "chat.completion", "model": body.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    return engine


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# The mock engine runs in its own daemon thread (its own event loop), so synchronous
# TestClient calls and per-step asyncio.run() helpers can both reach it over real HTTP
# without deadlocking against the loop that serves it.
def _start_engine(port: int) -> tuple[uvicorn.Server, threading.Thread]:
    config = uvicorn.Config(_engine_app(), host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            return server, thread
        time.sleep(0.05)
    raise RuntimeError(f"engine on port {port} failed to start")


def _stop_engine(server: uvicorn.Server, thread: threading.Thread) -> None:
    server.should_exit = True
    thread.join(timeout=5)


# --------------------------------------------------------------------------- seeding helpers
async def _ensure_tables() -> None:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)


def _uniq(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


async def _seed_owner() -> tuple[int, str, str, str]:
    """A login-able admin user with a client key. Returns (user_id, username, password, key)."""
    await _ensure_tables()
    username, password = _uniq("avail-admin"), "availpass123"
    raw = generate_client_key()
    async with get_session_factory()() as session:
        user = User(username=username, password_hash=hash_password(password), is_admin=True, is_active=True)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        session.add(ClientKey(
            user_id=user.id, name=_uniq("k"), key_hash=hash_token(raw),
            key_prefix=key_prefix(raw), priority=KeyPriority.medium,
        ))
        await session.commit()
        uid = user.id
    clear_key_cache()
    return uid, username, password, raw


async def _seed_server(
    owner_id: int,
    *,
    models: tuple[str, ...] = ("x", "y"),
    mode: ModelAccessMode = ModelAccessMode.blocklist,
    selection: tuple[str, ...] = (),
    engine_url: str = DEAD_ENGINE,
) -> tuple[int, str]:
    """A direct server (kept offline but eligible) with the given models + #99 availability."""
    name = _uniq("avail")
    async with get_session_factory()() as session:
        srv = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct, engine_url=engine_url,
            share_scope=ShareScope.owner,
            model_access_mode=mode, model_selection_json=json.dumps(list(selection)),
        )
        session.add(srv)
        await session.commit()
        await session.refresh(srv)
        for mid in models:
            session.add(ServerModel(server_id=srv.id, model_id=mid, status=ModelStatus.ready))
        await session.commit()
        return srv.id, name


async def _seed_api(
    *,
    models: tuple[str, ...] = ("x", "y"),
    mode: ModelAccessMode = ModelAccessMode.blocklist,
    selection: tuple[str, ...] = (),
    engine_url: str = DEAD_ENGINE,
) -> tuple[str, str, str, int, str]:
    """Self-contained owner + one server + one key. Returns (username, password, key, sid, name)."""
    _uid, username, password, raw = await _seed_owner()
    sid, name = await _seed_server(
        _uid, models=models, mode=mode, selection=selection, engine_url=engine_url
    )
    return username, password, raw, sid, name


def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": username, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient) -> str:
    client.get("/servers")
    return client.cookies.get("lr_csrf")


async def _read_server(sid: int) -> Server:
    async with get_session_factory()() as session:
        srv = await session.get(Server, sid)
        assert srv is not None
        return srv


# --------------------------------------------------------------------------- eligibility semantics
def test_availability_mode_semantics():
    srv = Server(
        owner_id=1, name="modes", connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE,
    )
    # Default (blocklist + empty selection) = the pre-#99 behaviour: everything available.
    assert model_is_available(srv, "a") and model_is_available(srv, "b")

    srv.model_access_mode = ModelAccessMode.blocklist
    srv.model_selection_json = json.dumps(["b"])
    assert model_is_available(srv, "a") and not model_is_available(srv, "b")

    srv.model_access_mode = ModelAccessMode.allowlist
    assert not model_is_available(srv, "a") and model_is_available(srv, "b")

    srv.model_access_mode = ModelAccessMode.disabled
    srv.model_selection_json = json.dumps(["a", "b"])  # selection is unused under disabled
    assert not model_is_available(srv, "a") and not model_is_available(srv, "b")

    # Selection ids are bare engine ids (public ids never stored).
    assert selected_model_ids(srv) == {"a", "b"}

    # Corrupt stored JSON degrades to "no selection", never raises.
    srv.model_selection_json = "{not json"
    assert selected_model_ids(srv) == set()
    srv.model_access_mode = ModelAccessMode.blocklist
    assert model_is_available(srv, "a")  # blocklist + no selection = all available
    srv.model_access_mode = ModelAccessMode.allowlist
    assert not model_is_available(srv, "a")  # allowlist + no selection = none available


def test_blocked_model_is_not_a_routing_candidate():
    async def _go() -> dict[str, list[int]]:
        _, _, _, sid, _ = await _seed_api(models=("x", "y", "z"), selection=("y",))
        out: dict[str, list[int]] = {}
        async with get_session_factory()() as session:
            srv = await session.get(Server, sid)
            for mid in ("x", "y", "z"):
                out[mid] = [c[1].model_id for c in await candidates_for_model(session, [srv], mid)]
        return out

    cands = asyncio.run(_go())
    assert cands["x"] == ["x"] and cands["z"] == ["z"]
    assert cands["y"] == [], "a blocklisted model must never be a routing candidate"


def test_blocked_model_contributes_no_capacity():
    srv = Server(
        owner_id=1, name="cap", connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE,
        model_access_mode=ModelAccessMode.blocklist, model_selection_json=json.dumps(["y"]),
    )
    grouped = _group_by_model({1: srv}, [(1, "x"), (1, "y")])
    assert set(grouped) == {"x"}, "a blocked model contributes zero capacity"


# --------------------------------------------------------------------------- client API surfaces
def test_availability_modes_shape_v1_models():
    """One key, three servers on one owner: blocklist, allowlist, and disabled each hide
    exactly the models the mode says — and only the allowlist's selected id stays visible."""
    async def _go() -> tuple[str, list[str]]:
        _uid, _u, _p, key = await _seed_owner()
        # All three servers belong to the key's owner, so only the modes differ.
        _s1, n1 = await _seed_server(_uid, selection=("y",))  # blocklist: hide y
        _s2, n2 = await _seed_server(_uid, mode=ModelAccessMode.allowlist, selection=("x",))
        # allowlist: only x visible (y hidden even though discovered)
        _s3, n3 = await _seed_server(_uid, mode=ModelAccessMode.disabled)
        return key, [n1, n2, n3]

    key, names = asyncio.run(_go())
    n1, n2, n3 = names
    with TestClient(app) as c:
        r = c.get("/v1/models", headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 200
        ids = {m["id"] for m in r.json()["data"]}
        assert public_id(n1, "x") in ids
        assert public_id(n1, "y") not in ids, "blocklisted model must not be advertised"
        assert public_id(n2, "x") in ids
        assert public_id(n2, "y") not in ids, "allowlist must advertise ONLY the selected ids"
        assert public_id(n3, "x") not in ids and public_id(n3, "y") not in ids, \
            "a fully disabled server advertises nothing"


def test_blocked_model_404s_never_503():
    """Chat to a blocked model must behave like a model that does not exist (404
    model_not_found) — even though the hosting server is live — never a 503."""
    _ADVERTISED[:] = ["x", "y"]
    port = _free_port()
    engine, engine_thread = _start_engine(port)
    try:
        async def _go() -> tuple[str, str, str, int, str]:
            username, password, key, sid, name = await _seed_api(
                selection=("y",), engine_url=f"http://127.0.0.1:{port}"
            )
            assert await discover_server(sid)
            return username, password, key, sid, name

        username, password, key, sid, name = asyncio.run(_go())
        with TestClient(app) as c:
            v1 = {"Authorization": f"Bearer {key}"}
            ok = c.post(
                "/v1/chat/completions", headers=v1,
                json={"model": public_id(name, "x"), "messages": [{"role": "user", "content": "hi"}]},
            )
            assert ok.status_code == 200, ok.text
            blocked = c.post(
                "/v1/chat/completions", headers=v1,
                json={"model": public_id(name, "y"), "messages": [{"role": "user", "content": "hi"}]},
            )
            assert blocked.status_code == 404, "a blocked model must 404 like an unknown one"
            assert blocked.status_code != 503
            err = blocked.json()["error"]
            assert err["code"] == "model_not_found", err

            # Model retrieve (answered from the catalog, not proxied) resolves through the same
            # choke point: the blocked id 404s, the available one retrieves fine.
            assert c.get(f"/v1/models/{public_id(name, 'y')}", headers=v1).status_code == 404
            got = c.get(f"/v1/models/{public_id(name, 'x')}", headers=v1)
            assert got.status_code == 200 and got.json()["id"] == public_id(name, "x")

        # Disabled mode on a LIVE server: every model 404s (still not 503), and the server
        # itself stays registered, discovered, and routable once re-enabled.
        async def _set_mode(mode: ModelAccessMode, selection: list[str] | None = None) -> None:
            async with get_session_factory()() as s:
                srv2 = await s.get(Server, sid)
                srv2.model_access_mode = mode
                if selection is not None:
                    srv2.model_selection_json = json.dumps(selection)
                s.add(srv2)
                await s.commit()

        asyncio.run(_set_mode(ModelAccessMode.disabled))
        assert asyncio.run(discover_server(sid)), "the server must keep discovering models"
        with TestClient(app) as c:
            v1 = {"Authorization": f"Bearer {key}"}
            off = c.post(
                "/v1/chat/completions", headers=v1,
                json={"model": public_id(name, "x"), "messages": [{"role": "user", "content": "hi"}]},
            )
            assert off.status_code == 404 and off.status_code != 503, \
                "a live server with all models disabled must 404, not 503"

            empty = c.get("/v1/models", headers=v1)
            ids = {m["id"] for m in empty.json()["data"]}
            assert public_id(name, "x") not in ids and public_id(name, "y") not in ids

            _login(c, username, password)
            out = c.get(f"/admin/api/v1/servers/{sid}").json()
            assert out["model_count"] == 0 and out["routable"] is False
            assert out["deleted"] is False, "disabling all models must not unregister the server"

        asyncio.run(_set_mode(ModelAccessMode.blocklist, []))
        with TestClient(app) as c:
            _login(c, username, password)
            back = c.get(f"/admin/api/v1/servers/{sid}").json()
            assert back["model_count"] == 2 and back["routable"] is True
    finally:
        _stop_engine(engine, engine_thread)


# --------------------------------------------------------------------------- the core guarantee
def test_selection_survives_rediscovery():
    """The #99 invariant: re-discovery never re-enables a blocked model and never loses the
    selection — availability is computed from mode+selection, not from what the engine last said."""
    _ADVERTISED[:] = ["x", "y"]
    port = _free_port()
    engine, engine_thread = _start_engine(port)
    try:
        async def _go() -> tuple[str, str, int]:
            username, _password, key, sid, _name = await _seed_api(engine_url=f"http://127.0.0.1:{port}")
            assert await discover_server(sid)
            return username, key, sid

        username, key, sid = asyncio.run(_go())

        # Block "y" through the admin REST API (cookie session).
        with TestClient(app) as c:
            _login(c, username, "availpass123")
            r = c.patch(
                f"/admin/api/v1/servers/{sid}",
                json={"model_access_mode": "blocklist", "model_selection": ["y"]},
            )
            assert r.status_code == 200
            assert r.json()["model_selection"] == ["y"]

            # Re-discovery: the engine now advertises x, y AND a new model z.
            _ADVERTISED[:] = ["x", "y", "z"]
            assert asyncio.run(discover_server(sid))

            srv = asyncio.run(_read_server(sid))
            assert json.loads(srv.model_selection_json) == ["y"], \
                "re-discovery must not touch the server's selection"

            models = c.get(f"/admin/api/v1/servers/{sid}/models").json()
            avail = {m["model_id"]: m["available"] for m in models}
            assert avail == {"x": True, "y": False, "z": True}, \
                "re-discovery must not silently re-enable the blocked model"

            ids = {m["id"] for m in c.get("/v1/models", headers={"Authorization": f"Bearer {key}"}).json()["data"]}
            assert public_id(srv.name, "y") not in ids
            assert public_id(srv.name, "z") in ids

            out = c.get(f"/admin/api/v1/servers/{sid}").json()
            assert out["model_count"] == 2 and out["model_selection"] == ["y"]
    finally:
        _stop_engine(engine, engine_thread)


# --------------------------------------------------------------------------- admin REST surface
def test_admin_patch_mode_selection_and_counts():
    username, password, _key, sid, name = asyncio.run(_seed_api(models=("x", "y")))
    with TestClient(app) as c:
        _login(c, username, password)

        # Allowlist + a selection that needs normalization (strip, drop empty, dedupe).
        r = c.patch(
            f"/admin/api/v1/servers/{sid}",
            json={"model_access_mode": "allowlist", "model_selection": [" x ", "x", ""]},
        )
        assert r.status_code == 200
        out = r.json()
        assert out["model_access_mode"] == "allowlist"
        assert out["model_selection"] == ["x"], "ids are stripped, deduped, empties dropped"
        assert out["model_count"] == 1 and out["routable"] is True

        # An empty selection REPLACES (clears) — allowlist with no ids serves nothing.
        out = c.patch(f"/admin/api/v1/servers/{sid}", json={"model_selection": []}).json()
        assert out["model_selection"] == [] and out["model_count"] == 0 and out["routable"] is False

        # PATCH without the availability keys leaves mode + selection untouched.
        out = c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 9}).json()
        assert out["model_access_mode"] == "allowlist" and out["model_selection"] == []

        # Switching back to blocklist (selection still empty) restores every discovered model.
        out = c.patch(f"/admin/api/v1/servers/{sid}", json={"model_access_mode": "blocklist"}).json()
        assert out["model_count"] == 2 and out["model_selection"] == [] and out["routable"] is True

        # Blocklist + selection blocks exactly the selected ids and keeps the rest.
        out = c.patch(f"/admin/api/v1/servers/{sid}", json={"model_selection": ["y"]}).json()
        assert out["model_count"] == 1 and out["model_access_mode"] == "blocklist"

        # GET /servers/{id}/models flags each model; the catalog hides blocked ids.
        models = c.get(f"/admin/api/v1/servers/{sid}/models").json()
        by_id = {m["model_id"]: m for m in models}
        assert set(by_id) == {"x", "y"}
        assert by_id["y"]["available"] is False and by_id["y"]["public_id"] == public_id(name, "y")
        assert by_id["y"]["status"] == "ready", "blocked != tombstoned: the model row is intact"
        assert by_id["x"]["available"] is True

        catalog = {m["public_id"] for m in c.get("/admin/api/v1/model-catalog").json()}
        assert public_id(name, "x") in catalog
        assert public_id(name, "y") not in catalog, "the catalog only lists routable models"

        # Invalid mode id is a validation error, not a silent fall-back.
        bad = c.patch(f"/admin/api/v1/servers/{sid}", json={"model_access_mode": "whatever"})
        assert bad.status_code == 422


def test_create_server_applies_availability_at_discovery():
    """Direct-mode REST create runs discovery; the #99 fields at creation bind availability to
    the models discovered by that same create."""
    _ADVERTISED[:] = ["x", "y"]
    port = _free_port()
    engine, engine_thread = _start_engine(port)
    try:
        username, password, key, _sid, _name = asyncio.run(_seed_api(models=()))
        with TestClient(app) as c:
            _login(c, username, password)
            created = c.post(
                "/admin/api/v1/servers",
                json={
                    "name": _uniq("avail-create"), "connect_mode": "direct",
                    "engine_url": f"http://127.0.0.1:{port}",
                    "model_access_mode": "allowlist", "model_selection": ["x"],
                },
            )
            assert created.status_code == 201
            body = created.json()
            sid = body["id"]
            assert body["model_access_mode"] == "allowlist" and body["model_selection"] == ["x"]
            assert body["model_count"] == 1, "only the allowlisted discovered model counts"

            flags = {m["model_id"]: m["available"] for m in c.get(f"/admin/api/v1/servers/{sid}/models").json()}
            assert flags == {"x": True, "y": False}

            ids = {m["id"] for m in c.get("/v1/models", headers={"Authorization": f"Bearer {key}"}).json()["data"]}
            srv = asyncio.run(_read_server(sid))
            assert public_id(srv.name, "x") in ids and public_id(srv.name, "y") not in ids
    finally:
        _stop_engine(engine, engine_thread)


# --------------------------------------------------------------------------- web UI surface
def test_web_form_flips_mode_and_selection_and_page_shows_blocked():
    username, password, _key, sid, _name = asyncio.run(_seed_api(models=("x", "y")))
    with TestClient(app) as c:
        _login(c, username, password)

        # The settings form submits mode + the full checkbox state (like share_user_ids:
        # present = selected, absent = cleared).
        r = c.post(
            f"/servers/{sid}",
            data={
                "name": "unused", "engine_url": DEAD_ENGINE, "max_concurrent": "8",
                "node_type": "auto", "share_scope": "owner",
                "model_access_mode": "allowlist", "model_selected": ["x"],
                "csrf_token": _csrf(c),
            },
            follow_redirects=False,
        )
        assert r.status_code == 303

        srv = asyncio.run(_read_server(sid))
        assert srv.model_access_mode == ModelAccessMode.allowlist
        assert json.loads(srv.model_selection_json) == ["x"]

        html = c.get("/servers").text
        assert 'value="allowlist" selected' in html, "the mode select shows the saved mode"
        assert "model-blocked" in html and ">blocked<" in html, \
            "the models table must badge the blocked model"
        assert 'name="model_selected"' in html and "checked" in html, \
            "the picker pre-selects the stored selection"

        # Uncheck everything → the selection clears (absent checkboxes = cleared).
        c.post(
            f"/servers/{sid}",
            data={
                "name": "unused", "engine_url": DEAD_ENGINE, "max_concurrent": "8",
                "node_type": "auto", "share_scope": "owner",
                "model_access_mode": "allowlist", "csrf_token": _csrf(c),
            },
            follow_redirects=False,
        )
        srv = asyncio.run(_read_server(sid))
        assert json.loads(srv.model_selection_json) == []

        # The global model browser (the copy-ids page) hides blocked ids too.
        srv = asyncio.run(_read_server(sid))
        html = c.get("/models").text
        assert public_id(srv.name, "y") not in html, "the model browser must not offer blocked ids"


# --------------------------------------------------------------------------- config surface
def test_config_export_import_round_trip():
    username, password, _key, sid, name = asyncio.run(_seed_api(
        mode=ModelAccessMode.allowlist, selection=("x",)
    ))
    with TestClient(app) as c:
        _login(c, username, password)

        cfg = c.get("/admin/api/v1/config").json()
        entry = next(s for s in cfg["servers"] if s["name"] == name)
        assert entry["model_access_mode"] == "allowlist"
        assert entry["model_selection"] == ["x"], "export carries the availability control"

        # Declarative import updates the control (additive; [] clears the selection).
        r = c.post("/admin/api/v1/config", json={"servers": [{
            "name": name, "connect_mode": "direct", "engine_url": DEAD_ENGINE,
            "model_access_mode": "blocklist", "model_selection": ["y"],
        }]})
        assert r.status_code == 200
        out = c.get(f"/admin/api/v1/servers/{sid}").json()
        assert out["model_access_mode"] == "blocklist" and out["model_selection"] == ["y"]
        assert out["model_count"] == 1


# --------------------------------------------------------------------------- virtual profiles
def test_virtual_profile_with_blocked_entry_404s_but_stays_advertised():
    async def _go() -> tuple[str, str, str]:
        _username, _p, key, sid, name = await _seed_api(selection=("y",))
        profile = _uniq("pool")
        async with get_session_factory()() as s:
            srv = await s.get(Server, sid)
            s.add(VirtualProfile(
                owner_id=srv.owner_id, name=profile, strategy=VirtualStrategy.any,
                entries_json=json.dumps([{"model": public_id(name, "y")}]),
                share_scope=ShareScope.owner,
            ))
            await s.commit()
        return key, name, profile

    key, server_name, profile = asyncio.run(_go())
    owner = None
    with TestClient(app) as c:
        listing = c.get("/v1/models", headers={"Authorization": f"Bearer {key}"}).json()["data"]
        # The profile stays advertised even though its only entry is currently blocked.
        entry = next(m for m in listing if m["id"].endswith(f"/{profile}"))
        owner = entry["id"]
        r = c.post(
            "/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
            json={"model": owner, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r.status_code == 404 and r.status_code != 503, \
            "a profile whose entries are all blocked must 404 like an unknown model"
        assert public_id(server_name, "y") not in {m["id"] for m in listing}


# --------------------------------------------------------------------------- MCP surface
def test_mcp_update_server_advertises_availability_fields():
    async def _go() -> dict:
        mcp = build_server(RouterClient(httpx.AsyncClient()))
        tools = {t.name: t for t in await mcp.list_tools()}
        return tools["update_server"].input_schema["properties"]

    props = asyncio.run(_go())
    assert "model_access_mode" in props and "model_selection" in props, \
        "MCP update_server must expose the #99 fields"
