"""OpenAI-compatible /v1 endpoints — the request lifecycle (§5, §6, §7).

Ordering per §5: AUTH (dependency) → VALIDATE → STICKY (Responses API) → RESOLVE
(virtual → concrete) → FILTER (eligibility) → PIN → SLOT (queue) → DISPATCH (transport
+ streaming + failover-before-first-byte) → COMPLETE (release slot · EWMA metrics ·
RequestLog via background writer · refresh pin · record response_id→server).

Non-streaming bodies are forwarded byte-for-byte with the ``model`` field rewritten to
the resolved concrete model; upstream errors pass through unchanged (503 + Retry-After
is forwarded and not counted against a server's error rate — §7). Streaming is SSE
chunk-level passthrough with keep-alive injection, a terminal error event on mid-stream
failure, and client-disconnect cancellation.
"""
from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..auth.keys import KeyPrincipal, require_client_key
from ..config import get_settings
from ..db import session_scope
from ..models import KeyPriority, ModelStatus, Server, ServerModel, User
from ..names import public_id
from ..routing import sticky
from ..routing.log_writer import enqueue_log
from ..routing.metrics import metrics_registry
from ..routing.pins import pin_table
from ..routing.priority import parse_request_priority, priority_rank
from ..routing.scheduler import Slot, acquire_slot, scheduler_registry
from ..routing.scoring import rank_candidates
from ..routing.virtual import order_pool
from .eligibility import accessible_profiles, authorized_servers, is_live, resolve_candidates_full
from .errors import OpenAIAPIError
from .transport import build_client

router = APIRouter(prefix="/v1", tags=["openai"])

_DROP_REQUEST_HEADERS = {
    "host", "content-length", "authorization", "connection", "keep-alive",
    "transfer-encoding", "accept-encoding", "proxy-authorization", "te", "upgrade",
}
_DROP_RESPONSE_HEADERS = {
    "content-length", "transfer-encoding", "connection", "keep-alive",
    "content-encoding", "date", "server",
}

# A transport failure or 5xx before any body is streamed → try the next candidate.
# At most one retry (first candidate + one failover) per §7.
_MAX_ATTEMPTS = 2


@dataclass
class Choice:
    server: Server
    model: str
    sm: ServerModel | None  # None for sticky hard-routes


@dataclass
class _Ctx:
    principal: KeyPrincipal
    requested: str
    request_priority: KeyPriority
    virtual_profile: str | None
    path: str
    pinned_id: int | None = None  # pin present at dispatch (None = none / sticky)
    sticky: bool = False  # served via previous_response_id, not the pin table
    queue_wait_ms: int | None = None  # time spent waiting for a slot on this attempt


# --------------------------------------------------------------------------- headers
def _forward_headers(request: Request) -> dict[str, str]:
    headers = {
        k: v for k, v in request.headers.items()
        if k.lower() not in _DROP_REQUEST_HEADERS
    }
    headers["accept-encoding"] = "identity"
    return headers


def _response_headers(resp: httpx.Response) -> dict[str, str]:
    return {k: v for k, v in resp.headers.items() if k.lower() not in _DROP_RESPONSE_HEADERS}


def _passthrough_json(resp: httpx.Response, resolved_model: str) -> Response:
    content_type = resp.headers.get("content-type", "application/json")
    status = resp.status_code
    if status < 400 and "application/json" in content_type:
        try:
            data = resp.json()
            if isinstance(data, dict):
                data["model"] = resolved_model
            content = json.dumps(data).encode("utf-8")
        except (ValueError, json.JSONDecodeError):
            content = resp.content
    else:
        content = resp.content  # upstream errors forwarded unchanged (§7)
    return Response(content=content, status_code=status, headers=_response_headers(resp), media_type=content_type)


# --------------------------------------------------------------------------- completion
def _pin_state(ctx: _Ctx, ch: Choice) -> str:
    """How this dispatch related to the (key, model) connection pin (§6.4).

    ``hit`` served by the already-pinned server, ``renewed`` had a pin but served
    elsewhere (expired / offline / saturated / failover), ``created`` no prior pin,
    ``sticky`` routed by previous_response_id rather than the pin table.
    """
    if ctx.sticky:
        return "sticky"
    if ctx.pinned_id is None:
        return "created"
    return "hit" if ctx.pinned_id == ch.server.id else "renewed"


