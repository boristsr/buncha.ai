"""OpenAI-compatible /v1 endpoints (§5, §7).

Non-streaming passthrough for chat/completions, completions, embeddings: bodies are
forwarded byte-for-byte with the ``model`` field rewritten to the resolved concrete
model; upstream errors pass through unchanged. Streaming is SSE chunk-level
passthrough with keep-alive comment injection when the upstream is silent, a terminal
error event on mid-stream failure, client-disconnect cancellation, and failover to the
next candidate when the upstream fails before the first byte. Router-generated errors
use the OpenAI error envelope.
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

import httpx
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..auth.keys import KeyPrincipal, require_client_key
from ..config import get_settings
from ..db import session_scope
from ..models import ServerModel, VirtualProfile
from .eligibility import authorized_servers, resolve_candidates
from .errors import OpenAIAPIError
from .transport import build_client

router = APIRouter(prefix="/v1", tags=["openai"])

# Headers we never forward upstream (client-side / hop-by-hop / router-specific).
_DROP_REQUEST_HEADERS = {
    "host", "content-length", "authorization", "connection", "keep-alive",
    "transfer-encoding", "accept-encoding", "proxy-authorization", "te", "upgrade",
}
_DROP_RESPONSE_HEADERS = {
    "content-length", "transfer-encoding", "connection", "keep-alive",
    "content-encoding", "date", "server",
}

# A transport failure or 5xx before any body is streamed to the client → try the next
# candidate. At most one retry (first candidate + one failover) per §7.
_MAX_ATTEMPTS = 2


def _forward_headers(request: Request) -> dict[str, str]:
    headers = {
        k: v for k, v in request.headers.items()
        if k.lower() not in _DROP_REQUEST_HEADERS
    }
    headers["accept-encoding"] = "identity"  # uncompressed bodies → clean passthrough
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
                data["model"] = resolved_model  # rewrite to the resolved concrete model
            content = json.dumps(data).encode("utf-8")
        except (ValueError, json.JSONDecodeError):
            content = resp.content
    else:
        content = resp.content  # upstream errors forwarded unchanged (§7)
    return Response(
        content=content, status_code=status,
        headers=_response_headers(resp), media_type=content_type,
    )


def _sse_error_event(exc: BaseException) -> bytes:
    """Terminal SSE payload so clients record a mid-stream failure as a system error
    rather than a user interrupt (§7)."""
    payload = {"error": {
        "message": f"upstream stream failed: {exc}",
        "type": "upstream_error", "code": "stream_error", "param": None,
    }}
    return ("data: " + json.dumps(payload) + "\n\n").encode("utf-8")


async def _sse_stream(resp: httpx.Response, client: httpx.AsyncClient) -> AsyncIterator[bytes]:
    """SSE passthrough that injects a keep-alive comment when the upstream is silent
    longer than the configured interval, and emits a terminal error event on failure."""
    keepalive = get_settings().keepalive_interval_s
    it = resp.aiter_bytes()
    read_task = asyncio.ensure_future(it.__anext__())
    try:
        while True:
            done, _ = await asyncio.wait({read_task}, timeout=keepalive)
            if read_task not in done:
                yield b": keep-alive\n\n"  # SSE comment: ignored by clients, resets idle timers
                continue
            try:
                chunk = read_task.result()
            except StopAsyncIteration:
                break
            except Exception as exc:  # httpx read error or tunnel ConnectionError → terminal event
                yield _sse_error_event(exc)
                break
            yield chunk
            read_task = asyncio.ensure_future(it.__anext__())
    finally:
        if not read_task.done():
            read_task.cancel()
        await resp.aclose()  # tunnel: sends cancel to the agent; direct: aborts httpx
        await client.aclose()


async def _raw_stream(resp: httpx.Response, client: httpx.AsyncClient) -> AsyncIterator[bytes]:
    try:
        async for chunk in resp.aiter_bytes():
            yield chunk
    finally:
        await resp.aclose()
        await client.aclose()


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

    candidates = await resolve_candidates(db, principal, model)  # raises 404 if none
    headers = _forward_headers(request)

    last_error: httpx.HTTPError | None = None
    last_failure: tuple[int, dict[str, str], bytes, str] | None = None  # (status, headers, body, ct)
    attempts = 0

    for server, resolved in candidates:
        if attempts >= _MAX_ATTEMPTS:
            break
        attempts += 1

        if resolved != model:
            forward_body = json.dumps({**payload, "model": resolved}).encode("utf-8")
        else:
            forward_body = raw_body

        client = build_client(server)
        try:
            if stream:
                req = client.build_request("POST", path, headers=headers, content=forward_body)
                resp = await client.send(req, stream=True)
                if resp.status_code >= 500:  # failure before first byte → failover
                    body = await resp.aread()
                    last_failure = (resp.status_code, _response_headers(resp), body,
                                    resp.headers.get("content-type", "application/json"))
                    await resp.aclose()
                    await client.aclose()
                    continue
                media = resp.headers.get("content-type", "application/json")
                is_sse = "text/event-stream" in media
                gen = _sse_stream(resp, client) if is_sse else _raw_stream(resp, client)
                resp_headers = _response_headers(resp)
                resp_headers["x-accel-buffering"] = "no"  # never buffer SSE (§7)
                return StreamingResponse(
                    gen, status_code=resp.status_code, headers=resp_headers, media_type=media,
                )
            resp = await client.post(path, headers=headers, content=forward_body)
            if resp.status_code >= 500:  # failure before first byte → failover
                last_failure = (resp.status_code, _response_headers(resp), resp.content,
                                resp.headers.get("content-type", "application/json"))
                await client.aclose()
                continue
            await client.aclose()
            return _passthrough_json(resp, resolved)
        except httpx.HTTPError as exc:  # connect error / timeout → failover
            await client.aclose()
            last_error = exc
            continue

    # Candidates exhausted: forward the last upstream 5xx unchanged, else a 502 envelope.
    if last_failure is not None:
        status, hdrs, content, ct = last_failure
        return Response(content=content, status_code=status, headers=hdrs, media_type=ct)
    raise OpenAIAPIError(502, f"Upstream request failed: {last_error}", "upstream_error")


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


@router.get("/models")
async def list_models(
    principal: KeyPrincipal = Depends(require_client_key),
    db: AsyncSession = Depends(session_scope),
) -> dict:
    """Virtual profiles + the union of concrete models this key is authorized to see (§6.5)."""
    servers = await authorized_servers(db, principal)
    data: dict[str, dict] = {}
    if servers:
        server_ids = [s.id for s in servers]
        rows = (
            await db.exec(select(ServerModel).where(ServerModel.server_id.in_(server_ids)))
        ).all()
        for sm in rows:
            data.setdefault(sm.model_id, {
                "id": sm.model_id, "object": "model", "owned_by": "router",
                "created": int(sm.updated_at.timestamp()),
            })
    for profile in (await db.exec(select(VirtualProfile))).all():
        data[profile.name] = {
            "id": profile.name, "object": "model", "owned_by": "virtual", "created": 0,
        }
    return {"object": "list", "data": list(data.values())}
