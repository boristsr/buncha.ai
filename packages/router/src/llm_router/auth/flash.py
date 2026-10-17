"""One-shot flash messages via a signed cookie."""
from __future__ import annotations

from fastapi import Request, Response

from .serializers import flash_serializer

FLASH_COOKIE = "lr_flash"


def set_flash(response: Response, category: str, text: str) -> None:
    response.set_cookie(
        FLASH_COOKIE,
        flash_serializer().dumps({"category": category, "text": text}),
        max_age=60,
        httponly=True,
        samesite="lax",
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
