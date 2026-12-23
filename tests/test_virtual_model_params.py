"""#992: a virtual model can carry generation defaults, merged request > profile > model row.

#701 ruled the other way (only the answering model row's defaults, no profile defaults), and the
maintainer reversed it on 2026-12-22 in #992: *"I changed my mind, i do want to be able to set
parameters on virtual models"*. The #992 decision comment (2026-12-23) ruled the precedence option A:
*a request > profile > model row*, **field by field** — a value the request sent wins; a parameter the
request left out takes the profile's value; one neither specified takes the answering model row's
stored default (`params_json`). Profile defaults apply on the same OpenAI-shaped generation doors as
model defaults (#150) — chat completions, completions, responses, compact — and not on embeddings or
Anthropic `/v1/messages`.

The mock engines record every body they receive, so "what the engine was actually sent" is the witness.
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlmodel import select

import live_uvicorn
from buncha_ai.auth.tokens import generate_admin_token, generate_client_key, hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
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

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


# --------------------------------------------------------------------------- echo engines
# Each engine records the bodies it is sent, keyed by its own port, so a test can say which machine
# answered and with what. Model ids are port-unique, so two servers in one test never share a row.
_SEEN: dict[int, list[dict]] = {}


def _engine_app() -> FastAPI:
    engine_app = FastAPI()

    @engine_app.get("/v1/models")
    async def _models(request: Request):
        port = request.url.port
        return {"object": "list", "data": [
            {"id": f"chat-{port}", "object": "model", "owned_by": "mock"},
            {"id": f"embed-{port}", "object": "model", "owned_by": "mock"},
        ]}

    @engine_app.post("/v1/chat/completions")
    async def _chat(request: Request):
        body = await request.json()
        if not body.get("messages"):
            # #197's route battery and discovery's probes arrive without messages; a real engine's
            # validation layer answers them and they are not served requests, so they are not recorded.
            return {"error": "'messages' field is required"}
        _SEEN.setdefault(request.url.port, []).append(body)
        return {
            "id": "chatcmpl-701", "object": "chat.completion", "model": body.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    @engine_app.post("/v1/embeddings")
    async def _embed(request: Request):
        body = await request.json()
        if not body.get("input"):
            return JSONResponse({"error": "'input' field is required"}, status_code=400)
        _SEEN.setdefault(request.url.port, []).append(body)
        return {"object": "list", "model": body.get("model"),
                "data": [{"object": "embedding", "embedding": [0.1, 0.2, 0.3], "index": 0}]}

    return engine_app


# --------------------------------------------------------------------------- harness
# Aliased to the helper that reads the port back from the socket uvicorn bound (#939): the servers a test
# needs are still started by the test, it just stops picking numbers nothing held afterwards.
_start = live_uvicorn.start
_shutdown = live_uvicorn.stop


async def _ensure_tables() -> None:
    async with get_engine().begin() as conn:
        from sqlmodel import SQLModel

        await conn.run_sync(SQLModel.metadata.create_all)


async def _admin_id() -> int:
    async with get_session_factory()() as s:
        admin = (await s.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return admin.id


async def _mint_admin_token(user_id: int) -> str:
    raw = generate_admin_token()
    async with get_session_factory()() as s:
        from buncha_ai.models import AdminApiToken

        s.add(AdminApiToken(user_id=user_id, name="701-admin", token_hash=hash_token(raw),
                            token_prefix="lr-admin"))
        await s.commit()
    return raw


async def _mint_key(user_id: int) -> str:
    raw = generate_client_key()
    async with get_session_factory()() as s:
        s.add(ClientKey(user_id=user_id, name="701-key", key_hash=hash_token(raw),
                        key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False))
        await s.commit()
    return raw


async def _seed_server(owner_id: int, engine_port: int) -> int:
    """A live direct server whose engine is the local echo, with its model rows discovered."""
    from buncha_ai.proxy.discovery import discover_server

    async with get_session_factory()() as s:
        server = Server(owner_id=owner_id, name=f"vmp-{uuid.uuid4().hex[:8]}",
                        connect_mode=ConnectMode.direct,
                        engine_url=f"http://127.0.0.1:{engine_port}", share_scope=ShareScope.owner)
        s.add(server)
        await s.commit()
        await s.refresh(server)
        sid = server.id
    await discover_server(sid)
    for _ in range(100):
        async with get_session_factory()() as s:
            rows = (await s.exec(select(ServerModel).where(ServerModel.server_id == sid))).all()
        if rows:
            return sid
        await asyncio.sleep(0.05)
    raise AssertionError(f"no model rows discovered for server {sid}")


async def _set_enabled(server_id: int, enabled: bool) -> None:
    async with get_session_factory()() as s:
        server = await s.get(Server, server_id)
        assert server is not None
        server.enabled = enabled
        s.add(server)
        await s.commit()


async def _create_profile(owner_id: int, entries: list[str],
                          params: dict | None = None) -> str:
    name = f"pool-{uuid.uuid4().hex[:8]}"
    async with get_session_factory()() as s:
        s.add(VirtualProfile(owner_id=owner_id, name=name, strategy=VirtualStrategy.any,
                             entries_json=json.dumps(entries),
                             params_json=json.dumps(params or {})))
        await s.commit()
    return name


async def _store_defaults(router_port: int, admin_token: str, row_id: int, blob: dict) -> None:
    """An operator's own write: the admin REST door, not a hand-edited column."""
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
        r = await client.patch(f"/admin/api/v1/model-params/{row_id}",
                               headers={"Authorization": f"Bearer {admin_token}"},
                               json={"params": blob})
    assert r.status_code == 200, r.text


