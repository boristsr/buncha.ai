"""Per-model generation defaults (#150): stored per (server, model), injected fill-missing-only.

The stored blob is a JSON object of top-level request fields — the maintainer's own OpenCode
config shape (temperature / top_p / top_k / min_p / presence_penalty / repetition_penalty) plus
engine extras (reasoning_effort, chat_template_kwargs). The Model params page edits the known
knobs as a structured field array (#152) — blank fields store nothing — with engine extras
behind a collapsed custom-fields JSON section. Three surfaces are covered here:

- proxy dispatch: chat completions / completions / responses bodies get the stored fields the
  request omitted; a field the request sent is never overwritten; embeddings bodies and warm
  probes are never injected; the defaults follow a model onto its sticky responses chain;
- storage: re-discovery never rewrites the column (the cost-column precedent), and a
  hand-broken blob behaves as "no defaults" instead of breaking routing;
- admin surfaces: the Model params page (structured save / guard errors / clear / advanced
  extras / copy / apply / owner-or-admin visibility) and its REST mirror
  /admin/api/v1/model-params, including known-field typing (#152) and the /fields contract.

The mock engine records every body it receives in _SEEN, so "what the engine actually got" is
asserted directly — the only witness that matters for an injection feature. Discovery's inference-free
probes (#192, #64) are the deliberate exception: they are rejected at the mock's validation layer and
never recorded, because they are not served requests.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.auth.tokens import generate_admin_token, generate_client_key, hash_token
from buncha_ai.db import get_session_factory
from buncha_ai.genparams import (
    KNOWN_PARAM_FIELDS,
    ParamsError,
    build_params,
    parse_params_json,
)
from buncha_ai.main import app
from buncha_ai.models import (
    AdminApiToken,
    ClientKey,
    ConnectMode,
    KeyPriority,
    ModelStatus,
    Server,
    ServerModel,
    User,
)
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59997"

# The maintainer's OpenCode sampling settings (dotfiles/opencode/opencode.json) — the initial
# param shape this feature was designed around.
DEFAULTS = {
    "temperature": 1.0,
    "top_p": 0.95,
    "top_k": 20,
    "min_p": 0.0,
    "presence_penalty": 0.0,
    "repetition_penalty": 1.0,
    "reasoning_effort": "high",
    "chat_template_kwargs": {"enable_thinking": False},
}


# --------------------------------------------------------------------------- echo engine
# Records every JSON body each endpoint receives, keyed by serving port, in arrival order.
# Model ids are port-unique so one test's servers never collide with another's routing.
engine_app = FastAPI()
_SEEN: dict[int, list[dict]] = {}


def _record(request: Request, body: dict) -> None:
    _SEEN.setdefault(request.url.port, []).append(body)


@engine_app.get("/v1/models")
async def _models(request: Request):
    port = request.url.port
    return {"object": "list", "data": [
        {"id": f"chat-{port}", "object": "model", "owned_by": "mock", "context_length": 4096},
        {"id": f"embed-{port}", "object": "model", "owned_by": "mock"},
    ]}


@engine_app.post("/v1/chat/completions")
async def _chat(request: Request):
    body = await request.json()
    if not body.get("messages"):
        # #197's route battery arrives with a model id or an empty body and no `messages`; the same
        # validation-layer answer a real engine gives (`"'messages' field is required"`) — and, like
        # #64's embeddings probe beside it, a probe is not a served request and is never recorded.
        return JSONResponse({"error": "'messages' field is required"}, status_code=400)
    _record(request, body)
    return {
        "id": "chatcmpl-p150", "object": "chat.completion", "model": body.get("model"),
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


@engine_app.post("/v1/completions")
async def _completions(request: Request):
    body = await request.json()
    if not body.get("prompt"):
        # #197's route battery, same rule as the chat handler above.
        return JSONResponse({"error": "'prompt' field is required"}, status_code=400)
    _record(request, body)
    return {
        "id": "cmpl-p150", "object": "text_completion", "model": body.get("model"),
        "choices": [{"index": 0, "text": "ok", "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


@engine_app.post("/v1/embeddings")
async def _embed(request: Request):
    body = await request.json()
    if not body.get("input"):
        # #64's per-door battery arrives here with an empty body; a real engine's validation layer
        # answers it (`"'input' field is required"`) without serving or recording a request.
        return JSONResponse({"error": "'input' field is required"}, status_code=400)
    _record(request, body)
    return {"object": "list", "model": body.get("model"),
            "data": [{"object": "embedding", "embedding": [0.1, 0.2, 0.3], "index": 0}]}


@engine_app.post("/v1/responses")
async def _responses(request: Request):
    body = await request.json()
    if not body.get("input") and not body.get("messages"):
        # #197's route battery, same rule as above. The Responses API takes either `input` or
        # `messages`, so the guard accepts both; the refusal still names `input`, which is what makes
        # discovery's claim about this route conclusive.
        return JSONResponse({"error": "'input' field is required"}, status_code=400)
    _record(request, body)
    return {
        "id": f"resp-p150-{uuid.uuid4().hex[:8]}", "object": "response",
        "model": body.get("model"), "status": "completed",
        "output": [{"type": "message", "content": [{"type": "output_text", "text": "hi"}]}],
    }


# --------------------------------------------------------------------------- harness (test_proxy pattern)
def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def _start(server_app: FastAPI, port: int):
    config = uvicorn.Config(server_app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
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
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return admin.id


async def _create_key(user_id: int) -> str:
    raw = generate_client_key()
    async with get_session_factory()() as session:
        session.add(ClientKey(
            user_id=user_id, name="p150-key", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False,
        ))
        await session.commit()
    return raw


async def _create_server(owner_id: int, engine_port: int, *, single_model: bool = False) -> tuple[int, str]:
    name = f"p150-{uuid.uuid4().hex[:8]}"
    async with get_session_factory()() as session:
        server = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", single_model_mode=single_model,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        sid = server.id
    await discover_server(sid)  # first health check doubles as discovery (§6.6)
    return sid, name


async def _model_row(server_id: int, model_id: str) -> ServerModel:
    async with get_session_factory()() as session:
        row = (await session.exec(select(ServerModel).where(
            ServerModel.server_id == server_id, ServerModel.model_id == model_id
        ))).first()
        assert row is not None and row.id is not None
        return row


async def _set_params(row_id: int, blob: str) -> None:
    async with get_session_factory()() as session:
        row = await session.get(ServerModel, row_id)
        assert row is not None
        row.params_json = blob
        session.add(row)
        await session.commit()


async def _read_params(row_id: int) -> str:
    async with get_session_factory()() as session:
        row = await session.get(ServerModel, row_id)
        assert row is not None
        return row.params_json


# --------------------------------------------------------------------------- proxy injection
async def test_defaults_fill_only_the_fields_the_request_omitted():
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        sid, name = await _create_server(admin_id, engine_port)
        row = await _model_row(sid, f"chat-{engine_port}")
        await _set_params(row.id, json.dumps(DEFAULTS))

        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {key}"},
        ) as client:
            plain = await client.post(
                "/v1/chat/completions",
                json={"model": f"{name}/chat-{engine_port}",
                      "messages": [{"role": "user", "content": "hi"}]},
            )
            assert plain.status_code == 200, plain.text
            picked = await client.post(
                "/v1/chat/completions",
                json={"model": f"{name}/chat-{engine_port}",
                      "messages": [{"role": "user", "content": "hi again"}],
                      "temperature": 0.3, "top_k": 5, "reasoning_effort": "low"},
            )
            assert picked.status_code == 200, picked.text

        first, second = _SEEN[engine_port]
        # The unmodified request gets every stored field, and the model is still rewritten bare.
        assert first["model"] == f"chat-{engine_port}"
        for key_name, value in DEFAULTS.items():
            assert first.get(key_name) == value, f"{key_name} should have been injected"
        # Fields the requester sent win verbatim; the rest of the blob still fills in.
        assert second["temperature"] == 0.3 and second["top_k"] == 5 and second["reasoning_effort"] == "low"
        assert second["top_p"] == DEFAULTS["top_p"] and second["min_p"] == DEFAULTS["min_p"]
        # Nested engine extras ride through untouched (top-level fill-missing only).
        assert second["chat_template_kwargs"] == {"enable_thinking": False}
    finally:
        await _shutdown(engine, router)


async def test_completions_get_defaults_embeddings_do_not():
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        sid, name = await _create_server(admin_id, engine_port)
        blob = json.dumps({"temperature": 1.0, "max_tokens": 128})
        await _set_params((await _model_row(sid, f"chat-{engine_port}")).id, blob)
        await _set_params((await _model_row(sid, f"embed-{engine_port}")).id, blob)

        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {key}"},
        ) as client:
            comp = await client.post(
                "/v1/completions",
                json={"model": f"{name}/chat-{engine_port}", "prompt": "hi"},
            )
            assert comp.status_code == 200, comp.text
            emb = await client.post(
                "/v1/embeddings", json={"model": f"{name}/embed-{engine_port}", "input": "hi"}
            )
            assert emb.status_code == 200, emb.text

        comp_body, emb_body = _SEEN[engine_port]
        assert comp_body.get("temperature") == 1.0 and comp_body.get("max_tokens") == 128
        # The embeddings row carries the very same blob — the endpoint gate, not the blob,
        # is what keeps sampling fields out of an embeddings body.
        assert "temperature" not in emb_body and "max_tokens" not in emb_body
        assert set(emb_body) == {"model", "input"}
    finally:
        await _shutdown(engine, router)


async def test_defaults_reapply_on_a_sticky_responses_chain():
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        sid, name = await _create_server(admin_id, engine_port)
        await _set_params((await _model_row(sid, f"chat-{engine_port}")).id,
                          json.dumps({"temperature": 1.0, "top_p": 0.95}))

        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {key}"},
        ) as client:
            created = await client.post(
                "/v1/responses", json={"model": f"{name}/chat-{engine_port}", "input": "hi"}
            )
            assert created.status_code == 200, created.text
            rid = created.json()["id"]
            follow = await client.post(
                "/v1/responses",
                json={"model": f"{name}/chat-{engine_port}", "input": "again",
                      "previous_response_id": rid},
            )
            assert follow.status_code == 200, follow.text

        first, second = _SEEN[engine_port]
        assert first.get("temperature") == 1.0 and first["input"] == "hi"
        # The chain really stuck (the id reached the engine), and the sticky turn re-sees the
        # same defaults — sticky routing resolves the persisted model row, not a synthetic one.
        assert second["previous_response_id"] == rid
        assert second.get("temperature") == 1.0 and second.get("top_p") == 0.95
    finally:
        await _shutdown(engine, router)


async def test_warm_probe_never_carries_the_defaults():
    """#103 × #150: the internal 1-token warm-up probe is the router's own body — stored
    defaults must not ride on it (max_tokens 128 on a probe could turn a warm-up into a load
    storm), and the client request it precedes still gets them."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        sid, name = await _create_server(admin_id, engine_port, single_model=True)
        await _set_params((await _model_row(sid, f"chat-{engine_port}")).id,
                          json.dumps({"max_tokens": 128, "temperature": 1.0}))

        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {key}"},
        ) as client:
            resp = await client.post(
                "/v1/chat/completions",
                json={"model": f"{name}/chat-{engine_port}",
                      "messages": [{"role": "user", "content": "real"}]},
            )
            assert resp.status_code == 200, resp.text

        bodies = _SEEN[engine_port]
        probes = [b for b in bodies if b.get("messages", [{}])[0].get("content") == "warmup"]
        reals = [b for b in bodies if b not in probes]
        assert probes, "the warm gate must have probed this opaque single-model engine"
        for probe in probes:
            assert probe["max_tokens"] == 1
            assert "temperature" not in probe
        assert any(b.get("max_tokens") == 128 and b.get("temperature") == 1.0 for b in reals), \
            "the real request must still receive the defaults"
        assert any(b["messages"][0]["content"] == "real" for b in reals)
    finally:
        await _shutdown(engine, router)


