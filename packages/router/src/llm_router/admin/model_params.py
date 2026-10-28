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
    """The row if it exists, is not tombstoned, sits on a server that is not deleted, and is
    owned-or-admin; otherwise 404 — the same "not yours, not here" answer the servers surface gives.
    A disabled or currently unreachable server's rows are included: this is an editing surface, so
    only deletion hides a row here.
    """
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
    """Every model row the viewer may edit: their own servers' for a normal user, every server's for
    an admin. Tombstoned models and deleted servers are excluded. "May edit" is ownership, not
    routability (#141): a server the viewer merely shares with contributes no rows, and rows on a
    disabled or currently unreachable server are still listed — this is the editing surface, unlike
    `/model-capacity`, which counts only live servers. Rows are ordered by server name then model id,
    and `params` is read defensively: a legacy blob carrying a reserved request field reads back
    without it rather than failing the whole listing.
    """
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
    form the web page shows. Nine of them, in form order: max_tokens, temperature, top_p, top_k,
    min_p, repetition_penalty, presence_penalty, frequency_penalty, reasoning_effort. `kind` is
    int, float or text; `min`/`max` are the nonsense guards that catch typos rather than
    engine-strict limits, and they serialize as floats, so max_tokens' minimum reads as 1.0.
    Everything else a body may carry is free-form engine territory and is not range-checked. What
    this route does not advertise is the blob-wide limit a consumer must respect: a stored blob is
    capped at 8192 characters and may not name a request field — see the PATCH description.
    """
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
    """Set the params object, validated as on the page (#152): a JSON object, known knobs typed and
    range-guarded, unknown keys accepted as free-form engine fields. A blob naming a request field is
    refused — model, messages, input, prompt, stream, previous_response_id define *what* a request
    asks for and must never be a stored default. The size cap is 8192 characters of the serialized
    blob. ``params: null`` clears the defaults, which stores an empty object rather than removing the
    row's storage. A rejected blob answers 400 with the reason in ``detail`` (not 422), nothing is
    written, and a row the viewer may not edit — or a tombstoned row on a deleted server — is 404.
    """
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
    """Copy another visible model row's params onto this row (cross-server copies are fine — both
    rows must be rows this viewer may edit). The stored text is copied verbatim, without re-validating
    it, so a legacy blob is carried across as the source holds it; a source that stores nothing clears
    this row's defaults. Copying a row onto itself is 400, and a source this viewer cannot see is 404
    rather than 403.
    """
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
    """Write this row's stored params into every other model row on the same server — the fleet-wide
    "same engine, same defaults" shortcut. Only tombstoned rows are skipped, so a model its server's
    availability mode blocks still receives the blob, and because this row's stored text is written as
    it stands, a row that stores nothing clears the defaults of every other model on that server.
    Answers 200 with `{model, server_id, updated}`; `updated` is 0 when this is the server's only row.
    """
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
