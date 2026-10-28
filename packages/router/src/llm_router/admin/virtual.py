"""Virtual-model profile CRUD (§6.5, §10.1).

A profile is a user-owned, shareable pool of concrete model ids plus a strategy. Routing reads
these rows live on every request, so edits take effect immediately. Entries are stored as an
ordered list of ``{"model": id}`` objects (the format ``eligibility.resolve_candidates_full``
parses; ids may be bare or ``server/model``).

Profiles are namespaced per owner: the public id is ``<owner-username>/<name>``. Any logged-in
user may create and manage their own profiles; sharing (``share_scope``) mirrors servers.
"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.deps import require_user
from ..db import session_scope
from ..models import ProfileUser, ShareScope, User, VirtualProfile
from ..names import public_id
from ..proxy.eligibility import accessible_profiles, profile_is_accessible
from ..schemas.admin import VirtualProfileCreate, VirtualProfileOut, VirtualProfileUpdate
from .cascade import tombstone_profile
from .sharing import validate_share_targets

router = APIRouter(prefix="/admin/api/v1/virtual", tags=["admin-virtual"])


def _entries(raw: str) -> list[str]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    out: list[str] = []
    for entry in data:
        model = entry.get("model") if isinstance(entry, dict) else entry
        if model:
            out.append(str(model))
    return out


async def _owner_username(db: AsyncSession, profile: VirtualProfile) -> str | None:
    owner = await db.get(User, profile.owner_id)
    return owner.username if owner else None


def _to_out(profile: VirtualProfile, owner_username: str | None) -> VirtualProfileOut:
    return VirtualProfileOut(
        id=profile.id, name=profile.name, strategy=profile.strategy,
        entries=_entries(profile.entries_json),
        owner=owner_username,
        public_id=public_id(owner_username, profile.name) if owner_username else None,
        share_scope=profile.share_scope,
    )


async def _set_grants(db: AsyncSession, profile: VirtualProfile, user_ids: list[int]) -> None:
    """Replace the specific-scope grantee set (the owner is never a grantee)."""
    for link in (await db.exec(select(ProfileUser).where(ProfileUser.profile_id == profile.id))).all():
        await db.delete(link)
    for uid in set(user_ids):
        if uid != profile.owner_id:
            db.add(ProfileUser(profile_id=profile.id, user_id=uid))


@router.get("", response_model=list[VirtualProfileOut])
async def list_profiles(
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[VirtualProfileOut]:
    """Profiles this user may use: their own first, then those shared to them, alphabetical inside
    each half. "Shared to them" covers both kinds — a profile whose `share_scope` is all is shared to
    every account — and each row's `share_scope` says which kind it is. Tombstoned profiles are never
    listed, to anyone, because every routing and listing path funnels through the same accessibility
    check (#168).

    There is no admin branch here, unlike `PATCH` and `DELETE`: an admin sees only its own profiles and
    those shared to it, so another user's unshared profile is not in this list and 404s on `GET` by id
    even though an admin may edit or delete it. Those two write routes answer 403 to a stranger rather
    than 404.
    """
    rows = await accessible_profiles(db, user.id)
    rows.sort(key=lambda p: (p.owner_id != user.id, p.name))
    return [_to_out(p, await _owner_username(db, p)) for p in rows]


@router.post("", response_model=VirtualProfileOut, status_code=201)
async def create_profile(
    payload: VirtualProfileCreate,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> VirtualProfileOut:
    name = payload.name.strip()
    # #168 gap 2: the name slot is active-scoped — a tombstoned profile releases it, so the
    # same name is reusable after deletion (DB backstop: ix_virtual_profile_owner_name_active).
    existing = (
        await db.exec(
            select(VirtualProfile).where(
                VirtualProfile.owner_id == user.id,
                VirtualProfile.name == name,
                VirtualProfile.deleted_at.is_(None),
            )
        )
    ).first()
    if existing:
        raise HTTPException(status_code=409, detail="You already have a profile with that name")
    # #168 gap 3: grant lists must name existing, active accounts on every REST surface;
    # validation runs before any write so a rejected create leaves nothing behind.
    if payload.share_user_ids is not None:
        target_error = await validate_share_targets(db, payload.share_user_ids)
        if target_error is not None:
            raise HTTPException(status_code=422, detail=target_error)
    profile = VirtualProfile(
        owner_id=user.id, name=name, strategy=payload.strategy,
        entries_json=json.dumps([{"model": m} for m in payload.entries]),
        share_scope=payload.share_scope,
    )
    db.add(profile)
    await db.commit()
    await db.refresh(profile)
    if payload.share_scope == ShareScope.specific:
        await _set_grants(db, profile, payload.share_user_ids)
        await db.commit()
    return _to_out(profile, user.username)


@router.get("/{profile_id}", response_model=VirtualProfileOut)
async def get_profile(
    profile_id: int,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> VirtualProfileOut:
    profile = await db.get(VirtualProfile, profile_id)
    if profile is None or not await profile_is_accessible(db, user.id, profile):
        raise HTTPException(status_code=404, detail="Profile not found")
    return _to_out(profile, await _owner_username(db, profile))


@router.patch("/{profile_id}", response_model=VirtualProfileOut)
async def update_profile(
    profile_id: int,
    payload: VirtualProfileUpdate,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> VirtualProfileOut:
    profile = await db.get(VirtualProfile, profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    if profile.owner_id != user.id and not user.is_admin:
        raise HTTPException(status_code=403, detail="Not your profile")
    if profile.deleted_at is not None:
        # #168 gap 2: tombstoned profiles are immutable — mirror the servers' 410 on mutation.
        raise HTTPException(status_code=410, detail="Profile has been deleted")
    # #168 gap 3: validate grant targets before any write — a rejected edit leaves both the
    # profile fields and the previous grants untouched (and never writes ghost grants).
    if payload.share_user_ids is not None:
        target_error = await validate_share_targets(db, payload.share_user_ids)
        if target_error is not None:
            raise HTTPException(status_code=422, detail=target_error)
    if payload.strategy is not None:
        profile.strategy = payload.strategy
    if payload.entries is not None:
        profile.entries_json = json.dumps([{"model": m} for m in payload.entries])
    if payload.share_scope is not None:
        profile.share_scope = payload.share_scope
    db.add(profile)
    await db.commit()
    await db.refresh(profile)
    if payload.share_user_ids is not None:
        await _set_grants(db, profile, payload.share_user_ids)
        await db.commit()
    return _to_out(profile, await _owner_username(db, profile))


@router.delete("/{profile_id}", status_code=204)
async def delete_profile(
    profile_id: int,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    profile = await db.get(VirtualProfile, profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    if profile.owner_id != user.id and not user.is_admin:
        raise HTTPException(status_code=403, detail="Not your profile")
    # #168 gap 2: tombstone instead of hard-deleting (the row and name survive for analytics)
    # and wipe the ProfileUser grant rows. tombstone_profile no-ops on an already-deleted
    # profile, so re-deleting stays idempotent (204), same as a server.
    await tombstone_profile(db, profile.id)
    await db.commit()
    return Response(status_code=204)
