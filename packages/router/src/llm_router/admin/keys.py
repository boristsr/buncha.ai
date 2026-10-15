"""Client-key self-service API (§10.1, §10.2): create / list / revoke sk-lr-… keys.

Keys are high-entropy, shown once, stored as SHA-256. Revoking clears the auth cache
so the key stops authenticating immediately.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..auth.deps import require_user
from ..auth.keys import clear_key_cache
from ..auth.tokens import generate_client_key, hash_token, key_prefix
from ..db import session_scope
from ..models import ClientKey, User, utcnow
from ..schemas.admin import KeyCreate, KeyCreated, KeyOut

router = APIRouter(prefix="/admin/api/v1/keys", tags=["admin-keys"])


def _to_out(record: ClientKey) -> KeyOut:
    return KeyOut(
        id=record.id, name=record.name, key_prefix=record.key_prefix,
        priority=record.priority, privacy_mode=record.privacy_mode,
        created_at=record.created_at, revoked_at=record.revoked_at,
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
    return [_to_out(r) for r in rows]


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
