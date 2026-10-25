"""Users REST API (§10.1, §10.4): admin CRUD over accounts and pending signup requests.

Admins can create accounts directly (bypassing invite codes), toggle the admin flag,
deactivate/reactivate (deactivation cascades: the account's live servers are disabled too,
#142 revisit), reset a password, and soft-delete (deactivate + anonymize, which
revokes the user's keys and tombstones their servers so analytics history survives).
Signup requests that arrived without an invite code are approved (creating the account)
or denied here.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import func
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.deps import require_admin
from ..auth.keys import clear_key_cache
from ..db import session_scope
from ..models import PendingSignup, User
from ..schemas.admin import PendingSignupOut, UserCreate, UserOut, UserUpdate
from ..security import hash_password
from .cascade import deactivate_user, disable_owner_servers
from .name_checks import email_taken, username_taken

router = APIRouter(prefix="/admin/api/v1/users", tags=["admin-users"])


def _to_out(user: User) -> UserOut:
    return UserOut(
        id=user.id, username=user.username, email=user.email,
        is_admin=user.is_admin, is_active=user.is_active, created_at=user.created_at,
        deleted=user.deleted_at is not None,
    )


async def _ensure_not_last_admin(db: AsyncSession, target: User) -> None:
    """Refuse an action that would leave the system with no active admin (§10.4 lockout)."""
    count = await db.scalar(
        select(func.count()).select_from(User).where(
            User.is_admin == True, User.is_active == True  # noqa: E712
        )
    )
    if target.is_admin and target.is_active and (count or 0) <= 1:
        raise HTTPException(status_code=409, detail="Cannot remove the last active admin")


# --------------------------------------------------------------------------- pending signups (§10.4)
# Declared before /{user_id} so "pending" is not parsed as an int path param.
@router.get("/pending", response_model=list[PendingSignupOut])
async def list_pending(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> list[PendingSignupOut]:
    rows = (await db.exec(select(PendingSignup).order_by(PendingSignup.requested_at))).all()
    return [
        PendingSignupOut(id=r.id, username=r.username, email=r.email, requested_at=r.requested_at)
        for r in rows
    ]


@router.post("/pending/{pending_id}/approve", response_model=UserOut)
async def approve_pending(
    pending_id: int,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> UserOut:
    pending = await db.get(PendingSignup, pending_id)
    if pending is None:
        raise HTTPException(status_code=404, detail="Pending request not found")
    if await username_taken(db, pending.username):
        raise HTTPException(status_code=409, detail="That username is already taken")
    user = User(
        username=pending.username, email=pending.email,
        password_hash=pending.password_hash, is_admin=False,
    )
    db.add(user)
    await db.delete(pending)
    await db.commit()
    await db.refresh(user)
    return _to_out(user)


@router.delete("/pending/{pending_id}", status_code=204)
async def deny_pending(
    pending_id: int,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    pending = await db.get(PendingSignup, pending_id)
    if pending is None:
        raise HTTPException(status_code=404, detail="Pending request not found")
    await db.delete(pending)
    await db.commit()
    return Response(status_code=204)


# --------------------------------------------------------------------------- users CRUD
@router.get("", response_model=list[UserOut])
async def list_users(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
    deleted: str = Query("all", pattern="^(all|active|deleted)$"),
) -> list[UserOut]:
    stmt = select(User).order_by(User.id)
    if deleted == "active":
        stmt = stmt.where(User.deleted_at.is_(None))
    elif deleted == "deleted":
        stmt = stmt.where(User.deleted_at.is_not(None))
    rows = (await db.exec(stmt)).all()
    return [_to_out(u) for u in rows]


@router.post("", response_model=UserOut, status_code=201)
async def create_user(
    payload: UserCreate,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> UserOut:
    username = payload.username.strip()
    if await username_taken(db, username):
        raise HTTPException(status_code=409, detail="Username already exists")
    if payload.email and await email_taken(db, payload.email):
        raise HTTPException(status_code=409, detail="That email is already registered")
    user = User(
        username=username,
        email=payload.email,
        password_hash=hash_password(payload.password),
        is_admin=payload.is_admin,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return _to_out(user)


@router.get("/{user_id}", response_model=UserOut)
async def get_user(
    user_id: int,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> UserOut:
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return _to_out(user)


@router.patch("/{user_id}", response_model=UserOut)
async def update_user(
    user_id: int,
    payload: UserUpdate,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> UserOut:
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    if user.deleted_at is not None:
        raise HTTPException(status_code=410, detail="User has been deleted")
    if payload.email is not None and payload.email != user.email:
        if payload.email and await email_taken(db, payload.email, exclude_id=user.id):
            raise HTTPException(status_code=409, detail="That email is already registered")
        user.email = payload.email
    if payload.is_admin is not None and payload.is_admin != user.is_admin:
        if not payload.is_admin:
            await _ensure_not_last_admin(db, user)
        user.is_admin = payload.is_admin
    if payload.is_active is not None and payload.is_active != user.is_active:
        if not payload.is_active:
            await _ensure_not_last_admin(db, user)
        user.is_active = payload.is_active
        if not payload.is_active:
            # #142 revisit: no user, no server — deactivation cascades to the account's live
            # servers in this same transaction, so the fleet stops routing the moment the
            # account does. Reactivating the user does NOT re-enable them (explicit per-server
            # enable, blocked while the owner is inactive).
            await disable_owner_servers(db, user.id)
            # #168 gap 4: flush the process-local key cache so the account's client keys
            # stop authenticating immediately, not after the ≤60 s TTL ages out. Only the
            # acting worker's cache flushes; other workers stay bounded by the TTL (§13).
            clear_key_cache()
    if payload.password:
        user.password_hash = hash_password(payload.password)
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return _to_out(user)


@router.delete("/{user_id}", status_code=204)
async def delete_user(
    user_id: int,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    if user.id == admin.id:
        raise HTTPException(status_code=400, detail="Cannot delete your own account")
    if user.deleted_at is not None:
        raise HTTPException(status_code=410, detail="User has already been deleted")
    await _ensure_not_last_admin(db, user)
    await deactivate_user(db, user_id)
    await db.commit()
    return Response(status_code=204)
