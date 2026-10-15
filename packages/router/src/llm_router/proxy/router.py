"""OpenAI-compatible /v1 endpoints (§5, §7).

Non-streaming passthrough for chat/completions, completions, embeddings: bodies are
forwarded byte-for-byte with the ``model`` field rewritten to the resolved concrete
model; upstream errors pass through unchanged. Router-generated errors use the OpenAI
error envelope. Streaming (keep-alive, cancellation, failover) lands in Phase 5; a raw
passthrough is provided here so the API is coherent.
"""
from __future__ import annotations

import json
from collections.abc import AsyncIterator

import httpx
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..auth.keys import KeyPrincipal, require_client_key
from ..db import session_scope
from ..models import ServerModel, VirtualProfile
from .eligibility import authorized_servers, resolve_model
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


async def _stream_and_close(resp: httpx.Response, client: httpx.AsyncClient) -> AsyncIterator[bytes]:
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

    server, resolved_model = await resolve_model(db, principal, model)

    # Rewrite the model to the resolved concrete model before forwarding byte-for-byte.
    if resolved_model != model:
        payload["model"] = resolved_model
        forward_body = json.dumps(payload).encode("utf-8")
    else:
        forward_body = raw_body

    headers = _forward_headers(request)
    client = build_client(server)
    try:
        if stream:
            req = client.build_request("POST", path, headers=headers, content=forward_body)
            resp = await client.send(req, stream=True)
            if resp.status_code >= 400:
                body = await resp.aread()
                await resp.aclose()
                await client.aclose()
                return Response(content=body, status_code=resp.status_code,
                                headers=_response_headers(resp),
                                media_type=resp.headers.get("content-type", "application/json"))
            return StreamingResponse(
                _stream_and_close(resp, client),
                status_code=resp.status_code,
                headers=_response_headers(resp),
                media_type=resp.headers.get("content-type", "application/json"),
            )
        resp = await client.post(path, headers=headers, content=forward_body)
        await client.aclose()
        return _passthrough_json(resp, resolved_model)
    except httpx.HTTPError as exc:
        await client.aclose()
        raise OpenAIAPIError(502, f"Upstream request failed: {exc}", "upstream_error")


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
