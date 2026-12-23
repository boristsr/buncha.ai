"""Per-account notification channels API (#683): list / add / remove / test one's own.

Every route here is **owner-only, with no administrator bypass**, which is the recorded override: the
maintainer ruled 2026-12-20 (comment 27451) that #141's owner-or-admin rule does *not* apply to
notification preferences — *"I see no reason an admin should change a user's notification
preferences."* Everywhere else in the router an administrator may at least narrow another account's
object; here an administrator who names a channel they do not own reads exactly the answer a stranger
reads (`404`), and no surface lists another account's channels at all. Hiding existence rather than
answering `403` is deliberate: `403` would confirm that a channel with that id belongs to somebody,
which is itself the kind of information Q1 of the same ruling keeps inside its owner.

The rules themselves live in `notify/channels.py::prepare_channel`, so this door and the profile form
cannot drift apart; the request schema adds what only a machine caller needs (field names, and the
provider spelled as a `Literal`).
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.deps import require_active_account, require_user
from ..db import session_scope
from ..models import NotifyChannel, User
from ..notify.channels import channel_out, prepare_channel, rows_for, test_channel
from ..schemas.admin import NotifyChannelCreate, NotifyChannelOut, NotifyChannelTestOut
from .row_id import RowId

router = APIRouter(prefix="/admin/api/v1/channels", tags=["admin-channels"])


async def _own_row(db: AsyncSession, channel_id: int, user_id: int) -> NotifyChannel:
    """The row if it belongs to this account, otherwise the one answer that hides everything.

    `404` for an unknown id and for another account's id alike, and `user.is_admin` is never read — so
    there is no path through this module in which being an administrator changes the reply.
    """
    row = await db.get(NotifyChannel, channel_id)
    if row is None or row.user_id != user_id:
        raise HTTPException(status_code=404, detail="Notification channel not found")
    return row


def _channel_out(row: NotifyChannel) -> NotifyChannelOut:
    """The documented shape of one channel, from the outward shape the Profile page renders too.

    The masking itself lives in `notify/channels.channel_out`, because the page and the API must not
    answer a channel differently; this only gives the API's answer the type `openapi.json` carries.
    """
    return NotifyChannelOut.model_validate(channel_out(row))


@router.get("", response_model=list[NotifyChannelOut])
async def list_channels(
    user: User = Depends(require_active_account),
    db: AsyncSession = Depends(session_scope),
) -> list[NotifyChannelOut]:
    """This account's own channels, oldest first, targets masked. None at all is `[]`, not an error."""
    return [_channel_out(row) for row in await rows_for(db, user.id)]


@router.post("", response_model=NotifyChannelOut, status_code=201)
async def add_channel(
    body: NotifyChannelCreate,
    user: User = Depends(require_active_account),
    db: AsyncSession = Depends(session_scope),
) -> NotifyChannelOut:
    """Add one channel to this account. Live on the next event, with no restart (#325's pattern).

    The refusals — unusable or unresolvable target, always-blocked address, duplicate, over the
    account's ceiling — come from `prepare_channel`, and its status comes along: `422` for something
    the caller typed wrong, `409` for something already stored or already at the limit.
    """
    try:
        row = await prepare_channel(
            db,
            user_id=user.id,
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
async def remove_channel(
    channel_id: RowId,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    """Remove one of this account's channels (204, no body).

    Removing is a recourse lever, not a create, so a parked account keeps it (#292, #1010): this
    door takes `require_user` like the Profile page's remove and the blacklist delete, so a
    suspended account can silence an outbound webhook the router would otherwise keep posting to.

    Deleted rather than tombstoned: nothing keys off a channel row, so there is no history whose
    attribution would break — which is the reason a client key is revoked rather than deleted (#168),
    and the reason that reasoning does not carry here.
    """
    row = await _own_row(db, channel_id, user.id)
    await db.delete(row)
    await db.commit()
    return Response(status_code=204)


@router.post("/{channel_id}/test", response_model=NotifyChannelTestOut)
async def test_one_channel(
    channel_id: RowId,
    user: User = Depends(require_active_account),
    db: AsyncSession = Depends(session_scope),
) -> NotifyChannelTestOut:
    """Send one test to this account's own channel (#390's rule: the send is the answer).

    The router-wide *Send a test* button on Settings probes the deployment's own channel — somebody
    else's webhook — so this account's button must say nothing about it. The probe goes through the same
    delivery path a real event uses (`notify/channels.test_channel` → `deliver`), including the
    decryption of the stored target, and the outcome is read from what the provider answered rather than
    inferred from a row existing.
    """
    row = await _own_row(db, channel_id, user.id)
    outcome, detail = await test_channel(row)
    return NotifyChannelTestOut(ok=outcome == "sent", outcome=outcome, detail=detail)
