"""Model-cost CRUD (§6.5 cost tie-breaker, §10.1 Model Cost page).

Costs live on each ``ServerModel`` row (per server + model) and act as a tie-breaker for the
``any``/``fastest`` virtual strategies. Model discovery preserves these fields, so a price survives
health-check refreshes. ``cost_cached_in_per_mtok`` (#162) prices the cached portion of the prompt:
``cost_in_per_mtok`` bills the whole prompt, cached tokens bill at the cached price instead, so the
uncached premium is ``in − cached``.

**Who may price what (#243, the maintainer's "A, strict" answer).** Writing a price belongs to the
server's owner alone — an administrator gets no pricing rights on someone else's machine, exactly as
#194 made enabling one owner-only. A price is not a label: it decides what a routed request is charged
and how the cost tie-breaker ranks that row, so somebody else setting it spends the owner's money.
Reading is deliberately wider: an administrator lists every row in the fleet, because knowing which
models are unpriced is part of fleet cost reporting, while a normal user lists only rows on servers
they own. A grantee (#206) sees nothing about a server they do not own.

A price is only meaningful on a row that can still route, so this surface treats a dead row the way
#168 treats a deleted virtual profile (#229): the list hides it and every write refuses it with
``410``. "Dead" is either half of the pair — the model row tombstoned because its engine stopped
advertising it (#88), or the server that hosts it deleted — which is the same rule the Costs page has
used since #217, so the page and the API list the same rows for the first time. Nothing is deleted
here: a price on a dead row stays in the database and is visible through
``GET /models?include_tombstoned=true`` for auditing.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.account_state import admin_authority_holds
from ..auth.deps import require_user
from ..db import session_scope
from ..models import Server, ServerModel, User
from ..schemas.admin import ModelCostOut, ModelCostUpdate
from .row_id import RowId
from .server_authority import PRICE_RULE

router = APIRouter(prefix="/admin/api/v1/models", tags=["admin-models"])


def _to_out(row: ServerModel, server: Server, *, user: User) -> ModelCostOut:
    """The REST shape of one price row, including whose row it is for this caller (#435).

    The hosting server travels with the row because two of the five fields come from it — the server's
    tombstone (`server_deleted_at`, #229) and the ownership this caller needs to know before it writes.
    Both are computed from what was loaded rather than assumed: a row whose server was never looked at
    must not be reported as the caller's own.
    """
    return ModelCostOut(
        id=row.id, server_id=row.server_id, model=row.model_id,
        cost_in_per_mtok=row.cost_in_per_mtok,
        cost_cached_in_per_mtok=row.cost_cached_in_per_mtok,
        cost_out_per_mtok=row.cost_out_per_mtok,
        deleted_at=row.deleted_at, server_deleted_at=server.deleted_at,
        owned_by_caller=server.owner_id == user.id,
    )


async def _priceable_row(db: AsyncSession, row_id: int, user: User) -> tuple[ServerModel, Server]:
    """Load a row this caller may price, or refuse it with the code that says why (#229, #243).

    404 for an id that never existed and 410 for one that exists but is dead — #168's split for
    tombstoned virtual profiles, kept identical here so a client sees one vocabulary across the admin
    API. Both halves of the pair are checked: a tombstoned model row is a model no engine advertises
    any more (#88), and a live row whose server is gone belongs to a machine that no longer exists, so
    either way a price written to it would route to nothing and appear on no page.

    Ownership is checked last, and answers differently per actor (#243's strict rule). The server's
    owner writes. An administrator — who *can* read this row, which is why 404 would be a lie — gets
    403 carrying the rule, so a scripted caller learns its change did not land and asks the owner.
    Anyone else gets the same 404 the servers surface uses for an object that is not theirs: a normal
    user cannot list another account's rows, so confirming the row exists would be the leak.
    """
    row = await db.get(ServerModel, row_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Model row not found")
    server = await db.get(Server, row.server_id)
    if server is not None and server.owner_id != user.id and not admin_authority_holds(user):
        raise HTTPException(status_code=404, detail="Model row not found")
    if row.deleted_at is not None:
        raise HTTPException(
            status_code=410, detail="Model row is no longer advertised by its engine"
        )
    if server is None or server.deleted_at is not None:
        raise HTTPException(status_code=410, detail="Model row belongs to a deleted server")
    if server.owner_id != user.id:
        raise HTTPException(status_code=403, detail=PRICE_RULE)
    return row, server


@router.get("", response_model=list[ModelCostOut])
async def list_costs(
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
    include_tombstoned: bool = Query(False),
) -> list[ModelCostOut]:
    """Every priceable model row and the price on it, at the caller's read scope.

    A row is one (server, model) pair: the same engine-reported id on two machines is two rows and they
    may be priced differently, so `id` is what an edit addresses while `server_id` and `model` say which
    machine and which model it belongs to. Prices are per million tokens. Unpriced rows report nulls, and
    routing treats those as zero cost — cost then plays no part in the tie-break. Model discovery
    preserves these fields, so a price survives health checks and a forced re-probe (#81). Costs are
    consulted when a virtual strategy has several candidates to choose between; the cached-input price
    (#162) exists so the priced prompt can separate cached from uncached tokens rather than billing the
    whole prompt at one rate.

    Read scope (#243): a normal user sees the rows on servers they own; an administrator sees the whole
    fleet, because knowing which rows are unpriced is what fleet cost reporting needs — the right to
    *write* them is still the owner's alone. A server shared with you contributes nothing (#206): a
    grantee may route to a model but does not get to read its costs as an editing surface.

    Live rows only by default: a row whose model is tombstoned (#88) or whose server has been deleted
    routes to nothing and cannot be priced, so it is hidden here as it is hidden on the Costs page
    (#217), and `PATCH` refuses it (#229). `?include_tombstoned=true` is the audit query — it adds the
    dead rows back so a price that outlived a model can be found, and never drops the live ones. Those
    extra rows carry which half is gone in `deleted_at` (the model) or `server_deleted_at` (its
    server); both are null on every row the default listing returns.
    """
    stmt = (
        select(ServerModel, Server)
        .join(Server, Server.id == ServerModel.server_id)
        .order_by(ServerModel.model_id)
    )
    if not admin_authority_holds(user):
        stmt = stmt.where(Server.owner_id == user.id)
    if not include_tombstoned:
        stmt = stmt.where(ServerModel.deleted_at.is_(None), Server.deleted_at.is_(None))
    return [_to_out(row, server, user=user) for row, server in (await db.exec(stmt)).all()]


@router.patch("/{row_id}", response_model=ModelCostOut)
async def set_cost(
    row_id: RowId,
    payload: ModelCostUpdate,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> ModelCostOut:
    """Price one (server, model) row in USD per million tokens — the server's owner only (#243).

    `row_id` is the discovered row's id from `GET /models`, not a model name — the same engine-reported
    id on two machines is two rows and they are priced separately, which is why a price set for a cheap
    quantisation does not follow the full weights next door. Partial like every other PATCH: only the
    fields you send change, and sending null for one leaves the stored value rather than clearing it —
    this route sets prices, it does not remove them; `DELETE /models/{row_id}/cost` does.
    `cost_in_per_mtok` and `cost_out_per_mtok` are what the tie-breaker sums when a virtual strategy has
    several candidates to choose between (§6.5), so an unpriced row contributes zero and never loses on
    cost. `cost_cached_in_per_mtok` (#162) is the discounted price of cached prompt tokens: it feeds cost
    metadata on the served request, not the tie-breaker, because a discount is not a summand. Discovery
    preserves all three fields, so a price an owner sets survives health checks, a forced re-probe, and
    a model that disappears and comes back.

    Refusals (#229): `404` for a row id that never existed, `410 Gone` for one that exists but cannot
    route — the model row tombstoned because its engine stopped advertising it (#88), or its server
    deleted. Both used to answer 200 and write the price, leaving money attached to a model no page
    lists and no request can reach; a client that priced dead rows today starts failing, which is the
    bug being removed rather than a feature lost. `403` for an administrator pricing a row on somebody
    else's server (#243) — they can read that row, so pretending it does not exist would be a lie, and
    the refusal says who may change it. Any other caller gets `404`, which is how the servers surface
    hides an object that is not theirs.
    """
    row, server = await _priceable_row(db, row_id, user)
    if payload.cost_in_per_mtok is not None:
        row.cost_in_per_mtok = payload.cost_in_per_mtok
    if payload.cost_cached_in_per_mtok is not None:
        row.cost_cached_in_per_mtok = payload.cost_cached_in_per_mtok
    if payload.cost_out_per_mtok is not None:
        row.cost_out_per_mtok = payload.cost_out_per_mtok
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return _to_out(row, server, user=user)


@router.delete("/{row_id}/cost", response_model=ModelCostOut)
async def clear_cost(
    row_id: RowId,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> ModelCostOut:
    """Remove every price from one (server, model) row, answering the unpriced row back — the
    server's owner only (#243).

    This is the API's only way to unprice anything (#229). `PATCH` deliberately cannot: a null on that
    route means "leave this field alone", which is what makes it partial, so clearing had to be its own
    call rather than a special value inside a partial update. The Costs page's *Clear* button is the
    other way, and the two now do the same thing to the same three columns — in, cached in, out.

    Clearing is idempotent: an already unpriced row answers 200 with three nulls. The same refusals as
    `PATCH` apply (#229) — `404` for an unknown id, `410 Gone` for a tombstoned model row or a deleted
    server — because a dead row is not a row an operator is pricing, and leaving its stale price behind
    while pretending to clear it would be worse than refusing. Unpricing somebody else's model is
    refused the same way pricing it is (#243).
    """
    row, server = await _priceable_row(db, row_id, user)
    row.cost_in_per_mtok = None
    row.cost_cached_in_per_mtok = None
    row.cost_out_per_mtok = None
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return _to_out(row, server, user=user)