def _log_row(ctx: _Ctx, ch: Choice, resolved: str, *, status: int, error_class: str | None,
             latency_ms: int, ttft_ms: int | None, streamed: bool,
             prompt_tokens: int | None = None, completion_tokens: int | None = None) -> None:
    enqueue_log({
        "key_id": ctx.principal.key_id, "user_id": ctx.principal.user_id, "server_id": ch.server.id,
        "model_requested": ctx.requested, "model_resolved": resolved, "virtual_profile": ctx.virtual_profile,
        "status": status, "error_class": error_class, "latency_ms": latency_ms, "ttft_ms": ttft_ms,
        "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
        "key_priority": ctx.principal.priority, "request_priority": ctx.request_priority,
        "streamed": streamed,
        # Routing analytics (§11): client address, queue wait, pin outcome, model warmth.
        "client_ip": ctx.principal.client_ip, "queue_wait_ms": ctx.queue_wait_ms,
        "pin_state": _pin_state(ctx, ch),
        "model_status": ch.sm.status.value if ch.sm is not None else None,
    })


def _record_failure(ctx: _Ctx, ch: Choice, resolved: str, status: int, error_class: str,
                    start: float, *, count_error: bool = True) -> None:
    latency_ms = int((time.monotonic() - start) * 1000)
    if count_error:
        metrics_registry.get(ch.server.id).update(latency_ms=latency_ms, ok=False)
    _log_row(ctx, ch, resolved, status=status, error_class=error_class,
             latency_ms=latency_ms, ttft_ms=None, streamed=False)


