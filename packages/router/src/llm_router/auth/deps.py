"""FastAPI auth dependencies: session cookie or Bearer admin token (§10.2)."""
from __future__ import annotations

from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..db import session_scope
from ..models import AdminApiToken, User, utcnow
from .sessions import SESSION_COOKIE, read_session_cookie
from .tokens import hash_token


async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(session_scope),
) -> User | None:
    # 1) Bearer admin API token (long-lived, for AI agents / scripts).
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        raw = auth[len("bearer ") :].strip()
        if raw:
            token = (
                await db.exec(
                    select(AdminApiToken).where(AdminApiToken.token_hash == hash_token(raw))
                )
            ).first()
            if token is not None:
                token.last_used_at = utcnow()
                db.add(token)
                user = await db.get(User, token.user_id)
                if user is not None and user.is_active:
                    return user
        return None

    # 2) Signed session cookie (browser UI).
    uid = read_session_cookie(request.cookies.get(SESSION_COOKIE))
    if uid is not None:
        user = await db.get(User, uid)
        if user is not None and user.is_active:
            return user
    return None


async def require_user(user: User | None = Depends(get_current_user)) -> User:
    if user is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user


async def require_admin(user: User = Depends(require_user)) -> User:
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Admin privileges required")
    return user
