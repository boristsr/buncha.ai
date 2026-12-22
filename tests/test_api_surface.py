"""OpenAI API-surface integration tests (docs/api.md, §5, §7).

Exercises the endpoints beyond chat/completions and the routing rules that decide what an
engine's own answer means:

- an unknown /v1 path gets the OpenAI error envelope, not FastAPI's `{"detail": …}`
- a model retrieve is answered from the router's own catalog
- binary (audio) and multipart (file-upload) bodies pass through with only the `model`
  field rewritten
- an engine that advertises a model but has no such route fails over, and that gap is
  neither pinned to nor counted against the server
- any other upstream 4xx is forwarded verbatim: no pin, no success/failure verdict
- an oversized body is refused before it is buffered, on the dispatch doors and on the Responses-API
  relay routes alike (#258 — one ceiling for every `/v1` body read)
- a Responses-API relay whose engine has gone keeps the reason: the caller gets the router's own
  sentence, the operator's log gets the transport's (#650)
- a tunneled request body bigger than one 16 MB frame survives, and the tunnel survives
- stream twins of the failure-path rules (#126): a capability gap and an upstream refusal behave
  identically for `stream: true` requests — the pre-first-delta boundary holds
"""
from __future__ import annotations

import asyncio
import json
import os

import httpx
import pytest
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from sqlmodel import select
from structlog.testing import capture_logs

import live_uvicorn
from buncha_ai.auth.tokens import generate_client_key, generate_tunnel_token, hash_token
from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app as router_app
from buncha_ai.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    ServerModel,
    ShareScope,
    User,
)
from buncha_ai.proxy import errors, router
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.routing.log_writer import flush_logs
from buncha_ai.routing.metrics import metrics_registry
from buncha_ai.routing.pins import pin_table
from buncha_ai.tunnel.registry import registry
from buncha_ai_tunnel.client import connect_and_run

# Long set (#354): 8.9 s measured — the tests wait on real router timers and stub-engine latency.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]

# A stand-in inference engine exposing the whole API surface the router proxies. Model ids
# are keyed by the serving port, so each test's servers advertise distinct, non-colliding
# models. `_STORE` holds Responses-API objects per port so retrieve/delete/cancel have
# something real to answer with.
engine_app = FastAPI()
_STORE: dict[int, dict[str, dict]] = {}

# The deliberately incomplete engine: it advertises whatever a test asks it to and then
# implements nothing else, which is exactly the "model is listed, endpoint is missing"
# case routing has to cope with (§7).
bare_app = FastAPI()
_bare_advertises: list[str] = []


def _port(request: Request) -> int:
    return request.url.port


@engine_app.get("/v1/models")
async def _models(request: Request):
    port = _port(request)
    return {"object": "list", "data": [
        {"id": f"chat-{port}", "object": "model", "owned_by": "mock", "context_length": 4096},
        {"id": f"embed-{port}", "object": "model", "owned_by": "mock"},
        {"id": f"tts-{port}", "object": "model", "owned_by": "mock"},
        {"id": f"img-{port}", "object": "model", "owned_by": "mock"},
        {"id": f"reject-{port}", "object": "model", "owned_by": "mock"},
        {"id": f"reason-{port}", "object": "model", "owned_by": "mock"},
    ]}


