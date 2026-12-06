"""CSRF double-submit protection for SSR forms (§10.1).

A random token is stored in a cookie and embedded in every form. On POST the
server compares the cookie to the submitted field. HttpOnly + SameSite=Lax means
a cross-site attacker can neither read the cookie nor know the token.
"""
from __future__ import annotations

import hmac
import secrets

from fastapi import HTTPException, Request, Response

from ..config import get_settings
from .sessions import SESSION_MAX_AGE

CSRF_COOKIE = "lr_csrf"
CSRF_FIELD = "csrf_token"


def get_csrf_token(request: Request) -> str:
    """Return the current CSRF token, generating one if absent (no cookie write)."""
    return request.cookies.get(CSRF_COOKIE) or secrets.token_urlsafe(32)


def set_csrf_cookie(response: Response, token: str) -> None:
    settings = get_settings()
    response.set_cookie(
        CSRF_COOKIE,
        token,
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )


def validate_csrf(request: Request, token: str | None) -> None:
    cookie = request.cookies.get(CSRF_COOKIE)
    if not cookie or not token or not hmac.compare_digest(cookie, token):
        raise HTTPException(status_code=403, detail="CSRF validation failed")
