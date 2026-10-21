"""Per-model generation defaults (#150) — admin REST mirror of the Model params page.

Params live on each ``ServerModel`` row as a JSON object; the proxy injects each field into
chat completions / completions / responses bodies only where the request left it unset (request
values always win). Discovery never touches the column, so a stored default survives
health-check refreshes (the cost-column precedent). The body stays free-form (engine extras
welcome), but the known sampling knobs carry the same typed validation the structured page form
applies (#152); ``GET /fields`` advertises those knobs and their guard ranges.

Owner-or-admin, like the server surface: a user edits the params of models on servers they
own; an admin edits every server's. A row the viewer may not touch answers 404, mirroring
how the servers API hides objects it does not own.
"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.deps import require_user
from ..db import session_scope
from ..genparams import KNOWN_PARAM_FIELDS, ParamsError, parse_params_json, stored_params
from ..models import Server, ServerModel, User
from ..schemas.admin import ModelParamFieldOut, ModelParamsCopy, ModelParamsOut, ModelParamsUpdate

router = APIRouter(prefix="/admin/api/v1/model-params", tags=["admin-model-params"])


async def _visible_row(db: AsyncSession, user: User, row_id: int) -> ServerModel:
    """The row if it exists, is not tombstoned, sits on a live server, and is owned-or-admin;
    otherwise 404 — the same "not yours, not here" answer the servers surface gives."""
    row = await db.get(ServerModel, row_id)
    if row is None or row.deleted_at is not None:
        raise HTTPException(404, "Model row not found")
    server = await db.get(Server, row.server_id)
    if server is None or server.deleted_at is not None:
        raise HTTPException(404, "Model row not found")
    if not user.is_admin and server.owner_id != user.id:
        raise HTTPException(404, "Model row not found")
    return row


def _to_out(row: ServerModel) -> ModelParamsOut:
    return ModelParamsOut(
        id=row.id, server_id=row.server_id, model=row.model_id, params=stored_params(row),
    )


@router.get("", response_model=list[ModelParamsOut])
async def list_model_params(
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
):
    """Every live model row the viewer may edit: their own servers' for a normal user,
    every server's for an admin. Tombstoned models and deleted servers are excluded."""
    stmt = (
        select(ServerModel)
        .join(Server, Server.id == ServerModel.server_id)
        .where(ServerModel.deleted_at.is_(None), Server.deleted_at.is_(None))
    )
    if not user.is_admin:
        stmt = stmt.where(Server.owner_id == user.id)
    rows = (await db.exec(stmt.order_by(Server.name, ServerModel.model_id))).all()
    return [_to_out(row) for row in rows]


@router.get("/fields", response_model=list[ModelParamFieldOut])
async def model_param_fields(user: User = Depends(require_user)):
    """The known sampling knobs the params form renders (#152): key, label, value kind, guard
    range, hint — the structured-field contract so an API or MCP consumer can build the same
    form the web page shows. Everything else a body may carry is free-form engine territory."""
    return [
        ModelParamFieldOut(key=f.key, label=f.label, kind=f.kind, min=f.min, max=f.max,
                           hint=f.hint)
        for f in KNOWN_PARAM_FIELDS.values()
    ]


@router.patch("/{row_id}", response_model=ModelParamsOut)
async def update_model_params(
    row_id: int,
    body: ModelParamsUpdate,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
):
    """Set the params object (validated as on the page: JSON object, no reserved request
    fields, size-capped, known knobs typed and range-guarded #152); ``params: null`` clears
    the defaults."""
    row = await _visible_row(db, user, row_id)
    try:
        row.params_json = parse_params_json(
            "" if body.params is None else json.dumps(body.params)
        )
    except ParamsError as exc:
        raise HTTPException(400, str(exc)) from exc
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return _to_out(row)


@router.post("/{row_id}/copy", response_model=ModelParamsOut)
async def copy_model_params(
    row_id: int,
    body: ModelParamsCopy,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
):
    """Copy another visible model row's params onto this row (cross-server copies are fine —
    both rows must be rows this viewer may edit)."""
    target = await _visible_row(db, user, row_id)
    source = await _visible_row(db, user, body.copy_from)
    if target.id == source.id:
        raise HTTPException(400, "Cannot copy a model's params onto itself")
    target.params_json = source.params_json
    db.add(target)
    await db.commit()
    await db.refresh(target)
    return _to_out(target)


@router.post("/{row_id}/apply-to-server")
async def apply_model_params_to_server(
    row_id: int,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
):
    """Write this row's stored params into every other live model on the same server —
    the fleet-wide "same engine, same defaults" shortcut."""
    row = await _visible_row(db, user, row_id)
    others = (await db.exec(
        select(ServerModel).where(
            ServerModel.server_id == row.server_id,
            ServerModel.id != row.id,
            ServerModel.deleted_at.is_(None),
        )
    )).all()
    for other in others:
        other.params_json = row.params_json
        db.add(other)
    await db.commit()
    return {"model": row.model_id, "server_id": row.server_id, "updated": len(others)}