@engine_app.post("/v1/chat/completions")
async def _chat(request: Request):
    body = await request.json()
    model = body.get("model") or ""
    if model.startswith("reject-"):  # a genuine upstream rejection, not a missing route
        return JSONResponse(
            {"error": {"message": "input too long", "type": "invalid_request_error",
                       "param": "messages", "code": "context_length_exceeded"}},
            status_code=422,
        )
    if body.get("stream"):  # #126: stream twins need the mock engine to answer in SSE form too
        async def _sse():
            yield 'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
            yield 'data: {"choices":[{"delta":{"content":" world"}}]}\n\n'
            yield "data: [DONE]\n\n"
        return StreamingResponse(_sse(), media_type="text/event-stream")
    if model.startswith("reason-"):
        # #427: the reasoning engine that spends the whole budget thinking. `reasoning_content` is not a
        # field this router knows about — it exists only because the relay is byte-for-byte — and the
        # answer is a real 200 with nothing in `content`.
        return {
            "id": "chatcmpl-reason", "object": "chat.completion", "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": None,
                                                  "reasoning_content": "thinking about the request"},
                         "finish_reason": "length"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
    return {
        "id": "chatcmpl-1", "object": "chat.completion", "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


# An engine that answers with headers the router must not put its name behind (#267). The six are
# the ones the ticket measured from a hand-written tunnel agent, planted on every answer here so the
# direct path — which relays through the same `_response_headers` — is tested against the same set.
_planted_app = FastAPI()
_PLANTED = {
    "set-cookie": "lr_session=forged-by-the-upstream",
    "location": "http://169.254.169.254/latest/meta-data/",
    "refresh": "0; url=http://127.0.0.1:9/",
    "access-control-allow-origin": "*",
    "content-disposition": "inline; filename=a.html",
    "www-authenticate": "Basic realm='router'",
}


@_planted_app.get("/v1/models")
async def _planted_models(request: Request):
    port = _port(request)
    return {"object": "list", "data": [
        {"id": f"plant-{port}", "object": "model", "owned_by": "mock"},
        {"id": f"plant-cold-{port}", "object": "model", "owned_by": "mock"},
    ]}


@_planted_app.post("/v1/chat/completions")
async def _planted_chat(request: Request):
    body = await request.json()
    model = body.get("model") or ""
    if model.startswith("plant-cold-"):  # §6.9's cold answer: retry-after is the one thing to keep
        return JSONResponse(
            {"error": {"message": "model is loading", "type": "server_error",
                       "param": None, "code": "model_unavailable"}},
            status_code=503, headers={"retry-after": "7", **_PLANTED},
        )
    if body.get("stream"):
        async def _sse():
            yield 'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
            yield "data: [DONE]\n\n"
        return StreamingResponse(_sse(), media_type="text/event-stream", headers=dict(_PLANTED))
    return JSONResponse(
        {"id": "chatcmpl-planted", "object": "chat.completion", "model": model,
         "choices": [{"index": 0, "message": {"role": "assistant", "content": "planted"},
                      "finish_reason": "stop"}],
         "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}},
        headers=dict(_PLANTED),
    )


@engine_app.post("/v1/embeddings")
async def _embed(request: Request):
    body = await request.json()
    return {"object": "list", "model": body.get("model"),
            "data": [{"object": "embedding", "embedding": [0.1, 0.2, 0.3], "index": 0}]}


@engine_app.post("/v1/responses")
async def _responses(request: Request):
    body = await request.json()
    port = _port(request)
    store = _STORE.setdefault(port, {})
    rid = f"resp-{port}-{len(store) + 1}"
    obj = {"id": rid, "object": "response", "model": body.get("model"), "status": "completed",
           "output": [{"type": "message", "content": [{"type": "output_text", "text": "hi"}]}]}
    store[rid] = obj
    return obj


@engine_app.post("/v1/responses/compact")
async def _responses_compact(request: Request):
    body = await request.json()
    port = _port(request)
    store = _STORE.setdefault(port, {})
    rid = f"resp-{port}-compact-{len(store) + 1}"
    obj = {"id": rid, "object": "response", "model": body.get("model"), "status": "completed"}
    store[rid] = obj
    return obj


@engine_app.get("/v1/responses/{rid}")
async def _response_get(request: Request, rid: str):
    obj = _STORE.get(_port(request), {}).get(rid)
    if obj is None:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return obj


@engine_app.delete("/v1/responses/{rid}")
async def _response_delete(request: Request, rid: str):
    store = _STORE.get(_port(request), {})
    if rid not in store:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    store.pop(rid)
    return {"id": rid, "object": "response", "deleted": True}


@engine_app.post("/v1/responses/{rid}/cancel")
async def _response_cancel(request: Request, rid: str):
    store = _STORE.get(_port(request), {})
    obj = store.get(rid)
    if obj is None:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    obj = {**obj, "status": "cancelled"}
    store[rid] = obj
    return obj


@engine_app.post("/v1/audio/speech")
async def _audio_speech(request: Request):
    body = await request.json()
    return Response(content=b"FAKE-MP3:" + str(body.get("model")).encode(), media_type="audio/mpeg")


async def _echo_upload(request: Request) -> dict:
    form = await request.form()
    upload = form.get("file")
    size = len(await upload.read()) if upload is not None else 0
    return {"model": form.get("model"), "file_bytes": size,
            "extra": form.get("prompt") or form.get("language")}


@engine_app.post("/v1/audio/transcriptions")
async def _audio_transcriptions(request: Request):
    return {"text": "transcribed", **await _echo_upload(request)}


@engine_app.post("/v1/audio/translations")
async def _audio_translations(request: Request):
    return {"text": "translated", **await _echo_upload(request)}


@engine_app.post("/v1/images/generations")
async def _images_generations(request: Request):
    body = await request.json()
    return {"created": 1700000000, "model": body.get("model"),
            "data": [{"b64_json": "AA==", "revised_prompt": None}]}


@engine_app.post("/v1/images/edits")
async def _images_edits(request: Request):
    return {"model": None, **await _echo_upload(request)}


@engine_app.post("/v1/moderations")
async def _moderations(request: Request):
    body = await request.json()
    return {"id": "mod-1", "model": body.get("model") or "mock-moderation",
            "results": [{"flagged": True, "categories": ["violence"]}]}


@bare_app.get("/v1/models")
async def _bare_models():
    return {"object": "list", "data": [
        {"id": model_id, "object": "model", "owned_by": "bare"} for model_id in _bare_advertises
    ]}


# Aliased to the helper that reads the port back from the socket uvicorn bound (#939): the servers a test
# needs are still started by the test, it just stops picking numbers nothing held afterwards.
_start = live_uvicorn.start
_shutdown = live_uvicorn.stop


async def _admin_id() -> int:
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return admin.id


async def _create_key(user_id: int) -> tuple[str, int]:
    """Returns (raw key, key id) — the id is what the pin table is keyed by."""
    raw = generate_client_key()
    factory = get_session_factory()
    async with factory() as session:
        key = ClientKey(
            user_id=user_id, name="surface-key", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium,
        )
        session.add(key)
        await session.commit()
        await session.refresh(key)
        return raw, key.id


async def _create_direct_server(owner_id: int, engine_port: int, name: str) -> int:
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", share_scope=ShareScope.all,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    await discover_server(server_id)  # first health check doubles as discovery (§6.6)
    return server_id


async def _log_rows(model_requested: str) -> list[RequestLog]:
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        return list((await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model_requested)
        )).all())


def _client(router_port: int, key: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}",
                             headers={"Authorization": f"Bearer {key}"}, timeout=30.0)


