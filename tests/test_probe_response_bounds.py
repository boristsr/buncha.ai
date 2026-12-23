"""#949: the router's own reads of an engine are bounded, so one host cannot size its memory.

Everything #266 capped was the **caller's** door: a non-streaming answer, a relayed upstream error,
realtime's one buffered read, and the tunneled answer nobody is reading. The router also asks engines
things for itself — `GET /v1/models`, the fingerprint battery's GETs and POSTs, the `OPTIONS` control,
a warm probe, a benchmark press — and those went through plain `client.get` / `client.post`, which put
the whole answer in RAM before the caller saw a status line.

That was reachable by any active account, because naming an engine URL is the whole feature: point a
server at a host that answers a health probe with a multi-gigabyte chunked body, and the read happens on
tunnel connect, on direct create, and every `health_check_interval_s` afterwards — in the one process
that serves everyone else on the box. The tunnel registry's unread-bytes bound never fired on it, because
`client.get` drains frames as they arrive, so nothing ever accumulated *unread*.

What is pinned here is both halves of the answer: `read_bounded` refusing an over-cap answer (announced
or chunked), and the catalog bound, because a model list is a claim the router then acts on per model.
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse
from sqlmodel import SQLModel, select

import live_uvicorn
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.models import ConnectMode, Server, ServerModel, ShareScope, User
from buncha_ai.proxy import body_limit, discovery
from buncha_ai.proxy.engines import ProbeCache
from buncha_ai.routing.benchmark import _ask

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]

# The engine writes this per chunk; the patched ceiling is a few chunks deep, so a refusal happens after
# reading little rather than after reading a configured megabyte of junk.
CHUNK = 64 * 1024
CAP = 256 * 1024


@pytest.fixture(autouse=True)
def _small_probe_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink the router's own ceiling so a test can cross it with a few hundred kilobytes.

    The number under test is the *mechanism* — a read past the cap must raise before the buffer grows
    past cap-plus-one-chunk — not the 4 MiB default, which is asserted on its own.
    """
    monkeypatch.setattr(body_limit, "PROBE_MAX_BODY_BYTES", CAP)


# --------------------------------------------------------------------------- engines that are too generous
#: What the module shipped as the router's own ceiling, captured before any test patches it: the
#: default is a fact about the tree, not about the test that happens to assert it.
DEFAULT_PROBE_CAP = body_limit.PROBE_MAX_BODY_BYTES


def _streaming_app(path: str, *, chunks: int, declared: int | None = None,
                   method: str = "GET") -> FastAPI:
    """An app that answers ``path`` with ``chunks`` × 64 KiB, and nothing useful elsewhere.

    ``declared`` is what it announces in ``Content-Length``. The body is *generated*, not held, which is
    the point of the declared case: the app keeps writing into a socket the router has already stopped
    reading, so the counter says how much the router actually took.

    ``method`` because the benchmark press speaks POST; a route that answers GET only would give it a 405
    and the test would pass for the wrong reason. ``/openapi.json`` is deliberately not used as a path:
    FastAPI serves its own schema there before any route the test adds, and the router would read a
    genuine 258-byte document instead of the flood.
    """
    app = FastAPI()
    app.state.chunks_written = 0
    app.state.hits = 0

    async def _body():
        for _ in range(chunks):
            app.state.chunks_written += 1
            yield b"x" * CHUNK

    async def huge():
        app.state.hits += 1
        headers = {} if declared is None else {"content-length": str(declared)}
        return StreamingResponse(_body(), headers=headers, media_type="application/json")

    app.api_route(path, methods=[method])(huge)
    return app


def _model_list_payload(count: int, *, pad: int = 2000) -> str:
    """A syntactically valid OpenAI model list of ``count`` ids, each carrying ``pad`` bytes of filler.

    Valid JSON is the point. A body the router cannot parse was already refused by the parse, so a test
    that sends junk measures `resp.json()`, not the read cap.
    """
    return json.dumps({"object": "list", "data": [
        {"id": f"m{i}", "object": "model", "owned_by": "o" * pad} for i in range(count)
    ]})


def _streaming_json_app(path: str, payload: str) -> FastAPI:
    """An engine that answers ``path`` with ``payload`` in 64 KiB chunks, and nothing useful elsewhere."""
    app = FastAPI()

    async def _body():
        for i in range(0, len(payload), CHUNK):
            yield payload[i:i + CHUNK].encode()

    @app.get(path)
    async def huge():
        return StreamingResponse(_body(), media_type="application/json")

    return app


def _model_list_app(count: int) -> FastAPI:
    """A plain OpenAI-compatible engine advertising ``count`` models."""
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [
            {"id": f"m{i}", "object": "model", "owned_by": "openai"} for i in range(count)
        ]}

    return app


# --------------------------------------------------------------------------- harness
async def _ensure_tables() -> None:
    async with get_engine().begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)


