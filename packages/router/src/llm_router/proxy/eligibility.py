"""Authorization + candidate selection for /v1 (§6.5 filter, §6.9 warm preference).

Phase 4 selects a live, authorized server that hosts the model (preferring `ready`
models). Priority queue, scoring, and pinning arrive in Phase 6.
"""
from __future__ import annotations

import json

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..auth.keys import KeyPrincipal
from ..models import ConnectMode, ModelStatus, ProfileUser, Server, ServerModel, ServerStatus, ServerUser, ShareScope, User, VirtualProfile
from ..names import split_prefixed
from ..tunnel.registry import registry
from .errors import OpenAIAPIError


def _is_live(server: Server) -> bool:
    # Manual disable (#33) overrides health: a disabled server is never eligible, whatever its
    # tunnel connection or probe status says.
    if not server.enabled:
        return False
    if server.connect_mode == ConnectMode.tunnel:
        return registry.is_online(server.id)
    # Direct mode has no persistent connection; eligible unless a health check
    # marked it degraded (Phase 7). Offline direct servers are usable once created.
    return server.status != ServerStatus.degraded


def is_live(server: Server) -> bool:
    """Public liveness check (used by sticky routing)."""
    return _is_live(server)


async def authorized_servers(db: AsyncSession, principal: KeyPrincipal) -> list[Server]:
    """Servers a key may use: share scope × privacy mode (§6.5)."""
    servers = (await db.exec(select(Server).where(Server.deleted_at.is_(None)))).all()
    out: list[Server] = []
    for server in servers:
        if not _is_live(server):
            continue
        # A privacy-mode key never leaves its owner's servers.
        if principal.privacy_mode and server.owner_id != principal.user_id:
            continue
        if server.share_scope == ShareScope.owner:
            if server.owner_id != principal.user_id:
                continue
        elif server.share_scope == ShareScope.specific:
            if server.owner_id != principal.user_id:
                link = (
                    await db.exec(
                        select(ServerUser).where(
                            ServerUser.server_id == server.id,
                            ServerUser.user_id == principal.user_id,
                        )
                    )
                ).first()
                if link is None:
                    continue
        # share_scope == all → any active user's key qualifies.
        out.append(server)
    return out


async def candidates_for_model(
    db: AsyncSession, servers: list[Server], model: str
) -> list[tuple[Server, ServerModel]]:
    if not servers:
        return []
    server_ids = [s.id for s in servers]
    rows = (
        await db.exec(
            select(ServerModel).where(
                ServerModel.server_id.in_(server_ids), ServerModel.model_id == model
            )
        )
    ).all()
    by_server = {sm.server_id: sm for sm in rows}
    cands = [(s, by_server[s.id]) for s in servers if s.id in by_server]
    # Prefer warm (`ready`) models over cold/loading ones (§6.9), then by server id.
    cands.sort(key=lambda t: (0 if t[1].status == ModelStatus.ready else 1, t[0].id))
    return cands


async def profile_is_accessible(db: AsyncSession, user_id: int, profile: VirtualProfile) -> bool:
    """A profile is usable by its owner, by everyone when share_scope==all, or by specific grantees."""
    if profile.owner_id == user_id:
        return True
    if profile.share_scope == ShareScope.all:
        return True
    if profile.share_scope == ShareScope.specific:
        link = (
            await db.exec(
                select(ProfileUser).where(
                    ProfileUser.profile_id == profile.id,
                    ProfileUser.user_id == user_id,
                )
            )
        ).first()
        return link is not None
    return False


async def accessible_profiles(db: AsyncSession, user_id: int) -> list[VirtualProfile]:
    """Virtual profiles this user may request: own + share_scope==all + specific grants."""
    out: list[VirtualProfile] = []
    for profile in (await db.exec(select(VirtualProfile))).all():
        if await profile_is_accessible(db, user_id, profile):
            out.append(profile)
    return out


async def _match_model(
    db: AsyncSession, servers: list[Server], requested: str
) -> list[tuple[Server, ServerModel]]:
    """Resolve a possibly-prefixed concrete model id to candidates among ``servers``.

    A ``<server-name>/`` prefix pins to servers with that name; otherwise the whole string is
    matched as a bare engine id (which may itself contain slashes, e.g. ``org/model``).
    """
    if not servers:
        return []
    parts = split_prefixed(requested)
    if parts:
        prefix, rest = parts
        named = [s for s in servers if s.name == prefix]
        if named:
            return await candidates_for_model(db, named, rest)
    return await candidates_for_model(db, servers, requested)


