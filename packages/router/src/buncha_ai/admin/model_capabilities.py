"""Admin-declared capability tags (#64) — the REST mirror of the capability overlay.

The overlay lives on each ``ServerModel`` row as a JSON object with two scopes: ``declared`` (the
operator's word) and ``protocols`` (per-door observations, keyed by the #192 protocol names). The
engine-reported floor stays in ``capabilities_json`` and keeps being rewritten by discovery; this
router only ever writes the overlay, so a declared tag survives every health cycle — the same
ownership rule the model params (#150) and the cost columns (#162) follow.

Why the operator is a source of truth at all: tool-calling on a vLLM-style box is a launch flag no
endpoint reports, and oMLX publishes no capability data for any of its models — including the
embedding models it actually serves (#64 comment 5206). Without a declared tag those facts are
unknowable, and an unknown key only ranks a candidate last instead of excluding it.

Owner-or-admin, like the server and params surfaces: a user edits the tags of models on servers they
own; an admin edits every server's. A row the viewer may not touch answers 404, mirroring how the
servers API hides objects it does not own. #273 answers why rights stay that wide — re-importing a
fleet's document has to be able to put a capability declaration back, so the control on a foreign
write is a record rather than a refusal (`CAPABILITY_RULE`, `server_authority.py`) — and what it costs
an owner: every accepted write by somebody who is not them lands in that server's edit history and is
announced on the notification bus, naming the scope and the flags that moved.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.account_state import admin_authority_holds
from ..auth.deps import require_user
from ..capabilities import (
    CAPABILITY_FIELDS,
    CapabilitiesError,
    overlay_json,
    overlay_scopes,
    overlay_size_ok,
    parse_flags,
    parse_overlay,
    validate_declared_context_length,
    validate_flags,
    validate_protocol_map,
)
from ..db import session_scope
from ..models import EDIT_SOURCE_REST, Server, ServerModel, User
from ..reasoning import (
    ReasoningError,
    declared_levels_json,
    levels_phrase,
    parse_levels,
    stored_levels,
)
from ..schemas.admin import (
    CapabilityFieldOut,
    ModelCapabilitiesOut,
    ModelCapabilitiesUpdate,
)
from .row_id import RowId
from .server_authority import describe_capability_changes, record_edit

router = APIRouter(prefix="/admin/api/v1/model-capabilities", tags=["admin-model-capabilities"])


async def _visible_row(db: AsyncSession, user: User, row_id: int) -> tuple[ServerModel, Server]:
    """The row and its server if the row exists, is not tombstoned, sits on a server that is not
    deleted, and is owned-or-admin; otherwise 404 — the same "not yours, not here" answer the servers
    surface gives. A disabled or currently unreachable server's rows are included: an overlay is a
    claim about a row, so only deletion removes it from view here.
    """
    row = await db.get(ServerModel, row_id)
    if row is None or row.deleted_at is not None:
        raise HTTPException(404, "Model row not found")
    server = await db.get(Server, row.server_id)
    if server is None or server.deleted_at is not None:
        raise HTTPException(404, "Model row not found")
    if not admin_authority_holds(user) and server.owner_id != user.id:
        raise HTTPException(404, "Model row not found")
    return row, server


def _to_out(row: ServerModel, server: Server) -> ModelCapabilitiesOut:
    overlay = parse_overlay(row.capability_overlay_json)
    levels = stored_levels(row)
    return ModelCapabilitiesOut(
        id=row.id,
        server_id=row.server_id,
        server=server.name,
        model=row.model_id,
        reported=parse_flags(row.capabilities_json),
        declared=overlay.declared,
        protocols=overlay.protocols,
        reasoning_levels=levels.levels,
        reasoning_default=levels.default,
        reasoning_rejected=levels.rejected,
        reasoning_source=levels.source,
        reported_context_length=row.context_length,
        declared_context_length=row.declared_context_length,
        context_length=row.effective_context_length(),
    )


@router.get("", response_model=list[ModelCapabilitiesOut])
async def list_model_capabilities(
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
):
    """Every live model row the viewer may edit, with the three capability layers reported apart:
    what the engine said, what the operator declared, and what each door was observed to do."""
    stmt = (
        select(ServerModel, Server)
        .join(Server, Server.id == ServerModel.server_id)
        .where(ServerModel.deleted_at.is_(None), Server.deleted_at.is_(None))
    )
    if not admin_authority_holds(user):
        stmt = stmt.where(Server.owner_id == user.id)
    rows = (await db.exec(stmt.order_by(Server.name, ServerModel.model_id))).all()
    return [_to_out(row, server) for row, server in rows]


@router.get("/fields", response_model=list[CapabilityFieldOut])
async def capability_fields(user: User = Depends(require_user)):
    """The capability vocabulary (#64): key, label, and the hint an operator declares from. A
    consumer builds the same checklist the UI will show, and `false` is storable — an explicit
    exclusion is weaker information than removing the key, and it is what excludes a candidate."""
    return [
        CapabilityFieldOut(key=f.key, label=f.label, hint=f.hint)
        for f in CAPABILITY_FIELDS.values()
    ]


@router.patch("/{row_id}", response_model=ModelCapabilitiesOut)
async def update_model_capabilities(
    row_id: RowId,
    body: ModelCapabilitiesUpdate,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
):
    """Replace one overlay scope (#64): a present key replaces that scope in full — it is not
    merged, so writing one door of ``protocols`` drops the other — ``{}`` clears it back to "inherit
    the engine's answer", and an omitted key leaves that scope alone. A key sent as ``null`` counts
    as omitted, not as a clear: ``{}`` is the only way to clear.

    Values must be real booleans and keys must be flags from ``GET /fields``, lowercased before the
    check; ``protocols`` door names are validated as well (``openai``, ``anthropic``). An unknown
    name, a non-boolean value or an overlay above 4096 characters is refused with 400 rather than
    dropped, and a refused write stores nothing. A row the caller cannot see answers 404. Precedence
    when routing reads this row is ``declared`` > that door's observation > the engine's answer, and
    a flag missing from all three means unknown, not unsupported. The engine's own answer
    (``reported``) is never written here, and a fingerprint cycle still owns the ``embedding`` flag
    inside a door — a durable claim belongs in ``declared``, which outranks it.

    Rights are owner-or-admin, unchanged (#273): an administrator may declare a capability on someone
    else's model, because a declaration has to be writable by whoever can see the fact — but a
    declared tag decides whether that machine is a candidate at all, so an accepted write by a
    non-owner is recorded in the server's edit history and announced to its owner, naming the scope
    and each flag that moved (#243 D). An owner editing their own row writes nothing to the trail, and
    a write that changes no flag is not an event either.
    """
    row, server = await _visible_row(db, user, row_id)
    overlay = parse_overlay(row.capability_overlay_json)
    declared = overlay.declared
    protocols = overlay.protocols
    before = overlay_scopes(row.capability_overlay_json)
    before_levels = parse_levels(row.reasoning_levels_json)
    before_context = row.declared_context_length
    context_supplied = "declared_context_length" in body.model_fields_set
    try:
        if body.declared is not None:
            declared = validate_flags(body.declared, field="declared")
        if body.protocols is not None:
            protocols = validate_protocol_map(body.protocols, field="protocols")
        stored = overlay_json(declared, protocols)
        overlay_size_ok(stored)
        # #502: a present `reasoning` declares this model's thinking levels. `{}` is the only clear,
        # `levels` is required otherwise, and provenance is set to `declared` here rather than taken
        # from the caller — all three rules live in `declared_levels_json`, shared with a config
        # document's `model_capabilities` entry so the two surfaces cannot drift apart.
        levels_stored: str | None = None
        if body.reasoning is not None:
            levels_stored = declared_levels_json(body.reasoning)
        if context_supplied:
            declared_context_length = validate_declared_context_length(body.declared_context_length)
        else:
            declared_context_length = before_context
    except (CapabilitiesError, ReasoningError) as exc:
        raise HTTPException(400, str(exc)) from exc
    row.capability_overlay_json = stored
    if levels_stored is not None:
        row.reasoning_levels_json = levels_stored
    if context_supplied:
        row.declared_context_length = declared_context_length
    db.add(row)
    await db.commit()
    await db.refresh(row)
    # #273: an accepted write by somebody who is not the server's owner stops being silent, like a
    # params retune before it (#243 D). Rights are unchanged — owner-or-admin stays right, see
    # `CAPABILITY_RULE` — so the control is this record and the notice that goes with it.
    changes = describe_capability_changes(before, overlay_scopes(stored), model=row.model_id)
    # A levels write joins the same sentence list, for the same reason a flag does: a declared menu
    # decides what a picker offers this model on every door, so an administrator changing it on someone
    # else's machine is a change its owner has to be told about. Naming the old and new menu is what
    # makes the line actionable; "levels changed" on a three-model server is not.
    after_levels = parse_levels(levels_stored) if levels_stored is not None else before_levels
    if after_levels != before_levels:
        changes.append(
            f"{row.model_id}: declared thinking levels changed from "
            f"{levels_phrase(before_levels)} to {levels_phrase(after_levels)}"
        )
    if declared_context_length != before_context:
        changes.append(
            f"{row.model_id}: declared context length changed from "
            f"{before_context if before_context is not None else 'unset'} to "
            f"{declared_context_length if declared_context_length is not None else 'unset'}"
        )
    await record_edit(db, server, user, changes, source=EDIT_SOURCE_REST)
    return _to_out(row, server)