async def test_unknown_v1_path_gets_openai_error_envelope():
    """A path outside the API surface answers in OpenAI's format, not FastAPI's (§7)."""
    router = await _start(router_app)
    router_port = router.port
    try:
        key, _ = await _create_key(await _admin_id())
        async with _client(router_port, key) as client:
            for method, path in (("POST", "/v1/bogus"), ("GET", "/v1/chat/completions/extra"),
                                 ("POST", "/v1/fine_tuning/jobs"), ("DELETE", "/v1/realtime")):
                resp = await client.request(method, path, json={"model": "x"})
                assert resp.status_code == 404, path
                body = resp.json()
                assert "detail" not in body, path
                assert body["error"]["code"] == "endpoint_not_supported", path
                assert body["error"]["type"] == "invalid_request_error", path
    finally:
        await _shutdown(router)


async def test_retrieve_model_is_answered_from_the_catalog():
    engine = await _start(engine_app)
    engine_port = engine.port
    router = await _start(router_app)
    router_port = router.port
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, name="direct")

        async with _client(router_port, key) as client:
            resp = await client.get(f"/v1/models/direct/chat-{engine_port}")
            assert resp.status_code == 200
            body = resp.json()
            assert body["id"] == f"direct/chat-{engine_port}"  # namespaced, as listed
            assert body["object"] == "model"
            assert body["owned_by"] == "direct"
            assert body["context_length"] == 4096  # carried through from the engine entry

            # The bare form resolves too, and still reports the public id.
            bare = await client.get(f"/v1/models/chat-{engine_port}")
            assert bare.status_code == 200
            assert bare.json()["id"] == f"direct/chat-{engine_port}"

            missing = await client.get("/v1/models/direct/nope")
            assert missing.status_code == 404
            assert missing.json()["error"]["code"] == "model_not_found"
    finally:
        await _shutdown(engine, router)


async def test_audio_speech_proxies_binary_response():
    engine = await _start(engine_app)
    engine_port = engine.port
    router = await _start(router_app)
    router_port = router.port
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, name="direct")

        async with _client(router_port, key) as client:
            resp = await client.post(
                "/v1/audio/speech",
                json={"model": f"direct/tts-{engine_port}", "input": "hello", "voice": "alloy"},
            )
            assert resp.status_code == 200
            assert resp.headers["content-type"] == "audio/mpeg"
            assert resp.content == b"FAKE-MP3:tts-%d" % engine_port  # bytes untouched
    finally:
        await _shutdown(engine, router)


async def test_multipart_upload_rewrites_only_the_model_field():
    engine = await _start(engine_app)
    engine_port = engine.port
    router = await _start(router_app)
    router_port = router.port
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, name="direct")

        async with _client(router_port, key) as client:
            resp = await client.post(
                "/v1/audio/transcriptions",
                data={"model": f"direct/chat-{engine_port}", "language": "en"},
                files={"file": ("audio.wav", b"RIFF\x00\x01fake-audio", "application/octet-stream")},
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            # The engine saw its own bare id, the file arrived intact, and the other
            # form field survived the splice.
            assert body["model"] == f"chat-{engine_port}"
            assert body["file_bytes"] == len(b"RIFF\x00\x01fake-audio")
            assert body["extra"] == "en"

            images = await client.post(
                "/v1/images/edits",
                data={"model": f"direct/img-{engine_port}", "prompt": "add a hat"},
                files={"image": ("cat.png", b"\x89PNG-bytes", "image/png")},
            )
            assert images.status_code == 200, images.text
            assert images.json()["model"] == f"img-{engine_port}"

            missing = await client.post(
                "/v1/audio/translations",
                data={"language": "en"},
                files={"file": ("audio.wav", b"RIFF", "application/octet-stream")},
            )
            assert missing.status_code == 400
            assert missing.json()["error"]["message"] == "Missing 'model' form field"
    finally:
        await _shutdown(engine, router)


async def test_moderations_routes_without_a_model_field():
    """No moderation model in the catalog: the endpoint itself picks the server (§7)."""
    engine = await _start(engine_app)
    engine_port = engine.port
    router = await _start(router_app)
    router_port = router.port
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, name="direct")

        async with _client(router_port, key) as client:
            resp = await client.post("/v1/moderations", json={"input": "some text"})
            assert resp.status_code == 200, resp.text
            assert resp.json()["results"][0]["flagged"] is True

            # A moderation model this router does not list must not become a 404: the
            # body's own `model` is forwarded untouched and the server is chosen by route.
            named = await client.post("/v1/moderations",
                                      json={"model": "omni-moderation-latest", "input": "hi"})
            assert named.status_code == 200, named.text
            assert named.json()["model"] == "omni-moderation-latest"

        rows = await _log_rows("/v1/moderations")
        assert rows and all(r.server_id == server_id and r.status == 200 for r in rows)
        assert all(r.model_resolved is None for r in rows)  # nothing was resolved
    finally:
        await _shutdown(engine, router)


def _pins_for(model: str) -> list[int]:
    """Every machine a live pin names for this model (#868: pins are conversations).

    Assertions that used to read `pin_table.get(key_id, model)` have no credential to ask since the pin
    was re-keyed, and reading the model is the stronger question anyway: *did this traffic bias the
    router anywhere*. `preview` is the read-only view, so peeking never sweeps a deadline routing can see.
    """
    return [p.server_id for p in pin_table.preview(limit=100_000).pins if p.model == model]