async def _profile_candidates(
    db: AsyncSession, servers: list[Server], profile: VirtualProfile
) -> list[tuple[Server, ServerModel]]:
    """Gather candidates across a profile's pool, de-duplicating servers."""
    try:
        entries = json.loads(profile.entries_json)
    except json.JSONDecodeError:
        entries = []
    out: list[tuple[Server, ServerModel]] = []
    seen: set[int] = set()
    for entry in entries:
        model = entry.get("model") if isinstance(entry, dict) else entry
        if not model:
            continue
        for s, sm in await _match_model(db, servers, str(model)):
            if s.id not in seen:
                seen.add(s.id)
                out.append((s, sm))
    return out


def _not_found(requested: str) -> OpenAIAPIError:
    return OpenAIAPIError(
        404, f"The model '{requested}' is not available to this key",
        "invalid_request_error", code="model_not_found", param="model",
    )


async def resolve_candidates_full(
    db: AsyncSession, principal: KeyPrincipal, requested: str
) -> tuple[list[tuple[Server, ServerModel]], VirtualProfile | None]:
    """Concrete candidates (with their `ServerModel`) + the virtual profile, if any.

    Accepts both the namespaced form (``server/model`` or ``username/profile``) and the bare
    form. A ``server/`` prefix pins to that server; a ``username/`` prefix resolves that user's
    shared profile; a bare id matches concrete models first, then a uniquely-named profile.
    The returned order is the eligibility/warm baseline; the routing engine layers scoring
    (§6.3) or the profile strategy (§6.5) on top. Raises 404 when nothing is available.
    """
    servers = await authorized_servers(db, principal)

    parts = split_prefixed(requested)
    if parts:
        prefix, rest = parts
        # 1) A prefix naming an authorized server pins to that server's copy of the model.
        named = [s for s in servers if s.name == prefix]
        if named:
            cands = await candidates_for_model(db, named, rest)
            if cands:
                return cands, None
            raise _not_found(requested)
        # 2) A prefix naming a user resolves their shared virtual profile `<username>/<name>`.
        owner_profile = None
        for p in (await db.exec(select(VirtualProfile).where(VirtualProfile.name == rest))).all():
            owner = await db.get(User, p.owner_id)
            if owner and owner.username == prefix and await profile_is_accessible(db, principal.user_id, p):
                owner_profile = p
                break
        if owner_profile is not None:
            out = await _profile_candidates(db, servers, owner_profile)
            if not out:
                raise OpenAIAPIError(
                    404, f"No available model in profile '{requested}'",
                    "invalid_request_error", code="model_not_found", param="model",
                )
            return out, owner_profile
        # 3) Prefix is neither a server name nor a profile owner: the whole string is a bare
        #    engine id that legitimately contains a slash (e.g. an HF-style `org/model`).
        cands = await candidates_for_model(db, servers, requested)
        if cands:
            return cands, None
        raise _not_found(requested)

    # Bare id: concrete models first, then a virtual profile requested by its bare name.
    cands = await candidates_for_model(db, servers, requested)
    if cands:
        return cands, None

    matches = [
        p for p in (await db.exec(select(VirtualProfile).where(VirtualProfile.name == requested))).all()
        if await profile_is_accessible(db, principal.user_id, p)
    ]
    # Prefer the caller's own profile; otherwise require an unambiguous match across owners.
    own = [p for p in matches if p.owner_id == principal.user_id]
    chosen = own[0] if own else (matches[0] if len(matches) == 1 else None)
    if chosen is None:
        raise _not_found(requested)
    out = await _profile_candidates(db, servers, chosen)
    if not out:
        raise OpenAIAPIError(
            404, f"No available model in profile '{requested}'",
            "invalid_request_error", code="model_not_found", param="model",
        )
    return out, chosen


async def resolve_candidates(
    db: AsyncSession, principal: KeyPrincipal, requested: str
) -> list[tuple[Server, str]]:
    """Ordered concrete (server, model-id) candidates. Kept for non-routing callers."""
    cands, _ = await resolve_candidates_full(db, principal, requested)
    return [(s, sm.model_id) for (s, sm) in cands]


async def resolve_model(
    db: AsyncSession, principal: KeyPrincipal, requested: str
) -> tuple[Server, str]:
    """Resolve to the single best concrete (server, model). Kept for non-failover callers."""
    cands, _ = await resolve_candidates_full(db, principal, requested)
    s, sm = cands[0]
    return (s, sm.model_id)
