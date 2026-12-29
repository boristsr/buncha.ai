"""Deployment-wide notification channels API (#1230): the deployment's own doors.

The rows managed here are the sentinel rows — `notify_channel` with `user_id IS NULL` — which the
maintainer ruled 2026-12-29 (comment 39436) into the same table accounts use: one table, one
delivery path, one masking rule. Every event reaches them, the way the router-wide settings channel
does; they are extra recipients beside it, not a replacement (#683 Q2 — the settings' Gotify keeps
firing exactly as today).

Every route here is **admin-only**, because a sentinel row has no owner to attach to: there is no
account whose channels these are, so the surface that manages them belongs to the people who run the
deployment. This is the complement of `admin/channels.py`, not a variant of it — that module is
owner-only with no administrator bypass (#683's override of #141), and the two stay disjoint by the
same structural fact: #683's owner-only rule holds because every account-facing query filters
`WHERE user_id = ?`, and SQL never matches NULL against `= ?`, so a sentinel row can never appear in
anyone's account list. The row lookup below refuses any row that *does* carry a `user_id`, so the
deployment door cannot reach an account's channel either.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.deps import require_admin
from ..db import session_scope
from ..models import NotifyChannel, User
from ..notify.channels import channel_out, prepare_channel, rows_for, test_channel
from ..schemas.admin import NotifyChannelCreate, NotifyChannelOut, NotifyChannelTestOut
from .row_id import RowId

router = APIRouter(prefix="/admin/api/v1/deployment-channels", tags=["admin-deployment-channels"])


async def _deployment_row(db: AsyncSession, channel_id: int) -> NotifyChannel:
    """The row if it is one of the deployment's (`user_id IS NULL`), 404 otherwise.

    An account's channel id answers the same 404 an unknown id does: this door manages the
    deployment's rows, and telling a caller which ids exist outside its scope is the kind of
    information #683 Q1 keeps inside its owner.
    """
    row = await db.get(NotifyChannel, channel_id)
    if row is None or row.user_id is not None:
        raise HTTPException(status_code=404, detail="Deployment notification channel not found")
    return row


def _channel_out(row: NotifyChannel) -> NotifyChannelOut:
    """The documented shape, from the outward shape the Settings page renders too.

    The masking itself lives in `notify/channels.channel_out`, because the page and the API must not
    answer a channel differently.
    """
    return NotifyChannelOut.model_validate(channel_out(row))


@router.get("", response_model=list[NotifyChannelOut])
async def list_deployment_channels(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> list[NotifyChannelOut]:
    """The deployment's channels, oldest first, targets masked. None at all is `[]`, not an error."""
    return [_channel_out(row) for row in await rows_for(db, None)]


@router.post("", response_model=NotifyChannelOut, status_code=201)
async def add_deployment_channel(
    body: NotifyChannelCreate,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> NotifyChannelOut:
    """Add one deployment-wide channel. Live on the next event, with no restart (#325's pattern).

    The same rules the account doors run — `notify/channels.prepare_channel` with `user_id=None`:
    unusable or unresolvable target, always-blocked address, duplicate against the deployment's rows,
    over the deployment's ceiling. The refusals' statuses come along: `422` for something the caller
    typed wrong, `409` for something already stored or already at the limit.
    """
    try:
        row = await prepare_channel(
            db,
            user_id=None,
            provider=body.provider,
            label=body.label,
            target=body.target,
            token=body.token or "",
        )
    except ValueError as exc:  # ChannelRefusal; the message names what to fix and never the target
        raise HTTPException(status_code=getattr(exc, "status", 422), detail=str(exc)) from exc
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return _channel_out(row)


@router.delete("/{channel_id}", status_code=204)
async def remove_deployment_channel(
    channel_id: RowId,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    """Remove one of the deployment's channels (204, no body).

    Deleted rather than tombstoned, for the same reason the account door does it: nothing keys off a
    channel row, so there is no history whose attribution would break.
    """
    row = await _deployment_row(db, channel_id)
    await db.delete(row)
    await db.commit()
    return Response(status_code=204)


@router.post("/{channel_id}/test", response_model=NotifyChannelTestOut)
async def test_one_deployment_channel(
    channel_id: RowId,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> NotifyChannelTestOut:
    """Send one test to one of the deployment's channels (#390's rule: the send is the answer).

    The probe goes through the same delivery path a real event uses
    (`notify/channels.test_channel` → `deliver`), including the decryption of the stored target, and
    the outcome is read from what the provider answered rather than inferred from a row existing.
    """
    row = await _deployment_row(db, channel_id)
    outcome, detail = await test_channel(row)
    return NotifyChannelTestOut(ok=outcome == "sent", outcome=outcome, detail=detail)