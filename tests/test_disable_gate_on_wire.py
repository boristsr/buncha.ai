"""#826: does the gate actually close? Measured at the engine, not at the scheduler.

The maintainer's observation of 2026-12-12 night: *"I disabled a server last night and i saw multiple
requests go through it after i had disabled it."* #406 (ruled 2026-12-13) is the policy half — a disable
is a **cut**, so parked waiters are released and nothing new is admitted — and `tests/test_disable_cut.py`
proves the queue's side of that from the scheduler's own tables. What neither side of that evidence does
is count **requests that reached an engine**, which is the thing the maintainer actually saw.

This rig therefore puts a counting engine behind a live router and reads the engine's own log:

* one machine, one slot, one slow request occupying it, and a second caller parked in that machine's queue;
* the switch flipped while both are outstanding;
* the parked caller must be refused, and the engine must show nothing added after the switch — the one
  request already inside it finishes, which is exactly what #406 protects;
* a caller arriving after the switch must be refused without the engine being dialed at all;
* re-enabling must put the machine back, so the run proves the gate closes *and* opens;
* and the same measurement on a machine with **two** busy slots, because the maintainer's sentence says
  *multiple* requests finished — several in-flight streams finishing is the ruling, not a defect, while the
  slots they free must go to nobody.

Everything here is the wire: `POST /admin/api/v1/servers/{id}/disable`, `POST /v1/chat/completions`,
the router's real scheduler timers, and the engine's request counter. Nothing stubs the dispatch path.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import time
import uuid

import httpx
import pytest
from fastapi import FastAPI, Request
from sqlmodel import select

import live_uvicorn
from buncha_ai.auth.tokens import generate_admin_token, generate_client_key, hash_token
from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app as router_app
from buncha_ai.models import (
    AdminApiToken,
    ClientKey,
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    User,
)
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.routing.log_writer import flush_logs

# Long set (#354): the rig waits on a real engine turn (1.5 s) and on the queue's release, so a run is
# several seconds. Never part of the quick set.
pytestmark = pytest.mark.slow

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]


@contextlib.contextmanager
def _settings(**overrides):
    """Override live settings on the cached instance (restored afterwards)."""
    s = get_settings()
    prev = {k: getattr(s, k) for k in overrides}
    for k, v in overrides.items():
        setattr(s, k, v)
    try:
        yield
    finally:
        for k, v in prev.items():
            setattr(s, k, v)


_start = live_uvicorn.start
_shutdown = live_uvicorn.stop


async def _admin_id() -> int:
    async with get_session_factory()() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return admin.id


async def _client_key(user_id: int, name: str) -> str:
    raw = generate_client_key()
    async with get_session_factory()() as session:
        session.add(ClientKey(
            user_id=user_id, name=name, key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False,
        ))
        await session.commit()
    return raw


async def _admin_token(user_id: int, name: str) -> str:
    """An admin REST credential, minted out of band like a client key (the switch is an admin act)."""
    raw = generate_admin_token()
    async with get_session_factory()() as session:
        session.add(AdminApiToken(
            user_id=user_id, created_by=user_id, name=name, token_hash=hash_token(raw),
        ))
        await session.commit()
    return raw


async def _server(owner_id: int, engine_port: int, name: str, *, slots: int = 1) -> int:
    async with get_session_factory()() as session:
        server = Server(
            owner_id=owner_id, name=f"{name}-{engine_port}", connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", max_concurrent=slots, enabled=True,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        assert server.id is not None
        server_id = server.id
    await discover_server(server_id)
    return server_id


def _counting_engine(model: str, hits: list[float], slow_s: float) -> FastAPI:
    """A stand-in engine that records the wall-clock time of every request it was actually asked for.

    The list is the measurement. The router's own ledger records admissions, so a dispatch that should
    not have happened appears here and nowhere else — which is exactly the fact #826 is about.
    """
    app = FastAPI(openapi_url=None)

    @app.get("/v1/models")
    async def _models():
        return {"object": "list", "data": [{"id": model, "object": "model", "owned_by": "mock"}]}

    @app.post("/v1/chat/completions")
    async def _chat(request: Request):
        await request.json()
        hits.append(time.monotonic())
        await asyncio.sleep(slow_s)
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:8]}", "object": "chat.completion",
            "created": int(time.time()), "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    return app


async def _chat(client: httpx.AsyncClient, key: str, model: str) -> httpx.Response:
    return await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "messages": [{"role": "user", "content": "hello"}]},
    )


async def _disable(client: httpx.AsyncClient, token: str, server_id: int, *, enabled: bool) -> int:
    """The operator's switch over REST — `enable` and `disable` are the two directions of one route pair."""
    path = f"/admin/api/v1/servers/{server_id}/{'enable' if enabled else 'disable'}"
    resp = await client.post(path, headers={"Authorization": f"Bearer {token}"})
    return resp.status_code


async def _rows(model: str) -> list[RequestLog]:
    await flush_logs()
    async with get_session_factory()() as session:
        rows = (await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model)
        )).all()
    return list(rows)