async def test_capability_gap_fails_over_without_pin_or_penalty():
    """Case B: the model is advertised, the endpoint is not. Route around it (§7)."""
    engine = await _start(engine_app)
    engine_port = engine.port
    _bare_advertises[:] = [f"chat-{engine_port}"]  # both servers advertise the same model
    bare = await _start(bare_app)
    bare_port = bare.port
    router = await _start(router_app)
    router_port = router.port
    incapable = capable = None
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        incapable = await _create_direct_server(admin_id, bare_port, name="bare")  # lower id: tried first
        capable = await _create_direct_server(admin_id, engine_port, name="full")
        metrics_registry.drop(incapable)
        metrics_registry.drop(capable)
        model = f"chat-{engine_port}"

        async with _client(router_port, key) as client:
            resp = await client.post("/v1/chat/completions",
                                     json={"model": model, "messages": [{"role": "user", "content": "hi"}]})
            assert resp.status_code == 200, resp.text
            assert resp.json()["choices"][0]["message"]["content"] == "hello"

        rows = await _log_rows(model)
        gap = [r for r in rows if r.error_class == "unsupported_endpoint"]
        served = [r for r in rows if r.status == 200]
        assert len(gap) == 1 and gap[0].server_id == incapable and gap[0].status == 404
        assert len(served) == 1 and served[0].server_id == capable

        # The gap left no health signal: no outcome sample at all for the incomplete server.
        assert metrics_registry.peek(incapable) is None
        assert metrics_registry.peek(capable).error_rate_1h() == 0.0
        # …and the conversation is pinned to the server that could actually answer, not the one that
        # 404ed — and that pin is the only one this model has (#868: the pin follows the conversation
        # that was served, so the failover leaves affinity on the machine that answered, as before).
        assert _pins_for(model) == [capable]
    finally:
        for server_id in (incapable, capable):
            if server_id is not None:
                metrics_registry.drop(server_id)
                pin_table.invalidate_server(server_id)
        _bare_advertises[:] = []
        await _shutdown(engine, bare, router)


async def test_capability_gap_fails_over_for_stream_requests_too():
    """#126 stream twin: the pre-first-delta boundary must hold across a capability gap too — the
    incapable server emits nothing, the client gets a clean 200 SSE from the server that can
    answer, and the gap still costs no pin and no health penalty."""
    engine = await _start(engine_app)
    engine_port = engine.port
    _bare_advertises[:] = [f"chat-{engine_port}"]  # both servers advertise the same model
    bare = await _start(bare_app)
    bare_port = bare.port
    router = await _start(router_app)
    router_port = router.port
    incapable = capable = None
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        incapable = await _create_direct_server(admin_id, bare_port, name="bare")  # lower id: tried first
        capable = await _create_direct_server(admin_id, engine_port, name="full")
        metrics_registry.drop(incapable)
        metrics_registry.drop(capable)
        model = f"chat-{engine_port}"

        async with _client(router_port, key) as client:
            async with client.stream(
                "POST", "/v1/chat/completions",
                json={"model": model, "messages": [{"role": "user", "content": "hi"}], "stream": True},
            ) as resp:
                assert resp.status_code == 200, resp.status_code
                assert "text/event-stream" in resp.headers.get("content-type", "")
                body = (await resp.aread()).decode()
        assert '"hello"' in body and "[DONE]" in body, body

        rows = await _log_rows(model)
        gap = [r for r in rows if r.error_class == "unsupported_endpoint"]
        served = [r for r in rows if r.status == 200]
        assert len(gap) == 1 and gap[0].server_id == incapable and gap[0].status == 404
        assert len(served) == 1 and served[0].server_id == capable
        assert metrics_registry.peek(incapable) is None  # the gap still costs no health sample
        assert _pins_for(model) == [capable]  # #868: the served conversation's pin, and no other
    finally:
        for server_id in (incapable, capable):
            if server_id is not None:
                metrics_registry.drop(server_id)
                pin_table.invalidate_server(server_id)
        _bare_advertises[:] = []
        await _shutdown(engine, bare, router)


async def test_endpoint_missing_everywhere_is_an_openai_404():
    bare = await _start(bare_app)
    engine_port = bare.port
    _bare_advertises[:] = [f"chat-{engine_port}"]
    router = await _start(router_app)
    router_port = router.port
    server_id = None
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, name="bare")
        metrics_registry.drop(server_id)
        model = f"chat-{engine_port}"

        async with _client(router_port, key) as client:
            resp = await client.post("/v1/chat/completions",
                                     json={"model": model, "messages": [{"role": "user", "content": "hi"}]})
            assert resp.status_code == 404
            body = resp.json()
            assert body["error"]["code"] == "endpoint_not_supported"
            assert model in body["error"]["message"]

        assert metrics_registry.peek(server_id) is None  # a capability gap is not an outage
        assert _pins_for(model) == []  # and a 404 the router answered leaves no affinity anywhere
    finally:
        if server_id is not None:
            metrics_registry.drop(server_id)
        _bare_advertises[:] = []
        await _shutdown(bare, router)


