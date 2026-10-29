"""Admin REST API — Phase 2 slice: identity, admin API tokens, invite codes (§10.2).

Authenticated by session cookie (browser) or ``Authorization: Bearer <admin token>``.
Full CRUD for servers/keys/users/virtual/settings and config import/export arrive in
Phase 8; this slice proves the auth model end-to-end.
"""
from __future__ import annotations

import json
from datetime import timedelta

import yaml
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.deps import require_admin, require_user
from ..auth.session_epoch import bump_session_epoch, current_epoch
from ..auth.tokens import generate_admin_token, hash_token
from ..db import session_scope
from ..engine_key_migration import drain_stored_keys, key_usage, pending_count
from ..engine_keys import active_key_id
from ..models import AdminApiToken, InviteCode, InviteUse, User, utcnow
from ..schemas.admin import (
    EngineKeyReencrypt,
    EngineKeyStatus,
    InviteCreate,
    InviteOut,
    MeOut,
    SessionEpochBumped,
    SessionEpochOut,
    SettingsOut,
    TokenCreate,
    TokenCreated,
    TokenOut,
)
from ..security import new_invite_code
from ..settings_runtime import (
    RUNTIME_SETTINGS,
    clear_runtime_setting,
    defaults,
    get_runtime_overrides,
    set_runtime_setting,
)
from .config_io import apply_config, build_config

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
    # #60: an admin may mint a token for a *different* user (the dedicated-operator
    # least-privilege pattern). The token acts as the target user; created_by records the minter.
    target_user_id = user.id
    if payload.user_id is not None:
        if not user.is_admin:
            raise HTTPException(status_code=403, detail="Only admins can mint a token for another user")
        target = await db.get(User, payload.user_id)
        if target is None or not target.is_active:
            raise HTTPException(status_code=404, detail="Target user not found")
        target_user_id = target.id
    raw = generate_admin_token()
    expires_at = utcnow() + timedelta(days=payload.expires_in_days) if payload.expires_in_days else None
    record = AdminApiToken(
        user_id=target_user_id,
        created_by=user.id,
        name=payload.name,
        token_hash=hash_token(raw),
        expires_at=expires_at,
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)
    return TokenCreated(
        id=record.id, name=record.name, created_at=record.created_at,
        last_used_at=record.last_used_at, created_by=record.created_by,
        created_by_username=user.username, expires_at=record.expires_at,
        expired=False, token=raw,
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
    creator_ids = {r.created_by for r in rows if r.created_by}
    names: dict[int, str] = {}
    if creator_ids:
        creators = (await db.exec(select(User).where(User.id.in_(creator_ids)))).all()
        names = {u.id: u.username for u in creators}
    now = utcnow()
    return [
        TokenOut(
            id=r.id, name=r.name, created_at=r.created_at, last_used_at=r.last_used_at,
            created_by=r.created_by, created_by_username=names.get(r.created_by),
            expires_at=r.expires_at,
            expired=(r.expires_at is not None and r.expires_at <= now),
        )
        for r in rows
    ]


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
async def _invite_usernames(db: AsyncSession, codes: list[str]) -> dict[str, list[str]]:
    """Map each invite code to the usernames that redeemed it (oldest first)."""
    if not codes:
        return {}
    rows = (
        await db.exec(
            select(InviteUse.code, User.username)
            .join(User, InviteUse.user_id == User.id)
            .where(InviteUse.code.in_(codes))
            .order_by(InviteUse.used_at)
        )
    ).all()
    out: dict[str, list[str]] = {}
    for code, username in rows:
        out.setdefault(code, []).append(username)
    return out


@router.post("/invite-codes", response_model=InviteOut, status_code=201)
async def create_invite(
    payload: InviteCreate,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> InviteOut:
    code = new_invite_code()
    record = InviteCode(
        code=code,
        name=payload.name.strip(),
        created_by=admin.id,
        max_uses=payload.max_uses,
        expires_at=utcnow() + timedelta(days=payload.expires_in_days),
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)
    return InviteOut(
        code=record.code, name=record.name, max_uses=record.max_uses, use_count=record.use_count,
        expires_at=record.expires_at, created_at=record.created_at, used_by=record.used_by,
    )


@router.get("/invite-codes", response_model=list[InviteOut])
async def list_invites(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> list[InviteOut]:
    rows = (await db.exec(select(InviteCode).order_by(InviteCode.created_at.desc()))).all()
    names = await _invite_usernames(db, [r.code for r in rows])
    return [
        InviteOut(code=r.code, name=r.name, max_uses=r.max_uses, use_count=r.use_count,
                  expires_at=r.expires_at, created_at=r.created_at, used_by=r.used_by,
                  used_by_usernames=names.get(r.code, []))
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


# --------------------------------------------------------------------------- settings (§10.1, §6.2)
@router.get("/settings", response_model=SettingsOut)
async def read_settings(admin: User = Depends(require_admin)) -> SettingsOut:
    from ..config import get_settings

    settings = get_settings()
    overrides = await get_runtime_overrides()
    effective = {key: getattr(settings, key) for key in RUNTIME_SETTINGS}
    return SettingsOut(effective=effective, overrides=overrides, defaults=defaults())


@router.put("/settings", response_model=SettingsOut)
async def update_settings(
    payload: dict[str, object],
    admin: User = Depends(require_admin),
) -> SettingsOut:
    from ..config import get_settings

    for key, value in payload.items():
        if key not in RUNTIME_SETTINGS:
            raise HTTPException(status_code=422, detail=f"Unknown setting: {key}")
        try:
            if value is None:
                # #121: PUT merges, so removing an override needs an explicit signal — a
                # `null` value drops it and the key reverts to its env/startup default,
                # mirroring the settings page's Reset action. Idempotent: clearing a key
                # that carries no override is a no-op.
                await clear_runtime_setting(key)
            else:
                await set_runtime_setting(key, value)
        except (ValueError, TypeError) as exc:
            # #195: the envelope names the parameter the caller sent, never a value the router
            # holds — `exc` text carries only what was submitted, so no secret can ride out of it.
            raise HTTPException(status_code=422, detail=f"Invalid value for {key}: {exc}") from exc

    settings = get_settings()
    overrides = await get_runtime_overrides()
    effective = {key: getattr(settings, key) for key in RUNTIME_SETTINGS}
    return SettingsOut(effective=effective, overrides=overrides, defaults=defaults())


# --------------------------------------------------------------------------- engine keys (#247)
@router.get("/engine-keys", response_model=EngineKeyStatus)
async def engine_keys_status(admin: User = Depends(require_admin)) -> EngineKeyStatus:
    """Where every stored upstream engine credential sits, and whether it can still be read.

    Fingerprints and counts only. This is the read that tells an operator when a retired
    `LLM_ROUTER_ENGINE_SECRET` may leave the environment: not before its row count is zero.
    """
    rows = await key_usage()
    return EngineKeyStatus(
        active_key_id=active_key_id(),
        keys=rows,
        pending=await pending_count(),
        unreadable_rows=sum(row["rows"] for row in rows if not row["accepted"]),
    )


@router.post("/engine-keys/re-encrypt", response_model=EngineKeyReencrypt)
async def engine_keys_reencrypt(admin: User = Depends(require_admin)) -> EngineKeyReencrypt:
    """Rewrite every stored upstream credential onto the active engine key (#247).

    The recovery step of a rotation, and the way to decouple rows written before the split from
    the session secret. Rows naming a key this process cannot read are left exactly as they are:
    there is no plaintext to re-encrypt, so the fix is re-entering the key or restoring the secret.
    """
    return EngineKeyReencrypt(**await drain_stored_keys())


# --------------------------------------------------------------------------- browser sessions (#247)
@router.get("/session-epoch", response_model=SessionEpochOut)
async def session_epoch_read(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> SessionEpochOut:
    """The current browser-session epoch (#247).

    An integer, not a credential. A session cookie whose epoch is not this value is refused even
    when its signature is valid, so it is the number to compare against after a sign-out.
    """
    return SessionEpochOut(epoch=await current_epoch(db))


@router.post("/session-epoch", response_model=SessionEpochBumped)
async def session_epoch_bump(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> SessionEpochBumped:
    """Sign every browser out by raising the session epoch (#247).

    This is the step a `session_secret` rotation needs when the old secret stays accepted for
    decryption, and the only lever when the old secret is gone: cookies the process can still
    verify are refused by epoch mismatch instead. Client keys, admin API tokens and tunnel agent
    connections are separate credentials and are not touched — including the caller's own, which
    is why this answers rather than redirecting.
    """
    epoch = await bump_session_epoch(db)
    return SessionEpochBumped(epoch=epoch, browsers_signed_out=True)


# --------------------------------------------------------------------------- config import/export (§10.2)
@router.get("/config")
async def export_config(
    format: str = "json",
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
):
    cfg = await build_config(db)
    if format == "yaml":
        return Response(content=yaml.safe_dump(cfg, sort_keys=False), media_type="application/x-yaml")
    return cfg


@router.post("/config")
async def import_config(
    request: Request,
    format: str = "json",
    admin: User = Depends(require_admin),
) -> dict:
    raw = await request.body()
    try:
        cfg = yaml.safe_load(raw) if format == "yaml" else json.loads(raw)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Invalid {format} config: {exc}") from exc
    if not isinstance(cfg, dict):
        raise HTTPException(status_code=422, detail="Config document must be an object")
    return await apply_config(cfg, admin_id=admin.id)