async def test_stored_params_survive_rediscovery():
    """The write path validates, the storage path endures: a second discovery pass rewrites
    context/capabilities/status but must never touch params_json (the cost-column precedent)."""
    engine_port = _free_port()
    engine = await _start(engine_app, engine_port)
    try:
        admin_id = await _admin_id()
        sid, _name = await _create_server(admin_id, engine_port)
        row = await _model_row(sid, f"chat-{engine_port}")
        blob = json.dumps({"temperature": 1.0, "top_k": 20})
        await _set_params(row.id, blob)
        await discover_server(sid)  # a second health-check pass must not rewrite the column
        assert await _read_params(row.id) == blob
    finally:
        await _shutdown(engine)


async def test_a_malformed_blob_behaves_as_no_defaults():
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(app, router_port)
    try:
        admin_id = await _admin_id()
        key = await _create_key(admin_id)
        sid, name = await _create_server(admin_id, engine_port)
        row = await _model_row(sid, f"chat-{engine_port}")
        await _set_params(row.id, "{ not valid json")  # hand-broken row: validation lives on the write path

        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {key}"},
        ) as client:
            resp = await client.post(
                "/v1/chat/completions",
                json={"model": f"{name}/chat-{engine_port}",
                      "messages": [{"role": "user", "content": "hi"}]},
            )
            assert resp.status_code == 200, resp.text

        body = _SEEN[engine_port][-1]
        assert set(body) == {"model", "messages"}  # routed exactly as if no params existed
    finally:
        await _shutdown(engine, router)