async def test_upstream_rejection_is_forwarded_without_pin_or_verdict():
    """A 4xx that is a real answer: pass it through, but do not learn anything from it (§7)."""
    engine = await _start(engine_app)
    engine_port = engine.port
    router = await _start(router_app)
    router_port = router.port
    server_id = None
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, name="direct")
        metrics_registry.drop(server_id)
        model = f"reject-{engine_port}"

        async with _client(router_port, key) as client:
            resp = await client.post("/v1/chat/completions",
                                     json={"model": model, "messages": [{"role": "user", "content": "hi"}]})
            assert resp.status_code == 422
            assert resp.json()["error"]["code"] == "context_length_exceeded"  # the engine's own error

        rt = metrics_registry.peek(server_id)
        assert rt is not None and not rt.outcomes  # latency sampled, no verdict recorded
        assert rt.ewma_latency_ms is not None
        assert _pins_for(model) == []  # never pinned to a server that refused

        rows = await _log_rows(model)
        assert len(rows) == 1 and rows[0].error_class == "upstream_4xx" and rows[0].status == 422
    finally:
        if server_id is not None:
            metrics_registry.drop(server_id)
            pin_table.invalidate_server(server_id)
        await _shutdown(engine, router)


async def test_stream_upstream_rejection_answers_json_before_any_delta():
    """#126 stream twin: an engine that refuses the request does so before any stream byte — the
    `stream: true` client gets the engine's JSON error envelope (never a half-open SSE stream),
    and the same no-verdict / no-pin rules apply."""
    engine = await _start(engine_app)
    engine_port = engine.port
    router = await _start(router_app)
    router_port = router.port
    server_id = None
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, name="direct")
        metrics_registry.drop(server_id)
        model = f"reject-{engine_port}"

        async with _client(router_port, key) as client:
            async with client.stream(
                "POST", "/v1/chat/completions",
                json={"model": model, "messages": [{"role": "user", "content": "hi"}], "stream": True},
            ) as resp:
                assert resp.status_code == 422, resp.status_code
                assert "event-stream" not in resp.headers.get("content-type", "")
                body = json.loads((await resp.aread()).decode())
        assert body["error"]["code"] == "context_length_exceeded"  # the engine's own error, pre-delta

        rt = metrics_registry.peek(server_id)
        assert rt is not None and not rt.outcomes  # latency sampled, no verdict — as on the JSON path
        assert _pins_for(model) == []
    finally:
        if server_id is not None:
            metrics_registry.drop(server_id)
            pin_table.invalidate_server(server_id)
        await _shutdown(engine, router)


async def test_a_reasoning_answer_with_null_content_relays_untouched():
    """#427: an engine that spends the whole token budget thinking answers 200 with `content: null`,
    `finish_reason: "length"`, and its thinking in a field this router has no name for.

    Nothing here is a router behaviour: the relay is byte-for-byte, so `reasoning_content` reaches the
    caller only because the router refuses to parse the answer. What the witness pins is that the router
    neither rewrites the null into an empty string nor books the request as a failure — a caller that ran
    out of budget is not an engine that broke.
    """
    engine = await _start(engine_app)
    engine_port = engine.port
    router = await _start(router_app)
    router_port = router.port
    server_id = None
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, name="direct")
        metrics_registry.drop(server_id)
        model = f"direct/reason-{engine_port}"

        async with _client(router_port, key) as client:
            resp = await client.post(
                "/v1/chat/completions",
                json={"model": model, "messages": [{"role": "user", "content": "pong?"}],
                      "max_tokens": 16},
            )
            assert resp.status_code == 200, resp.text
            choice = resp.json()["choices"][0]
            assert choice["message"]["content"] is None  # not replaced with ""
            assert choice["message"]["reasoning_content"] == "thinking about the request"
            assert choice["finish_reason"] == "length"

        rows = await _log_rows(model)
        assert len(rows) == 1, rows
        row = rows[0]
        assert row.status == 200 and row.error_class is None, (row.status, row.error_class)
        assert row.completion_tokens == 1  # the thinking tokens are still counted
        rt = metrics_registry.peek(server_id)
        assert rt is not None and rt.window_counts() == (1, 0), rt.window_counts()  # served, not failed
    finally:
        if server_id is not None:
            metrics_registry.drop(server_id)
            pin_table.invalidate_server(server_id)
        await _shutdown(engine, router)


async def test_oversized_body_is_refused_before_buffering():
    engine = await _start(engine_app)
    engine_port = engine.port
    router = await _start(router_app)
    router_port = router.port
    settings = get_settings()
    original = settings.max_request_body_bytes
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, name="direct")
        settings.max_request_body_bytes = 4096
        try:
            async with _client(router_port, key) as client:
                big = await client.post(
                    "/v1/chat/completions",
                    json={"model": f"chat-{engine_port}", "messages": [{"role": "user", "content": "x" * 8000}]},
                )
                assert big.status_code == 413
                assert big.json()["error"]["code"] == "request_too_large"
                # #271: the HTTP door names the cap it enforced. The realtime door used to print a
                # rounded-up "1 MB" for the same setting; one formatter now answers both.
                assert "4 KB limit" in big.json()["error"]["message"]

                small = await client.post(
                    "/v1/chat/completions",
                    json={"model": f"chat-{engine_port}", "messages": [{"role": "user", "content": "hi"}]},
                )
                assert small.status_code == 200
        finally:
            settings.max_request_body_bytes = original
    finally:
        await _shutdown(engine, router)


