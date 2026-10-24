"""Per-model concurrency capacity for the admin API (#83).

How much concurrency the router can actually back for a model: the live, enabled servers that
currently offer it, each contributing its own ``max_concurrent`` admission cap. This is the sibling
of the model catalog (#62) on the agent-facing side — where the catalog says *which* servers offer
a model, capacity says *how many requests at once* that model can take across them, so a client or
agent can self-throttle instead of guessing.

Only servers that really back concurrency are counted: not deleted, enabled, and live (a direct
server that is not degraded, a tunnel server whose agent is connected). Tombstoned models (#88) are
excluded. Scoping matches the catalog: an admin sees every server, a normal user only their own.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.deps import require_user
from ..db import session_scope
from ..models import Server, ServerModel, User
from ..proxy.eligibility import is_live, model_is_available
from ..schemas.admin import ModelCapacityOut, ModelCapacityServer

router = APIRouter(prefix="/admin/api/v1/model-capacity", tags=["admin-model-capacity"])


async def _contributing_servers(user: User, db: AsyncSession) -> dict[int, Server]:
    """Live, enabled, non-deleted servers the caller may manage, keyed by id.

    A disabled server (manual off, #33) or an offline one (degraded direct, disconnected tunnel)
    cannot serve requests right now, so it contributes no concurrency.
    """
    stmt = select(Server).where(Server.deleted_at.is_(None))
    if not user.is_admin:
        stmt = stmt.where(Server.owner_id == user.id)
    servers = (await db.exec(stmt)).all()
    return {s.id: s for s in servers if s.enabled and is_live(s)}  # ty: ignore[invalid-return-type]  # SQLModel Model.id: int | None until flushed


async def _offerings(db: AsyncSession, server_ids: list[int]) -> list[tuple[int, str]]:
    """(server_id, model_id) pairs for live servers, tombstoned models excluded (#88)."""
    if not server_ids:
        return []
    rows = (
        await db.exec(
            select(ServerModel.server_id, ServerModel.model_id).where(
                ServerModel.server_id.in_(server_ids),
                ServerModel.deleted_at.is_(None),
            )
        )
    ).all()
    return [(sid, mid) for sid, mid in rows]


def _group_by_model(servers: dict[int, Server], offerings: list[tuple[int, str]]) -> dict[str, list[Server]]:
    by_model: dict[str, list[Server]] = {}
    for sid, mid in offerings:
        server = servers.get(sid)
        # A model on a server that is no longer live is not counted; #99: neither is a model
        # blocked by its server's availability mode — a blocked model contributes zero capacity.
        if server is not None and model_is_available(server, mid):
            by_model.setdefault(mid, []).append(server)
    return by_model


def _to_out(model_id: str, contributors: list[Server]) -> ModelCapacityOut:
    servers_out = sorted(
        (
            ModelCapacityServer(server_id=s.id, server=s.name, max_concurrent=s.max_concurrent)
            for s in contributors
        ),
        key=lambda s: s.server,
    )
    return ModelCapacityOut(
        model=model_id,
        capacity=sum(s.max_concurrent for s in contributors),
        servers=servers_out,
    )


@router.get("", response_model=list[ModelCapacityOut])
async def list_capacity(
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[ModelCapacityOut]:
    """Capacity for every model offered by the caller's live servers, sorted by model id."""
    servers = await _contributing_servers(user, db)
    offerings = await _offerings(db, list(servers))
    out = [_to_out(mid, contrib) for mid, contrib in _group_by_model(servers, offerings).items()]
    out.sort(key=lambda o: o.model)
    return out


@router.get("/{model_id:path}", response_model=ModelCapacityOut)
async def get_capacity(
    model_id: str,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> ModelCapacityOut:
    """Capacity for one model. 404 when no live server currently offers it."""
    servers = await _contributing_servers(user, db)
    offerings = await _offerings(db, list(servers))
    contributors = _group_by_model(servers, offerings).get(model_id)
    if contributors is None:
        raise HTTPException(status_code=404, detail="No live server offers this model")
    return _to_out(model_id, contributors)
