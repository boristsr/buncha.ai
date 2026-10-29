"""Model-cost CRUD (§6.5 cost tie-breaker, §10.1 Model Cost page).

Costs live on each ``ServerModel`` row (per server + model) and act as a tie-breaker for the
``any``/``fastest`` virtual strategies. Model discovery preserves these fields, so an admin-set price
survives health-check refreshes. ``cost_cached_in_per_mtok`` (#162) prices the cached portion of the
prompt: ``cost_in_per_mtok`` bills the whole prompt, cached tokens bill at the cached price instead,
so the uncached premium is ``in − cached``. Admin-only.

A price is only meaningful on a row that can still route, so this surface treats a dead row the way
#168 treats a deleted virtual profile (#229): the list hides it and every write refuses it with
``410``. "Dead" is either half of the pair — the model row tombstoned because its engine stopped
advertising it (#88), or the server that hosts it deleted — which is the same rule the Costs page has
used since #217, so the page and the API list the same rows for the first time. Nothing is deleted
here: a price on a dead row stays in the database and is visible through
``GET /models?include_tombstoned=true`` for auditing.
"""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.deps import require_admin
from ..db import session_scope
from ..models import Server, ServerModel, User
from ..schemas.admin import ModelCostOut, ModelCostUpdate

router = APIRouter(prefix="/admin/api/v1/models", tags=["admin-models"])


def _to_out(row: ServerModel, server_deleted_at: datetime | None) -> ModelCostOut:
    return ModelCostOut(
        id=row.id, server_id=row.server_id, model=row.model_id,
        cost_in_per_mtok=row.cost_in_per_mtok,
        cost_cached_in_per_mtok=row.cost_cached_in_per_mtok,
        cost_out_per_mtok=row.cost_out_per_mtok,
        deleted_at=row.deleted_at, server_deleted_at=server_deleted_at,
    )


async def _priceable_row(db: AsyncSession, row_id: int) -> ServerModel:
    """Load a row that may still carry a price, or refuse it with the code that says why (#229).

    404 for an id that never existed and 410 for one that exists but is dead — #168's split for
    tombstoned virtual profiles, kept identical here so a client sees one vocabulary across the admin
    API. Both halves of the pair are checked: a tombstoned model row is a model no engine advertises
    any more (#88), and a live row whose server is gone belongs to a machine that no longer exists, so
    either way a price written to it would route to nothing and appear on no page.
    """
    row = await db.get(ServerModel, row_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Model row not found")
    if row.deleted_at is not None:
        raise HTTPException(
            status_code=410, detail="Model row is no longer advertised by its engine"
        )
    server = await db.get(Server, row.server_id)
    if server is None or server.deleted_at is not None:
        raise HTTPException(status_code=410, detail="Model row belongs to a deleted server")
    return row


@router.get("", response_model=list[ModelCostOut])
async def list_costs(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
    include_tombstoned: bool = Query(False),
) -> list[ModelCostOut]:
    """Every priceable model row and the price on it, across all servers (admin only).

    A row is one (server, model) pair: the same engine-reported id on two machines is two rows and they
    may be priced differently, so `id` is what an edit addresses while `server_id` and `model` say which
    machine and which model it belongs to. Prices are per million tokens. Unpriced rows report nulls, and
    routing treats those as zero cost — cost then plays no part in the tie-break. Model discovery
    preserves these fields, so a price survives health checks and a forced re-probe (#81). Costs are
    consulted when a virtual strategy has several candidates to choose between; the cached-input price
    (#162) exists so the priced prompt can separate cached from uncached tokens rather than billing the
    whole prompt at one rate.

    Live rows only by default: a row whose model is tombstoned (#88) or whose server has been deleted
    routes to nothing and cannot be priced, so it is hidden here as it is hidden on the Costs page
    (#217), and `PATCH` refuses it (#229). `?include_tombstoned=true` is the audit query — it adds the
    dead rows back so a price that outlived a model can be found, and never drops the live ones. Those
    extra rows carry which half is gone in `deleted_at` (the model) or `server_deleted_at` (its
    server); both are null on every row the default listing returns.
    """
    stmt = (
        select(ServerModel, Server.deleted_at)
        .join(Server, Server.id == ServerModel.server_id)
        .order_by(ServerModel.model_id)
    )
    if not include_tombstoned:
        stmt = stmt.where(ServerModel.deleted_at.is_(None), Server.deleted_at.is_(None))
    return [_to_out(row, server_deleted_at) for row, server_deleted_at in (await db.exec(stmt)).all()]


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
    this route sets prices, it does not remove them; `DELETE /models/{row_id}/cost` does.
    `cost_in_per_mtok` and `cost_out_per_mtok` are what the tie-breaker sums when a virtual strategy has
    several candidates to choose between (§6.5), so an unpriced row contributes zero and never loses on
    cost. `cost_cached_in_per_mtok` (#162) is the discounted price of cached prompt tokens: it feeds cost
    metadata on the served request, not the tie-breaker, because a discount is not a summand. Discovery
    preserves all three fields, so a price an admin sets survives health checks, a forced re-probe, and a
    model that disappears and comes back.

    Refusals (#229): `404` for a row id that never existed, `410 Gone` for one that exists but cannot
    route — the model row tombstoned because its engine stopped advertising it (#88), or its server
    deleted. Both used to answer 200 and write the price, leaving money attached to a model no page
    lists and no request can reach; a client that priced dead rows today starts failing, which is the
    bug being removed rather than a feature lost.
    """
    row = await _priceable_row(db, row_id)
    if payload.cost_in_per_mtok is not None:
        row.cost_in_per_mtok = payload.cost_in_per_mtok
    if payload.cost_cached_in_per_mtok is not None:
        row.cost_cached_in_per_mtok = payload.cost_cached_in_per_mtok
    if payload.cost_out_per_mtok is not None:
        row.cost_out_per_mtok = payload.cost_out_per_mtok
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return _to_out(row, None)


@router.delete("/{row_id}/cost", response_model=ModelCostOut)
async def clear_cost(
    row_id: int,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> ModelCostOut:
    """Remove every price from one (server, model) row, answering the unpriced row back (admin only).

    This is the API's only way to unprice anything (#229). `PATCH` deliberately cannot: a null on that
    route means "leave this field alone", which is what makes it partial, so clearing had to be its own
    call rather than a special value inside a partial update. The Costs page's *Clear* button is the
    other way, and the two now do the same thing to the same three columns — in, cached in, out.

    Clearing is idempotent: an already unpriced row answers 200 with three nulls. The same refusals as
    `PATCH` apply (#229) — `404` for an unknown id, `410 Gone` for a tombstoned model row or a deleted
    server — because a dead row is not a row an operator is pricing, and leaving its stale price behind
    while pretending to clear it would be worse than refusing.
    """
    row = await _priceable_row(db, row_id)
    row.cost_in_per_mtok = None
    row.cost_cached_in_per_mtok = None
    row.cost_out_per_mtok = None
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return _to_out(row, None)
