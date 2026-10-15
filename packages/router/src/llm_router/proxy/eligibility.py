"""Authorization + candidate selection for /v1 (§6.5 filter, §6.9 warm preference).

Phase 4 selects a live, authorized server that hosts the model (preferring `ready`
models). Priority queue, scoring, and pinning arrive in Phase 6.
"""
from __future__ import annotations

import json

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..auth.keys import KeyPrincipal
from ..models import ConnectMode, ModelStatus, Server, ServerModel, ServerStatus, ServerUser, ShareScope, VirtualProfile
from ..tunnel.registry import registry
from .errors import OpenAIAPIError


def _is_live(server: Server) -> bool:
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


async def resolve_candidates_full(
    db: AsyncSession, principal: KeyPrincipal, requested: str
) -> tuple[list[tuple[Server, ServerModel]], VirtualProfile | None]:
    """Concrete candidates (with their `ServerModel`) + the virtual profile, if any.

    The returned order is the eligibility/warm baseline; the routing engine layers
    scoring (§6.3) or the profile strategy (§6.5) on top. Raises 404 when nothing is
    available to this key.
    """
    servers = await authorized_servers(db, principal)

    profile = (
        await db.exec(select(VirtualProfile).where(VirtualProfile.name == requested))
    ).first()

    if profile is None:
        cands = await candidates_for_model(db, servers, requested)
        if not cands:
            raise OpenAIAPIError(
                404, f"The model '{requested}' is not available to this key",
                "invalid_request_error", code="model_not_found", param="model",
            )
        return cands, None

    # Virtual profile: gather candidates across the pool, de-duplicating servers.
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
        for s, sm in await candidates_for_model(db, servers, str(model)):
            if s.id not in seen:
                seen.add(s.id)
                out.append((s, sm))
    if not out:
        raise OpenAIAPIError(
            404, f"No available model in profile '{requested}'",
            "invalid_request_error", code="model_not_found", param="model",
        )
    return out, profile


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