async def _row_id(server_id: int, model_id: str) -> int:
    async with get_session_factory()() as s:
        row = (await s.exec(select(ServerModel).where(ServerModel.server_id == server_id,
                                                      ServerModel.model_id == model_id))).first()
        assert row is not None and row.id is not None
        return row.id


# --------------------------------------------------------------------------- the ruling, on the wire
def test_a_profile_request_carries_the_backing_models_stored_defaults():
    """The rule's plain case: name the profile, get the model's defaults to the engine (#701)."""

    async def _go():
        await _ensure_tables()
        engine = await _start(_engine_app())
        engine_port = engine.port
        router = await _start(app)
        router_port = router.port
        try:
            admin = await _admin_id()
            sid = await _seed_server(admin, engine_port)
            model = f"chat-{engine_port}"
            await _store_defaults(router_port, await _mint_admin_token(admin),
                                  await _row_id(sid, model),
                                  {"temperature": 0.31, "top_k": 20, "reasoning_effort": "high"})
            profile = await _create_profile(admin, [model])
            key = await _mint_key(admin)
            _SEEN.clear()
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                         headers={"Authorization": f"Bearer {key}"}) as client:
                r = await client.post("/v1/chat/completions",
                                      json={"model": profile, "messages": [{"role": "user", "content": "hi"}]})
            assert r.status_code == 200, r.text
            assert r.json()["model"] == model  # the pool resolved to the concrete model
            sent = _SEEN[engine_port][-1]
            assert sent["model"] == model
            assert sent["temperature"] == 0.31, "the profile name reached the engine but its defaults did not"
            assert sent["top_k"] == 20
            assert sent["reasoning_effort"] == "high"
        finally:
            _SEEN.clear()
            await _shutdown(engine, router)

    asyncio.run(_go())


def test_profile_defaults_override_the_answering_row_field_by_field():
    """#992 option A: request > profile > answering model row, per parameter."""

    async def _go():
        await _ensure_tables()
        engine = await _start(_engine_app())
        engine_port = engine.port
        router = await _start(app)
        router_port = router.port
        try:
            admin = await _admin_id()
            sid = await _seed_server(admin, engine_port)
            model = f"chat-{engine_port}"
            await _store_defaults(router_port, await _mint_admin_token(admin),
                                  await _row_id(sid, model),
                                  {"temperature": 0.31, "top_k": 20, "reasoning_effort": "high"})
            profile = await _create_profile(admin, [model],
                                            {"temperature": 0.5, "presence_penalty": 0.25})
            key = await _mint_key(admin)
            _SEEN.clear()
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                         headers={"Authorization": f"Bearer {key}"}) as client:
                r = await client.post("/v1/chat/completions",
                                      json={"model": profile,
                                            "messages": [{"role": "user", "content": "hi"}]})
                assert r.status_code == 200, r.text
                asked = await client.post("/v1/chat/completions",
                                          json={"model": profile, "temperature": 0.9,
                                                "messages": [{"role": "user", "content": "hi"}]})
                assert asked.status_code == 200, asked.text
            first, second = _SEEN[engine_port][-2:]
            # Profile overrides the row for the fields it names; unset fields still fall back to the row.
            assert first["temperature"] == 0.5
            assert first["presence_penalty"] == 0.25
            assert first["top_k"] == 20
            assert first["reasoning_effort"] == "high"
            # Request beats both; profile still fills the field the request left out.
            assert second["temperature"] == 0.9
            assert second["presence_penalty"] == 0.25
            assert second["top_k"] == 20
        finally:
            _SEEN.clear()
            await _shutdown(engine, router)

    asyncio.run(_go())