# --------------------------------------------------------------------------- admin REST mirror
async def _seed_owner() -> tuple[int, str, str]:
    """A login-able *normal* user (owners manage their own models' params, no admin needed)."""
    username, password = f"p150-{uuid.uuid4().hex[:8]}", "p150pass123"
    async with get_session_factory()() as session:
        user = User(username=username, password_hash=hash_password(password),
                    is_admin=False, is_active=True)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user.id, username, password


async def _mint_admin_token(user_id: int) -> str:
    """A bearer token for the REST mirror (the OpenAPI-advertised auth path, §10.2)."""
    raw = generate_admin_token()
    async with get_session_factory()() as session:
        session.add(AdminApiToken(
            user_id=user_id, name="p150-rest", token_hash=hash_token(raw),
            expires_at=datetime.now(UTC) + timedelta(days=1),
        ))
        await session.commit()
    return raw


async def test_rest_mirror_scopes_lists_and_drives_patch_copy_apply():
    """GET list scoping (stranger 404s a hidden row, owner sees their own), PATCH validation,
    copy, apply-to-server — the whole REST surface, bearer-token authenticated, no SSR page."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(app, router_port)
    try:
        admin_id = await _admin_id()
        sid, _name = await _create_server(admin_id, engine_port)
        chat_row = await _model_row(sid, f"chat-{engine_port}")
        embed_row = await _model_row(sid, f"embed-{engine_port}")
        token = await _mint_admin_token(admin_id)
        bob_id, _u, _p = await _seed_owner()
        bob_token = await _mint_admin_token(bob_id)
        base = f"http://127.0.0.1:{router_port}"
        api = "/admin/api/v1/model-params"
        async with httpx.AsyncClient(base_url=base) as client:
            admin_h = {"Authorization": f"Bearer {token}"}
            bob_h = {"Authorization": f"Bearer {bob_token}"}

            # A stranger's list never holds the row, and touching it 404s like the servers API.
            listed = (await client.get(api, headers=bob_h)).json()
            assert all(item["id"] not in (chat_row.id, embed_row.id) for item in listed)
            patched = await client.patch(f"{api}/{chat_row.id}", headers=bob_h,
                                         json={"params": {"temperature": 1.0}})
            assert patched.status_code == 404

            # The admin sees the rows and stores params; validation mirrors the page's.
            listed = (await client.get(api, headers=admin_h)).json()
            own = {item["id"]: item for item in listed if item["server_id"] == sid}
            assert set(own) == {chat_row.id, embed_row.id}
            patched = await client.patch(f"{api}/{chat_row.id}", headers=admin_h,
                                         json={"params": {"temperature": 2.5,
                                                          "chat_template_kwargs": {"e": 1}}})
            assert patched.status_code == 200, patched.text
            assert patched.json()["params"] == {"temperature": 2.5,
                                                "chat_template_kwargs": {"e": 1}}
            assert json.loads(await _read_params(chat_row.id)) == {"temperature": 2.5,
                                                                   "chat_template_kwargs": {"e": 1}}
            bad = await client.patch(f"{api}/{chat_row.id}", headers=admin_h,
                                     json={"params": {"previous_response_id": "x"}})
            assert bad.status_code == 400 and "cannot carry a default" in bad.json()["detail"]

            copied = await client.post(f"{api}/{embed_row.id}/copy", headers=admin_h,
                                       json={"copy_from": chat_row.id})
            assert copied.status_code == 200
            assert json.loads(await _read_params(embed_row.id)) == {"temperature": 2.5,
                                                                    "chat_template_kwargs": {"e": 1}}
            applied = await client.post(f"{api}/{chat_row.id}/apply-to-server", headers=admin_h)
            assert applied.status_code == 200 and applied.json()["updated"] == 1

            cleared = await client.patch(f"{api}/{chat_row.id}", headers=admin_h,
                                         json={"params": None})
            assert cleared.status_code == 200 and cleared.json()["params"] == {}
            assert await _read_params(chat_row.id) == "{}"
    finally:
        await _shutdown(engine, router)


async def test_an_admin_editing_a_foreign_row_is_told_it_is_foreign():
    """#435: params rights are owner-**or**-admin, so an admin writes rows that are not theirs — and those
    are precisely the writes #243 D records on the owner's server and announces to them. The row now says
    which case it is, on the listing and on the write answer, so an agent can say "this will be announced"
    before it makes the change instead of guessing after. A normal account never sees a false row: the flag
    and the scoping have to agree with each other."""
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(engine_app, engine_port)
    router = await _start(app, router_port)
    try:
        admin_id = await _admin_id()
        owner_id, _username, _password = await _seed_owner()
        admin_srv, _aname = await _create_server(admin_id, engine_port)
        foreign_srv, _fname = await _create_server(owner_id, engine_port)
        mine = await _model_row(admin_srv, f"chat-{engine_port}")
        theirs = await _model_row(foreign_srv, f"chat-{engine_port}")

        api = "/admin/api/v1/model-params"
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
            admin_h = {"Authorization": f"Bearer {await _mint_admin_token(admin_id)}"}
            listed = {item["id"]: item for item in (await client.get(api, headers=admin_h)).json()}
            assert listed[mine.id]["owned_by_caller"] is True
            assert listed[theirs.id]["owned_by_caller"] is False, \
                "the admin's fleet-wide listing must name the rows that are not its own"

            written = await client.patch(f"{api}/{theirs.id}", headers=admin_h,
                                         json={"params": {"temperature": 0.3}})
            assert written.status_code == 200, written.text
            assert written.json()["owned_by_caller"] is False, \
                "the write answer repeats the flag: no second request to work out whose row was changed"

            owner_h = {"Authorization": f"Bearer {await _mint_admin_token(owner_id)}"}
            own = (await client.get(api, headers=owner_h)).json()
            assert theirs.id in {item["id"] for item in own}
            assert all(item["server_id"] == foreign_srv for item in own), \
                "the owner's listing is their machine only, not the fleet"
            assert all(item["owned_by_caller"] for item in own), \
                "an owner is never told its own row is somebody else's"
    finally:
        await _shutdown(engine, router)


# --------------------------------------------------------------------------- admin surfaces (SSR + REST)
async def _seed_params_server(owner_id: int) -> tuple[int, str, dict[str, int]]:
    """A dead-engine server (rows survive: tombstones only happen on re-online) with three
    models. Returns (server_id, server_name, {model_name: row_id})."""
    name = f"p150srv-{uuid.uuid4().hex[:8]}"
    async with get_session_factory()() as session:
        server = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url=DEAD_ENGINE,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        rows: dict[str, int] = {}
        for model in ("p150-alpha", "p150-beta", "p150-gamma"):
            row = ServerModel(server_id=server.id, model_id=model, status=ModelStatus.ready)
            session.add(row)
            await session.commit()
            await session.refresh(row)
            rows[model] = row.id
        return server.id, name, rows


def _login_as(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": username, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient) -> str:
    client.get("/model-params")
    return client.cookies.get("lr_csrf")


def _post_form(client: TestClient, url: str, **fields) -> str:
    """Submit one model card's structured form (blank knobs are still sent — a blank field is
    the editor's way of clearing a stored default)."""
    data = {f"f_{k}": "" for k in KNOWN_PARAM_FIELDS}
    data["params_extra"] = ""
    data.update({k: v for k, v in fields.items() if v is not None})
    data["csrf_token"] = _csrf(client)
    return client.post(url, follow_redirects=True, data=data).text


