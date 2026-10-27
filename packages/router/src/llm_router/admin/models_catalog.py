"""Discovered-model catalog for the admin API (#62).

The concrete models a caller can route to, scoped exactly like the server CRUD surface:
an admin sees every server's models, a normal user sees only models on servers they own.
This is the data behind the MCP ``list_models`` tool and gives agents the exact
``<server>/<model_id>`` ids to send to ``/v1``.

Each row also carries a speed profile (#86) — prefill / decode / output tokens-per-second over a
recent window for that model on that server, plus the server's live EWMA — so an agent ranking
models by speed can do it from the same call it already uses to discover them. Rates are gated on a
minimum sample count; the sample counts and window ride along so the agent knows the confidence.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Query
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.deps import require_user
from ..capabilities import parse_flags, parse_overlay
from ..db import session_scope
from ..models import Server, ServerModel, User, utcnow
from ..monitor import analytics
from ..names import public_id
from ..proxy.eligibility import model_is_available
from ..routing.metrics import metrics_registry
from ..schemas.admin import ModelCatalogOut

router = APIRouter(prefix="/admin/api/v1/model-catalog", tags=["admin-models"])

_WINDOW_HOURS = {"1h": 1, "24h": 24, "7d": 168, "30d": 720}


def _since(window: str) -> datetime:
    hours = _WINDOW_HOURS.get(window)
    if hours is None:
        try:
            hours = int(window)
        except (TypeError, ValueError):
            hours = 24
    hours = max(1, min(hours, 720))
    return utcnow() - timedelta(hours=hours)


def _capabilities(sm: ServerModel) -> dict[str, bool]:
    """The engine-reported floor (#85). The overlay is reported separately, one field below, so a
    reader can tell what the engine said from what the operator declared (#64)."""
    return parse_flags(sm.capabilities_json)


@router.get("", response_model=list[ModelCatalogOut])
async def list_models(
    window: str = Query("24h", description="Speed look-back: 1h/24h/7d/30d or a number of hours."),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[ModelCatalogOut]:
    stmt = select(Server).where(Server.deleted_at.is_(None))
    if not user.is_admin:
        stmt = stmt.where(Server.owner_id == user.id)
    servers = (await db.exec(stmt)).all()
    names = {s.id: s.name for s in servers}
    engines = {s.id: s.engine_type for s in servers}
    server_by_id = {s.id: s for s in servers}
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

    # Speed per (server, model_resolved) over the window, scoped to the caller (#86). model_resolved
    # is the concrete engine id, which is exactly the catalog's model_id. limit=None: the catalog is
    # a full table — the top-N cut belongs on the speed board, not here.
    speed = await analytics.speed_report(
        db, since=_since(window), user_id=(None if user.is_admin else user.id), limit=None
    )
    speed_map = {(sm["server_id"], sm["model"]): sm for sm in speed["server_models"]}

    out = []
    for sm in rows:
        # #99: a model blocked by its server's availability mode is not routable — exclude
        # it from the catalog exactly as /v1/models and the resolver do.
        if not model_is_available(server_by_id[sm.server_id], sm.model_id):
            continue
        sp = speed_map.get((sm.server_id, sm.model_id))
        m = metrics_registry.peek(sm.server_id)
        out.append(
            ModelCatalogOut(
                public_id=public_id(names[sm.server_id], sm.model_id),
                server_id=sm.server_id,
                server=names[sm.server_id],
                model_id=sm.model_id,
                status=sm.status.value,
                context_length=sm.context_length,
                capabilities=_capabilities(sm),
                declared_capabilities=parse_overlay(sm.capability_overlay_json).declared,
                engine_type=engines.get(sm.server_id),
                prefill_tps=sp["prefill_tps"] if sp else None,
                decode_tps=sp["decode_tps"] if sp else None,
                output_tps=sp["output_tps"] if sp else None,
                ewma_tps=round(m.ewma_tps, 1) if m and m.ewma_tps is not None else None,
                samples=sp["samples"] if sp else 0,
                prefill_samples=sp["prefill_samples"] if sp else 0,
                decode_samples=sp["decode_samples"] if sp else 0,
                output_samples=sp["output_samples"] if sp else 0,
                window=window,
            )
        )
    out.sort(key=lambda c: c.public_id)
    return out