def test_a_profile_default_is_a_pool_wide_override_whichever_machine_answers():
    """The profile value applies over different model-row defaults; the row still fills the gaps."""

    async def _go():
        await _ensure_tables()
        engine_a = await _start(_engine_app())
        port_a = engine_a.port
        engine_b = await _start(_engine_app())
        port_b = engine_b.port
        router = await _start(app)
        router_port = router.port
        try:
            admin = await _admin_id()
            sid_a = await _seed_server(admin, port_a)
            sid_b = await _seed_server(admin, port_b)
            model_a, model_b = f"chat-{port_a}", f"chat-{port_b}"
            token = await _mint_admin_token(admin)
            await _store_defaults(router_port, token, await _row_id(sid_a, model_a),
                                  {"temperature": 0.1})
            await _store_defaults(router_port, token, await _row_id(sid_b, model_b),
                                  {"temperature": 0.9, "top_k": 5})
            profile = await _create_profile(admin, [model_a, model_b],
                                            {"temperature": 0.5, "presence_penalty": 0.2})
            key = await _mint_key(admin)

            async def _ask() -> None:
                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                             headers={"Authorization": f"Bearer {key}"}) as client:
                    r = await client.post("/v1/chat/completions",
                                          json={"model": profile,
                                                "messages": [{"role": "user", "content": "hi"}]})
                assert r.status_code == 200, r.text

            await _set_enabled(sid_a, False)
            _SEEN.clear()
            await _ask()
            sent_b = _SEEN[port_b][-1]
            assert sent_b["model"] == model_b
            assert sent_b["temperature"] == 0.5, "profile default must override the answering row"
            assert sent_b["presence_penalty"] == 0.2
            assert sent_b["top_k"] == 5  # gap still filled from B's row

            await _set_enabled(sid_a, True)
            await _set_enabled(sid_b, False)
            _SEEN.clear()
            await _ask()
            sent_a = _SEEN[port_a][-1]
            assert sent_a["model"] == model_a
            assert sent_a["temperature"] == 0.5
            assert sent_a["presence_penalty"] == 0.2
            assert "top_k" not in sent_a, "the pool carried a value from a model that never served the request"
        finally:
            _SEEN.clear()
            await _shutdown(engine_a, engine_b, router)

    asyncio.run(_go())


