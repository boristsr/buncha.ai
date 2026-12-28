"""Admin REST API — Phase 2 slice: identity, admin API tokens, invite codes (§10.2).

Authenticated by session cookie (browser) or ``Authorization: Bearer <admin token>``.
Full CRUD for servers/keys/users/virtual/settings and config import/export arrive in
Phase 8; this slice proves the auth model end-to-end.
"""
from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import yaml
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from .. import buildinfo
from ..auth.account_state import admin_authority_holds
from ..auth.deps import require_active_account, require_admin, require_user
from ..auth.session_epoch import bump_session_epoch, current_epoch
from ..auth.tokens import generate_admin_token, hash_token
from ..coordination import leader_snapshot, live_workers
from ..db import session_scope
from ..engine_key_migration import drain_stored_keys, key_usage, pending_count
from ..engine_keys import active_key_id
from ..models import AdminApiToken, InviteCode, InviteUse, SettingEpoch, User, utcnow
from ..monitor.retention import compact_database, optimise_database, truncate_wal
from ..routing.displacement import pin_writes_held
from ..routing.pins import pin_table
from ..schemas.admin import (
    BuildInfo,
    CoordinationOut,
    DatabaseCompactOut,
    EngineKeyReencrypt,
    EngineKeyStatus,
    InviteCreate,
    InviteOut,
    LeaderOut,
    MeOut,
    PinEntryOut,
    PinsCleared,
    PinTableStatus,
    SessionEpochBumped,
    SessionEpochOut,
    SettingsOut,
    TokenCreate,
    TokenCreated,
    TokenOut,
    WorkerNodeOut,
)
from ..security import new_invite_code
from ..settings_epoch import SETTINGS_RELOAD_INTERVAL_S, applied_epoch
from ..settings_runtime import (
    RUNTIME_SETTINGS,
    BadSettingValueError,
    SettingPolicyError,
    UnknownSettingError,
    apply_runtime_settings,
    defaults,
    get_runtime_overrides,
    mask_secret_map,
    masked_secret_keys,
)
from ..worker_lease import MULTI_WORKER_SUPPORTED
from .body_guard import MAX_ADMIN_BODY_BYTES, body_too_large, human_body_limit
from .config_io import (
    ConfigRefusal,
    apply_config,
    apply_scoped_config,
    build_config,
    entry_value_refusal,
    parse_config_format,
    section_shape_refusal,
)
from .row_id import RowId

router = APIRouter(prefix="/admin/api/v1", tags=["admin-api"])

# #822's containment rule, one sentence for every door: no surface mints a token as another
# account. An admin never holds a credential that speaks as another account; the operator pattern
# is that the operator account mints its own time-boxed token and hands it over out of band. The
# web door (``POST /users/{user_id}/mint-token``) answers this same sentence to an administrator
# after its role check, so the refusal is not a surface's opinion but the project's rule.
TOKEN_MINT_REFUSAL = (
    "Tokens are minted for the caller only: a user_id naming another account is refused, "
    "administrators included. An admin never holds a credential that speaks as another account. "
    "The operator pattern is for the operator account to mint its own time-boxed token "
    "with an expiry in days and hand it over out of band."
)


@router.get("/me", response_model=MeOut)
async def me(user: User = Depends(require_user)) -> MeOut:
    """Who this credential belongs to — the cheapest way to check it before configuring anything.

    Any authenticated caller may call it, admin or not: an ``Authorization: Bearer <admin API
    token>`` header and the browser's session cookie are the two credentials and both work. The
    answer is the account's id, username, email and `is_admin` — which is what tells a caller
    whether it is driving the router as an ordinary account or as an administrator, since most of
    this surface is owner-or-admin and several routes are admin-only (#243 draws that line across
    servers). A missing, unknown or expired bearer token answers 401, as does a cookie on a retired
    session epoch (#247) or one issued before that account rotated its password (#276); an invalid
    bearer header never falls back to the cookie. A **deleted** account cannot authenticate at all, so
    it answers 401 rather than reporting the account. A **deactivated** one does authenticate (#292):
    this route reports who the caller is, and identity is exactly what a suspended account keeps —
    what it loses is the ability to produce work, which every write route refuses with `403`, and its
    administrative authority.
    Refusals here are FastAPI's ``{"detail": "…"}``, not the OpenAI error envelope. Calling with a
    bearer token also stamps that token's `last_used_at`.
    """
    return MeOut(id=user.id, username=user.username, email=user.email, is_admin=user.is_admin)


