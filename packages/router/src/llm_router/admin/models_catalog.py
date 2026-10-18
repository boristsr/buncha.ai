"""Discovered-model catalog for the admin API (#62).

The concrete models a caller can route to, scoped exactly like the server CRUD surface:
an admin sees every server's models, a normal user sees only models on servers they own.
This is the data behind the MCP ``list_models`` tool and gives agents the exact
``<server>/<model_id>`` ids to send to ``/v1``.
"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.deps import require_user
from ..db import session_scope
from ..models import Server, ServerModel, User
from ..names import public_id
from ..schemas.admin import ModelCatalogOut

router = APIRouter(prefix="/admin/api/v1/model-catalog", tags=["admin-models"])


def _capabilities(sm: ServerModel) -> dict[str, bool]:
    try:
        parsed = json.loads(sm.capabilities_json or "{}")
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


@router.get("", response_model=list[ModelCatalogOut])
async def list_models(
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[ModelCatalogOut]:
    stmt = select(Server).where(Server.deleted_at.is_(None))
    if not user.is_admin:
        stmt = stmt.where(Server.owner_id == user.id)
    servers = (await db.exec(stmt)).all()
    names = {s.id: s.name for s in servers}
    engines = {s.id: s.engine_type for s in servers}
    if not names:
        return []
    rows = (
        await db.exec(
            select(ServerModel).where(
                ServerModel.server_id.in_(list(names)),
                ServerModel.deleted_at.is_(None),  # tombstoned models are not routable (#88)
            )
        )
    ).all()
    out = [
        ModelCatalogOut(
            public_id=public_id(names[sm.server_id], sm.model_id),
            server_id=sm.server_id,
            server=names[sm.server_id],
            model_id=sm.model_id,
            status=sm.status.value,
            context_length=sm.context_length,
            capabilities=_capabilities(sm),
            engine_type=engines.get(sm.server_id),
        )
        for sm in rows
    ]
    out.sort(key=lambda c: c.public_id)
    return out
