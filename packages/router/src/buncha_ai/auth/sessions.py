"""Signed-cookie sessions via itsdangerous (§10.1).

HttpOnly, SameSite=Lax, Secure-behind-TLS, 12 h expiry. The cookie value is a
signed, timestamped payload carrying the user id — no server-side session store.

The payload also carries the session epoch (#247). A cookie whose epoch is not the current one is
refused even when its signature is valid, which is what lets an admin sign every browser out
without changing a secret — and what makes a secret rotation that keeps the old secret accepted
still sign everyone out.

And it carries the account's session cut-off (#276): a cookie *issued* before
`user.sessions_invalidated_at` is refused too, which is what makes changing a password evict a
cookie copied before the change. That comparison lives in `auth/deps.py`, where the user row is
already loaded, because this module must not reach for the database on the hot path (#183).
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast

from fastapi import Response
from itsdangerous import BadSignature, SignatureExpired, TimestampSigner

from ..config import get_settings
from .serializers import session_serializer

SESSION_COOKIE = "lr_session"
SESSION_MAX_AGE = 12 * 3600  # 12 hours


def create_session_token(user_id: int, epoch: int = 0) -> str:
    """Issue a session cookie: user id, epoch (#247), and the router's own issue stamp (#276).

    `iat` is written here rather than read from itsdangerous's signature timestamp because that
    stamp is whole seconds: a sign-in landing in the same second as a password change would then
    look exactly as old as the cut-off it is being checked against, and a legitimate new session
    would be refused. One float is all it costs to be precise.
    """
    return session_serializer().dumps({
        "uid": user_id, "ep": epoch, "iat": datetime.now(UTC).timestamp(),
    })


async def read_session_cookie(value: str | None, epoch: int) -> tuple[int, datetime] | None:
    """Resolve a session cookie against the epoch this request must present (#247).

    Returns the user id *and* the moment the cookie was issued, or None when the cookie is not
    usable. The issue stamp is what lets the caller apply the account's session cut-off (#276)
    without this function touching the database.

    `epoch` is passed in rather than read here so the caller resolves it inside its own already
    open database session: a file-backed SQLite deployment has one writer slot, and a second,
    nested session on the hot request path is how #183's deadlock was produced.
    """
    if not value:
        return None
    try:
        # `make_signer()` is annotated as returning the base `Signer`; this serializer is a
        # `URLSafeTimedSerializer`, so the instance really is a `TimestampSigner` and only that
        # variant can hand back the signature's timestamp.
        payload, signed_at = cast(TimestampSigner, session_serializer().make_signer()).unsign(
            value, max_age=SESSION_MAX_AGE, return_timestamp=True)
        data: Any = session_serializer().load_payload(payload)
    except (BadSignature, SignatureExpired):
        return None
    uid = data.get("uid")
    # A cookie from before the epoch existed carries no `ep`, so it is refused: an upgrade that
    # introduces the epoch signs browsers out once, which is the safe direction to fail.
    if int(data.get("ep", -1)) != epoch:
        return None
    if uid is None:
        return None
    # A cookie minted before #276 carries no `iat`, so it falls back to its signature timestamp
    # — whole seconds, and conservative enough for the cookies that predate the column. Refusing
    # them outright would sign every browser out on the upgrade, which #276 has no reason to do.
    issued = data.get("iat")
    issued_at = datetime.fromtimestamp(float(issued), UTC) if issued is not None else signed_at
    return int(uid), issued_at


def set_session_cookie(response: Response, user_id: int, epoch: int = 0) -> None:
    settings = get_settings()
    response.set_cookie(
        SESSION_COOKIE,
        create_session_token(user_id, epoch),
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/")