async def _owner_id() -> int:
    await _ensure_tables()
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        if admin is not None and admin.id is not None:
            return admin.id
        user = User(username=f"949-owner-{uuid.uuid4().hex[:8]}", password_hash="x", is_admin=True)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user.id


@asynccontextmanager
async def _engine(app: FastAPI):
    """Serve ``app`` on a kernel-chosen port (#935) and yield that port."""
    server, task, port = await live_uvicorn.start(app)
    try:
        yield port
    finally:
        await live_uvicorn.stop((server, task))


def _client(port: int) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=10.0)


async def _server_row(port: int) -> int:
    """A direct server row pointing at the mock engine: what discovery is asked to read."""
    owner = await _owner_id()
    factory = get_session_factory()
    async with factory() as session:
        srv = Server(
            owner_id=owner, name=f"949-{uuid.uuid4().hex[:8]}", connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{port}", share_scope=ShareScope.owner,
        )
        session.add(srv)
        await session.commit()
        await session.refresh(srv)
        assert srv.id is not None
        return srv.id


async def _stored_models(sid: int) -> list[str]:
    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.exec(select(ServerModel).where(ServerModel.server_id == sid))).all()
        return sorted(r.model_id for r in rows)


# --------------------------------------------------------------------------- read_bounded
def test_read_bounded_refuses_a_chunked_answer_over_the_cap() -> None:
    """A chunked body with no announced size is refused by the running total, not held."""
    async def _go() -> None:
        async with _engine(_streaming_app("/healthz", chunks=64)) as port:
            async with _client(port) as client:
                with pytest.raises(body_limit.AnswerBufferOverflow):
                    await body_limit.read_bounded(client, "GET", "/healthz")

    asyncio.run(_go())


def test_the_refusal_is_on_the_transports_own_vocabulary() -> None:
    """#264's rule, carried onto this path: the callers' `except httpx.HTTPError` arms must catch it.

    Every caller of `read_bounded` already reads a transport failure as "the engine did not answer". If
    this refusal were a builtin `ConnectionError` it would escape those arms, which is how #264's queue
    slot leaked.
    """
    assert issubclass(body_limit.AnswerBufferOverflow, httpx.ReadError)
    assert issubclass(body_limit.AnswerBufferOverflow, httpx.HTTPError)


def test_read_bounded_refuses_an_announced_size_before_reading_the_body() -> None:
    """``Content-Length`` past the cap is refused without consuming the answer.

    The app announces 64 MB and writes until the socket stops taking it. The router's buffer never grows,
    so the engine's own counter is the measurement of what the router consumed: it must not have finished.
    """
    async def _go() -> None:
        app = _streaming_app("/metrics", chunks=1024, declared=64 * 1024 * 1024)
        async with _engine(app) as port:
            async with _client(port) as client:
                with pytest.raises(body_limit.AnswerBufferOverflow) as exc:
                    await body_limit.read_bounded(client, "GET", "/metrics")
                assert "declared" in str(exc.value)
                assert app.state.chunks_written < 1024, (
                    f"the router read {app.state.chunks_written} chunks of an answer its head already "
                    "refused: the declared check is not the cheap path it claims to be"
                )

    asyncio.run(_go())


def test_read_bounded_leaves_a_normal_answer_readable() -> None:
    """Under the cap the caller sees exactly what `client.get` left: status, text, JSON."""
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": "m1", "object": "model"}]}

    async def _go() -> None:
        async with _engine(app) as port:
            async with _client(port) as client:
                resp = await body_limit.read_bounded(client, "GET", "/v1/models")
        assert resp.status_code == 200
        assert resp.json()["data"][0]["id"] == "m1"
        assert "m1" in resp.text
        # The body is attached, so nothing is left holding a stream the client has already closed.
        assert resp.content.startswith(b"{")

    asyncio.run(_go())


def test_read_bounded_honours_an_explicit_cap() -> None:
    """A caller may ask for a tighter bound than the router-wide one."""
    app = FastAPI()

    @app.get("/healthz")
    async def health():
        return JSONResponse({"ok": True})

    async def _go() -> None:
        async with _engine(app) as port:
            async with _client(port) as client:
                ok = await body_limit.read_bounded(client, "GET", "/healthz", max_bytes=1024)
                assert ok.status_code == 200
                # Eleven bytes is under the probe cap but over the 8 this caller stated, and the head
                # says so: refused before a byte of it was taken.
                with pytest.raises(body_limit.AnswerBufferOverflow):
                    await body_limit.read_bounded(client, "GET", "/healthz", max_bytes=8)

    asyncio.run(_go())


def test_probe_cap_is_its_own_ceiling_and_never_above_the_operators(monkeypatch) -> None:
    """`min`, in both directions: a lowered caller cap lowers this too; a raised one does not."""
    monkeypatch.setattr(body_limit, "get_settings",
                        lambda: SimpleNamespace(max_response_body_bytes=1024))
    assert body_limit.probe_body_cap() == 1024
    monkeypatch.setattr(body_limit, "get_settings",
                        lambda: SimpleNamespace(max_response_body_bytes=64 * 1024 * 1024))
    assert body_limit.probe_body_cap() == CAP  # the fixture's stand-in for the 4 MiB default
    assert DEFAULT_PROBE_CAP == 4 * 1024 * 1024


