"""#701: a virtual model is a pointer, so its generation defaults are the backing model's.

The maintainer ruled on 2026-12-13 (comment 23325): *a request through a virtual profile picks up the stored
defaults of the model that actually serves it*. A profile stores no defaults of its own, and there is no
per-profile blob for one to fall back to — per-profile overrides were deferred as a feature (option 2), and
defaults that applied *only* to the profile name (option 3) were rejected because they would drop the backing
model's stored values, which is the opposite of the ask.

So the ruling asks for no new mechanism, and that is the subtle part of the ticket: #150 already reads a
candidate's defaults out of its `ServerModel` row at the instant the forward body is built
(`proxy/router.py::_forward_body_for` → `genparams.stored_params(ch.sm)`), and eligibility expands a profile
into concrete `(server, model)` candidates long before that. What no test pinned is that the two rules
**compose**: a profile is the one path where the model a request ends on is not the model the caller named,
which is exactly where a reader would fear the defaults were being taken from the wrong row.

Four things are asserted, plus the documents:

* a profile request carries the backing model's stored defaults to the engine — stored through the admin REST
  door an operator actually uses, not by hand;
* when a pool spans two models whose rows hold *different* defaults, the model that answers supplies them:
  one profile name legitimately serves with different sampling values, and the profile contributes none of
  its own to either;
* a field the caller sent still wins through a profile, exactly as on a direct request (#150's rule is not
  weakened by the indirection);
* the shape that makes the deferral real rather than accidental — `VirtualProfile` has no column that could
  hold defaults, and the params door takes a `ServerModel` row id, so there is nothing for a pool to inherit.

The mock engines record every body they receive, so "what the engine was actually sent" is the witness.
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
from sqlmodel import select

from buncha_ai.admin.model_params import router as model_params_router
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


# --------------------------------------------------------------------------- echo engines
# Each engine records the bodies it is sent, keyed by its own port, so a test can say which machine
# answered and with what. Model ids are port-unique, so two servers in one test never share a row.
_SEEN: dict[int, list[dict]] = {}


def _engine_app() -> FastAPI:
    engine_app = FastAPI()

    @engine_app.get("/v1/models")
    async def _models(request: Request):
        port = request.url.port
        return {"object": "list", "data": [{"id": f"chat-{port}", "object": "model", "owned_by": "mock"}]}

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

    return engine_app


# --------------------------------------------------------------------------- harness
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


async def _create_profile(owner_id: int, entries: list[str]) -> str:
    name = f"pool-{uuid.uuid4().hex[:8]}"
    async with get_session_factory()() as s:
        s.add(VirtualProfile(owner_id=owner_id, name=name, strategy=VirtualStrategy.any,
                             entries_json=json.dumps(entries)))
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
    engine_port, router_port = _free_port(), _free_port()

    async def _go():
        await _ensure_tables()
        engine = await _start(_engine_app(), engine_port)
        router = await _start(app, router_port)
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


def test_the_model_that_answers_supplies_the_defaults_not_the_pool():
    """The ruling's real content: one name, two backing models, and each answers with its own defaults.

    A pool spanning two machines is where a reader expects the defaults to be taken from the wrong row — the
    first entry, the profile, the machine the caller walked up to. Neither: eligibility hands the walk a
    concrete model row, and #150's injection reads that row. So switching which machine may serve switches
    which sampling values the engine is sent, and the profile contributes none of its own to either.
    """
    port_a, port_b, router_port = _free_port(), _free_port(), _free_port()

    async def _go():
        await _ensure_tables()
        engine_a = await _start(_engine_app(), port_a)
        engine_b = await _start(_engine_app(), port_b)
        router = await _start(app, router_port)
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
    engine_port, router_port = _free_port(), _free_port()

    async def _go():
        await _ensure_tables()
        engine = await _start(_engine_app(), engine_port)
        router = await _start(app, router_port)
        try:
            admin = await _admin_id()
            sid = await _seed_server(admin, engine_port)
            model = f"chat-{engine_port}"
            await _store_defaults(router_port, await _mint_admin_token(admin),
                                  await _row_id(sid, model), {"temperature": 0.31, "top_k": 20})
            profile = await _create_profile(admin, [model])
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
            assert sent["top_k"] == 20  # the field the caller left out is still filled
        finally:
            _SEEN.clear()
            await _shutdown(engine, router)

    asyncio.run(_go())


# --------------------------------------------------------------------------- the shape behind the ruling
def test_a_virtual_profile_has_no_defaults_of_its_own_to_inherit():
    """Option 2 (per-profile overrides) is deferred, and this is the shape that keeps it deferred.

    The ruling says a profile is a pointer that carries no parameters. That holds because there is nowhere to
    put them: `VirtualProfile` has no column for a generation default, and the one door that writes defaults
    takes a `ServerModel` row id. A future per-profile override is therefore an additive change — a column and
    a precedence rule — and not a re-decision about who owns a model's defaults.
    """
    assert "params_json" not in VirtualProfile.model_fields
    assert "params" not in {f for f in VirtualProfile.model_fields if "param" in f}
    # Every write route on the params surface addresses a model row, never a profile.
    paths = {getattr(route, "path", "") for route in model_params_router.routes}
    assert paths, "the params router exposes no routes at all"
    assert all("{row_id}" in path or path.endswith("/fields") or path == "/admin/api/v1/model-params"
               for path in paths), f"a params route addresses something other than a model row: {paths}"


def test_both_documents_state_where_a_profile_requests_defaults_live():
    """A reader of either page finds the other's rule (#701's acceptance clause)."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    admin_api = (root / "docs" / "admin-api.md").read_text(encoding="utf-8")

    profiles = admin_api.split("### Virtual profiles (`/virtual`)")[1].split("### Model prices")[0]
    assert "#701" in profiles, "the profile surface says nothing about generation defaults"
    assert "model-params" in profiles, "the profile section does not point at where defaults live"
    # No new word for an old rule: the profile section repeats #150's own wording.
    assert "unset" in profiles

    params = admin_api.split("### Model generation params")[1].split("### ", 1)[0]
    assert "#701" in params, "the params surface says nothing about virtual models"
    assert "virtual" in params.lower()

    api = (root / "docs" / "api.md").read_text(encoding="utf-8")
    assert "carries no generation defaults of its own" in api, (
        "the client-facing guide never says that a profile name carries no sampling defaults"
    )
