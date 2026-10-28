"""Client-key self-service API (§10.1, §10.2): create / list / revoke sk-lr-… keys.

Keys are high-entropy, shown once, stored as SHA-256. Revoking clears the auth cache
so the key stops authenticating immediately.
"""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import func
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.deps import require_user
from ..auth.keys import clear_key_cache
from ..auth.tokens import generate_client_key, hash_token, key_prefix
from ..config import get_settings
from ..db import session_scope
from ..models import ClientKey, RequestLog, User, utcnow
from ..schemas.admin import KeyCreate, KeyCreated, KeyOut, KeySnippetsOut
from .snippets import client_base_url, pinned_params, render_snippets, validated_base_override

router = APIRouter(prefix="/admin/api/v1/keys", tags=["admin-keys"])


async def last_used_by_key(db: AsyncSession, key_ids: list[int]) -> dict[int, datetime]:
    """Newest ``RequestLog.ts`` per key id (§10.1). Derived from the request log rather than
    a stored column, so there is no write on the hot request path. Shared by the REST and web
    key views. Empty map for keys that have never been used."""
    if not key_ids:
        return {}
    rows = (await db.exec(
        select(RequestLog.key_id, func.max(RequestLog.ts))
        .where(RequestLog.key_id.in_(key_ids))
        .group_by(RequestLog.key_id)
    )).all()
    return {kid: ts for kid, ts in rows if kid is not None}


def _to_out(record: ClientKey, last_used_at: datetime | None = None) -> KeyOut:
    return KeyOut(
        id=record.id, name=record.name, key_prefix=record.key_prefix,
        priority=record.priority, privacy_mode=record.privacy_mode,
        created_at=record.created_at, revoked_at=record.revoked_at,
        last_used_at=last_used_at,
    )


@router.post("", response_model=KeyCreated, status_code=201)
async def create_key(
    payload: KeyCreate,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> KeyCreated:
    raw = generate_client_key()
    record = ClientKey(
        user_id=user.id,
        name=payload.name,
        key_hash=hash_token(raw),
        key_prefix=key_prefix(raw),
        priority=payload.priority,
        privacy_mode=payload.privacy_mode,
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)
    return KeyCreated(
        **_to_out(record).model_dump(), key=raw,
    )


@router.get("", response_model=list[KeyOut])
async def list_keys(
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
    deleted: str = Query("all", pattern="^(all|active|deleted)$"),
) -> list[KeyOut]:
    stmt = select(ClientKey).order_by(ClientKey.id)
    if deleted == "active":
        stmt = stmt.where(ClientKey.revoked_at.is_(None))
    elif deleted == "deleted":
        stmt = stmt.where(ClientKey.revoked_at.is_not(None))
    if not user.is_admin:
        stmt = stmt.where(ClientKey.user_id == user.id)
    rows = (await db.exec(stmt)).all()
    last_used = await last_used_by_key(db, [r.id for r in rows])
    return [_to_out(r, last_used.get(r.id)) for r in rows]


@router.get("/{key_id}/snippets", response_model=KeySnippetsOut)
async def key_snippets(
    key_id: int,
    request: Request,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
    base_url: str | None = Query(
        None, description="Override the public base URL the snippets call /v1 on (http/https)."
    ),
    model: str | None = Query(None, description="Concrete model id to bake in; default is a placeholder."),
    include_params: bool = Query(
        False,
        description="Inject the model's pinned generation params (#150) into snippets that support "
                    "per-model options (OpenCode/Codex/generic example); off by default.",
    ),
) -> KeySnippetsOut:
    """Ready-to-paste client configs for this key (#123): OpenCode, Codex CLI, Claude Code,
    Open WebUI and a generic OpenAI-compatible block. Snippets reference the key only through
    ``LLM_ROUTER_API_KEY`` — the secret was shown once at creation and is never re-read here, so a
    revoked key still renders its snippets (with ``revoked`` set) and they will not authenticate.
    ``?base_url=`` replaces the base clients call /v1 on; otherwise it is the ``public_url``
    setting, this request's own host, or a localhost fallback, and a value that is not an absolute
    http(s) URL is 422 rather than used as typed. ``?model=`` bakes a concrete ``server/model`` id
    into the snippets — with no model the config prints the ``MODEL_ID`` placeholder.
    ``include_params`` additionally embeds that model's pinned generation params (#150) in the three
    renderings that carry per-model options: OpenCode's ``models.<id>.options``, Codex's two keys it
    understands with the rest as a comment, and the generic curl body. That lookup needs the
    qualified id, a server this caller owns (an admin sees all) and un-tombstoned rows — a bare model
    id, or a model on a server merely shared to the caller, renders plain snippets with no note that
    nothing was injected. A key that is not the caller's is 404.
    """
    record = await db.get(ClientKey, key_id)
    if record is None or (record.user_id != user.id and not user.is_admin):
        raise HTTPException(status_code=404, detail="Key not found")
    try:
        override = validated_base_override(base_url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    base = override or client_base_url(get_settings(), request)
    params = await pinned_params(db, user, model) if include_params else None
    return KeySnippetsOut(
        key_id=record.id,
        key_name=record.name,
        key_prefix=record.key_prefix,
        revoked=record.revoked_at is not None,
        base_url=base,
        tools=render_snippets(base, model, params),
    )


@router.delete("/{key_id}", status_code=204)
async def revoke_key(
    key_id: int,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    record = await db.get(ClientKey, key_id)
    if record is None or (record.user_id != user.id and not user.is_admin):
        raise HTTPException(status_code=404, detail="Key not found")
    record.revoked_at = utcnow()
    db.add(record)
    await db.commit()
    clear_key_cache()
    return Response(status_code=204)
