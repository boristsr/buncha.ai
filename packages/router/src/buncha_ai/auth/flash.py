"""One-shot flash messages via a signed cookie."""
from __future__ import annotations

from fastapi import Request, Response

from ..config import get_settings
from .serializers import flash_serializer

FLASH_COOKIE = "lr_flash"


def set_flash(response: Response, category: str, text: str) -> None:
    # The third signed cookie (#278). Its payload is `{category, text}` and the text can quote what
    # the router was just told — `admin/web.py` puts `f"Unsafe engine URL: {exc}"` in it, which
    # echoes an engine URL the operator typed. So it gets the same flags as `lr_session` and
    # `lr_csrf`, `Secure` included: a plain-HTTP deployment must not send it where the other two
    # would not be sent. `tests/test_cookie_flags.py` pins all three together so a fourth signed
    # cookie cannot be added without deciding its flags.
    response.set_cookie(
        FLASH_COOKIE,
        flash_serializer().dumps({"category": category, "text": text}),
        max_age=60,
        httponly=True,
        samesite="lax",
        secure=get_settings().cookie_secure,
        path="/",
    )


def peek_flash(request: Request) -> dict | None:
    """Read the flash payload without clearing it (so it can be rendered)."""
    raw = request.cookies.get(FLASH_COOKIE)
    if not raw:
        return None
    from itsdangerous import BadSignature

    try:
        value: dict = flash_serializer().loads(raw)
        return value
    except BadSignature:
        return None


def clear_flash(response: Response) -> None:
    response.delete_cookie(FLASH_COOKIE, path="/")
