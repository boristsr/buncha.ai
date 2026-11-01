"""Users REST API (§10.1, §10.4): admin CRUD over accounts and pending signup requests.

Admins can create accounts directly (bypassing invite codes), toggle the admin flag,
deactivate/reactivate (a deactivation stops the account's servers from routing by consulting the
owner's state rather than writing to them, #142 refined by #292), reset a password, and soft-delete
(deactivate + anonymize, which revokes the user's keys and tombstones their servers so analytics
history survives).
Signup requests that arrived without an invite code are approved (creating the account)
or denied here.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import func
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..auth.deps import require_admin, require_user
from ..db import session_scope
from ..models import PendingSignup, User, utcnow
from ..schemas.admin import (
    AccountDeletionOut,
    AccountSelfDelete,
    CredentialRevocationOut,
    PendingSignupOut,
    UserCreate,
    UserOut,
    UserUpdate,
)
from ..security import hash_password, verify_password
from .account_lifecycle import SELF_DELETE_REFUSAL, delete_account, set_account_active
from .credential_revocation import invalidate_credentials, revocation_history
from .name_checks import email_taken, username_taken

router = APIRouter(prefix="/admin/api/v1/users", tags=["admin-users"])


def _to_out(user: User) -> UserOut:
    return UserOut(
        id=user.id, username=user.username, email=user.email,
        is_admin=user.is_admin, is_active=user.is_active, created_at=user.created_at,
        deleted=user.deleted_at is not None,
    )


async def _ensure_not_last_admin(db: AsyncSession, target: User) -> None:
    """Refuse an action that would leave the system with no active admin (§10.4 lockout)."""
    count = await db.scalar(
        select(func.count()).select_from(User).where(
            User.is_admin == True, User.is_active == True  # noqa: E712
        )
    )
    if target.is_admin and target.is_active and (count or 0) <= 1:
        raise HTTPException(status_code=409, detail="Cannot remove the last active admin")


# --------------------------------------------------------------------------- pending signups (§10.4)
# Declared before /{user_id} so "pending" is not parsed as an int path param.
@router.get("/pending", response_model=list[PendingSignupOut])
async def list_pending(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> list[PendingSignupOut]:
    """Sign-up requests waiting for a decision, oldest first (admin only).

    These are accounts that asked to join while the signup gate was closed — `allow_public_signup` off,
    or `signup_auto_approve` off (#10.4). Each row carries only the id, username, email and when it was
    requested: the applicant's password stays a hash on the row and is never returned, which is what
    makes `POST /pending/{id}/approve` enough to hand them an account they can sign straight into. An
    empty list means nobody is queued — decide with `approve` or `deny`, and both consume the row.
    """
    rows = (await db.exec(select(PendingSignup).order_by(PendingSignup.requested_at))).all()
    return [
        PendingSignupOut(id=r.id, username=r.username, email=r.email, requested_at=r.requested_at)
        for r in rows
    ]


@router.post("/pending/{pending_id}/approve", response_model=UserOut)
async def approve_pending(
    pending_id: int,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> UserOut:
    """Turn a queued sign-up request into a live account (admin only).

    The account is created with the username, email and password the applicant submitted — so they sign
    in with the credential they already have, and nothing has to be emailed or reset; this response
    carries no credential back. The new account is an ordinary user (`is_admin` false; grant
    admin with `PATCH /users/{id}`), active immediately, able to register servers and mint client keys at
    once. The pending row is consumed, so approving twice cannot happen: the second call 404s, as does an
    unknown id. 409 if the username has meanwhile been claimed by a live account, leaving the request
    queued rather than half-created.
    """
    pending = await db.get(PendingSignup, pending_id)
    if pending is None:
        raise HTTPException(status_code=404, detail="Pending request not found")
    if await username_taken(db, pending.username):
        raise HTTPException(status_code=409, detail="That username is already taken")
    user = User(
        username=pending.username, email=pending.email,
        password_hash=pending.password_hash, is_admin=False,
    )
    db.add(user)
    await db.delete(pending)
    await db.commit()
    await db.refresh(user)
    return _to_out(user)


@router.delete("/pending/{pending_id}", status_code=204)
async def deny_pending(
    pending_id: int,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    """Reject a queued sign-up request (admin only, 204).

    The row is discarded, not tombstoned: no account is created, nothing is attributed to an applicant,
    and the request is simply gone. An unknown or already-decided id answers 404, which covers both
    outcomes — approve and deny consume the same row. A rejected applicant is contacted by nobody: there
    is no account to notify, only the sign-up page they came from, and asking again means signing up
    afresh under whatever gate is set then.
    """
    pending = await db.get(PendingSignup, pending_id)
    if pending is None:
        raise HTTPException(status_code=404, detail="Pending request not found")
    await db.delete(pending)
    await db.commit()
    return Response(status_code=204)


# --------------------------------------------------------------------------- users CRUD
@router.get("", response_model=list[UserOut])
async def list_users(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
    deleted: str = Query("all", pattern="^(all|active|deleted)$"),
) -> list[UserOut]:
    """Every account, in id order (admin only).

    `?deleted=all|active|deleted` filters on the tombstone; `all` is the default, so an account that was
    deleted still appears — renamed to its `deleted-<id>-…` tombstone handle with `deleted: true`, which
    is what lets an operator see that history attributed to an account has an account behind it. Admins
    see every account; this route is admin-only, so an ordinary user has no view of the roster and cannot
    enumerate who else is on the router. Each row is the account's identity and state — id, username,
    email, `is_admin`, `is_active`, created_at — and no credential material: password hashes are never
    readable through any surface.
    """
    stmt = select(User).order_by(User.id)
    if deleted == "active":
        stmt = stmt.where(User.deleted_at.is_(None))
    elif deleted == "deleted":
        stmt = stmt.where(User.deleted_at.is_not(None))
    rows = (await db.exec(stmt)).all()
    return [_to_out(u) for u in rows]


@router.post("", response_model=UserOut, status_code=201)
async def create_user(
    payload: UserCreate,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> UserOut:
    """Create an account directly, bypassing invite codes and the signup queue (admin only, 201).

    The way to add an operator or a colleague without handing them a code: the account is active on
    creation, so it can sign in, register servers and mint client keys immediately. `username` and
    `password` are checked by the same rule bootstrap, the sign-up page and the admin form apply
    (#237, #246) — a violation is a 422 that quotes the shared wording, not a half-made account — and a
    username that a live account already holds, or an email already registered, is 409. Names matter
    beyond this call: a server cannot take an account's username, because `<username>/<profile>` and
    `<server>/<model>` share one prefix namespace (#207). `is_admin: true` grants the whole admin
    surface; #141 gives admins their authority over other people's servers, bounded by #243. The password
    is hashed and never returned.
    """
    username = payload.username.strip()
    if await username_taken(db, username):
        raise HTTPException(status_code=409, detail="Username already exists")
    if payload.email and await email_taken(db, payload.email):
        raise HTTPException(status_code=409, detail="That email is already registered")
    user = User(
        username=username,
        email=payload.email,
        password_hash=hash_password(payload.password),
        is_admin=payload.is_admin,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return _to_out(user)


@router.get("/{user_id}", response_model=UserOut)
async def get_user(
    user_id: int,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> UserOut:
    """One account by id (admin only) — including a deleted one, badged `deleted: true`.

    A tombstoned account still answers here with its anonymized handle, so a `user_id` found in the
    request history can be resolved after the fact; only an id with no row answers 404. `is_active`
    distinguishes a deactivated account — whose credentials stop authenticating and whose servers are
    forced out of routing (#142) — from a deleted one. No credential material is exposed on any read:
    password hashes are never returned.
    """
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return _to_out(user)


@router.patch("/{user_id}", response_model=UserOut)
async def update_user(
    user_id: int,
    payload: UserUpdate,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> UserOut:
    """Change an account: its email, admin flag, active flag, or reset its password (admin only).

    Partial — only the fields you send are touched — and 410 once the account is deleted. The username is
    not editable: it is the namespace key that `<username>/<profile>` ids are addressed by (#207), so
    renaming an account would break what its clients send. An email another live account already holds is
    409. `password` applies the same strength rule as creation (#237), takes effect on the next sign-in,
    and **signs that account's browsers out** (#276): cookies issued before the reset are refused from
    their next request, which is what makes a reset the evict-the-attacker step. Nothing about the
    previous credential is reported. Bearer credentials stop only if you ask: `require_reauthentication`
    (#288) retires every admin API token and client key that account issued before this moment, and the
    response says how many of each — an inference client cannot re-login itself, so a routine reset must
    not stop one. When the account is somebody else's, the act is recorded and the owner is notified
    (#243's rule for an administrator's blast radius); read it back at `GET /users/{id}/edits`.

    Two refusals protect the router from itself: clearing `is_admin` or `is_active` on the only active
    admin is 409, because a router nobody can administer cannot be operated (§10.4). Deactivating is a
    consequence rather than a label — the account's servers leave routing and its client keys stop
    authenticating immediately, with the process-local key cache flushed instead of left to age out
    (#168 gap 4; only the acting worker's cache, so other workers are bounded by the lookup TTL) — but
    **no server row is written** (#292). Routing consults the owner's state instead, so reactivating
    the account brings back exactly the servers its owner had enabled and leaves the ones they
    switched off alone; enabling a server while its owner is still inactive stays refused (#194). The
    account keeps signing in and administering its own objects while suspended — see `docs/security.md`
    for what a suspension stops and what it does not. When the account is somebody else's, the stop is
    recorded and announced the same way a revocation is (#243 D).
    """
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    if user.deleted_at is not None:
        raise HTTPException(status_code=410, detail="User has been deleted")
    if payload.email is not None and payload.email != user.email:
        if payload.email and await email_taken(db, payload.email, exclude_id=user.id):
            raise HTTPException(status_code=409, detail="That email is already registered")
        user.email = payload.email
    if payload.is_admin is not None and payload.is_admin != user.is_admin:
        if not payload.is_admin:
            await _ensure_not_last_admin(db, user)
        user.is_admin = payload.is_admin
    if payload.is_active is not None and payload.is_active != user.is_active:
        if not payload.is_active:
            await _ensure_not_last_admin(db, user)
        # #292: the fleet follows the flag as a *gate*, not as a write. Nothing here flips on the
        # account's servers any more — eligibility refuses to route a server whose owner is
        # inactive, so a reactivation restores exactly the servers its owner had enabled and leaves
        # the ones they switched off alone. `set_account_active` also flushes the key cache, applies
        # #276's session stamp on a reactivation, and records plus announces a foreign act — the
        # panel's toggle calls the same function, so both surfaces do all of it identically.
        await set_account_active(db, user, admin, active=payload.is_active)
    if payload.password:
        user.password_hash = hash_password(payload.password)
        # #276: a reset is the evict-the-attacker path, so it signs the account's browsers out at
        # the same moment. An administrator resetting somebody else's password is deliberately not
        # required to warn the owner first: the only consequence of *this* half is that the owner has
        # to sign in again. The bearer half below is the one with a blast radius, and it announces
        # itself (#243).
        user.sessions_invalidated_at = utcnow()
    elif payload.require_reauthentication:
        # A caller that sent the flag expects credentials to stop. Answering 200 while retiring
        # nothing would leave it believing an agent's token or a fleet of inference keys was dead.
        raise HTTPException(
            status_code=422,
            detail="require_reauthentication applies to a password reset; send `password` as well.",
        )
    db.add(user)
    await db.commit()

    counts: tuple[int, int] | None = None
    if payload.password and payload.require_reauthentication:
        # #288. `actor=admin` records and notifies only when this is a foreign account; resetting your
        # own password has nobody to announce it to. The key cache is flushed inside, because keys
        # resolve through a ≤60 s cache and a ticked box that still serves a client reads as a failed
        # revocation (#168's pattern; other workers stay bounded by the TTL, §13).
        counts = await invalidate_credentials(db, user, actor=admin)
    await db.refresh(user)
    out = _to_out(user)
    if counts is not None:
        out.tokens_invalidated, out.keys_invalidated = counts
    return out


@router.get("/{user_id}/edits", response_model=list[CredentialRevocationOut])
async def user_edits(
    user_id: int,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> list[CredentialRevocationOut]:
    """The recorded administrator acts on an account, newest first (#288, widened by #292; admin only).

    An administrator stopping another account's tokens and keys is an act that breaks that account's
    scripts, so it has to be readable after the fact — the notification is a channel the owner may
    have switched off, and the account's own Profile page shows only the latest one. Rows name the
    actor as their username at the time of the act and carry the counts, never credential material.
    #292 added two more kinds of row, because suspending an account stops its whole fleet the same way
    a revocation stops its clients: `kind` says which act each row is, and a row written before that
    column existed says "act not recorded" rather than being read as one or the other (#66).
    A tombstoned account still answers, because the history outlives the account. An empty list means
    nobody ever acted on this account from outside it: the ordinary case.
    """
    rows = await revocation_history(db, user_id)
    return [CredentialRevocationOut(**row) for row in rows]


@router.delete("/{user_id}", status_code=204)
async def delete_user(
    user_id: int,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(session_scope),
) -> Response:
    """Delete an account: deactivate and anonymize it, keeping its history (admin only, 204).

    Nothing is hard-deleted. The row survives with `deleted_at` stamped, so request history keeps its
    attribution, while the account becomes unusable: a unique tombstone username, email cleared, a
    password hash that can never verify, and the admin and active flags cleared. Its client keys are
    revoked rather than deleted (per-key stats survive, and the key cache is flushed), its servers and
    virtual profiles are tombstoned with their grant rows dropped, and access it held on other people's
    servers and profiles is removed (#168). Their agents' live sockets close at once, because a
    tombstoned server's token is gone and its reconnect is refused (#168 gap 1). Admin API tokens stay on
    the row but go inert — the auth layer refuses any credential for a *deleted* account (#292 makes
    `deleted_at` the inert rule, because a merely suspended account keeps signing in).

    Refused: 400 for your own account — that act has its own route now,
    `POST /users/me/delete`, which re-checks the password rather than trusting an admin token (#294);
    410 for one already deleted; 409 for the last active admin. Deleting an account takes a whole fleet
    out of routing at once, which is the consequence #142's "no user, no server" rule intends. The
    per-server audit trail (#243 D) records edits and deletions made through the server routes, and the
    cascade now writes one `source=cascade` row per machine it tombstones (#299) so a server's own trail
    does not read as untouched at the moment it lost its engine secrets and its routes; `delete_account`
    adds the `account_deleted` row on the account, which is what explains the disappearance to a grantee
    and to the account's own history.
    """
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    if user.id == admin.id:
        raise HTTPException(
            status_code=400,
            detail="Cannot delete your own account here; erase it with "
                   "POST /admin/api/v1/users/me/delete, which re-checks your password (#294).",
        )
    if user.deleted_at is not None:
        raise HTTPException(status_code=410, detail="User has already been deleted")
    await _ensure_not_last_admin(db, user)
    await delete_account(db, user, admin)
    return Response(status_code=204)


@router.post("/me/delete", response_model=AccountDeletionOut)
async def delete_own_account(
    payload: AccountSelfDelete,
    user: User = Depends(require_user),
    db: AsyncSession = Depends(session_scope),
) -> AccountDeletionOut:
    """Erase the calling account: the same cascade an administrator runs, plus a password re-check (#294).

    This is the privacy path — an account can remove its own identity from the router without asking
    anybody, and a *suspended* account can reach it too, which is #292's whole reason for letting a
    disabled account sign in. The route therefore depends on `require_user`, not `require_admin` and
    not `require_active_account`: a suspension stops an account from creating things, and erasing
    itself is not creating a thing. An admin token, a session cookie or a suspended admin's token all
    reach it, and all erase only the account that credential belongs to — `/me` is the caller, so there
    is no way to delete somebody else through here, whatever privilege the caller holds elsewhere.

    The password is required and re-verified before anything runs. A bearer credential is the account's
    *access*, and the act is irreversible: an erased account cannot undo it, so access alone is not
    proof the person holding it wants this. A blank or wrong password answers the same 400 as the
    other, so the route cannot be probed for whether the account has a usable password (#261's
    constant-cost rule applies to the check itself — `verify_password` runs on the caller's own row and
    says nothing about any other account).

    Refused: 401 with no credential, 400 when the password does not match, 409 for the last active
    admin (a sole admin erasing itself would strand the deployment with nobody who can administer it),
    410 if the account is already deleted. Nothing is written on a refusal. On success the cascade runs
    unchanged (#168): keys revoked, servers, profiles and grant rows gone from routing, tunnel sockets
    closed, and every credential of the account inert — `deleted_at` is what `auth/deps.py` refuses
    (#292). The caller's own session cookie or token dies with it; this route cannot clear a cookie it
    did not issue, so a browser has to be signed out by the page that performed the act.
    """
    if user.deleted_at is not None:
        raise HTTPException(status_code=410, detail="Account has already been deleted")
    if not payload.password or not verify_password(user.password_hash, payload.password):
        raise HTTPException(status_code=400, detail=SELF_DELETE_REFUSAL)
    await _ensure_not_last_admin(db, user)
    facts = await delete_account(db, user, user)
    return AccountDeletionOut(
        self_service=facts.self_service,
        keys_revoked=facts.keys,
        servers_tombstoned=facts.servers,
        profiles_tombstoned=facts.profiles,
        shared_servers=facts.shared_servers,
    )
