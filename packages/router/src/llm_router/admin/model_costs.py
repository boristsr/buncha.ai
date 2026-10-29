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
    """Every discovered model row and the price on it, across all servers (admin only).

    A row is one (server, model) pair: the same engine-reported id on two machines is two rows and they
    may be priced differently, so `id` is what an edit addresses while `server_id` and `model` say which
    machine and which model it belongs to. Prices are per million tokens. Unpriced rows report nulls, and
    routing treats those as zero cost — cost then plays no part in the tie-break. Model discovery
    preserves these fields, so a price survives health checks and a forced re-probe (#81). Costs are
    consulted when a virtual strategy has several candidates to choose between; the cached-input price
    (#162) exists so the priced prompt can separate cached from uncached tokens rather than billing the
    whole prompt at one rate.
    """
    rows = (await db.exec(select(ServerModel).order_by(ServerModel.model_id))).all()
    return [_to_out(r) for r in rows]


@router.patch("/{row_id}", response_model=ModelCostOut)
async def set_cost(
    row_id: int,
    payload: ModelCostUpdate,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> ModelCostOut:
    """Price one (server, model) row in USD per million tokens (admin only).

    `row_id` is the discovered row's id from `GET /models`, not a model name — the same engine-reported
    id on two machines is two rows and they are priced separately, which is why a price set for a cheap
    quantisation does not follow the full weights next door. Partial like every other PATCH: only the
    fields you send change, and sending null for one leaves the stored value rather than clearing it —
    this route sets prices, it does not remove them. `cost_in_per_mtok` and `cost_out_per_mtok` are what
    the tie-breaker sums when a virtual strategy has several candidates to choose between (§6.5), so an
    unpriced row contributes zero and never loses on cost. `cost_cached_in_per_mtok` (#162) is the
    discounted price of cached prompt tokens: it feeds cost metadata on the served request, not the
    tie-breaker, because a discount is not a summand. Discovery preserves all three fields, so a price an
    admin sets survives health checks, a forced re-probe, and a model that disappears and comes back.
    Unknown row 404.
    """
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
