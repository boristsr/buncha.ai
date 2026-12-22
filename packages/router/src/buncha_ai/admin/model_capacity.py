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

from ..auth.account_state import admin_authority_holds
from ..auth.deps import require_user
from ..db import session_scope
from ..models import Server, ServerModel, User
from ..proxy.eligibility import inactive_owner_ids, is_live, model_is_available, owner_is_active
from ..schemas.admin import ModelCapacityOut, ModelCapacityServer

router = APIRouter(prefix="/admin/api/v1/model-capacity", tags=["admin-model-capacity"])


async def _contributing_servers(user: User, db: AsyncSession) -> dict[int, Server]:
    """Live, enabled, non-deleted servers the caller may manage, keyed by id.

    A disabled server (manual off, #33) or an offline one (degraded direct, disconnected tunnel)
    cannot serve requests right now, so it contributes no concurrency. Neither does a server whose
    owner's account is deactivated (#292): the routing gate that excludes it from candidates applies
    here too, or the capacity page would count slots nobody can actually reach.
    """
    stmt = select(Server).where(Server.deleted_at.is_(None))
    if not admin_authority_holds(user):
        stmt = stmt.where(Server.owner_id == user.id)
    servers = (await db.exec(stmt)).all()
    inactive = await inactive_owner_ids(db)
    return {
        s.id: s
        for s in servers
        if s.enabled and is_live(s, owner_active=owner_is_active(s, inactive))
    }  # ty: ignore[invalid-explicit-return]  # SQLModel Model.id: int | None until flushed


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
    # #697: a contributor with no ceiling makes the sum meaningless as a number — "how many can
    # be admitted at once" has no answer while one machine answers any count. None is the honest
    # reply; the contributor list names the machine whose 0 caused it.
    caps = [s.max_concurrent for s in contributors]
    return ModelCapacityOut(
        model=model_id,
        capacity=None if 0 in caps else sum(caps),
        servers=servers_out,
    )


@router.get("", response_model=list[ModelCapacityOut])
async def list_capacity(
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[ModelCapacityOut]:
    """Capacity for every model offered by the servers the caller owns and can serve right now,
    sorted by model id. A server counts only if it is enabled and reachable (#33: manually off or
    offline contributes nothing), and a model its server's availability mode blocks contributes
    nothing and is not listed at all (#99). `capacity` is the sum of those servers' admission limits
    (`max_concurrent`), so it is how many requests they could admit at once in principle — free slots
    right now are lower, and this route does not read the queue. A server at `0` has no limit (#697),
    and any such contributor makes the sum `null` — see `ModelCapacityOut`. A server shared to the
    caller is not counted: capacity belongs to the owner, unlike the routing view, which admits
    shared servers.
    """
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
    """Capacity for one model, under the same rules as the listing: the caller's own enabled and
    reachable servers, blocked models excluded (#99). Address it by the **bare engine id** — the
    catalog's namespaced `public_id` (`server/model`) is not a key here and answers 404 even though
    the model exists. 404 also means no server you own offers it, rather than that the model is
    someone else's, and covers a model that is tombstoned (#88) or blocked by its server.
    """
    servers = await _contributing_servers(user, db)
    offerings = await _offerings(db, list(servers))
    contributors = _group_by_model(servers, offerings).get(model_id)
    if contributors is None:
        raise HTTPException(status_code=404, detail="No live server offers this model")
    return _to_out(model_id, contributors)