def test_the_model_that_answers_supplies_the_defaults_not_the_pool():
    """The ruling's real content: one name, two backing models, and each answers with its own defaults.

    A pool spanning two machines is where a reader expects the defaults to be taken from the wrong row — the
    first entry, the profile, the machine the caller walked up to. Neither: eligibility hands the walk a
    concrete model row, and #150's injection reads that row. So switching which machine may serve switches
    which sampling values the engine is sent, and the profile contributes none of its own to either.
    """

    async def _go():
        await _ensure_tables()
        engine_a = await _start(_engine_app())
        port_a = engine_a.port
        engine_b = await _start(_engine_app())
        port_b = engine_b.port
        router = await _start(app)
        router_port = router.port
        try:
            admin = await _admin_id()
            sid_a = await _seed_server(admin, port_a)
            sid_b = await _seed_server(admin, port_b)
            model_a, model_b = f"chat-{port_a}", f"chat-{port_b}"
            token = await _mint_admin_token(admin)
            await _store_defaults(router_port, token, await _row_id(sid_a, model_a),
                                  {"temperature": 0.1})
            await _store_defaults(router_port, token, await _row_id(sid_b, model_b),
                                  {"temperature": 0.9, "top_k": 5})
            profile = await _create_profile(admin, [model_a, model_b])
            key = await _mint_key(admin)

            async def _ask() -> None:
                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                             headers={"Authorization": f"Bearer {key}"}) as client:
                    r = await client.post("/v1/chat/completions",
                                          json={"model": profile,
                                                "messages": [{"role": "user", "content": "hi"}]})
                assert r.status_code == 200, r.text

            # Only B may serve: B's row's defaults go to B's engine, and A's 0.1 does not travel with the name.
            await _set_enabled(sid_a, False)
            _SEEN.clear()
            await _ask()
            assert _SEEN.get(port_a) in (None, []), "a disabled machine was handed the profile's request"
            sent_b = _SEEN[port_b][-1]
            assert sent_b["model"] == model_b
            assert sent_b["temperature"] == 0.9 and sent_b["top_k"] == 5

            # Only A may serve: a different model, so a different temperature, and B's `top_k` is gone.
            await _set_enabled(sid_a, True)
            await _set_enabled(sid_b, False)
            _SEEN.clear()
            await _ask()
            assert _SEEN.get(port_b) in (None, [])
            sent_a = _SEEN[port_a][-1]
            assert sent_a["model"] == model_a
            assert sent_a["temperature"] == 0.1
            assert "top_k" not in sent_a, "the pool carried a value from a model that never served the request"
        finally:
            _SEEN.clear()
            await _shutdown(engine_a, engine_b, router)

    asyncio.run(_go())


def test_a_value_the_caller_sent_still_wins_through_a_profile():
    """#150's fill-missing-only rule survives the indirection: the caller's value is never overwritten."""

    async def _go():
        await _ensure_tables()
        engine = await _start(_engine_app())
        engine_port = engine.port
        router = await _start(app)
        router_port = router.port
        try:
            admin = await _admin_id()
            sid = await _seed_server(admin, engine_port)
            model = f"chat-{engine_port}"
            await _store_defaults(router_port, await _mint_admin_token(admin),
                                  await _row_id(sid, model), {"temperature": 0.31, "top_k": 20})
            profile = await _create_profile(admin, [model],
                                            {"temperature": 0.2, "presence_penalty": 0.4})
            key = await _mint_key(admin)
            _SEEN.clear()
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                         headers={"Authorization": f"Bearer {key}"}) as client:
                r = await client.post("/v1/chat/completions",
                                      json={"model": profile, "temperature": 0.7,
                                            "messages": [{"role": "user", "content": "hi"}]})
            assert r.status_code == 200, r.text
            sent = _SEEN[engine_port][-1]
            assert sent["temperature"] == 0.7, "a profile request let a stored default overrule the caller"
            assert sent["presence_penalty"] == 0.4  # the profile still fills a field the caller left out
            assert sent["top_k"] == 20  # and the row fills one neither named
        finally:
            _SEEN.clear()
            await _shutdown(engine, router)

    asyncio.run(_go())


# --------------------------------------------------------------------------- endpoint gate + shared helper
def test_profile_defaults_do_not_apply_on_an_embeddings_door():
    """#150's endpoint gate holds for profile defaults too: non-generation doors get no injection."""

    async def _go():
        await _ensure_tables()
        engine = await _start(_engine_app())
        engine_port = engine.port
        router = await _start(app)
        router_port = router.port
        try:
            admin = await _admin_id()
            sid = await _seed_server(admin, engine_port)
            model = f"embed-{engine_port}"
            await _store_defaults(router_port, await _mint_admin_token(admin),
                                  await _row_id(sid, model), {"temperature": 0.31})
            profile = await _create_profile(admin, [model], {"temperature": 0.5, "top_k": 9})
            key = await _mint_key(admin)
            _SEEN.clear()
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                         headers={"Authorization": f"Bearer {key}"}) as client:
                r = await client.post("/v1/embeddings",
                                      json={"model": profile, "input": "hi"})
            assert r.status_code == 200, r.text
            sent = _SEEN[engine_port][-1]
            assert "temperature" not in sent and "top_k" not in sent
            assert set(sent) == {"model", "input"}
        finally:
            _SEEN.clear()
            await _shutdown(engine, router)

    asyncio.run(_go())