# --------------------------------------------------------------------------- ProbeCache (the probe battery)
def test_probe_cache_records_no_answer_for_an_over_sized_reply() -> None:
    """The battery's own reads are the second place a host could grow the router.

    `response()` already means "None, the engine did not answer" for a closed tunnel, so an answer this
    router refused to hold lands in the same arm — and the refusal is cached, so a sick host is asked once
    per cycle rather than re-buffered every time it is consulted.
    """
    async def _go() -> None:
        app = _streaming_app("/healthz", chunks=64)
        async with _engine(app) as port:
            async with _client(port) as client:
                probe = ProbeCache(client)
                assert await probe.response("/healthz") is None
                assert await probe.response("/healthz") is None
                assert await probe.json("/healthz") is None
                assert await probe.text("/healthz") is None
        assert app.state.hits == 1, "an over-sized answer was re-read instead of cached as no answer"

    asyncio.run(_go())


def test_probe_cache_still_answers_a_normal_probe() -> None:
    """The control: a probe under the cap behaves exactly as it did before the cap existed."""
    app = FastAPI()

    @app.get("/healthz")
    async def health():
        return {"status": "ok"}

    @app.post("/api/show")
    async def show():
        return {"context_length": 4096}

    @app.options("/v1/chat/completions")
    async def options():
        return {"allow": "POST"}

    async def _go() -> None:
        async with _engine(app) as port:
            async with _client(port) as client:
                probe = ProbeCache(client)
                assert await probe.json("/healthz") == {"status": "ok"}
                status, parsed = await probe.post_json_status("/api/show", {"model": "m"})
                assert status == 200 and parsed == {"context_length": 4096}
                assert await probe.options("/v1/chat/completions") == 200
                code, text = await probe.post_raw("/api/show", {"model": "m"})
                assert code == 200 and "context_length" in text

    asyncio.run(_go())


# --------------------------------------------------------------------------- discovery
def test_discovery_refuses_a_model_list_bigger_than_the_read_cap() -> None:
    """`GET /v1/models` answered 200 with a *valid* multi-megabyte list: the cycle refuses, stores nothing.

    Before the cap that was +4 MB of router memory for one server on tunnel connect, on direct create, and
    on every `health_check_interval_s` afterwards — and the list parsed into rows the router then routed
    against, for models nobody had loaded. An engine that answered unreadable junk was already refused by
    the JSON parse, so the flood has to be well-formed for this to measure the ceiling.
    """
    payload = _model_list_payload(2000)
    assert len(payload) > CAP

    async def _go() -> None:
        async with _engine(_streaming_json_app("/v1/models", payload)) as port:
            sid = await _server_row(port)
            assert await discovery.discover_server(sid) is False
            assert await _stored_models(sid) == []

    asyncio.run(_go())


def test_discovery_stores_only_the_bound_of_advertised_models(monkeypatch) -> None:
    """A body cap bounds bytes; this bounds rows, because a model's cost is per model.

    One row is a routing candidate, an enrichment ask on families that read `/api/show` per id, and a line
    in every table that lists what a server hosts. The engine here answers a well-formed list of 200 ids,
    so the refusal is purely the count — and the ids that survive are the engine's own, in its order.
    """
    monkeypatch.setattr(discovery, "MAX_ADVERTISED_MODELS", 5)

    async def _go() -> None:
        async with _engine(_model_list_app(200)) as port:
            sid = await _server_row(port)
            assert await discovery.discover_server(sid)
            rows = await _stored_models(sid)
            assert len(rows) == 5
            assert rows == ["m0", "m1", "m2", "m3", "m4"]

    asyncio.run(_go())


def test_discovery_stores_a_normal_catalog_whole() -> None:
    """The control: three models are a catalog, not a truncated one."""
    async def _go() -> None:
        async with _engine(_model_list_app(3)) as port:
            sid = await _server_row(port)
            assert await discovery.discover_server(sid)
            assert await _stored_models(sid) == ["m0", "m1", "m2"]

    asyncio.run(_go())


# --------------------------------------------------------------------------- warm probe, benchmark press
def test_benchmark_press_treats_an_over_sized_answer_as_no_reply() -> None:
    """A host that replies 400 MB to a press is not a rate, so no duration column is filled.

    `_ask`'s existing `except httpx.HTTPError` arm means "the engine was never reached" — the same verdict
    an over-cap answer deserves, and the reason this path needed no new handling beyond the cap.
    """
    async def _go() -> None:
        async with _engine(_streaming_app("/v1/chat/completions", chunks=64, method="POST")) as port:
            async with _client(port) as client:
                attempt = await _ask(client, "m1", "prompt", 16, read_timeout=5.0)
        assert attempt.reached_engine is False
        assert attempt.status is None
        assert attempt.ms is None

    asyncio.run(_go())
