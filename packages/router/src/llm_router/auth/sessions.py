"""Signed-cookie sessions via itsdangerous (§10.1).

HttpOnly, SameSite=Lax, Secure-behind-TLS, 12 h expiry. The cookie value is a
signed, timestamped payload carrying the user id — no server-side session store.

The payload also carries the session epoch (#247). A cookie whose epoch is not the current one is
refused even when its signature is valid, which is what lets an admin sign every browser out
without changing a secret — and what makes a secret rotation that keeps the old secret accepted
still sign everyone out.
"""
from __future__ import annotations

from fastapi import Response

from ..config import get_settings
from .serializers import session_serializer

SESSION_COOKIE = "lr_session"
SESSION_MAX_AGE = 12 * 3600  # 12 hours


def create_session_token(user_id: int, epoch: int = 0) -> str:
    return session_serializer().dumps({"uid": user_id, "ep": epoch})


async def read_session_cookie(value: str | None, epoch: int) -> int | None:
    """Resolve a session cookie against the epoch this request must present (#247).

    `epoch` is passed in rather than read here so the caller resolves it inside its own already
    open database session: a file-backed SQLite deployment has one writer slot, and a second,
    nested session on the hot request path is how #183's deadlock was produced.
    """
    if not value:
        return None
    from itsdangerous import BadSignature, SignatureExpired

    try:
        data = session_serializer().loads(value, max_age=SESSION_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
    uid = data.get("uid")
    # A cookie from before the epoch existed carries no `ep`, so it is refused: an upgrade that
    # introduces the epoch signs browsers out once, which is the safe direction to fail.
    if int(data.get("ep", -1)) != epoch:
        return None
    return int(uid) if uid is not None else None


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
