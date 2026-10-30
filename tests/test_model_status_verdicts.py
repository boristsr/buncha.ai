"""#227: who owns `ServerModel.status`, and what a discovery cycle may write into it.

The column is a routing input — the ranking's warm tier and the pin gate read it — and it used to be
rewritten on every health cycle from the OpenAI `/v1/models` entry, which for LM Studio says nothing
about residency. §6.9's best-effort `ready` default therefore overwrote the `not-loaded` verdict the
engine's native endpoint had given: on `box-anon` (server 12) three cold models were stored as
`ready`, one cycle apart, with no request sent to that host in between. #218 made the hole visible by
making enrichment re-read those rows — the truthful verdict appeared for one cycle and was erased by
the next.

The rules this file encodes are the ones the ticket settled:

1. the health cycle reads native load state where the engine publishes it — one request per server
   per interval, covering all of its models, and no request at all for families that publish none;
2. that read stays separate from enrichment, which is the expensive one (Ollama fans out per model);
3. a cycle that observed no verdict writes no verdict — #218's rule for the context window, now
   applied to status;
4. the warm / residency path publishes what it observes, because models load and swap *between* the
   health intervals and that path is the only thing which sees it;
5. no staleness column and no expiry — the stored verdict is the ranking input, and the pre-dispatch
   native read remains the authority at the moment it matters.

Assertions go through the stored rows, which are the same values the Models page and
`/model-catalog` print, plus ledger rows: `model_status` is this column's history.
"""
from __future__ import annotations

import asyncio
import itertools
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
from llm_router.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    ModelStatus,
    RequestLog,
    Server,
    ServerModel,
    ServerStatus,
    ShareScope,
    User,
)
from llm_router.proxy.discovery import discover_server, publish_model_status
from llm_router.routing import warmth
from llm_router.routing.log_writer import flush_logs

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
MODEL = "verdict-model"
NATIVE_PATH = "/api/v0/models"


# --------------------------------------------------------------------------- mock engines
def _count_requests(app: FastAPI, hits: list[str]) -> FastAPI:
    """Record every path this engine was asked for, so a test can say what a cycle costs."""

    @app.middleware("http")
    async def record(request: Request, call_next):
        hits.append(request.url.path)
        return await call_next(request)

    return app


