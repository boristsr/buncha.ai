"""Model-cost CRUD (§6.5 cost tie-breaker, §10.1 Model Cost page).

Costs live on each ``ServerModel`` row (per server + model) and act as a tie-breaker for
the ``any``/``fastest`` virtual strategies. Model discovery preserves these fields, so an
admin-set price survives health-check refreshes. ``cost_cached_in_per_mtok`` (#162) prices
the cached portion of the prompt: ``cost_in_per_mtok`` bills the whole prompt, cached tokens
bill at the cached price instead, so the uncached premium is ``in − cached``. Admin-only.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.deps import require_admin
from ..db import session_scope
from ..models import ServerModel, User
from ..schemas.admin import ModelCostOut, ModelCostUpdate

router = APIRouter(prefix="/admin/api/v1/models", tags=["admin-models"])


def _to_out(row: ServerModel) -> ModelCostOut:
    return ModelCostOut(
        id=row.id, server_id=row.server_id, model=row.model_id,
        cost_in_per_mtok=row.cost_in_per_mtok,
        cost_cached_in_per_mtok=row.cost_cached_in_per_mtok,
        cost_out_per_mtok=row.cost_out_per_mtok,
    )


@router.get("", response_model=list[ModelCostOut])
async def list_costs(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> list[ModelCostOut]:
    rows = (await db.exec(select(ServerModel).order_by(ServerModel.model_id))).all()
    return [_to_out(r) for r in rows]


@router.patch("/{row_id}", response_model=ModelCostOut)
async def set_cost(
    row_id: int,
    payload: ModelCostUpdate,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> ModelCostOut:
    row = await db.get(ServerModel, row_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Model row not found")
    if payload.cost_in_per_mtok is not None:
        row.cost_in_per_mtok = payload.cost_in_per_mtok
    if payload.cost_cached_in_per_mtok is not None:
        row.cost_cached_in_per_mtok = payload.cost_cached_in_per_mtok
    if payload.cost_out_per_mtok is not None:
        row.cost_out_per_mtok = payload.cost_out_per_mtok
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return _to_out(row)
