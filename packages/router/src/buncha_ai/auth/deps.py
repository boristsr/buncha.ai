"""FastAPI auth dependencies: session cookie or Bearer admin token (§10.2).

The Bearer path is declared as a FastAPI security scheme (``HTTPBearer``) so the
generated OpenAPI schema advertises ``Authorization: Bearer <admin token>`` and AI
agents can self-serve against the admin REST API (#58). It is ``auto_error=False``
so the session-cookie path still works for the browser UI.
"""
from __future__ import annotations

from fastapi import Depends, HTTPException, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..db import session_scope
from ..models import AdminApiToken, User, utcnow
from .account_state import DISABLED_ADMIN_REFUSAL, admin_authority_holds, write_refusal
from .session_epoch import current_epoch
from .sessions import SESSION_COOKIE, read_session_cookie
from .tokens import hash_token

# Advertised in OpenAPI as an HTTP/bearer scheme; auto_error=False keeps the
# session-cookie path usable and lets get_current_user return None (401) itself.
bearer_scheme = HTTPBearer(auto_error=False, description="Admin API token (for AI agents / scripts)")


async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(session_scope),
    credentials: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
) -> User | None:
    # 1) Bearer admin API token (long-lived, for AI agents / scripts).
    if credentials is not None and credentials.credentials:
        raw = credentials.credentials.strip()
        token = (
            await db.exec(
                select(AdminApiToken).where(AdminApiToken.token_hash == hash_token(raw))
            )
        ).first()
        if token is not None:
            # #60: an expired token is treated as invalid — and, like any invalid Bearer
            # header, it does not fall back to the session cookie.
            if token.expires_at is not None and token.expires_at <= utcnow():
                return None
            user = await db.get(User, token.user_id)
            # #288: an opt-in password change retired this account's bearer credentials, and this
            # token was minted before that stamp. Checked before any bookkeeping write, because
            # stamping `last_used_at` on a refused token would put a use in its history that never
            # authenticated. The caller is holding a token that really exists, so naming the reason
            # is not an oracle — and it needs the mint route rather than a mystery, since the
            # credential it is sending is exactly the one that has to be re-minted.
            if user is not None and user.credentials_invalidated_at is not None \
                    and token.created_at <= user.credentials_invalidated_at:
                raise HTTPException(
                    status_code=401,
                    detail="Admin API token retired by a password change. "
                           "Mint a new one with POST /admin/api/v1/tokens, or on the Tokens page "
                           "of the web panel (#347).",
                )
            # #292: a *deactivated* account is a suspension, not an evaporation, so its admin token
            # keeps authenticating — reads and its own object edits — while the create/mint/enable
            # routes refuse it (`auth/account_state.py`). A deleted account still answers None: that
            # is the credential-inert rule `deactivate_user` documents, and the tombstone clears both
            # flags, so spelling `deleted_at` here is defence against a row anonymized without them.
            # Client keys are the exception and keep refusing: they are inference traffic, and a
            # disabled account must not keep running work nobody can see the reason for.
            if user is None or user.deleted_at is not None:
                return None
            token.last_used_at = utcnow()
            db.add(token)
            # #183: commit this #60 bookkeeping write immediately. FastAPI holds this
            # dependency's session open until after the handler returns, and a file-backed
            # SQLite deployment has exactly one writer slot (NullPool + WAL): autoflush has
            # already run this UPDATE on this connection, so any handler that opens its own
            # session — settings_runtime's set/clear_runtime_setting via PUT /settings or
            # POST /config — deadlocks against it until busy_timeout fires (500 "database
            # is locked"). Committing here releases the writer slot before the handler
            # runs; the factory's expire_on_commit=False keeps `token` usable.
            await db.commit()
            return user
        # A Bearer header was present but invalid: do not fall back to the cookie.
        return None

    # 2) Signed session cookie (browser UI).
    epoch = await current_epoch(db)  # #247: a cookie on another epoch is refused, signature or not
    cookie = await read_session_cookie(request.cookies.get(SESSION_COOKIE), epoch)
    if cookie is not None:
        uid, issued_at = cookie
        user = await db.get(User, uid)
        # #292: deactivation no longer refuses the session. The account is suspended from *producing*
        # work, and the pages it needs to see that — and to revoke its own tokens, or delete itself
        # (#294) — are reached through this cookie. Deletion still refuses, and is the reason
        # `deleted_at` is spelled out rather than trusted to the flag deletion also clears.
        if user is not None and user.deleted_at is None:
            # #276: a password change (or a reactivation, which would otherwise revive a cookie
            # issued before the deactivation) stamps a cut-off here, and a cookie issued before it
            # is refused even though its signature is still valid. This is the eviction an operator
            # or a locked-out user expects from rotating a credential. Compared here, not in
            # `read_session_cookie`, because this dependency already holds the user row and the
            # cookie reader must not open a second database session (#183).
            if user.sessions_invalidated_at is not None and issued_at < user.sessions_invalidated_at:
                return None
            return user
    return None


async def require_user(user: User | None = Depends(get_current_user)) -> User:
    if user is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user


async def require_active_account(user: User = Depends(require_user)) -> User:
    """Dependency for the routes that *make* something: 403 for a deactivated account (#292).

    Not ``require_user``, which deliberately keeps answering "who is this" for a deactivated account.
    Every create/mint/re-credential route takes this dependency instead, so a new surface cannot
    forget the gate by authenticating correctly and then writing anyway.
    """
    refusal = write_refusal(user)
    if refusal is not None:
        raise HTTPException(status_code=403, detail=refusal)
    return user


async def require_admin(user: User = Depends(require_user)) -> User:
    # #292: a deactivated account keeps managing its own objects, and that is all it keeps. Admin
    # authority is not one of its objects — it is the router's, and the flag that says the account
    # is suspended has to mean something on the surfaces that act on everybody else's servers,
    # accounts and settings. The last-active-admin guard (`admin/users._ensure_not_last_admin`) is
    # what keeps this from ever being a lockout: someone always holds the re-enable lever.
    #
    # #944 is why this calls the predicate instead of testing the two state columns here: the same
    # rule is asked on the far larger surface that authenticates with `require_user` and then decides
    # with the raw flag (`_get_owned`, the analytics scope, the SSR helpers), and a second spelling of
    # "is this authority live" is how one door suspends an account and another does not. The generic
    # refusal for a non-admin is answered first, so an ordinary account is not told that suspension
    # exists.
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Admin privileges required")
    if not admin_authority_holds(user):
        raise HTTPException(status_code=403, detail=DISABLED_ADMIN_REFUSAL)
    return user