def _lmstudio_app(states: dict[str, str], hits: list[str]) -> FastAPI:
    """The LM Studio split that caused the bug: no load state on the OpenAI list, load state on the
    native endpoint, and nothing on either about residency for a model that is merely installed.

    `states` is mutable so a test can load or swap a model between cycles, and `hits` is what makes
    rule 1's cost measurable rather than asserted in prose.
    """
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": MODEL, "object": "model", "owned_by": "lmstudio"}]}

    @app.get(NATIVE_PATH)
    async def native():
        return {"object": "list", "version": "0.3.9", "data": [
            {"id": MODEL, "type": "llm", "max_context_length": 262144,
             "state": states.get(MODEL, "not-loaded")}]}

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        body = await request.json()
        if states.get(MODEL) != "loaded":
            # The swap-window signature: a cold engine refuses every attempt in milliseconds.
            return JSONResponse({"error": {"message": "model is loading", "type": "server_error"}},
                                status_code=500)
        return {"id": "chatcmpl-1", "object": "chat.completion", "model": body["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 1}}

    @app.post("/v1/moderations")
    async def moderations():
        return {"id": "mod-1", "object": "list",
                "results": [{"flagged": False, "score": 0.01, "category": "toxic"}]}

    return _count_requests(app, hits)


def _opaque_app(hits: list[str]) -> FastAPI:
    """A family that publishes no load state anywhere (vLLM-like): the OpenAI list only.

    It serves no native path at all, so the request counter proves rule 1 costs such a server
    nothing: an ordinary cycle asks for `/v1/models` and for no other path.
    """
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": MODEL, "object": "model", "owned_by": "vllm"}]}

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        body = await request.json()
        if int(body.get("max_tokens") or 0) <= 1:  # the 1-token warm probe (#103 Tier 2)
            return JSONResponse({"choices": []}, status_code=int(body.get("_probe_status") or 200))
        return {"id": "chatcmpl-2", "object": "chat.completion", "model": body["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 1}}

    @app.post("/v1/moderations")
    async def moderations():
        return {"id": "mod-2", "object": "list",
                "results": [{"flagged": False, "score": 0.01, "category": "toxic"}]}

    return _count_requests(app, hits)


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


async def _server(owner_id: int, port: int, name: str) -> int:
    """A direct server that is already online, which is what an ordinary health cycle serves.

    Online rather than offline on purpose: a server that is not online is *recovering* (#132), and
    that cycle re-reads every advertised model instead of only the new ones — a different cadence,
    covered by `test_recovery_revalidation.py`. Model ids are also unique per test's server: rows
    accumulate in one database across a suite run, so a lookup that is not scoped by `server_id`
    can read another test's row.
    """
    async with get_session_factory()() as session:
        server = Server(owner_id=owner_id, name=f"{name}-{uuid.uuid4().hex[:6]}",
                        connect_mode=ConnectMode.direct, engine_url=f"http://127.0.0.1:{port}",
                        share_scope=ShareScope.all, status=ServerStatus.online)
        session.add(server)
        await session.commit()
        await session.refresh(server)
        return server.id


async def _server_row(server_id: int) -> Server:
    async with get_session_factory()() as session:
        row = await session.get(Server, server_id)
        assert row is not None
        return row


async def _status(server_id: int, model: str = MODEL) -> ModelStatus:
    async with get_session_factory()() as session:
        row = (await session.exec(
            select(ServerModel).where(ServerModel.server_id == server_id,
                                      ServerModel.model_id == model)
        )).first()
        assert row is not None, f"no ServerModel row for {model} on server {server_id}"
        return row.status


async def _context(server_id: int, model: str = MODEL) -> int | None:
    async with get_session_factory()() as session:
        row = (await session.exec(
            select(ServerModel).where(ServerModel.server_id == server_id,
                                      ServerModel.model_id == model)
        )).first()
        assert row is not None
        return row.context_length


async def _create_key(user_id: int) -> tuple[str, int]:
    """A key of this test's own: request-log rows accumulate across tests in one database, so the
    key id is what makes the rows a test reads back its own."""
    raw = generate_client_key()
    async with get_session_factory()() as session:
        key = ClientKey(user_id=user_id, name=f"verdict-key-{uuid.uuid4().hex[:6]}",
                        key_hash=hash_token(raw), key_prefix="sk-lr-test",
                        priority=KeyPriority.medium)
        session.add(key)
        await session.commit()
        await session.refresh(key)
        return raw, key.id


async def _logs(key_id: int) -> list[RequestLog]:
    await flush_logs()
    async with get_session_factory()() as session:
        return list((await session.exec(
            select(RequestLog).where(RequestLog.key_id == key_id).order_by(RequestLog.id)
        )).all())


# --------------------------------------------------------------------------- the clobber (#227's reproduction)
async def test_an_ordinary_cycle_keeps_the_cold_verdict_the_engine_gave():
    """The ticket's reproduction: a first cycle reads `not-loaded` and stores it, and the next
    ordinary cycle — same list, same engine, same cold answer, nothing new learned — used to write
    §6.9's `ready` default back over it. The context window read in the same response survives too,
    which is #218's rule for that column."""
    hits: list[str] = []
    states = {MODEL: "not-loaded"}
    port = _free_port()
    engine = await _start(_lmstudio_app(states, hits), port)
    try:
        admin_id = await _admin_id()
        sid = await _server(admin_id, port, "clobber-gate")
        assert await discover_server(sid)
        assert await _status(sid) == ModelStatus.unloaded
        assert await _context(sid) == 262144

        assert await discover_server(sid)  # ordinary cycle: it has nothing new to say
        assert await _status(sid) == ModelStatus.unloaded, \
            "a cycle that observed nothing about residency erased the engine's verdict"
        assert await _context(sid) == 262144
    finally:
        await _shutdown(engine)


async def test_the_health_cycle_clears_a_cold_verdict_when_the_engine_loads():
    """Rule 1 is what stops rule 3 from freezing a verdict: the model loads between cycles and the
    next ordinary cycle re-reads the native endpoint and writes the new verdict — no forced refresh,
    no warm probe, no waiting for a fingerprint cycle."""
    hits: list[str] = []
    states = {MODEL: "not-loaded"}
    port = _free_port()
    engine = await _start(_lmstudio_app(states, hits), port)
    try:
        admin_id = await _admin_id()
        sid = await _server(admin_id, port, "health-clears")
        assert await discover_server(sid)
        assert await _status(sid) == ModelStatus.unloaded

        states[MODEL] = "loaded"
        assert await discover_server(sid)
        assert await _status(sid) == ModelStatus.ready

        states[MODEL] = "loading"
        assert await discover_server(sid)
        assert await _status(sid) == ModelStatus.loading

        states[MODEL] = "not-loaded"
        assert await discover_server(sid)
        assert await _status(sid) == ModelStatus.unloaded
    finally:
        await _shutdown(engine)


async def test_load_state_costs_one_native_request_per_server_per_cycle():
    """The cost the ticket accepted, measured: on a family that publishes load state, an ordinary
    cycle asks the native endpoint exactly once — per server, whatever the model count — on top of
    the `/v1/models` list it already reads. Enrichment, the half that fans out per model on some
    families, stays off these cycles (rule 2; see the Ollama cost guard in
    `test_discovery_enrichment.py`)."""
    hits: list[str] = []
    states = {MODEL: "not-loaded"}
    port = _free_port()
    engine = await _start(_lmstudio_app(states, hits), port)
    try:
        admin_id = await _admin_id()
        sid = await _server(admin_id, port, "one-read")
        assert await discover_server(sid)  # first cycle: detection, enrichment and load state all
        # want LM Studio's `/api/v0/models`, and the cycle's native-GET cache answers them once.
        native_after_first = hits.count(NATIVE_PATH)
        cycles = [len(hits)]

        for _ in range(3):
            assert await discover_server(sid)
            cycles.append(len(hits))

        assert native_after_first == 1, \
            f"a fingerprint cycle reads a native endpoint once, whatever steps want it: {hits}"
        per_cycle = [b - a for a, b in itertools.pairwise(cycles)]
        assert per_cycle == [2, 2, 2], f"an ordinary cycle costs the list plus one native read: {hits}"
        assert hits.count(NATIVE_PATH) == native_after_first + 3, \
            "one load-state read per ordinary cycle — not per model, and not none"
    finally:
        await _shutdown(engine)


async def test_an_engine_that_publishes_no_load_state_is_never_asked_and_never_assumed():
    """Rules 1 and 3 for the families that publish nothing (their adapter defines no `load_state`):
    no extra traffic at all, and no invented verdict either. A row the router has just created still
    starts from §6.9's default — there is no stored verdict to contradict — and once the warm path
    has observed coldness, a health cycle with nothing to say leaves it alone."""
    hits: list[str] = []
    port = _free_port()
    engine = await _start(_opaque_app(hits), port)
    try:
        admin_id = await _admin_id()
        sid = await _server(admin_id, port, "opaque-engine")
        assert await discover_server(sid)
        assert await _status(sid) == ModelStatus.ready  # a new row, no engine statement to keep

        before = len(hits)
        assert await publish_model_status(sid, MODEL, ModelStatus.unloaded)  # rule 4's write
        assert await discover_server(sid) and await discover_server(sid)  # two ordinary cycles
        assert len(hits) == before + 2, \
            f"a family with no load state must not be probed for one: {hits[before:]}"
        assert await _status(sid) == ModelStatus.unloaded, \
            "an ordinary cycle invented `ready` over the observed verdict"
    finally:
        await _shutdown(engine)


# --------------------------------------------------------------------------- the warm path (rule 4)
async def test_a_native_read_on_the_request_path_publishes_the_verdict_it_saw():
    """A model that loads between health intervals is seen by the guard and not by discovery. No
    discovery cycle runs in this test: the guard's own pre-dispatch read (#103 Tier 1) is what moves
    the column, which is the half of rule 4 the health cadence cannot cover."""
    hits: list[str] = []
    states = {MODEL: "not-loaded"}
    port = _free_port()
    engine = await _start(_lmstudio_app(states, hits), port)
    warmth.reset()
    try:
        admin_id = await _admin_id()
        sid = await _server(admin_id, port, "warm-publish")
        assert await discover_server(sid)
        assert await _status(sid) == ModelStatus.unloaded

        states[MODEL] = "loaded"
        assert await warmth._native_map(await _server_row(sid)) == {MODEL: "loaded"}
        assert await _status(sid) == ModelStatus.ready, \
            "the guard saw the load and the stored verdict stayed cold"
    finally:
        warmth.reset()
        await _shutdown(engine)


async def test_a_probe_answer_and_a_swap_refusal_are_published_too():
    """The opaque-engine half of rule 4: where the engine publishes nothing, the guard's probe is the
    only observation there is, and Tier 3's instant refusal is the only evidence a served model
    stopped being resident. Neither reaches the column through discovery at all."""
    hits: list[str] = []
    port = _free_port()
    engine = await _start(_opaque_app(hits), port)
    warmth.reset()
    try:
        admin_id = await _admin_id()
        sid = await _server(admin_id, port, "probe-publish")
        assert await discover_server(sid)
        assert await _status(sid) == ModelStatus.ready

        probe_body = {"model": MODEL, "messages": [{"role": "user", "content": "warmup"}],
                      "max_tokens": 1}
        ok, reason = await warmth.ensure_warm(
            await _server_row(sid), MODEL, "/v1/chat/completions", probe_body)
        assert (ok, reason) == (True, "probed")
        assert await _status(sid) == ModelStatus.ready

        warmth.demote(sid, MODEL)  # Tier 3: the instant-5xx swap-window signature
        await warmth.flush_verdicts()
        assert await _status(sid) == ModelStatus.unloaded
    finally:
        warmth.reset()
        await _shutdown(engine)


# --------------------------------------------------------------------------- the ledger
async def test_the_ledger_records_the_verdict_routing_chose_on_and_none_where_there_is_no_row():
    """`model_status` is this column's history, so it inherits the same honesty: a request records
    what the stored row said when its candidate was resolved — which is what lets the ledger tell a
    cold start from an engine fault — and a candidate chosen by endpoint capability records nothing,
    because its `ServerModel` is a scoring placeholder and not an observation."""
    hits: list[str] = []
    states = {MODEL: "not-loaded"}
    engine_port, router_port = _free_port(), _free_port()
    engine = await _start(_lmstudio_app(states, hits), engine_port)
    router = await _start(router_app, router_port)
    try:
        admin_id = await _admin_id()
        sid = await _server(admin_id, engine_port, "ledger-verdict")
        assert await discover_server(sid)
        assert await _status(sid) == ModelStatus.unloaded

        key, key_id = await _create_key(admin_id)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                                     headers={"Authorization": f"Bearer {key}"}, timeout=20.0) as c:
            cold = await c.post("/v1/chat/completions",
                                json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}]})
            assert cold.status_code == 500, cold.text  # the engine refused: it is cold
            rows = await _logs(key_id)
            assert [(r.status, r.model_status) for r in rows] == [(500, ModelStatus.unloaded.value)], \
                "a cold start was logged against a model the router claimed was ready"

            states[MODEL] = "loaded"
            assert await discover_server(sid)
            warm = await c.post("/v1/chat/completions",
                                json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}]})
            assert warm.status_code == 200, warm.text
            rows = await _logs(key_id)
            assert [(r.status, r.model_status) for r in rows][-1] == (200, ModelStatus.ready.value)

            # The model-less endpoint: no stored row behind the candidate, so no verdict either.
            mod = await c.post("/v1/moderations", json={"input": "hello"})
            assert mod.status_code == 200, mod.text
            rows = await _logs(key_id)
            assert rows[-1].status == 200 and rows[-1].model_status is None, \
                "a capability placeholder reported a verdict nobody observed"
        # The served dispatch's publish is queued by the synchronous hook, so await it the way a
        # test awaits `flush_logs` before reading the row back.
        await warmth.flush_verdicts()
        assert await _status(sid) == ModelStatus.ready, \
            "the served dispatch confirms residency (#227 rule 4); the capability request that " \
            "followed it must not rewrite anything"
    finally:
        await _shutdown(engine, router)