async def _wait(predicate, label: str, timeout_s: float = 10.0) -> None:
    """Poll a condition on a real clock, with the failure named if it never becomes true."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(label)


@contextlib.asynccontextmanager
async def _rig(*, slow_s: float = 1.5, slots: int = 1):
    """One enabled machine, `slots` engine slots, one counting engine, one live router, one client key."""
    model = f"gate-{uuid.uuid4().hex[:8]}"
    hits: list[float] = []
    engine = await _start(_counting_engine(model, hits, slow_s))
    router = await _start(router_app)
    client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{router.port}", timeout=30)
    admin_id = await _admin_id()
    key = await _client_key(admin_id, f"gate-{model[:12]}")
    token = await _admin_token(admin_id, f"gate-{model[:12]}")
    server_id = await _server(admin_id, engine.port, "gate", slots=slots)
    try:
        yield client, key, token, server_id, model, hits
    finally:
        await client.aclose()
        await _shutdown(engine, router)


async def test_the_engine_is_asked_nothing_after_the_switch_and_the_waiter_is_refused():
    """#826's answer at the engine: a disable stops dispatch, and the parked caller is refused.

    The run has one engine request in it — the in-flight one #406 protects. Anything the engine was
    asked for *after* the switch is the bug the maintainer reported, so `hits` is compared against the
    switch's own timestamp rather than against a count the test picked in advance.
    """
    async with _rig() as (client, key, token, server_id, model, hits):
        served = await _chat(client, key, model)
        assert served.status_code == 200, served.text
        assert len(hits) == 1

        busy = asyncio.create_task(_chat(client, key, model))
        await _wait(lambda: len(hits) == 2, "the second request never reached the engine, so nothing is queued")
        await asyncio.sleep(0.2)  # the third caller parks in this machine's queue
        parked = asyncio.create_task(_chat(client, key, model))
        await asyncio.sleep(0.2)

        switched_at = time.monotonic()
        assert await _disable(client, token, server_id, enabled=False) == 200

        # The waiter is released at the switch rather than paid for with `queue_wait_timeout_s` (#406).
        waiter = await parked
        assert waiter.status_code == 503, waiter.text
        assert waiter.json()["error"]["code"] == "server_offline", waiter.text

        # A caller arriving after the switch must be refused without the endpoint being dialed (#33).
        after = await _chat(client, key, model)
        assert after.status_code == 503, after.text
        first = await busy
        assert first.status_code == 200, first.text  # the in-flight request finishes untouched

        late = [h for h in hits if h > switched_at]
        assert late == [], (
            f"{len(late)} request(s) reached the engine after the switch: the gate did not close"
        )
        # Warm-up, then the one request that was already in the engine when the switch landed. The
        # parked caller never reached it, and neither did the caller that arrived afterwards.
        assert len(hits) == 2, [round(h, 3) for h in hits]

        rows = await _rows(model)
        classes = [(r.status, r.error_class) for r in rows]
        assert (200, None) in classes, classes
        assert sum(1 for s, c in classes if s == 503 and c == "server_offline") == 1, classes
        assert sum(1 for s, c in classes if s == 503 and c == "model_unavailable") == 1, classes
        # A refusal is an admission decision, so it carries no server id (#133): the ledger cannot
        # blame the machine for a request it was never asked to serve.
        assert all(r.server_id is None for r in rows if r.status == 503), classes


async def test_re_enabling_puts_the_machine_back_in_rotation():
    """The other half of the gate: an enable is reversible, so a refusal is not permanent (#406).

    Without this, a test that only proves nothing is served while a row is off could be satisfied by a
    machine that has simply stopped routing anything at all.
    """
    async with _rig(slow_s=0.4) as (client, key, token, server_id, model, hits):
        assert await _disable(client, token, server_id, enabled=False) == 200
        refused = await _chat(client, key, model)
        assert refused.status_code == 503, refused.text
        assert hits == [], "a disabled machine was dialed before anyone enabled it"

        assert await _disable(client, token, server_id, enabled=True) == 200
        served = await _chat(client, key, model)
        assert served.status_code == 200, served.text
        assert len(hits) == 1


async def test_every_request_already_in_the_engine_finishes_after_the_switch():
    """The boundary the maintainer's sentence sits on: *several* finished, and that is the ruling.

    "Multiple requests went through it" is not one defect when the machine had several slots busy — a
    disable protects what has already reached the engine, up to `max_concurrent` of it, and takes nothing
    away from those streams (no cancellation, no refusal on the way out). What it must not do is let the
    machine's **freed** slots go to parked callers (#124's drain, reversed by #406), so this rig counts
    the engine's requests rather than the router's responses: two slots busy, one caller queued, and the
    engine asked exactly twice however long those two take after the switch.
    """
    async with _rig(slow_s=1.5, slots=2) as (client, key, token, server_id, model, hits):
        busy = [asyncio.create_task(_chat(client, key, model)) for _ in range(2)]
        await _wait(lambda: len(hits) == 2, "both slots never reached the engine")
        await asyncio.sleep(0.2)
        parked = asyncio.create_task(_chat(client, key, model))
        await asyncio.sleep(0.2)

        switched_at = time.monotonic()
        assert await _disable(client, token, server_id, enabled=False) == 200

        waiter = await parked
        assert waiter.status_code == 503, waiter.text
        answers = await asyncio.gather(*busy)
        assert [r.status_code for r in answers] == [200, 200], [r.text for r in answers]
        assert [h for h in hits if h > switched_at] == [], (
            "a freed slot was handed to a parked caller after the switch — #124's drain, not #406's cut"
        )
        assert len(hits) == 2, [round(h, 3) for h in hits]
