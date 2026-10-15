"""Virtual-model profile CRUD (§6.5, §10.1).

A profile is an ordered pool of concrete model ids plus a strategy. Routing reads these
rows live on every request, so edits take effect immediately. Entries are stored as an
ordered list of ``{"model": id}`` objects (the format ``eligibility.resolve_candidates_full``
parses).
"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..auth.deps import require_admin
from ..db import session_scope
from ..models import User, VirtualProfile
from ..schemas.admin import VirtualProfileCreate, VirtualProfileOut, VirtualProfileUpdate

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


def _to_out(profile: VirtualProfile) -> VirtualProfileOut:
    return VirtualProfileOut(
        id=profile.id, name=profile.name, strategy=profile.strategy,
        entries=_entries(profile.entries_json),
    )


@router.get("", response_model=list[VirtualProfileOut])
async def list_profiles(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> list[VirtualProfileOut]:
    rows = (await db.exec(select(VirtualProfile).order_by(VirtualProfile.name))).all()
    return [_to_out(p) for p in rows]


@router.post("", response_model=VirtualProfileOut, status_code=201)
async def create_profile(
    payload: VirtualProfileCreate,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> VirtualProfileOut:
    name = payload.name.strip()
    if (await db.exec(select(VirtualProfile).where(VirtualProfile.name == name))).first():
        raise HTTPException(status_code=409, detail="Profile name already exists")
    profile = VirtualProfile(
        name=name, strategy=payload.strategy,
        entries_json=json.dumps([{"model": m} for m in payload.entries]),
    )
    db.add(profile)
    await db.commit()
    await db.refresh(profile)
    return _to_out(profile)


@router.get("/{profile_id}", response_model=VirtualProfileOut)
async def get_profile(
    profile_id: int,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> VirtualProfileOut:
    profile = await db.get(VirtualProfile, profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    return _to_out(profile)


@router.patch("/{profile_id}", response_model=VirtualProfileOut)
async def update_profile(
    profile_id: int,
    payload: VirtualProfileUpdate,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> VirtualProfileOut:
    profile = await db.get(VirtualProfile, profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    if payload.strategy is not None:
        profile.strategy = payload.strategy
    if payload.entries is not None:
        profile.entries_json = json.dumps([{"model": m} for m in payload.entries])
    db.add(profile)
    await db.commit()
    await db.refresh(profile)
    return _to_out(profile)


@router.delete("/{profile_id}", status_code=204)
async def delete_profile(
    profile_id: int,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    profile = await db.get(VirtualProfile, profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    await db.delete(profile)
    await db.commit()
    return Response(status_code=204)