def test_params_page_edits_structured_fields_and_guards_typos():
    _uid, username, password = asyncio.run(_seed_owner())
    _sid, sname, rows = asyncio.run(_seed_params_server(_uid))
    alpha, beta = rows["p150-alpha"], rows["p150-beta"]
    with TestClient(app) as c:
        _login_as(c, username, password)
        page = c.get("/model-params").text
        assert sname in page and "p150-alpha" in page
        # The structured knob array replaced the raw-JSON textarea (#152): labelled inputs,
        # the grey Default placeholder, and a collapsed custom-fields section for extras.
        assert 'name="f_temperature"' in page and 'placeholder="Default"' in page
        assert 'name="params_extra"' in page and 'name="params_json"' not in page
        # A model with no stored defaults renders NO summary chip (#170): the old
        # "no defaults — injects nothing" placeholder was noise on every untouched model.
        assert "no defaults" not in page and "(temperature" not in page
        # Tap-safe tooltips (#170): the page mounts the shared #tooltip element and loads
        # ui.js, so the "?" badges reveal on hover/focus/tap like on the server page.
        assert 'id="tooltip"' in page and 'src="/static/ui.js"' in page
        # Field layout (#171): every hint sits inline right after its field name (never a
        # disconnected item below the input) and is tab-skipped, so tabbing runs
        # input-to-input; hover/tap still reveals the hint. The count check means no hint
        # renders outside the label header.
        inline = re.findall(
            r'<span class="params-label">[^<]*<button type="button" class="tip" tabindex="-1"',
            page)
        cards = page.count('<details class="params-model"')
        assert len(inline) == cards * len(KNOWN_PARAM_FIELDS) == page.count('class="tip"')

        html = _post_form(c, f"/model-params/{alpha}",
                          f_temperature="0.6", f_top_k="20", f_reasoning_effort="high")
        assert "Params updated" in html
        assert json.loads(asyncio.run(_read_params(alpha))) == {
            "temperature": 0.6, "top_k": 20, "reasoning_effort": "high"}
        # Stored knobs come back prefilled in their own inputs (values your clients send still
        # win — #150 injection semantics are unchanged), and they never leak into the advanced
        # textarea: known knobs render only as structured fields.
        page = c.get("/model-params").text
        assert 'value="0.6"' in page and 'value="20"' in page and 'value="high"' in page
        assert "temperature 0.6 · top_k 20 · reasoning_effort high" in page
        assert "&#34;top_k&#34;" not in page
        assert "no defaults — injects nothing" not in page  # beta untouched: no chip at all (#170)

        # Guards catch nonsense, not engine-strict limits: each names its field.
        html = _post_form(c, f"/model-params/{beta}", f_temperature="hot")
        assert "Temperature must be a number" in html
        assert asyncio.run(_read_params(beta)) == "{}"
        html = _post_form(c, f"/model-params/{beta}", f_top_p="1.5")
        assert "Top p must be between 0 and 1" in html
        assert asyncio.run(_read_params(beta)) == "{}"
        html = _post_form(c, f"/model-params/{beta}", f_max_tokens="0")
        assert "Max tokens must be at least 1" in html
        assert asyncio.run(_read_params(beta)) == "{}"

        # A valid save through one field… then blanking every field clears the defaults.
        _post_form(c, f"/model-params/{beta}", f_top_p="0.5")
        assert json.loads(asyncio.run(_read_params(beta))) == {"top_p": 0.5}
        _post_form(c, f"/model-params/{beta}", f_top_p="")
        assert asyncio.run(_read_params(beta)) == "{}"