def test_forward_body_merges_profile_defaults_between_request_and_row():
    """Direct call on the shared merge helper: request > profile > model row, field by field."""
    from buncha_ai.models import ServerModel
    from buncha_ai.proxy.router import _ENDPOINTS, Choice, _forward_body_for

    server = Server(owner_id=1, name="s", connect_mode=ConnectMode.direct,
                    engine_url="http://127.0.0.1:1")
    sm = ServerModel(server_id=1, model_id="m",
                     params_json=json.dumps({"temperature": 0.1, "top_k": 9}))
    profile = VirtualProfile(owner_id=1, name="p", entries_json="[]",
                             params_json=json.dumps({"temperature": 0.5, "presence_penalty": 0.3}))
    choice = Choice(server=server, model="m", sm=sm)
    payload = {"model": "p", "messages": [{"role": "user", "content": "hi"}],
               "temperature": 0.9}
    raw = json.dumps(payload).encode()
    endpoint = _ENDPOINTS["/v1/chat/completions"]
    body, _ = _forward_body_for(choice, "m", "p", raw, payload, endpoint,
                                "/v1/chat/completions", False, False, profile=profile)
    sent = json.loads(body)
    assert sent["model"] == "m"
    assert sent["temperature"] == 0.9  # request wins
    assert sent["presence_penalty"] == 0.3  # profile fills
    assert sent["top_k"] == 9  # row fills

    # The same helper without profile keeps the old row-only behaviour.
    body2, _ = _forward_body_for(choice, "m", "m", raw, payload, endpoint,
                                 "/v1/chat/completions", False, False)
    sent2 = json.loads(body2)
    assert sent2["temperature"] == 0.9 and sent2["top_k"] == 9
    assert "presence_penalty" not in sent2


def test_a_virtual_profile_carries_params_and_both_surfaces_say_the_precedence():
    """The shape after #992: a real column and real docs, not the old absence guard (#701)."""
    assert "params_json" in VirtualProfile.model_fields
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    admin_api = (root / "docs" / "admin-api.md").read_text(encoding="utf-8")
    api = (root / "docs" / "api.md").read_text(encoding="utf-8")
    profiles = admin_api.split("### Virtual profiles (`/virtual`)")[1].split("### Model prices")[0]
    assert "#992" in profiles and "request > profile > answering model row" in profiles
    params = admin_api.split("### Model generation params")[1].split("### ", 1)[0]
    assert "#992" in params and "request > profile > answering model row" in params
    assert "#992" in api and "request > profile > answering model row" in api


# --------------------------------------------------------------------------- REST, SSR, config
def _login_admin(client):
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                    "csrf_token": csrf}, follow_redirects=False)
    assert r.status_code == 303


def test_rest_profile_params_round_trip_validation_and_clear():
    from fastapi.testclient import TestClient

    from buncha_ai.main import app as sync_app

    name = f"restparams-{uuid.uuid4().hex[:8]}"
    with TestClient(sync_app) as c:
        _login_admin(c)
        created = c.post("/admin/api/v1/virtual", json={
            "name": name, "entries": ["m"], "strategy": "any",
            "params": {"temperature": 0.4, "chat_template_kwargs": {"enable_thinking": False}}})
        assert created.status_code == 201, created.text
        row = created.json()
        assert row["params"] == {"temperature": 0.4, "chat_template_kwargs": {"enable_thinking": False}}

        # Invalid known range / reserved request key are 400 and leave the row untouched.
        for bad in ({"temperature": 99}, {"messages": []}, {"top_k": "five"}):
            r = c.patch(f"/admin/api/v1/virtual/{row['id']}", json={"params": bad})
            assert r.status_code == 400, (bad, r.text)
        assert c.get(f"/admin/api/v1/virtual/{row['id']}").json()["params"]["temperature"] == 0.4

        patched = c.patch(f"/admin/api/v1/virtual/{row['id']}",
                          json={"params": {"temperature": 0.6}})
        assert patched.status_code == 200 and patched.json()["params"] == {"temperature": 0.6}
        # Editing entries only leaves params alone.
        patched2 = c.patch(f"/admin/api/v1/virtual/{row['id']}", json={"entries": ["m", "n"]})
        assert patched2.json()["params"] == {"temperature": 0.6}
        cleared = c.patch(f"/admin/api/v1/virtual/{row['id']}", json={"params": None})
        assert cleared.status_code == 200 and cleared.json()["params"] == {}
        assert c.delete(f"/admin/api/v1/virtual/{row['id']}").status_code == 204


