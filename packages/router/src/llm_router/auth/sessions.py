"""Signed-cookie sessions via itsdangerous (§10.1).

HttpOnly, SameSite=Lax, Secure-behind-TLS, 12 h expiry. The cookie value is a
signed, timestamped payload carrying the user id — no server-side session store.
"""
from __future__ import annotations

from fastapi import Response

from ..config import get_settings
from .serializers import session_serializer

SESSION_COOKIE = "lr_session"
SESSION_MAX_AGE = 12 * 3600  # 12 hours


def create_session_token(user_id: int) -> str:
    return session_serializer().dumps({"uid": user_id})


def read_session_cookie(value: str | None) -> int | None:
    if not value:
        return None
    from itsdangerous import BadSignature, SignatureExpired

    try:
        data = session_serializer().loads(value, max_age=SESSION_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
    uid = data.get("uid")
    return int(uid) if uid is not None else None


def set_session_cookie(response: Response, user_id: int) -> None:
    settings = get_settings()
    response.set_cookie(
        SESSION_COOKIE,
        create_session_token(user_id),
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/")