def test_advanced_extras_carry_engine_specific_fields():
    """Engine extras stay free-form JSON, but run through the same blob rules as before."""
    _uid, username, password = asyncio.run(_seed_owner())
    _sid, _sname, rows = asyncio.run(_seed_params_server(_uid))
    alpha = rows["p150-alpha"]
    with TestClient(app) as c:
        _login_as(c, username, password)

        html = _post_form(c, f"/model-params/{alpha}",
                          f_temperature="0.6",
                          params_extra='{"chat_template_kwargs": {"enable_thinking": false},'
                                       ' "min_p": 0.1}')
        assert "Params updated" in html
        assert json.loads(asyncio.run(_read_params(alpha))) == {
            "temperature": 0.6, "min_p": 0.1, "chat_template_kwargs": {"enable_thinking": False}}
        # A known knob stored via extras migrates into its structured input on reload, and the
        # extras textarea then holds only the engine extras.
        page = c.get("/model-params").text
        assert 'value="0.1"' in page
        assert "&#34;chat_template_kwargs&#34;" in page and "&#34;min_p&#34;" not in page

        # A known knob present in both sections is refused — edit it in one place.
        html = _post_form(c, f"/model-params/{alpha}",
                          f_min_p="0.2", params_extra='{"min_p": 0.1}')
        assert "appears in both the fields above and the custom fields" in html
        assert json.loads(asyncio.run(_read_params(alpha))) == {
            "temperature": 0.6, "min_p": 0.1, "chat_template_kwargs": {"enable_thinking": False}}

        # The reserved-field and JSON rules still guard the extras path.
        html = _post_form(c, f"/model-params/{alpha}", params_extra='{"stream": true}')
        assert "cannot carry a default" in html
        html = _post_form(c, f"/model-params/{alpha}", params_extra="not json{[")
        assert "valid JSON object" in html
        assert json.loads(asyncio.run(_read_params(alpha))) == {
            "temperature": 0.6, "min_p": 0.1, "chat_template_kwargs": {"enable_thinking": False}}