# --------------------------------------------------------------------------- build identity (#464)
@router.get("/build", response_model=BuildInfo)
async def build_info(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> BuildInfo:
    """Which build of this router is answering — commit, image tag, schema revision.

    The question this exists to answer without forensics: *is the fix I deployed the one serving?* Before
    it the only answers were a release number that had not moved in weeks (`/openapi.json` says `0.1.1`
    for every build, because the product version is not the revision) and, on the host,
    `docker image inspect` for an OCI label — which a Coolify deployment with no shell cannot reach.

    **Administrators only**, and that audience is a decision rather than an oversight: an unauthenticated
    build string names the exact known-vulnerable build an attacker is talking to before they hold any
    credential, so `/healthz` says `{"status":"ok"}` and nothing else and this route is where the fact
    lives for the caller who has earned it. `source` names where the answer came from — `baked` (the
    image build wrote it, so it may be trusted enough to check a deploy against), `runtime-git` (a
    checkout read its own `HEAD`), or `unknown` (nothing knew, and `commit_display` says the literal
    `unknown git` rather than guessing).

    Reads no application rows: `db_revision` is the one query, and a router that refused to boot on skew
    never serves this at all, which is itself the answer to "which build did that box run".
    """
    return BuildInfo(**await buildinfo.as_dict(db))


# --------------------------------------------------------------------------- worker coordination (#1176)
@router.get("/workers", response_model=CoordinationOut)
async def workers(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> CoordinationOut:
    """Which processes are serving this database, and who is allowed to run each fleet loop.

    The read that makes the multi-worker groundwork checkable without a shell: `workers` is the
    registry of processes still heartbeating (pid, host, when each started), and `leaders` is one row
    per fleet loop naming the worker currently entitled to run it — health probes, metrics snapshots,
    retention, notifications, the engine-key drain and pre-warm (#985 §2's duplicated work).

    **Administrators only**, for the same reason as `/build`: a pid and a hostname are inventory about
    someone's machine, and the caller who has not earned a credential has no need of it.

    `multi_worker_supported` is False while #985's guard refuses a second process against this
    database. It is reported rather than implied because this route shows what is *built*, and an
    operator reading three leader rows after a failed `uvicorn --workers 3` needs the answer that says
    the second worker never started.

    `settings_epoch` is the shared stamp (#1176 stage 2), and `settings_applied_epoch` is what **this**
    worker — the one answering — has applied. `applied` behind `epoch` means this process is still
    serving a settings document another worker has already changed, which should resolve within
    `settings_reload_interval_s`; `applied` ahead of it is impossible, and a missing stamp reads as
    `null` with every worker reloading until the row exists again.
    """
    nodes = await live_workers()
    stamp = await db.get(SettingEpoch, 1)
    return CoordinationOut(
        workers=[WorkerNodeOut(
            worker_id=node.worker_id, pid=node.pid, hostname=node.hostname,
            started_at=node.started_at, heartbeat_at=node.heartbeat_at,
        ) for node in nodes],
        live_workers=len(nodes),
        leaders=[LeaderOut(**entry) for entry in await leader_snapshot()],
        multi_worker_supported=MULTI_WORKER_SUPPORTED,
        settings_epoch=None if stamp is None else stamp.epoch,
        settings_applied_epoch=applied_epoch(),
        settings_reload_interval_s=SETTINGS_RELOAD_INTERVAL_S,
    )


# --------------------------------------------------------------------------- admin API tokens
@router.post("/tokens", response_model=TokenCreated, status_code=201)
async def create_token(
    payload: TokenCreate,
    user: User = Depends(require_active_account),
    db: AsyncSession = Depends(session_scope),
) -> TokenCreated:
    """Mint an admin API token — the bearer credential an agent or script calls this API with.

    The plaintext `token` in the response is shown once and cannot be read back: only its SHA-256
    hash is stored, so a lost token is re-minted rather than recovered, and `GET /tokens` reports
    metadata only. `expires_in_days` (#60, 1–3650) sets a hard expiry; an expired token is rejected
    at auth rather than quietly kept, so a time-boxed operator token is the safest way to hand the
    router to an agent. Omit it and the token lasts until revoked.

    A **deactivated caller is refused with 403** (#292, and #356 for this route specifically):
    minting is creating, and the gate here is the same `require_active_account` every other mint
    route takes, so the sentence the caller reads is the one that already describes their account
    rather than a surface that disagrees with it. Revoking is the other half of the posture and
    stays open — see :func:`revoke_token`.

    #822's containment rule: `user_id` must be the caller's own (or absent — the ordinary mint).
    A value naming another account is refused with :data:`TOKEN_MINT_REFUSAL` for **any** caller,
    administrators included, because an admin never holds a credential that speaks as another
    account. The operator pattern is the replacement shape: the operator account mints its own
    time-boxed token here and hands it over out of band. Undo with ``DELETE /tokens/{token_id}``.
    """
    if payload.user_id is not None and payload.user_id != user.id:
        raise HTTPException(status_code=403, detail=TOKEN_MINT_REFUSAL)
    raw = generate_admin_token()
    expires_at = utcnow() + timedelta(days=payload.expires_in_days) if payload.expires_in_days else None
    record = AdminApiToken(
        user_id=user.id,
        created_by=user.id,
        name=payload.name,
        token_hash=hash_token(raw),
        expires_at=expires_at,
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)
    return TokenCreated(
        id=record.id, name=record.name, owner_id=record.user_id, owner_username=user.username,
        created_at=record.created_at, last_used_at=record.last_used_at,
        created_by=record.created_by, created_by_username=user.username,
        expires_at=record.expires_at, expired=False, token=raw,
    )


@router.get("/tokens", response_model=list[TokenOut])
async def list_tokens(
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> list[TokenOut]:
    """Admin API tokens — metadata only, never a secret.

    Nothing in a row can be replayed: name, created_at, `last_used_at` (stamped on every bearer
    call), the owning account and its username, the minting account and its username, `expires_at`,
    and a convenience `expired` flag.

    The filter is #822's containment shape: an ordinary account sees only its own rows (#206, kept
    for everyone else), while an **administrator sees every account's** — each row naming its owner
    — so a leaked or abandoned credential under any account is visible and stoppable. Visibility is
    containment, not proxy: the same ruling that gives an admin this list refuses it a credential
    that speaks as another account (:func:`create_token`). Rows past their expiry are listed with
    `expired: true`, because a stale credential somebody is still trying to use is worth seeing.
    """
    stmt = select(AdminApiToken).order_by(AdminApiToken.id)
    if not admin_authority_holds(user):
        stmt = stmt.where(AdminApiToken.user_id == user.id)
    rows = (await db.exec(stmt)).all()
    people = {u.id: u for u in (await db.exec(
        select(User).where(User.id.in_({r.user_id for r in rows} | {r.created_by for r in rows
                                                              if r.created_by}))
    )).all()}
    now = utcnow()
    return [
        TokenOut(
            id=r.id, name=r.name, owner_id=r.user_id,
            owner_username=people[r.user_id].username if r.user_id in people else None,
            created_at=r.created_at, last_used_at=r.last_used_at,
            created_by=r.created_by,
            created_by_username=people[r.created_by].username if r.created_by in people else None,
            expires_at=r.expires_at,
            expired=(r.expires_at is not None and r.expires_at <= now),
        )
        for r in rows
    ]


@router.delete("/tokens/{token_id}", status_code=204)
async def revoke_token(
    token_id: RowId,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    """Delete an admin API token; it stops authenticating on the very next call (204, no body).

    Owner-or-admin: an id that does not exist and a token belonging to another account both answer
    404 to a non-admin, rather than saying which of the two it was. The hash is looked up per
    request — there is no credential cache on this path — so the cut is immediate, not bounded by a
    TTL. Revoking the token you are calling with works and locks that token out; a browser session
    cookie is a separate credential and survives it (#247's session epoch is the lever for that).

    This route takes `require_user`, not `require_active_account` (#356, deliberately): a suspended
    account keeps the levers that *reduce* its exposure, and revoking a credential is the one it
    needs most while parked. `auth/deps.py` says the same about its session, and the keys page
    already keeps revoke for the same reason. Minting refuses, revoking does not.
    """
    record = await db.get(AdminApiToken, token_id)
    if record is None or (record.user_id != user.id and not admin_authority_holds(user)):
        raise HTTPException(status_code=404, detail="Token not found")
    await db.delete(record)
    await db.commit()
    return Response(status_code=204)


# --------------------------------------------------------------------------- invite codes (admin)
async def _invite_usernames(db: AsyncSession, codes: list[str]) -> dict[str, list[str]]:
    """Map each invite code to the usernames that redeemed it (oldest first)."""
    if not codes:
        return {}
    rows = (
        await db.exec(
            select(InviteUse.code, User.username)
            .join(User, InviteUse.user_id == User.id)
            .where(InviteUse.code.in_(codes))
            .order_by(InviteUse.used_at)
        )
    ).all()
    out: dict[str, list[str]] = {}
    for code, username in rows:
        out.setdefault(code, []).append(username)
    return out


@router.post("/invite-codes", response_model=InviteOut, status_code=201)
async def create_invite(
    payload: InviteCreate,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> InviteOut:
    """Create an invite code for the sign-up page (admin only, 201).

    Unlike an admin token or a client key this secret is **re-readable**: `GET /invite-codes` lists
    the code again, because its job is to be handed to somebody who then signs up. `max_uses`
    (default 1, 1–1000) is how many accounts it may create and `expires_in_days` (default 7,
    1–365) how long it stays live; either limit reached means sign-up refuses it. `name` is a label
    only. With `allow_public_signup` off, this route or `POST /users` is the only way to add an
    account.
    """
    code = new_invite_code()
    record = InviteCode(
        code=code,
        name=payload.name.strip(),
        created_by=admin.id,
        max_uses=payload.max_uses,
        expires_at=utcnow() + timedelta(days=payload.expires_in_days),
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)
    return InviteOut(
        code=record.code, name=record.name, max_uses=record.max_uses, use_count=record.use_count,
        expires_at=record.expires_at, created_at=record.created_at, used_by=record.used_by,
    )


@router.get("/invite-codes", response_model=list[InviteOut])
async def list_invites(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> list[InviteOut]:
    """Every invite code, with its use count and who redeemed it (admin only).

    Newest first, including codes that have expired or used up — `use_count` against `max_uses` is
    what tells an operator a code is spent rather than merely unused, and `expires_at` says when it
    stops being accepted. `used_by_usernames` names the accounts that redeemed the code, oldest
    first, so a one-person invite cannot quietly become a link shared with a crowd. The code itself
    is included: unlike a token or a client key, an invite is meant to be re-read and handed out.
    """
    rows = (await db.exec(select(InviteCode).order_by(InviteCode.created_at.desc()))).all()
    names = await _invite_usernames(db, [r.code for r in rows])
    return [
        InviteOut(code=r.code, name=r.name, max_uses=r.max_uses, use_count=r.use_count,
                  expires_at=r.expires_at, created_at=r.created_at, used_by=r.used_by,
                  used_by_usernames=names.get(r.code, []))
        for r in rows
    ]


@router.post("/invite-codes/{code}/expire", response_model=InviteOut)
async def expire_invite(
    code: str,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> InviteOut:
    """Close an invite code now and keep the row (admin only) — the REST mirror of the page's Expire.

    Keyed by the code string, not an id; an unknown code answers `404 Invite code not found` and nothing
    is written (#240: a route must not report success about a code it did not find, as #229 now demands
    of the price routes). Expire is the single off-switch here rather than one state beside `revoked`:
    `expires_at` becomes the current time, so sign-up refuses the code from that moment by
    ``expires_at < now``, and a code with uses left over simply stops being redeemable.

    The row survives with its `use_count` and `used_by_usernames` because that is the campaign's
    history — it is why this route replaced `DELETE /invite-codes/{code}`, which destroyed the
    redemption trail the page deliberately keeps (#240). Accounts that already signed up through the
    code are untouched: this closes the door, it does not undo what went through it. Reopening a closed
    campaign means a future `expires_at`, and no surface writes one — `POST /invite-codes` mints a new
    code instead, so a reopened campaign stays distinguishable from a code that was never closed.
    """
    record = await db.get(InviteCode, code)
    if record is None:
        raise HTTPException(status_code=404, detail="Invite code not found")
    record.expires_at = utcnow()
    db.add(record)
    await db.commit()
    await db.refresh(record)
    names = await _invite_usernames(db, [record.code])
    return InviteOut(
        code=record.code, name=record.name, max_uses=record.max_uses, use_count=record.use_count,
        expires_at=record.expires_at, created_at=record.created_at, used_by=record.used_by,
        used_by_usernames=names.get(record.code, []),
    )


# --------------------------------------------------------------------------- settings (§10.1, §6.2)
async def _settings_out() -> SettingsOut:
    """The three settings maps with every credential masked (#325), for both settings routes.

    One function because `effective`, `overrides` and `defaults` are three different sources of the
    same secret — the live settings field, the stored row, the environment — and masking two of them
    would leave the third holding a readable value. `masked_keys` is what lets a caller tell a
    masked key from an unset one instead of reading the marker as a literal.
    """
    from ..config import get_settings

    settings = get_settings()
    overrides = await get_runtime_overrides()
    effective = {key: getattr(settings, key) for key in RUNTIME_SETTINGS}
    return SettingsOut(
        effective=mask_secret_map(effective),
        overrides=mask_secret_map(overrides),
        defaults=mask_secret_map(defaults()),
        masked_keys=masked_secret_keys(),
    )


@router.get("/settings", response_model=SettingsOut)
async def read_settings(admin: User = Depends(require_admin)) -> SettingsOut:
    """The runtime-editable settings, as three maps (admin only).

    `effective` is the current value of every runtime-editable key — 126 of the router's 151 settings
    fields; `overrides` holds only those changed at runtime, which are persisted in the database and
    therefore survive a restart; `defaults` is what a reset restores, i.e. the environment and
    startup values. Secrets and boot-only fields (the two signing secrets, the data dir, host and
    port, bootstrap credentials, the session epoch, the key-migration interval and the response cap
    `max_response_body_bytes`, #266) appear in none of
    the three: they are environment-only by design, so this route can neither read nor write them
    (§6.2, #247). Write with ``PUT /settings``; the same surface is on the Settings page.

    The one runtime key that is a **credential** — ``notify_gotify_token`` (#325) — is reported as
    the marker in ``masked_keys``, in all three maps and never as its value: the stored row holds
    #247's ciphertext and the plaintext is recovered only inside the notification send that posts it.
    An empty value means the credential is not configured; the marker means it is.
    """
    return await _settings_out()


@router.put("/settings", response_model=SettingsOut)
async def update_settings(
    payload: dict[str, object],
    admin: User = Depends(require_admin),
) -> SettingsOut:
    """Change runtime settings, applying only the keys you send (admin only).

    A key outside the runtime-editable list is 422 ``Unknown setting: <key>``, and a value of the
    wrong type or outside that key's bounds is 422 ``Invalid value for <key>: …`` — which names the
    parameter the caller sent and never a value the router holds (#195). A boolean key takes a JSON
    boolean or the words ``1/true/yes/on/0/false/no/off`` in any case, and refuses anything else rather
    than resolving it by truthiness (#779): on ``cookie_secure`` and the other posture keys the two
    readings are a protection on and a protection off. ``log_level`` takes one of Python's five level
    names in any case and moves the running process to it, and ``public_url`` takes an absolute
    ``http``/``https`` address, because the tunnel agent's dial-back URL and the client snippets are
    built from it (#781, #780). A value refused because of
    **another** key's value is 422 with the pair rule's own message (#208: keyless access cannot be
    turned on while ``rate_limit_per_ip_unauth_per_min`` is 0, nor that cap set to 0 while keyless
    access is on). Secrets and boot-only
    fields are not writable here at all — with one exception (#325): ``notify_gotify_token`` is a
    runtime setting that carries a credential, so it is writable as a real value and masked on the
    way out. The body is a partial merge: keys you leave out keep their
    value, and sending ``null`` for a key **clears** its runtime override so it reverts to its
    environment or startup value (#121, mirroring the Settings page's Reset). Overrides are
    persisted and applied to the live settings object, so a change takes effect on the next request
    without a restart. **A refused write changes nothing** (#259): the whole payload is validated
    against the state it would produce before any key is written, so a 422 means the settings are
    exactly as they were — including the pair rule, which is checked against the merged result and so
    accepts ``{keyless access on, address cap 30}`` in one write however the keys are ordered. The
    response is the same three maps as ``GET /settings``, read back after the write — that is the
    confirmation that a value landed and was coerced as expected.

    **Writing ``allow_private_engine_urls`` false here also takes stored servers out of rotation**
    (#277): the switch is a revocation, not only a rule about what may be saved, so every row whose
    `engine_url` resolves to a private or loopback address is disabled, notified, and logged with
    this account as its actor. Putting the switch back on restores exactly those rows and no others
    — a server its owner had switched off themselves stays off, because re-enabling a machine is its
    owner's decision (#194). A row the guard stopped can also not be re-enabled while the switch is
    off: ``POST /servers/{id}/enable`` and ``enabled: true`` refuse it with 409.

    **A credential is read back masked, never as its value (#325).** ``notify_gotify_token`` appears
    in all three maps as the marker in ``masked_keys``, and submitting that marker is a 422 rather
    than a write, so a caller that reads this route and PUTs the same document back changes nothing.
    The stored ciphertext is not returned either: the plaintext exists only inside the notification
    send that posts it.
    """
    try:
        await apply_runtime_settings(payload, actor_name=admin.username)
    except UnknownSettingError as exc:
        raise HTTPException(status_code=422, detail=f"Unknown setting: {exc.key}") from exc
    except SettingPolicyError as exc:
        # #208: a refused pair, not a bad value. The detail names both keys and the fix, since
        # "Invalid value for allow_anonymous_access" would point a caller at the wrong knob.
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except BadSettingValueError as exc:
        # #195: the envelope names the parameter the caller sent, never a value the router
        # holds — `exc` text carries only what was submitted, so no secret can ride out of it.
        raise HTTPException(status_code=422, detail=f"Invalid value for {exc.key}: {exc}") from exc
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=f"Invalid value: {exc}") from exc

    return await _settings_out()


# --------------------------------------------------------------------------- engine keys (#247)
@router.get("/engine-keys", response_model=EngineKeyStatus)
async def engine_keys_status(admin: User = Depends(require_admin)) -> EngineKeyStatus:
    """Where every stored upstream engine credential sits, and whether it can still be read.

    Fingerprints and counts only. This is the read that tells an operator when a retired
    `BUNCHA_AI_ENGINE_SECRET` may leave the environment: not before its row count is zero.
    """
    rows = await key_usage()
    return EngineKeyStatus(
        active_key_id=active_key_id(),
        keys=rows,
        pending=await pending_count(),
        unreadable_rows=sum(row["rows"] for row in rows if not row["accepted"]),
    )


@router.post("/engine-keys/re-encrypt", response_model=EngineKeyReencrypt)
async def engine_keys_reencrypt(admin: User = Depends(require_admin)) -> EngineKeyReencrypt:
    """Rewrite every stored upstream credential onto the active engine key (#247).

    The recovery step of a rotation, and the way to decouple rows written before the split from
    the session secret. Rows naming a key this process cannot read are left exactly as they are:
    there is no plaintext to re-encrypt, so the fix is re-entering the key or restoring the secret.
    """
    return EngineKeyReencrypt(**await drain_stored_keys())


# --------------------------------------------------------------------------- storage housekeeping (#716)
@router.post("/database/compact", response_model=DatabaseCompactOut)
async def database_compact(admin: User = Depends(require_admin)) -> DatabaseCompactOut:
    """Run the retention job's housekeeping now: statistics, write-ahead log, and a rewrite if one is
    due (#716).

    Admin-only, because it is the one route that can hold the database file. `VACUUM` takes an exclusive
    lock, so this route **declines while anything is in flight** — queued or holding a slot — rather than
    making a request wait out `busy_timeout` for the sake of disk space: `reason` says
    `traffic_in_flight` with both counts, and a retry later is the answer. It also declines when the
    space the database has freed is too small to be worth copying it for (`nothing_worth_reclaiming`
    with `free_bytes`), and while another connection still holds the write-ahead log open
    (`readers_open`). The first two are the ordinary answers on a database that has not been pruned
    since it was last rewritten.

    What it always does is `PRAGMA optimize` and the log fold, neither of which needs the lock: the
    statistics are what makes the planner's choices track the traffic the fleet actually sends, and the
    `-wal` file is the other thing that grows during a busy week.

    A rewrite is safe to run at any time and never changes a row; it is slow on a large file, so run it
    out of hours. `db_vacuum_interval_s` is the same job on a schedule, and `0` there means this route is
    the only way to reach it.
    """
    optimised = await optimise_database()
    wal = await truncate_wal()
    result = await compact_database()
    return DatabaseCompactOut(**result, optimised=bool(optimised.get("ran")), wal=wal)


# --------------------------------------------------------------------------- browser sessions (#247)
@router.get("/session-epoch", response_model=SessionEpochOut)
async def session_epoch_read(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> SessionEpochOut:
    """The current browser-session epoch (#247).

    An integer, not a credential. A session cookie whose epoch is not this value is refused even
    when its signature is valid, so it is the number to compare against after a sign-out.
    """
    return SessionEpochOut(epoch=await current_epoch(db))


@router.post("/session-epoch", response_model=SessionEpochBumped)
async def session_epoch_bump(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> SessionEpochBumped:
    """Sign every browser out by raising the session epoch (#247).

    This is the step a `session_secret` rotation needs when the old secret stays accepted for
    decryption, and the only lever when the old secret is gone: cookies the process can still
    verify are refused by epoch mismatch instead. Client keys, admin API tokens and tunnel agent
    connections are separate credentials and are not touched — including the caller's own, which
    is why this answers rather than redirecting.
    """
    epoch = await bump_session_epoch(db)
    return SessionEpochBumped(epoch=epoch, browsers_signed_out=True)


# --------------------------------------------------------------------------- dispatch pins (#394)
@router.get("/pins", response_model=PinTableStatus)
async def pin_table_status(admin: User = Depends(require_admin)) -> PinTableStatus:
    """What the dispatch pin table holds right now — the read that makes a contaminated run visible.

    #394 measured the failure this route exists to catch: a routing A/B where both arms share one
    client key is not an A/B, because arm 1's dispatch pins that key to the server it landed on and
    the pin jumps the same server to the front of arm 2's candidate list for `pin_ttl_s`. The
    control arm silently repeats the experiment arm. The panel showed the pin per request after the
    fact; nothing could inspect the table, so the contamination was only discoverable from the
    ledger afterwards, by someone who already knew to look.

    A pin is keyed on `(conversation_id, requested-model)` (#868), so a caller who wants to know whether
    *their* comparison is contaminated reads their conversation id — the same value their own rows carry in
    `requestlog.conversation_id` — and their model string out of `pins`, which is why the list carries the
    id rather than only a count. #394's specific failure is gone by that re-key: two arms under one client
    key are two conversations, and two conversations hold two pins, so arm 1 no longer pins arm 2's answer.
    Repeating the **same** messages through two arms is still one conversation and still one pin, so the
    read is worth taking before treating two runs as independent. `pending` is reported beside `live`
    because of #396: a pin whose row the background writer has not flushed yet is still a pin
    routing will honour, so a run that clears pins and reads only the table's rows would conclude
    it is clean while its pins are still in the queue.

    `ttl_s` is the current `pin_ttl_s`: the wait that would clear a pin by itself. Read it rather
    than assuming 600 — it is a setting, and the answer to "do I mint a fresh key per arm or wait"
    depends on it.

    `writes_held` (#643) counts the pin writes this process refused because a flip window was still
    running on that pair. It answers the question the ledger cannot: `pin_flip_cooldown_s` reports its
    verdicts from `RequestLog.flip_verdict`, but a held write is not a refusal and writes no row of its
    own — the request was served, and the only event is a pin that stayed where it was. So the number
    that says whether the limit is actually reducing churn, rather than merely describing it, is here
    and nowhere else. It is a process figure, not a window: it counts since the router came up, and
    `POST /pins/clear` does not reset it (clearing pins is not restarting the measurement).
    """
    from ..config import get_settings

    preview = pin_table.preview()
    return PinTableStatus(
        ttl_s=get_settings().pin_ttl_s,
        live=preview.live,
        pending=preview.pending,
        pins=[PinEntryOut(conversation_id=p.conversation_id, model=p.model, server_id=p.server_id,
                          expires_in_s=p.expires_in_s) for p in preview.pins],
        truncated=preview.truncated,
        writes_held=pin_writes_held(),
    )


@router.post("/pins/clear", response_model=PinsCleared)
async def pin_table_clear(admin: User = Depends(require_admin)) -> PinsCleared:
    """Drop every dispatch pin — from routing's memory, from the queue, and from the table.

    The reset a routing A/B needs between arms (#394), and deliberately global: a pin is a
    preference, never a constraint (§6.4), so the whole cost of dropping one is that the next
    request on that pair is ordered by the ranking instead of by affinity. That is what makes an
    unscoped drop safe to offer an operator — and what makes it safe to *want*, since a stale pin
    is exactly the thing that silently repeats an experiment arm.

    All three stores are cleared because `clear` alone would not clear the last one: the rows
    survive a memory reset, and `load` at startup re-adopts them, so an operator who cleared pins
    and restarted would get the pins straight back. The queue is dropped with the memory for the
    same reason #396 gives for `invalidate_server` — a row still waiting to be written is a pin
    that has not happened yet, and it is what would put them back.
    """
    preview = pin_table.preview()
    cleared_live, cleared_pending = preview.live, preview.pending
    pin_table.clear()
    return PinsCleared(
        cleared_live=cleared_live,
        cleared_pending=cleared_pending,
        deleted_rows=await pin_table.clear_persisted(),
    )


# --------------------------------------------------------------------------- config import/export (§10.2)
@router.get("/config")
async def export_config(
    format: str = Query(
        default="json",
        description="`json` (default) or `yaml`. `yml` is accepted as a spelling of `yaml`; "
        "any other value is refused rather than answered as JSON (#659).",
        json_schema_extra={"enum": ["json", "yaml", "yml"]},
    ),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
):
    """Export the declarative config surface — as JSON, or YAML with ``?format=yaml`` (admin only).

    The document carries `version`, the runtime `settings` overrides, `servers`, `virtual_profiles`,
    `model_costs` and `model_capabilities`. Version 2 (#253) gives a price its server: `model_costs`
    entries are per `(server, model)`, so two hosts of one model id keep their own numbers. It is
    deliberately **not** a backup and carries no secrets: no tunnel tokens, upstream engine keys,
    client keys, admin tokens, passwords, request history or discovered-model rows. Recovering those is
    a database file restore, which is its own procedure with its own preflight (#287,
    `docs/deployment.md` §8) — this document cannot do it and is not a substitute for it. Tombstoned servers
    and profiles are excluded so an export-then-import round trip cannot resurrect something that was
    deleted, and a price on a tombstoned row or a deleted server is excluded with it (#229). Two fields
    are for the reader only: a profile's `owner` and `share_scope` are written here and ignored on
    import, and an imported profile belongs to the account that runs the import (§6).
    """
    cfg = await build_config(db)
    fmt = _config_format(format)
    if fmt == "yaml":
        return Response(content=yaml.safe_dump(cfg, sort_keys=False), media_type="application/x-yaml")
    return cfg


@router.post("/config")
async def import_config(
    request: Request,
    format: str = Query(
        default="json",
        description="`json` (default) or `yaml`, choosing the parser the body gets. `yml` is accepted "
        "as a spelling of `yaml`; any other value is refused before the body is read (#659).",
        json_schema_extra={"enum": ["json", "yaml", "yml"]},
    ),
    acknowledge_posture: bool = False,
    restore: bool = False,
    admin: User = Depends(require_admin),
) -> dict:
    """Apply a config document: additive, idempotent, and never destructive (admin only).

    Send the ``GET /config`` shape as the body, or YAML with ``?format=yaml``; a body that does not
    parse, or that is not an object, is 422 rather than a partial apply. Missing entries are created
    and existing ones updated on the fields the document names — nothing is deleted, and a field the
    document omits is left alone, so re-importing the same document is a no-op. Three behaviours to
    know before trusting an import (§6): a tunnel token is minted **only when a server row is
    created**, never on an update, so re-importing cannot silently cut a connected agent (and
    exports never carry one); a profile created here belongs to the importing account whatever
    `owner` names and is shared as its entry says, while an entry matching a profile that already
    exists may narrow that pool's sharing and never widen it (#26); a profile entry applies
    ``strategy`` and ``entries`` only when it names them, so an entry written to change a pool's
    sharing cannot empty it, and ``entries: []`` clears it on purpose (#301); and an import-created
    server defaults `max_concurrent` to 8, where ``POST /servers`` defaults it to 1. On a server the
    caller does not own, #243's reduce-only rule is applied field by field: a field outside that
    bound is logged as `config_server_field_skipped` and skipped while the rest of the entry still
    applies, so an exported fleet stays re-importable. Answers per-section counters — `settings`,
    `servers_created`, `servers_updated`, `servers_skipped`, `profiles_created`,
    `profiles_updated`, `costs_updated`, `costs_skipped`, `capabilities_updated`,
    `capabilities_skipped`, `posture_applied`, `posture_skipped`, `posture_changed`,
    `restore_applied`, `restore_rows`. A skipped price entry names a server this instance does not
    have, a model no engine has advertised onto it yet
    (#253), or a server this account does not own (#243 —
    a price is the server owner's to set, and this route is otherwise a door around that rule):
    re-import once the fleet is online, with the owning account running the import.

    **The document carries security posture (#279).** `GET /config` exports the runtime settings this
    router runs with, including `cookie_secure`, `allow_private_engine_urls` and
    `trusted_proxy_cidrs`, so an export is a statement about the box it came from and importing one
    onto a hardened box would take its protections off in a call that answers 200. Such a laxing move
    is therefore **refused**: the row is skipped, counted as `posture_skipped`, and logged as
    `config_posture_skipped` naming the key, its current value and the value proposed — while the
    rest of the document applies, as every other refusal here does. Tightening a key
    (`cookie_secure=true`, `allow_private_engine_urls=false`, `trusted_proxy_cidrs` empty or shorter
    than this box's list — #443) is never refused, and a key whose value already matches is a no-op.
    To apply a loosening deliberately, acknowledge it **on the call** —
    `?acknowledge_posture=true`, beside `format` — not inside the document, so the permission never
    travels with the artifact it loosens. The forced path applies the rows, returns
    `posture_applied` and `posture_changed` (each key with its old and new value), logs
    `config_posture_changed`, and emits a `config_posture_changed` notification event.

    **A stored credential is neither exported nor imported (#325).** `notify_gotify_token` is dropped
    from `GET /config`'s `settings` section rather than masked, so neither the value nor #247's
    ciphertext rides a file an operator may commit or copy onto another host — and masking it would
    make the export un-reimportable, because a document naming that key is refused outright. That
    refusal is whole, not row-by-row: `POST /config` answers 422 with the sentence saying where the
    value belongs and applies nothing at all. There is no acknowledgement for it, unlike posture: a
    credential is written on the Settings page or through ``PUT /settings``, where it is encrypted on
    the way in and masked on the way out.

    **Restoring a backup across the owner boundary: `?restore=true` (#286).** An import that obeys
    #243's reduce-only rule cannot put a broken configuration back — a foreign server's raised
    `max_concurrent`, revealed hidden model, opened nested-router gate, preferred node and **price**
    are exactly the fields a restore has to write, and a restore that skipped them would leave the
    broken half of the fleet broken. `restore=true` lifts that gate for servers the caller does not
    own, and nothing else. It is a query parameter rather than a document field, as `format` and
    `acknowledge_posture` are, so the permission never travels inside the artifact it loosens. It does
    **not** imply `acknowledge_posture`: a restore is not a licence to take `cookie_secure`,
    `allow_private_engine_urls` or `trusted_proxy_cidrs` off their protected value, and an operator who
    means both says both. It writes no secret an export never carried — no engine URL, no engine key, no
    tunnel token minted or cleared on an update, no client key — and it still refuses a widening share
    scope (#141), an unknown server, and a model no engine has advertised onto a server yet.

    Because it is a door around an ownership rule, it is loud in three places: every foreign row it
    writes records itself in that server's history with `source=config_restore` (#285) so the owner's
    trail reads "restored from a config document" rather than an unexplained raise, each owner gets
    `server_edited_by_admin` as #243 D requires, and the response reports `restore_applied` with
    `restore_rows` — one entry per recorded row, naming the server, whether it is a server field, a
    price or a capability overlay, and the same sentences the owner reads. One `config_import_restore_applied`
    warning line names the actor, the number of foreign servers moved and the number of price rows.
    """
    # #258: the document used to be read without any bound and handed straight to `yaml.safe_load`,
    # which is where size actually costs CPU and memory. An admin sent it, so this is hygiene rather
    # than a door — but a YAML bomb is still an out-of-memory router, and §7's proxy cap says nothing
    # about this route. Refused before the read, on the caller's own ceiling for admin documents.
    cfg = await _read_config_document(request, format)
    try:
        return await apply_config(
            cfg, admin_id=admin.id, acknowledge_posture=acknowledge_posture, restore=restore
        )
    except ConfigRefusal as exc:
        # #325: the document named a stored credential. The refusal is the whole document — nothing
        # applied — and the detail says where that value belongs instead.
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _config_format(value: str) -> str:
    """The canonical `?format=` name, or a 422 naming the value the caller actually sent (#659).

    The refusal wording follows #463's rule for a value outside a small accepted table — name the
    value, name the set — rather than FastAPI's pattern rejection, which answers with its
    validation-error array. The value is quoted with `!r` and is never echoed into a later message:
    this function is where the unvalidated string stops being a string and becomes one of two words.
    """
    try:
        return parse_config_format(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


async def _read_config_document(request: Request, format: str) -> dict[str, Any]:
    """Parse a posted config document, refusing an oversized one before it is read (#258).

    Shared by the admin route and the scoped one (#336) so the two caps cannot drift: the same
    announced-or-actual 413 and the same 422 for a body that is not an object apply to a document an
    ordinary account posts, and a document is a document whichever route carries it.
    """
    # The parameter is checked before the body is read, which is what keeps #659's Face 2 dead: the
    # format decides which parser the body gets, so an unrecognised spelling has to be refused before
    # anything is parsed rather than producing a parse error blamed on the caller's document.
    fmt = _config_format(format)
    if body_too_large(request):
        raise HTTPException(
            status_code=413,
            detail=f"Config document exceeds the {human_body_limit(MAX_ADMIN_BODY_BYTES)} import limit",
        )
    raw = await request.body()
    if len(raw) > MAX_ADMIN_BODY_BYTES:
        # Belt, not the working check (#953): the floor reads this route's body and refuses anything over
        # the ceiling before the handler runs, so `raw` cannot reach here oversized — unless a deployment
        # mounts the app without the middleware, which is why the line stays.
        raise HTTPException(
            status_code=413,
            detail=f"Config document exceeds the {human_body_limit(MAX_ADMIN_BODY_BYTES)} import limit",
        )
    try:
        cfg = yaml.safe_load(raw) if fmt == "yaml" else json.loads(raw)
    except Exception as exc:
        # Names the format the router actually used, and only that: `format` itself is unvalidated
        # input, and interpolating it echoed the caller's own string — 500 characters of it, measured —
        # into the error body (#659's Face 3). `fmt` is one of two words by construction.
        raise HTTPException(status_code=422, detail=f"Invalid {fmt} config: {exc}") from exc
    if not isinstance(cfg, dict):
        raise HTTPException(status_code=422, detail="Config document must be an object")
    # The same 422 one level down (#656): a named section that is not the shape `GET /config` writes.
    # Checked here rather than in each applier because that is where the two routes already agree —
    # #258's size cap and this object check are both shared rather than restated — and because the
    # failure modes it prevents are unlike each other. A list where `settings` wanted an object raises
    # `AttributeError` inside `_apply_settings` and the route answers 500; a dict where `servers`
    # wanted a list iterates its keys, misses every entry's isinstance guard, and answers 200 while
    # importing nothing. Both are this router refusing to tell the caller what it received.
    refusal = section_shape_refusal(cfg)
    if refusal is not None:
        raise HTTPException(status_code=422, detail=refusal)
    # And one level down again (#658): a well-shaped entry whose value no applier could parse. Same
    # reason the shapes are checked here — both routes pass this door, and the refusal has to precede
    # any apply, because the appliers commit per entry. Without it `node_type: gpu` answered 500 with
    # the entries before it already written, breaking the promise this docstring makes about 422.
    refusal = entry_value_refusal(cfg)
    if refusal is not None:
        raise HTTPException(status_code=422, detail=refusal)
    return cfg


# --------------------------------------------------------------------------- scoped config (§10.2, #336)
@router.get("/config/account")
async def export_account_config(
    format: str = Query(
        default="json",
        description="`json` (default) or `yaml`. `yml` is accepted as a spelling of `yaml`; "
        "any other value is refused rather than answered as JSON (#659).",
        json_schema_extra={"enum": ["json", "yaml", "yml"]},
    ),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
):
    """Export **this account's** config rows — the scoped sibling of `GET /config` (#336).

    The same document shape, minus three things: the `settings` section, every row the caller does not
    own, and nothing weaker. `scoped: true` is how a reader tells the two apart, and `settings` is
    **absent** rather than `{}` because an empty section reads to anyone trusting a round trip as
    "clear the overrides" — instance settings (queue behaviour, the instance name, the posture keys,
    every other runtime key) are admin-only in every shape, which is today's rule written down rather
    than a new one. A server shared *with* the caller but owned by somebody else is not in the
    document, and neither is a price on it: prices belong to the server's owner (#243).

    The exclusions an admin export already makes carry over unchanged — no tunnel tokens, upstream
    engine keys, client keys, admin tokens, passwords, request history or discovered-model rows, and
    no tombstoned servers or profiles (#168 gap 2, #229), so a round trip cannot resurrect a deletion.
    This is configuration, not a backup (#287).

    `?format=yaml` answers the same document as text. A **deactivated** account may still read it:
    `require_user`, not `require_active_account` (#356's rule for read routes — suspension costs an
    account its work and its authority, not its own records).
    """
    cfg = await build_config(db, owner_id=user.id)
    fmt = _config_format(format)
    if fmt == "yaml":
        return Response(content=yaml.safe_dump(cfg, sort_keys=False),
                        media_type="application/x-yaml")
    return cfg


@router.post("/config/account")
async def import_account_config(
    request: Request,
    format: str = Query(
        default="json",
        description="`json` (default) or `yaml`, choosing the parser the body gets. `yml` is accepted "
        "as a spelling of `yaml`; any other value is refused before the body is read (#659).",
        json_schema_extra={"enum": ["json", "yaml", "yml"]},
    ),
    acknowledge_posture: bool = False,
    restore: bool = False,
    user: User = Depends(require_active_account),
) -> dict:
    """Apply a config document on **the caller's own rows only** (#336).

    Additive, idempotent and never destructive, with every entry-level behaviour of the admin route
    unchanged: a field the document omits is left alone, a tunnel token is minted only when a server
    row is **created**, a profile entry applies `strategy` and `entries` only when it names them
    (#301), an import-created server defaults `max_concurrent` to 8 where `POST /servers` defaults it
    to 1, and an applied row records itself in that row's edit history (#285) — the same appliers run,
    with the caller as the actor. What an owner may do to their own machine here is what they can do
    one object at a time: raise their own `max_concurrent`, reveal their own hidden models, reprice
    their own models. #243's reduce-only rule is an admin acting on somebody else's server, so it is
    not in play on this route at all. `require_active_account` is the gate (#292): a suspended account
    keeps the read above and loses this write, and a token minted with `user_id` acts as that account
    here — one account's rows, never the instance's.

    Three refusals, each reported rather than silently applied:

    * **the `settings` section, whole** — refused rather than filtered key by key, because instance
      settings stay admin-only and a filtered section would apply the tuning rows.
      `settings_skipped` and `settings_keys` say what arrived; posture keys among them are counted as
      `posture_skipped` (#279's counter keeps meaning "a posture row this call refused").
    * **rows another account owns**, entry by entry — `foreign_rows_skipped` and `foreign_rows`,
      naming each refused entry as the document wrote it while the rest applies (#243's precedent,
      chosen over a 403 so an exported document stays re-importable).
    * **both permission flags.** `restore` (#286) exists to cross the owner boundary, and on a route
      that has no boundary to cross it reports `restore_skipped` instead of doing nothing in silence;
      `acknowledge_posture` has nothing left to acknowledge once settings are refused and reports
      `posture_ack_skipped`.

    Every scoped answer carries these counters, including one that refused nothing: `0` means "nothing
    was refused this way", not "this router does not say". The 2 MiB document cap (#258) and the 422
    for a body that is not an object are the admin route's, shared rather than restated.
    """
    cfg = await _read_config_document(request, format)
    return await apply_scoped_config(
        cfg, user_id=user.id, acknowledge_posture=acknowledge_posture, restore=restore
    )