def test_ssr_profile_form_renders_saves_and_validates_params():
    from fastapi.testclient import TestClient

    from buncha_ai.main import app as sync_app

    name = f"ssrparams-{uuid.uuid4().hex[:8]}"
    token = None
    with TestClient(sync_app) as c:
        _login_admin(c)
        html = c.get("/virtual").text
        assert 'name="f_temperature"' in html and 'name="params_extra"' in html
        token = c.cookies.get("lr_csrf")
        r = c.post("/virtual", data={
            "csrf_token": token, "name": name, "strategy": "any", "entries": "m",
            "share_scope": "owner", "f_temperature": "0.65",
            "f_presence_penalty": "0.25",
            "params_extra": '{"chat_template_kwargs": {"enable_thinking": false}}',
        }, follow_redirects=False)
        assert r.status_code == 303
        profiles = c.get("/admin/api/v1/virtual").json()
        row = next(p for p in profiles if p["name"] == name)
        assert row["params"] == {"temperature": 0.65, "presence_penalty": 0.25,
                                 "chat_template_kwargs": {"enable_thinking": False}}

        # Invalid known value and reserved key are flashed and leave the stored params unchanged.
        r = c.post(f"/virtual/{row['id']}", data={
            "csrf_token": token, "strategy": "any", "entries": "m", "share_scope": "owner",
            "f_temperature": "hot", "params_extra": "",
        }, follow_redirects=False)
        assert r.status_code == 303
        assert c.get(f"/admin/api/v1/virtual/{row['id']}").json()["params"]["temperature"] == 0.65
        r = c.post(f"/virtual/{row['id']}", data={
            "csrf_token": token, "strategy": "any", "entries": "m", "share_scope": "owner",
            "f_temperature": "0.8", "params_extra": '{"stream": true}',
        }, follow_redirects=False)
        assert r.status_code == 303
        assert c.get(f"/admin/api/v1/virtual/{row['id']}").json()["params"]["temperature"] == 0.65

        # A valid update replaces the blob.
        r = c.post(f"/virtual/{row['id']}", data={
            "csrf_token": token, "strategy": "any", "entries": "m", "share_scope": "owner",
            "f_temperature": "0.8", "params_extra": "",
        }, follow_redirects=False)
        assert r.status_code == 303
        assert c.get(f"/admin/api/v1/virtual/{row['id']}").json()["params"] == {"temperature": 0.8}
        assert c.delete(f"/admin/api/v1/virtual/{row['id']}").status_code == 204


def test_config_round_trips_profile_params_and_refuses_bad_ones():
    from fastapi.testclient import TestClient

    from buncha_ai.main import app as sync_app

    name = f"cfgparams-{uuid.uuid4().hex[:8]}"
    bad = f"cfgbad-{uuid.uuid4().hex[:8]}"
    with TestClient(sync_app) as c:
        _login_admin(c)
        created = c.post("/admin/api/v1/virtual", json={
            "name": name, "entries": ["m", "n"], "params": {"temperature": 0.3}})
        assert created.status_code == 201, created.text
        row = created.json()
        doc = c.get("/admin/api/v1/config?format=json").json()
        entry = next(e for e in doc["virtual_profiles"] if e["name"] == name)
        assert entry["params"] == {"temperature": 0.3}

        # Clear then round-trip the exported entry restores params.
        c.patch(f"/admin/api/v1/virtual/{row['id']}", json={"params": {}})
        imported = c.post("/admin/api/v1/config?format=json", json={"version": 2, "virtual_profiles": [entry]})
        assert imported.status_code == 200, imported.text
        assert c.get(f"/admin/api/v1/virtual/{row['id']}").json()["params"] == {"temperature": 0.3}

        # Bad params in a config document are refused whole, creating nothing.
        refused = c.post("/admin/api/v1/config?format=json", json={
            "version": 2,
            "virtual_profiles": [{"name": bad, "entries": ["m"], "params": {"messages": []}}],
        })
        assert refused.status_code == 422, refused.text
        assert not any(p["name"] == bad for p in c.get("/admin/api/v1/virtual").json())
        assert c.delete(f"/admin/api/v1/virtual/{row['id']}").status_code == 204