def test_copy_from_and_apply_to_server_actions():
    _uid, username, password = asyncio.run(_seed_owner())
    _sid, _sname, rows = asyncio.run(_seed_params_server(_uid))
    alpha, beta, gamma = rows["p150-alpha"], rows["p150-beta"], rows["p150-gamma"]
    with TestClient(app) as c:
        _login_as(c, username, password)
        _post_form(c, f"/model-params/{alpha}", f_temperature="0.6")
        r = c.post(f"/model-params/{beta}/copy", follow_redirects=True, data={
            "copy_from": alpha, "csrf_token": _csrf(c),
        })
        assert "Copied params from" in r.text
        assert json.loads(asyncio.run(_read_params(beta))) == {"temperature": 0.6}

        _post_form(c, f"/model-params/{gamma}", f_top_p="0.5")
        r = c.post(f"/model-params/{gamma}/apply", follow_redirects=True, data={
            "csrf_token": _csrf(c),
        })
        assert "2 other model(s)" in r.text
        for row_id in (alpha, beta):
            assert json.loads(asyncio.run(_read_params(row_id))) == {"top_p": 0.5}


def test_params_page_and_rest_are_owner_or_admin_scoped():
    _uid, username, password = asyncio.run(_seed_owner())
    _sid, sname, rows = asyncio.run(_seed_params_server(_uid))
    alpha, beta, gamma = rows["p150-alpha"], rows["p150-beta"], rows["p150-gamma"]
    _buid, bob, bob_pass = asyncio.run(_seed_owner())

    with TestClient(app) as c:
        # A stranger sees none of it — page or REST — and cannot even confirm a row exists.
        _login_as(c, bob, bob_pass)
        page = c.get("/model-params").text
        assert sname not in page and "p150-alpha" not in page
        listed = c.get("/admin/api/v1/model-params").json()
        assert all(item["id"] not in rows.values() for item in listed)
        assert c.patch(f"/admin/api/v1/model-params/{alpha}",
                       json={"params": {"temperature": 1.0}}).status_code == 404
        html = _post_form(c, f"/model-params/{alpha}", f_temperature="1.0")
        assert "Model row not found." in html
        assert asyncio.run(_read_params(alpha)) == "{}"

        # The owner (a normal user) edits their own models through REST: list, PATCH, copy,
        # apply-to-server, and the same validations the page enforces.
        _login_as(c, username, password)
        listed = c.get("/admin/api/v1/model-params").json()
        own = {item["id"]: item for item in listed if item["id"] in rows.values()}
        assert set(own) == set(rows.values())

        patched = c.patch(f"/admin/api/v1/model-params/{alpha}",
                          json={"params": {"temperature": 2.5}})
        assert patched.status_code == 200, patched.text
        assert patched.json()["params"] == {"temperature": 2.5}
        assert json.loads(asyncio.run(_read_params(alpha))) == {"temperature": 2.5}

        bad = c.patch(f"/admin/api/v1/model-params/{alpha}", json={"params": {"stream": True}})
        assert bad.status_code == 400 and "cannot carry a default" in bad.json()["detail"]

        selfcopy = c.post(f"/admin/api/v1/model-params/{alpha}/copy",
                          json={"copy_from": alpha})
        assert selfcopy.status_code == 400

        copied = c.post(f"/admin/api/v1/model-params/{beta}/copy", json={"copy_from": alpha})
        assert copied.status_code == 200
        assert json.loads(asyncio.run(_read_params(beta))) == {"temperature": 2.5}

        applied = c.post(f"/admin/api/v1/model-params/{alpha}/apply-to-server")
        assert applied.status_code == 200 and applied.json()["updated"] == 2
        for row_id in (beta, gamma):
            assert json.loads(asyncio.run(_read_params(row_id))) == {"temperature": 2.5}

        # #152: REST runs the known-field guards the page applies; unknown engine extras
        # still pass through untouched.
        for body, detail in (
            ({"temperature": "hot"}, "must be a number"),
            ({"top_p": 1.5}, "between 0 and 1"),
            ({"max_tokens": 12.5}, "whole number"),
        ):
            guarded = c.patch(f"/admin/api/v1/model-params/{alpha}", json={"params": body})
            assert guarded.status_code == 400, guarded.text
            assert detail in guarded.json()["detail"], guarded.text
        assert asyncio.run(_read_params(alpha)) == '{"temperature": 2.5}'
        extras = c.patch(f"/admin/api/v1/model-params/{alpha}",
                         json={"params": {"seed": 7, "chat_template_kwargs": {"e": 1}}})
        assert extras.status_code == 200, extras.text
        assert extras.json()["params"] == {"seed": 7, "chat_template_kwargs": {"e": 1}}

        # /fields exposes the structured-form contract: the knobs the UI renders, typed.
        by_key = {f["key"]: f for f in c.get("/admin/api/v1/model-params/fields").json()}
        assert set(by_key) == set(KNOWN_PARAM_FIELDS)
        assert by_key["top_p"]["kind"] == "float" and by_key["top_p"]["max"] == 1.0
        assert by_key["max_tokens"]["kind"] == "int" and by_key["max_tokens"]["min"] == 1.0
        assert by_key["reasoning_effort"]["kind"] == "text"
        assert "messages" not in by_key and "model" not in by_key

        # An admin may edit every server's rows — and null clears them.
        _login_as(c, ADMIN_USER, ADMIN_PASS)
        cleared = c.patch(f"/admin/api/v1/model-params/{gamma}", json={"params": None})
        assert cleared.status_code == 200
        assert cleared.json()["params"] == {}
        assert asyncio.run(_read_params(gamma)) == "{}"


