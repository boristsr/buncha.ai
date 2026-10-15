"""Admin REST API — Phase 2 slice: identity, admin API tokens, invite codes (§10.2).

Authenticated by session cookie (browser) or ``Authorization: Bearer <admin token>``.
Full CRUD for servers/keys/users/virtual/settings and config import/export arrive in
Phase 8; this slice proves the auth model end-to-end.
"""
from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..auth.deps import require_admin, require_user
from ..auth.tokens import generate_admin_token, hash_token
from ..db import session_scope
from ..models import AdminApiToken, InviteCode, User, utcnow
from ..schemas.admin import (
    InviteCreate,
    InviteOut,
    MeOut,
    TokenCreate,
    TokenCreated,
    TokenOut,
)
from ..security import new_token

router = APIRouter(prefix="/admin/api/v1", tags=["admin-api"])


@router.get("/me", response_model=MeOut)
async def me(user: User = Depends(require_user)) -> MeOut:
    return MeOut(id=user.id, username=user.username, email=user.email, is_admin=user.is_admin)


# --------------------------------------------------------------------------- admin API tokens
@router.post("/tokens", response_model=TokenCreated, status_code=201)
async def create_token(
    payload: TokenCreate,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> TokenCreated:
    raw = generate_admin_token()
    record = AdminApiToken(user_id=user.id, name=payload.name, token_hash=hash_token(raw))
    db.add(record)
    await db.commit()
    await db.refresh(record)
    return TokenCreated(
        id=record.id, name=record.name, created_at=record.created_at,
        last_used_at=record.last_used_at, token=raw,
    )


@router.get("/tokens", response_model=list[TokenOut])
async def list_tokens(
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[TokenOut]:
    rows = (
        await db.exec(
            select(AdminApiToken).where(AdminApiToken.user_id == user.id).order_by(AdminApiToken.id)
        )
    ).all()
    return [TokenOut(id=r.id, name=r.name, created_at=r.created_at, last_used_at=r.last_used_at) for r in rows]


@router.delete("/tokens/{token_id}", status_code=204)
async def revoke_token(
    token_id: int,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    record = await db.get(AdminApiToken, token_id)
    if record is None or (record.user_id != user.id and not user.is_admin):
        raise HTTPException(status_code=404, detail="Token not found")
    await db.delete(record)
    await db.commit()
    return Response(status_code=204)


# --------------------------------------------------------------------------- invite codes (admin)
@router.post("/invite-codes", response_model=InviteOut, status_code=201)
async def create_invite(
    payload: InviteCreate,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> InviteOut:
    code = new_token("inv", nbytes=9)
    record = InviteCode(
        code=code,
        created_by=admin.id,
        max_uses=payload.max_uses,
        expires_at=utcnow() + timedelta(days=payload.expires_in_days),
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)
    return InviteOut(
        code=record.code, max_uses=record.max_uses, use_count=record.use_count,
        expires_at=record.expires_at, created_at=record.created_at, used_by=record.used_by,
    )


@router.get("/invite-codes", response_model=list[InviteOut])
async def list_invites(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> list[InviteOut]:
    rows = (await db.exec(select(InviteCode).order_by(InviteCode.created_at.desc()))).all()
    return [
        InviteOut(code=r.code, max_uses=r.max_uses, use_count=r.use_count,
                  expires_at=r.expires_at, created_at=r.created_at, used_by=r.used_by)
        for r in rows
    ]


@router.delete("/invite-codes/{code}", status_code=204)
async def delete_invite(
    code: str,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    record = await db.get(InviteCode, code)
    if record is None:
        raise HTTPException(status_code=404, detail="Invite code not found")
    await db.delete(record)
    await db.commit()
    return Response(status_code=204)
