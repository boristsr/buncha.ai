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

from ..auth.account_state import admin_authority_holds
from ..auth.deps import require_active_account, require_user
from ..db import session_scope
from ..genparams import ParamsError, parse_params_json, stored_params
from ..models import ProfileUser, ShareScope, User, VirtualProfile
from ..names import public_id
from ..proxy.eligibility import accessible_profiles, profile_is_accessible
from ..schemas.admin import VirtualProfileCreate, VirtualProfileOut, VirtualProfileUpdate
from .cascade import tombstone_profile
from .name_checks import profile_name_taken
from .row_id import RowId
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
        params=stored_params(profile),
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
    user: User = Depends(require_active_account),
    db: AsyncSession = Depends(session_scope),
) -> VirtualProfileOut:
    """Create a virtual-model pool owned by the calling account (§6.5, 201).

    403 while the calling account is deactivated (#292): a pool is a thing routing reads on every
    request, so a suspended account cannot add one — the same gate as creating a server or minting a
    key. Editing, sharing and deleting a pool it already has stay open.

    A profile is an ordered pool of concrete model ids — bare engine ids or `<server>/<model>` — plus a
    strategy, and routing reads these rows on every request, so an edit is live on the next call rather
    than after a restart. Clients address it as `<your-username>/<name>`: the name is unique only inside
    your own active profiles, never across accounts, and it is one name whatever the case you typed it
    in (#677), so tombstoning frees the slot and a deleted pool's name can be used again (#168). `entries` is not checked against the catalogue — an id nothing hosts
    simply never wins a request instead of failing the create. `share_scope` mirrors servers (`owner`,
    `all`, or `specific` with `share_user_ids`), and a grant list naming an unknown, deactivated or
    tombstoned account is 422 before the row is written, so a rejected create leaves nothing behind and no
    grant that resolves to nobody (#168 gap 3).
    """
    name = payload.name.strip()
    # #168 gap 2: the name slot is active-scoped — a tombstoned profile releases it, so the
    # same name is reusable after deletion (DB backstop: ix_virtual_profile_owner_name_active).
    # #677: the match folds case, so `Fast` cannot sit beside `fast` as a second pool the
    # operator reads as one.
    if await profile_name_taken(db, user.id, name):
        raise HTTPException(status_code=409, detail="You already have a profile with that name")
    # #168 gap 3: grant lists must name existing, active accounts on every REST surface;
    # validation runs before any write so a rejected create leaves nothing behind.
    if payload.share_user_ids is not None:
        target_error = await validate_share_targets(db, payload.share_user_ids)
        if target_error is not None:
            raise HTTPException(status_code=422, detail=target_error)
    try:
        params_json = parse_params_json(
            "" if payload.params is None else json.dumps(payload.params)
        )
    except ParamsError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    profile = VirtualProfile(
        owner_id=user.id, name=name, strategy=payload.strategy,
        entries_json=json.dumps([{"model": m} for m in payload.entries]),
        params_json=params_json,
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
    profile_id: RowId,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> VirtualProfileOut:
    """One profile by id, for a caller who is allowed to use it: owner, grantee, or anyone when shared.

    The check is the same accessibility test routing applies, so this read answers for exactly the
    accounts that could send `<owner>/<name>` to `/v1`: `share_scope: all` makes a pool visible to every
    account, `specific` only to its grantees, `owner` to its owner. A pool you have no claim on and an id
    with no row both answer 404, and a tombstoned profile answers 404 to everyone — one guard keeps
    deleted pools out of this read, the lists, and candidate resolution alike (#168). An admin gets no
    special view here; `PATCH` and `DELETE` are where an admin may reach somebody else's pool, and those
    refuse a stranger with 403 rather than 404.
    """
    profile = await db.get(VirtualProfile, profile_id)
    if profile is None or not await profile_is_accessible(db, user.id, profile):
        raise HTTPException(status_code=404, detail="Profile not found")
    return _to_out(profile, await _owner_username(db, profile))


@router.patch("/{profile_id}", response_model=VirtualProfileOut)
async def update_profile(
    profile_id: RowId,
    payload: VirtualProfileUpdate,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> VirtualProfileOut:
    """Edit a profile — its strategy, its pool, or who may use it (owner or admin).

    404 for an unknown id, 403 for a stranger who is not an admin, 410 for a tombstoned pool: a deleted
    profile is immutable, mirroring a deleted server (#168 gap 2). Partial, like a server PATCH: omitted
    fields stay as they are. `entries` **replaces** the whole pool and the order is kept, since the pool
    is the candidate list a strategy resolves; send the full list you want, not an addition.
    `share_user_ids` replaces the grant set and is validated against live accounts *before* anything is
    written, so a rejected edit leaves both the profile's fields and its previous grants untouched
    (#168 gap 3). Unlike a foreign **server**, a profile carries no reduce-only rule for an admin (#141,
    #243 govern servers): whoever may edit may set any scope. Routing reads these rows per request, so the
    new pool is in effect on the next call.
    """
    profile = await db.get(VirtualProfile, profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    if profile.owner_id != user.id and not admin_authority_holds(user):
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
    params_json: str | None = None
    if "params" in payload.model_fields_set:
        try:
            params_json = parse_params_json(
                "" if payload.params is None else json.dumps(payload.params)
            )
        except ParamsError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if payload.strategy is not None:
        profile.strategy = payload.strategy
    if payload.entries is not None:
        profile.entries_json = json.dumps([{"model": m} for m in payload.entries])
    if params_json is not None:
        profile.params_json = params_json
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
    profile_id: RowId,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    """Tombstone a profile: it stops routing, the row and the name survive (owner or admin, 204).

    Mirrors a server tombstone rather than deleting (#168 gap 2): `deleted_at` is stamped, the grant rows
    are wiped, and one accessibility check then excludes the pool from candidate resolution, the public-id
    lookup and every list, so `<owner>/<name>` stops resolving on the next request while the row stays for
    history. The entries are kept so the tombstone reads recognisably in the UI — a pool holds no secret to
    wipe — and the `(owner, name)` slot is released, so the name can be created again. Idempotent: deleting
    twice answers 204 again, whereas `PATCH` answers 410. Deleting the owning account tombstones its
    profiles through the same helper, along with any grants it held on other people's pools.
    """
    profile = await db.get(VirtualProfile, profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    if profile.owner_id != user.id and not admin_authority_holds(user):
        raise HTTPException(status_code=403, detail="Not your profile")
    # #168 gap 2: tombstone instead of hard-deleting (the row and name survive for analytics)
    # and wipe the ProfileUser grant rows. tombstone_profile no-ops on an already-deleted
    # profile, so re-deleting stays idempotent (204), same as a server.
    await tombstone_profile(db, profile.id)
    await db.commit()
    return Response(status_code=204)