# --------------------------------------------------------------------------- who may edit (#678)
_GROUP_HEAD = re.compile(r'<h3>([A-Za-z0-9_.-]+) <span class="muted">#\d+</span>(.*?)</h3>', re.S)
_FORM_ROW = re.compile(r'action="/model-params/(\d+)')


def _group_heads(page: str) -> dict[str, str]:
    """Each server group's head, as `{server name: whatever follows the name}`."""
    return dict(_GROUP_HEAD.findall(page))


def _editable_rows(page: str) -> set[int]:
    """Row ids the page offers a write form for. Model names repeat across servers by design
    (`_seed_params_server` gives both the same three), so the row id is the only thing that says
    whose model a card is."""
    return {int(m) for m in _FORM_ROW.findall(page)}


def test_the_params_page_says_who_may_change_a_models_defaults():
    """#678: the ownership rule is stated where the editing happens, not only in the API reference.

    The maintainer asked "Who can change model params?" The rule was already enforced on every door
    — page and REST, save, copy and apply — and already written down in `docs/admin-api.md`; what
    carried it to the person doing the editing was nothing. That is the failure this pins: a rule an
    operator can only learn by being refused, or by reading an API doc while standing on a form.

    Two halves, both about the page rather than the rights:

    * **The rule is on the page for every viewer.** The owner needs the same sentence as the admin:
      the defaults belong to the server, and a server merely *shared with* them is not listed here at
      all — that is the case a sharer reaches for and does not find.
    * **A group the viewer does not own names its owner.** An administrator lists foreign servers
      among their own, and the card they are about to write on has to say whose machine it is and, by
      implication, whose notification is coming. On their own groups the name would be their own, so
      it does not render — the label is a fact about the viewer's relation to the server, not a
      column of data.
    """
    uid, alice, alice_pass = asyncio.run(_seed_owner())
    _sid, a_name, a_rows = asyncio.run(_seed_params_server(uid))
    buid, bob, bob_pass = asyncio.run(_seed_owner())
    _bsid, b_name, b_rows = asyncio.run(_seed_params_server(buid))

    rule = ("A model's defaults belong to the server that hosts it",
            # who may write, and what happens when it is not the owner
            "An administrator sees every server", "recorded on that server's history",
            "sent to its owner",
            # the case a sharer looks for, and the three doors the rule covers
            "shared with", "Apply to all on server")

    with TestClient(app) as c:
        _login_as(c, alice, alice_pass)
        page = c.get("/model-params").text
        for phrase in rule:
            assert phrase in page, f"the page does not state {phrase!r}"
        heads = _group_heads(page)
        assert set(heads) == {a_name}, "a normal user sees only their own server's group"
        assert _editable_rows(page) == set(a_rows.values())
        assert "owned by" not in heads[a_name], "their own name printed back at them"

    with TestClient(app) as c:
        _login_as(c, ADMIN_USER, ADMIN_PASS)
        page = c.get("/model-params").text
        heads = _group_heads(page)
        assert {a_name, b_name} <= set(heads), "an administrator lists every server's defaults"
        assert f"owned by {alice}" in heads[a_name]
        assert f"owned by {bob}" in heads[b_name]
        # The name is the only difference in the markup: the same six model editors are offered, so
        # this is an attribution, not a second and weaker form for foreign rows.
        assert _editable_rows(page) == set(a_rows.values()) | set(b_rows.values())

    with TestClient(app) as c:
        # The stranger gets neither: no group, no name, no row of someone else's to write on
        # (#141's read side) — and the page still explains the rule they are being refused by.
        _login_as(c, bob, bob_pass)
        page = c.get("/model-params").text
        assert set(_group_heads(page)) == {b_name}
        assert _editable_rows(page) == set(b_rows.values()), "a foreign model row offered a form"
        assert "owned by" not in page, "nothing to attribute: no foreign group is listed at all"
        assert "A model's defaults belong to the server that hosts it" in page