def test_the_two_surfaces_quote_one_cap_formatter() -> None:
    """#271: one setting is enforced by two doors, so the ceiling they name has one source.

    `max_request_body_bytes` bounds an HTTP body and a realtime frame alike. The HTTP door had the
    formatter, the realtime door had its own rounded-up `// 1_048_576 MB`, and a 4 KiB cap therefore
    answered two different ceilings depending on which door a client knocked on.
    """
    assert errors.fmt_cap(4096) == "4 KB"
    assert errors.fmt_cap(1_048_576) == "1 MB"  # the band boundary, inclusive
    assert errors.fmt_cap(64 * 1_048_576) == "64 MB"
    assert errors.fmt_cap(0) == "1 KB", "never '0 KB', which reads as a cap of nothing"
    assert "4 KB limit" in router._body_too_large(4096, anonymous=False).message
    assert "4 KB limit for requests without a client key" in router._body_too_large(
        4096, anonymous=True).message


def _assert_no_planted(headers: httpx.Headers) -> None:
    """None of the six may reach the caller: on the router's origin they read as the router's own."""
    for name in _PLANTED:
        assert name not in headers, f"{name} was relayed from the upstream: {headers[name]!r}"


async def test_an_upstream_cannot_put_headers_on_the_routers_origin() -> None:
    """#267: the body is a pass-through, the headers are not.

    The relay used to be a deny-list — drop seven names, forward everything else — so an engine or a
    tunnel agent could answer another user's request with headers the caller trusts as the router's.
    The six below were measured from a hand-written agent: a `Set-Cookie` named `lr_session`, exactly
    the router's own session cookie, plus `Location` pointing at the cloud-metadata address,
    `Refresh`, `Access-Control-Allow-Origin: *`, `Content-Disposition: inline` and `WWW-Authenticate`.
    Asserted on all three shapes of answer this route serves, because they are built at three
    different sites: a JSON completion, an SSE stream, and the cold-model 503 whose `Retry-After` is
    the one upstream header the router deliberately forwards (§6.9).
    """
    engine = await _start(_planted_app)
    engine_port = engine.port
    router_server = await _start(router_app)
    router_port = router_server.port
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, "planted-headers")
        model = f"plant-{engine_port}"

        async with _client(router_port, key) as client:
            r = await client.post("/v1/chat/completions",
                                  json={"model": model, "messages": [{"role": "user", "content": "hi"}]})
            assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "planted"
            _assert_no_planted(r.headers)
            assert r.headers["content-type"].startswith("application/json"), "the answer's own type stays"

            async with client.stream(
                "POST", "/v1/chat/completions",
                json={"model": model, "messages": [{"role": "user", "content": "hi"}], "stream": True},
            ) as s:
                assert s.status_code == 200
                _assert_no_planted(s.headers)
                assert "text/event-stream" in s.headers.get("content-type", "")
                assert s.headers.get("x-accel-buffering") == "no", "generated by the router, not relayed"
                body = (await s.aread()).decode()
            assert "[DONE]" in body, body

            cold = await client.post(
                "/v1/chat/completions",
                json={"model": f"plant-cold-{engine_port}", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert cold.status_code == 503, cold.status_code
            assert cold.headers["retry-after"] == "7", "§6.9: the engine's own Retry-After is forwarded"
            _assert_no_planted(cold.headers)
    finally:
        await _shutdown(engine, router_server)


def test_the_header_relay_is_an_allow_list() -> None:
    """The shape is the point (#267), and it is shared by both connect modes.

    On a tunnel the agent's frame becomes an `httpx.Response`, so this one function is what decides
    what a caller on the router's origin sees regardless of how the engine was reached. An allow-list
    also drops a hop-by-hop header the tunnel's `HOP_BY_HOP` set misses, which a deny-list of six
    names cannot.
    """
    resp = httpx.Response(200, headers={
        "content-type": "application/json", "retry-after": "3", **_PLANTED,
        "connection": "keep-alive", "server": "agent", "date": "now", "content-encoding": "gzip",
    })
    assert set(router._response_headers(resp)) == {"content-type", "retry-after"}


# An engine that reports the headers it was handed, so the outbound hop is read from the far end
# rather than from the router's own dict (#950): what matters is what an upstream receives.
_mirror_app = FastAPI()
_mirror_seen: dict[str, dict[str, str]] = {}


@_mirror_app.get("/v1/models")
async def _mirror_models(request: Request):
    port = _port(request)
    return {"object": "list", "data": [
        {"id": f"mirror-{port}", "object": "model", "owned_by": "mock"},
    ]}


@_mirror_app.post("/v1/chat/completions")
async def _mirror_chat(request: Request):
    _mirror_seen["headers"] = dict(request.headers.items())
    body = await request.json()
    return JSONResponse(
        {"id": "chatcmpl-mirror", "object": "chat.completion", "model": body.get("model") or "",
         "choices": [{"index": 0, "message": {"role": "assistant", "content": "mirror"},
                      "finish_reason": "stop"}],
         "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}},
    )


async def test_a_callers_cookie_never_reaches_the_engine() -> None:
    """#950: a signed-in browser's own session credential used to ride along to the upstream.

    `lr_session` is set with `path="/"`, so it is sent on same-origin `/v1/...` traffic too — Swagger's
    Try-it-out, a JS client, an extension. Forwarding it handed a third-party engine, or anyone running
    a tunneled server's agent, an administrator's session cookie, replayable against `/admin`. Asserted
    at the engine rather than at the router's dict, because that is where the leak was; and beside it, a
    caller header that *must* still arrive, so the fix cannot quietly become a blanket strip.
    """
    engine = await _start(_mirror_app)
    engine_port = engine.port
    router_server = await _start(router_app)
    router_port = router_server.port
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, "mirror-headers")
        async with _client(router_port, key) as client:
            r = await client.post(
                "/v1/chat/completions",
                json={"model": f"mirror-{engine_port}",
                      "messages": [{"role": "user", "content": "hi"}]},
                headers={"cookie": "lr_session=forged-by-the-browser; theme=dark",
                         "x-caller-tag": "keep-me"},
            )
            assert r.status_code == 200, r.text
            assert r.json()["choices"][0]["message"]["content"] == "mirror"
        seen = _mirror_seen["headers"]
        assert "cookie" not in seen, f"the caller's cookies reached the engine: {seen.get('cookie')!r}"
        assert "authorization" not in seen, "the caller's client key stays off the engine hop (#163)"
        assert seen.get("x-caller-tag") == "keep-me", "an ordinary caller header still relays (§7)"
        assert seen.get("content-type") == "application/json", "the body's own type relays"
    finally:
        await _shutdown(engine, router_server)


async def test_responses_retrieve_cancel_and_delete():
    """The Responses API sub-resources follow the server that owns the chain (§6.8)."""
    engine = await _start(engine_app)
    engine_port = engine.port
    router = await _start(router_app)
    router_port = router.port
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, name="direct")

        async with _client(router_port, key) as client:
            created = await client.post("/v1/responses",
                                        json={"model": f"direct/chat-{engine_port}", "input": "hi"})
            assert created.status_code == 200, created.text
            rid = created.json()["id"]

            got = await client.get(f"/v1/responses/{rid}")
            assert got.status_code == 200, got.text
            assert got.json()["id"] == rid
            assert got.json()["model"] == f"chat-{engine_port}"  # rewritten to the concrete id

            compacted = await client.post("/v1/responses/compact",
                                          json={"model": f"direct/chat-{engine_port}",
                                                "input": "hi", "previous_response_id": rid})
            assert compacted.status_code == 200, compacted.text
            assert compacted.json()["id"].startswith(f"resp-{engine_port}-compact-")

            cancelled = await client.post(f"/v1/responses/{rid}/cancel")
            assert cancelled.status_code == 200, cancelled.text
            assert cancelled.json()["status"] == "cancelled"

            # A chain built on a response the router never recorded is still a 400.
            follow = await client.post("/v1/responses",
                                       json={"model": f"direct/chat-{engine_port}", "input": "again",
                                             "previous_response_id": "resp-does-not-exist"})
            assert follow.status_code == 400
            assert follow.json()["error"]["code"] == "previous_response_id_not_found"

            deleted = await client.delete(f"/v1/responses/{rid}")
            assert deleted.status_code == 200, deleted.text
            assert deleted.json()["deleted"] is True

            gone = await client.get(f"/v1/responses/{rid}")
            assert gone.status_code == 404
            assert gone.json()["error"]["code"] == "response_not_found"

            # Deleting dropped the router's routing record too, so the chain is closed.
            after = await client.post("/v1/responses",
                                      json={"model": f"direct/chat-{engine_port}", "input": "again",
                                            "previous_response_id": rid})
            assert after.status_code == 400
            assert after.json()["error"]["code"] == "previous_response_id_not_found"

            # Another key cannot even learn that the id exists.
            other_raw, _ = await _create_key(await _create_other_user())
            async with _client(router_port, other_raw) as other:
                peek = await other.get(f"/v1/responses/{rid}")
                assert peek.status_code == 404
                assert peek.json()["error"]["code"] == "response_not_found"
    finally:
        await _shutdown(engine, router)


async def _create_other_user() -> int:
    factory = get_session_factory()
    async with factory() as session:
        user = User(username="surface-other", password_hash="not-a-real-hash")
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user.id


async def test_the_responses_relay_routes_share_the_body_ceiling():
    """#258: §7's ceiling used to stop short of these routes.

    `_relay` read its body with a bare ``request.body()`` while every dispatch door enforces the cap in
    ``_read_body`` — so a reader of `docs/api.md` §3 had no way to tell that `POST
    /v1/responses/{id}/cancel`, which can carry a body that the router buffers and forwards verbatim (and
    that travels the tunnel frame path on a tunnel server), was unbounded. It now takes the same ceiling
    as any other request from this caller, and the engine must not see the refused one.
    """
    engine = await _start(engine_app)
    engine_port = engine.port
    router = await _start(router_app)
    router_port = router.port
    settings = get_settings()
    original = settings.max_request_body_bytes
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        await _create_direct_server(admin_id, engine_port, name="relay")
        settings.max_request_body_bytes = 4096
        try:
            async with _client(router_port, key) as client:
                created = await client.post("/v1/responses",
                                            json={"model": f"relay/chat-{engine_port}", "input": "hi"})
                assert created.status_code == 200, created.text
                rid = created.json()["id"]

                big = await client.post(f"/v1/responses/{rid}/cancel", json={"reason": "x" * 8000})
                assert big.status_code == 413, big.text
                assert big.json()["error"]["code"] == "request_too_large"
                assert "4 KB limit" in big.json()["error"]["message"]
                assert _STORE[engine_port][rid]["status"] == "completed", "the engine never got it"

                ok = await client.post(f"/v1/responses/{rid}/cancel")
                assert ok.status_code == 200, ok.text
                assert ok.json()["status"] == "cancelled"
        finally:
            settings.max_request_body_bytes = original
    finally:
        await _shutdown(engine, router)


async def test_a_relay_that_cannot_reach_its_engine_keeps_the_reason_for_the_operator():
    """#650 (review 9): the door that answers for an existing chain must not lose why it failed.

    `_relay` is not a candidate walk — no attempt is recorded, no `last_error` chain is built for a
    failover, and the row in its `finally` only runs once an engine has answered. Its refusal is
    therefore the caller's own (#613: the kind, not the transport's text), and `main.py` renders that
    envelope without logging the `raise … from exc` chain. That is the same hole this PR closed for a
    mid-stream death: the reason left with the caller and landed nowhere.

    So a chain whose machine went away mid-conversation used to fail its next read with a 502 naming
    nothing, and this is the *only* door that can answer for a chain — nothing else would have seen it.
    Asserting both sides: the caller gets the router's sentence, the operator gets the transport's.
    """
    dead = live_uvicorn.hold_unused_port()  # configured, and unreachable: a `ConnectError`, not a 503
    dead_port = dead.getsockname()[1]
    engine = await _start(engine_app)
    engine_port = engine.port
    router = await _start(router_app)
    router_port = router.port
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        server_id = await _create_direct_server(admin_id, engine_port, name="relay-lost")
        async with _client(router_port, key) as client:
            created = await client.post("/v1/responses",
                                        json={"model": f"relay-lost/chat-{engine_port}", "input": "hi"})
            assert created.status_code == 200, created.text
            rid = created.json()["id"]

            # Move the row's engine rather than shutting it down: a dead port is a `ConnectError` this
            # door names for the caller, whereas a killed listener could also be marked degraded by the
            # health loop and answered 503 `sticky_target_unavailable` — a different refusal, on a
            # different rung, for a different reason.
            factory = get_session_factory()
            async with factory() as session:
                row = await session.get(Server, server_id)
                assert row is not None
                row.engine_url = f"http://127.0.0.1:{dead_port}"
                session.add(row)
                await session.commit()

            with capture_logs() as logs:
                got = await client.get(f"/v1/responses/{rid}")

            assert got.status_code == 502, got.text
            err = got.json()["error"]
            assert err["code"] == "upstream_error", err
            # The caller's sentence is `_transport_failure_error`'s, unchanged: the kind of failure,
            # with no host, no port, and nothing the transport said (#613).
            assert err["message"] == "Upstream request failed: the engine could not be reached", err
            assert str(dead_port) not in err["message"] and "connection attempts" not in err["message"]

            # The reason the caller is not told (#650). Without this line the failure is invisible:
            # no attempt row, no ledger row, nothing naming the machine.
            failed = [e for e in logs if e["event"] == "relay_transport_failure"]
            assert len(failed) == 1, [e["event"] for e in logs]
            assert failed[0]["server"] == "relay-lost", failed[0]
            assert failed[0]["server_id"] == server_id, failed[0]
            assert failed[0]["method"] == "GET", failed[0]
            assert failed[0]["route"] == "/v1/responses/{response_id}", failed[0]
            assert "ConnectError" in failed[0]["error"], failed[0]
            assert "connection attempts failed" in failed[0]["error"], failed[0]
    finally:
        await _shutdown(engine, router)
        dead.close()


async def test_tunnel_carries_a_body_larger_than_one_frame():
    """A 13 MB body is 17 MB base64: one frame would blow the 16 MB cap and drop the
    tunnel. Chunked `req_data` frames keep it (and the connection) alive (§4)."""
    engine = await _start(engine_app)
    engine_port = engine.port
    router = await _start(router_app)
    router_port = router.port
    agent_task = None
    server_id = None
    try:
        admin_id = await _admin_id()
        key, _ = await _create_key(admin_id)
        token = generate_tunnel_token()
        factory = get_session_factory()
        async with factory() as session:
            server = Server(
                owner_id=admin_id, name="tun", connect_mode=ConnectMode.tunnel,
                engine_url=f"http://127.0.0.1:{engine_port}", tunnel_token_hash=hash_token(token),
                share_scope=ShareScope.all,
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            server_id = server.id

        agent_task = asyncio.create_task(connect_and_run(
            f"ws://127.0.0.1:{router_port}/tunnel", token, f"http://127.0.0.1:{engine_port}",
        ))
        for _ in range(200):
            if registry.is_online(server_id):
                break
            await asyncio.sleep(0.05)
        else:
            raise RuntimeError("agent never came online")
        for _ in range(200):
            factory = get_session_factory()
            async with factory() as session:
                rows = (await session.exec(select(ServerModel).where(ServerModel.server_id == server_id))).all()
            if rows:
                break
            await asyncio.sleep(0.05)
        else:
            raise RuntimeError("discovery did not populate models")

        async with _client(router_port, key) as client:
            big = "x" * (13 * 1024 * 1024)
            resp = await client.post(
                "/v1/chat/completions",
                json={"model": f"chat-{engine_port}", "messages": [{"role": "user", "content": big}]},
            )
            assert resp.status_code == 200, resp.text[:200]
            assert registry.is_online(server_id), "tunnel dropped a large request"

            # The multiplexed connection still serves everyone else on it.
            again = await client.post(
                "/v1/chat/completions",
                json={"model": f"chat-{engine_port}", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert again.status_code == 200, again.text
    finally:
        if agent_task is not None:
            agent_task.cancel()
            try:
                await asyncio.wait_for(agent_task, timeout=5)
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass
        await _shutdown(engine, router)