async def _complete_success(ctx: _Ctx, ch: Choice, resolved: str, start: float,
                            resp: httpx.Response) -> None:
    """Non-streaming completion: metrics + log + pin refresh + Responses response_id."""
    latency_ms = int((time.monotonic() - start) * 1000)
    prompt_tokens = completion_tokens = None
    data = None
    try:
        data = resp.json()
    except (ValueError, json.JSONDecodeError):
        data = None
    if isinstance(data, dict):
        usage = data.get("usage")
        if isinstance(usage, dict):
            prompt_tokens = usage.get("prompt_tokens")
            completion_tokens = usage.get("completion_tokens")
    tps = None
    if completion_tokens and latency_ms > 0:
        tps = completion_tokens / (latency_ms / 1000.0)
    metrics_registry.get(ch.server.id).update(latency_ms=latency_ms, ttfb_ms=latency_ms, tps=tps, ok=True)
    _log_row(ctx, ch, resolved, status=resp.status_code, error_class=None,
             latency_ms=latency_ms, ttft_ms=latency_ms, streamed=False,
             prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
    await pin_table.set(ctx.principal.key_id, ctx.requested, ch.server.id, get_settings().pin_ttl_s)
    if ctx.path == "/v1/responses" and isinstance(data, dict):
        rid = data.get("id")
        if isinstance(rid, str) and rid:
            await sticky.record(rid, ch.server.id, ctx.principal.key_id, resolved)


def _make_completion(ctx: _Ctx, ch: Choice, resolved: str, start: float, slot: Slot):
    """Streaming completion: returns (on_complete, on_first_chunk, on_usage) hooks."""
    state = {"ttft_ms": None, "prompt_tokens": None, "completion_tokens": None}

    def on_first_chunk() -> None:
        if state["ttft_ms"] is None:
            state["ttft_ms"] = int((time.monotonic() - start) * 1000)

    def on_usage(prompt_tokens: int | None, completion_tokens: int | None) -> None:
        # Best-effort usage from an OpenAI stream that carries a usage chunk
        # (stream_options.include_usage); engines that omit it leave these None.
        if prompt_tokens is not None:
            state["prompt_tokens"] = prompt_tokens
        if completion_tokens is not None:
            state["completion_tokens"] = completion_tokens

    async def on_complete(*, ok: bool = True, status: int = 200) -> None:
        latency_ms = int((time.monotonic() - start) * 1000)
        ttft_ms = state["ttft_ms"]
        completion = state["completion_tokens"]
        tps = None
        # Decode throughput = completion tokens over the generation window (first token →
        # last token); whole-request rate when TTFT is unavailable.
        if completion and completion > 0:
            window_ms = (latency_ms - ttft_ms) if (ttft_ms is not None and latency_ms > ttft_ms) else latency_ms
            if window_ms > 0:
                tps = completion / (window_ms / 1000.0)
        metrics_registry.get(ch.server.id).update(
            latency_ms=latency_ms, ttfb_ms=ttft_ms, tps=tps, ok=ok
        )
        slot.release()
        _log_row(ctx, ch, resolved, status=status if ok else 502,
                 error_class=None if ok else "stream_error",
                 latency_ms=latency_ms, ttft_ms=ttft_ms, streamed=True,
                 prompt_tokens=state["prompt_tokens"], completion_tokens=completion)
        if ok:
            await pin_table.set(ctx.principal.key_id, ctx.requested, ch.server.id, get_settings().pin_ttl_s)

    return on_complete, on_first_chunk, on_usage


# --------------------------------------------------------------------------- streaming
def _sse_error_event(exc: BaseException) -> bytes:
    payload = {"error": {
        "message": f"upstream stream failed: {exc}",
        "type": "upstream_error", "code": "stream_error", "param": None,
    }}
    return ("data: " + json.dumps(payload) + "\n\n").encode("utf-8")


def _scan_sse_usage(chunk: bytes) -> tuple[int | None, int | None]:
    """Best-effort (prompt, completion) token capture from an SSE chunk.

    Only OpenAI streams that emit a usage object (``stream_options.include_usage``)
    carry it; everything else is skipped defensively so passthrough stays byte-for-byte.
    """
    prompt = completion = None
    for line in chunk.split(b"\n"):
        line = line.strip()
        if not line.startswith(b"data:"):
            continue
        payload = line[len(b"data:"):].strip()
        if not payload or payload == b"[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except (ValueError, json.JSONDecodeError):
            continue
        if not isinstance(obj, dict):
            continue
        usage = obj.get("usage")
        if isinstance(usage, dict):
            p, c = usage.get("prompt_tokens"), usage.get("completion_tokens")
            if isinstance(p, int):
                prompt = p
            if isinstance(c, int):
                completion = c
    return prompt, completion


async def _sse_stream(resp: httpx.Response, client: httpx.AsyncClient,
                      on_complete, on_first_chunk, on_usage) -> AsyncIterator[bytes]:
    """SSE passthrough: inject a keep-alive comment on upstream silence; emit a terminal
    error event on mid-stream failure; release the slot when the stream ends."""
    keepalive = get_settings().keepalive_interval_s
    it = resp.aiter_bytes()
    read_task = asyncio.ensure_future(it.__anext__())
    ok = True
    try:
        while True:
            done, _ = await asyncio.wait({read_task}, timeout=keepalive)
            if read_task not in done:
                yield b": keep-alive\n\n"
                continue
            try:
                chunk = read_task.result()
            except StopAsyncIteration:
                break
            except Exception as exc:  # httpx read error or tunnel ConnectionError
                ok = False
                yield _sse_error_event(exc)
                break
            on_first_chunk()
            prompt, completion = _scan_sse_usage(chunk)
            if prompt is not None or completion is not None:
                on_usage(prompt, completion)
            yield chunk
            read_task = asyncio.ensure_future(it.__anext__())
    finally:
        if not read_task.done():
            read_task.cancel()
        await resp.aclose()  # tunnel: sends cancel to the agent; direct: aborts httpx
        await client.aclose()
        await on_complete(ok=ok, status=resp.status_code)


async def _raw_stream(resp: httpx.Response, client: httpx.AsyncClient, on_complete) -> AsyncIterator[bytes]:
    ok = True
    try:
        async for chunk in resp.aiter_bytes():
            yield chunk
    except Exception:
        ok = False
        raise
    finally:
        await resp.aclose()
        await client.aclose()
        await on_complete(ok=ok, status=resp.status_code)


# --------------------------------------------------------------------------- selection
def _pin_has_capacity(server: Server) -> bool:
    sched = scheduler_registry.peek(server.id)
    if sched is None:
        return True
    return not sched.queue_full()


async def _order_choices(
    cands: list[tuple[Server, ServerModel]], profile, request_priority: KeyPriority,
    principal: KeyPrincipal, requested: str,
) -> tuple[list[Choice], int | None]:
    if profile is not None:
        choices = [Choice(s, sm.model_id, sm) for (s, sm) in order_pool(cands, profile.strategy)]
    else:
        choices = [Choice(sc.server, sc.model.model_id, sc.model) for sc in rank_candidates(cands, request_priority)]

    # PIN (§6.4): a valid pin jumps to the front when eligible, ready, and not saturated.
    pinned_id = pin_table.get(principal.key_id, requested)
    if pinned_id is not None:
        for i, ch in enumerate(choices):
            if ch.server.id == pinned_id:
                if (ch.sm is None or ch.sm.status == ModelStatus.ready) and _pin_has_capacity(ch.server):
                    choices.insert(0, choices.pop(i))
                break
    return choices, pinned_id


async def _sticky_choices(db: AsyncSession, prev_id: str, principal: KeyPrincipal) -> list[Choice]:
    state = await sticky.lookup(db, prev_id)
    if state is None:
        raise OpenAIAPIError(
            400, "Unknown previous_response_id", "invalid_request_error",
            code="previous_response_id_not_found", param="previous_response_id",
        )
    if state.key_id is not None and state.key_id != principal.key_id:
        raise OpenAIAPIError(
            400, "previous_response_id does not belong to this key", "invalid_request_error",
            code="previous_response_id_not_found", param="previous_response_id",
        )
    server = await db.get(Server, state.server_id)
    if server is None or not is_live(server):
        raise OpenAIAPIError(
            503, "The server that produced this response is currently unavailable",
            "server_error", code="sticky_target_unavailable",
        )
    sm = ServerModel(server_id=server.id, model_id=state.model, status=ModelStatus.ready)
    return [Choice(server, state.model, sm)]


# --------------------------------------------------------------------------- dispatch
async def _handle(request: Request, principal: KeyPrincipal, db: AsyncSession, path: str) -> Response:
    raw_body = await request.body()
    try:
        payload = json.loads(raw_body) if raw_body else {}
    except json.JSONDecodeError:
        raise OpenAIAPIError(400, "Request body is not valid JSON", "invalid_request_error")
    if not isinstance(payload, dict):
        raise OpenAIAPIError(400, "Request body must be a JSON object", "invalid_request_error")

    model = payload.get("model")
    if not model or not isinstance(model, str):
        raise OpenAIAPIError(400, "Missing 'model' field", "invalid_request_error", param="model")
    stream = bool(payload.get("stream"))
    request_priority = parse_request_priority(request.headers.get("x-priority"))
    rank = priority_rank(principal.priority, request_priority)

    # STICKY (§6.8) for the Responses API; otherwise resolve + filter + order.
    sticky_route = path == "/v1/responses" and bool(payload.get("previous_response_id"))
    if sticky_route:
        choices = await _sticky_choices(db, str(payload["previous_response_id"]), principal)
        virtual_profile = None
        pinned_id = None
    else:
        cands, profile = await resolve_candidates_full(db, principal, model)
        choices, pinned_id = await _order_choices(cands, profile, request_priority, principal, model)
        virtual_profile = model if profile is not None else None

    ctx = _Ctx(principal=principal, requested=model, request_priority=request_priority,
               virtual_profile=virtual_profile, path=path, pinned_id=pinned_id,
               sticky=sticky_route)
    headers = _forward_headers(request)

    last_error: httpx.HTTPError | None = None
    last_failure: tuple[int, dict[str, str], bytes, str] | None = None
    attempts = 0

    for ch in choices:
        if attempts >= _MAX_ATTEMPTS:
            break
        attempts += 1
        resolved = ch.model
        forward_body = (
            json.dumps({**payload, "model": resolved}).encode("utf-8")
            if resolved != model else raw_body
        )

        try:
            enqueue_at = time.monotonic()
            slot = await acquire_slot(ch.server, principal.user_id, rank)
            # Time waiting for a slot (0 on a non-blocking grab, >0 when queued) (§11).
            ctx.queue_wait_ms = int((time.monotonic() - enqueue_at) * 1000)
        except OpenAIAPIError:
            raise  # queue-full (503) / queue-timeout (504) is terminal for this request

        start = time.monotonic()
        client = build_client(ch.server)
        try:
            if stream:
                req = client.build_request("POST", path, headers=headers, content=forward_body)
                resp = await client.send(req, stream=True)
                if resp.status_code == 503 and "retry-after" in resp.headers:  # cold model (§6.9)
                    body = await resp.aread()
                    await resp.aclose()
                    await client.aclose()
                    _record_failure(ctx, ch, resolved, 503, "cold_model", start, count_error=False)
                    slot.release()
                    return Response(content=body, status_code=503, headers=_response_headers(resp),
                                    media_type=resp.headers.get("content-type", "application/json"))
                if resp.status_code >= 500:  # failure before first byte → failover
                    body = await resp.aread()
                    last_failure = (resp.status_code, _response_headers(resp), body,
                                    resp.headers.get("content-type", "application/json"))
                    await resp.aclose()
                    await client.aclose()
                    _record_failure(ctx, ch, resolved, resp.status_code, "upstream_5xx", start)
                    slot.release()
                    continue
                media = resp.headers.get("content-type", "application/json")
                is_sse = "text/event-stream" in media
                on_complete, on_first_chunk, on_usage = _make_completion(ctx, ch, resolved, start, slot)
                gen = _sse_stream(resp, client, on_complete, on_first_chunk, on_usage) if is_sse else _raw_stream(resp, client, on_complete)
                resp_headers = _response_headers(resp)
                resp_headers["x-accel-buffering"] = "no"  # never buffer SSE (§7)
                return StreamingResponse(gen, status_code=resp.status_code, headers=resp_headers, media_type=media)

            resp = await client.post(path, headers=headers, content=forward_body)
            if resp.status_code == 503 and "retry-after" in resp.headers:  # forward, don't penalize (§7)
                await client.aclose()
                _record_failure(ctx, ch, resolved, 503, "cold_model", start, count_error=False)
                slot.release()
                return _passthrough_json(resp, resolved)
            if resp.status_code >= 500:  # failure before first byte → failover
                last_failure = (resp.status_code, _response_headers(resp), resp.content,
                                resp.headers.get("content-type", "application/json"))
                await client.aclose()
                _record_failure(ctx, ch, resolved, resp.status_code, "upstream_5xx", start)
                slot.release()
                continue
            await client.aclose()
            await _complete_success(ctx, ch, resolved, start, resp)
            slot.release()
            return _passthrough_json(resp, resolved)
        except httpx.HTTPError as exc:  # connect error / timeout → failover
            await client.aclose()
            _record_failure(ctx, ch, resolved, 0, "transport_error", start)
            slot.release()
            last_error = exc
            continue

    if last_failure is not None:
        status, hdrs, content, ct = last_failure
        return Response(content=content, status_code=status, headers=hdrs, media_type=ct)
    raise OpenAIAPIError(502, f"Upstream request failed: {last_error}", "upstream_error")


# --------------------------------------------------------------------------- endpoints
@router.post("/chat/completions")
async def chat_completions(
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    return await _handle(request, principal, db, "/v1/chat/completions")


@router.post("/completions")
async def completions(
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    return await _handle(request, principal, db, "/v1/completions")


@router.post("/embeddings")
async def embeddings(
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    return await _handle(request, principal, db, "/v1/embeddings")


@router.post("/responses")
async def responses(
    request: Request,
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    return await _handle(request, principal, db, "/v1/responses")


@router.get("/models")
async def list_models(
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> dict:
    """Namespaced model ids this key may use: `server/model` concrete + `username/profile` virtual."""
    servers = await authorized_servers(db, principal)
    data: dict[str, dict] = {}
    if servers:
        server_names = {s.id: s.name for s in servers}
        rows = (await db.exec(select(ServerModel).where(ServerModel.server_id.in_(list(server_names))))).all()
        for sm in rows:
            name = server_names.get(sm.server_id)
            if not name:
                continue
            public = public_id(name, sm.model_id)
            data.setdefault(public, {
                "id": public, "object": "model", "owned_by": name,
                "created": int(sm.updated_at.timestamp()),
            })
    for profile in await accessible_profiles(db, principal):
        owner = await db.get(User, profile.owner_id)
        if not owner:
            continue
        public = public_id(owner.username, profile.name)
        data[public] = {"id": public, "object": "model", "owned_by": owner.username, "created": 0}
    return {"object": "list", "data": list(data.values())}