# --------------------------------------------------------------------------- non-finite numbers (#754)
def test_a_non_finite_default_is_refused_at_both_param_doors():
    """NaN and infinity are refused, because the text they would store is unreadable (#754).

    Python lets a non-finite number reach this column on every path: `float("nan")` succeeds,
    `json.loads` accepts the bare `NaN` / `Infinity` / `-Infinity` literals, and `json.dumps` writes
    them back unquoted. What lands in the column is then text `stored_params` reads as "no
    defaults", and that is the harm rather than a typing nit: the page answers *Params updated*,
    the audit entry compares `{}` with `{}` and records nothing, and every default the row did hold
    is gone — while `/apply` hands the unusable blob to every other model on the server. A range
    guard cannot see it either: `nan < min` and `nan > max` are both `False`, and an engine extra
    is never range-guarded at all.
    """
    _uid, username, password = asyncio.run(_seed_owner())
    _sid, _sname, rows = asyncio.run(_seed_params_server(_uid))
    alpha = rows["p150-alpha"]
    with TestClient(app) as c:
        _login_as(c, username, password)
        _post_form(c, f"/model-params/{alpha}", f_temperature="0.6", f_top_p="0.9")
        good = asyncio.run(_read_params(alpha))
        assert json.loads(good) == {"temperature": 0.6, "top_p": 0.9}

        # Every float knob, spelled the way Python accepts it.
        for key in ("temperature", "top_p", "min_p", "repetition_penalty",
                    "presence_penalty", "frequency_penalty"):
            for raw in ("nan", "NaN", "inf", "-inf", "Infinity", "1e999"):
                html = _post_form(c, f"/model-params/{alpha}", **{f"f_{key}": raw})
                assert "finite" in html, (key, raw)
                assert asyncio.run(_read_params(alpha)) == good, (key, raw)

        # An int knob keeps its existing wording — `int("nan")` is not a number to begin with.
        html = _post_form(c, f"/model-params/{alpha}", f_max_tokens="nan")
        assert "Max tokens must be a number" in html
        assert asyncio.run(_read_params(alpha)) == good

        # The custom-fields textarea: Python's JSON literals are refused, nested ones included.
        for extras in ('{"seed": NaN}', '{"x": Infinity}', '{"a": {"b": -Infinity}}'):
            html = _post_form(c, f"/model-params/{alpha}", params_extra=extras)
            assert "must not contain" in html, extras
            assert asyncio.run(_read_params(alpha)) == good, extras

        # The REST door sends the same literals in a JSON body, which FastAPI's own parser accepts.
        for payload in (b'{"params": {"temperature": NaN}}', b'{"params": {"seed": Infinity}}'):
            refused = c.patch(f"/admin/api/v1/model-params/{alpha}", content=payload,
                              headers={"Content-Type": "application/json"})
            assert refused.status_code == 400, refused.text
            assert "not JSON" in refused.json()["detail"], refused.text
            assert asyncio.run(_read_params(alpha)) == good

        # A refusal leaves the row readable: what this prevents is a blob that parses as nothing.
        assert json.loads(asyncio.run(_read_params(alpha))) == {"temperature": 0.6, "top_p": 0.9}


def test_no_params_door_can_write_text_that_is_not_json():
    """The serializer is a gate too, so no path can store text that reads back as no defaults.

    The doors' own checks are the first line; `allow_nan=False` is the last. Asserting the last
    line is the point — the property that matters is about what reaches the column, not about
    which check caught the value.
    """
    for raw in ('{"a": NaN}', '{"a": Infinity}', '{"a": -Infinity}', '{"a": {"b": NaN}}'):
        with pytest.raises(ParamsError, match="must not contain"):
            parse_params_json(raw)
    with pytest.raises(ParamsError, match="finite"):
        build_params({"temperature": "nan"}, "")
    with pytest.raises(ParamsError, match="must not contain"):
        build_params({}, '{"seed": NaN}')

    # The ordinary shapes still round-trip, including an extra nested object.
    assert json.loads(parse_params_json('{"seed": 7}')) == {"seed": 7}
    assert json.loads(build_params({"top_p": "0.5"}, '{"chat_template_kwargs": {"e": 1}}')) == {
        "top_p": 0.5, "chat_template_kwargs": {"e": 1}}
