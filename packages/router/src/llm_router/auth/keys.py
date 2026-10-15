"""Client-key authentication for /v1 (§5 step 1): Bearer sk-lr-… → principal.

In-memory LRU (TTL 60 s) with a SQLite fallback. Returns a lightweight principal so
routing never needs the ORM objects on a cache hit.
"""
from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..db import session_scope
from ..models import ClientKey, KeyPriority, User
from ..security import sha256_hex
from ..proxy.errors import OpenAIAPIError
from ..proxy.ratelimit import check_key_rate

_CACHE_TTL = 60.0
_CACHE_MAX = 4096
_cache: OrderedDict[str, tuple[float, "KeyPrincipal"]] = OrderedDict()


@dataclass(frozen=True)
class KeyPrincipal:
    key_id: int
    user_id: int
    priority: KeyPriority
    privacy_mode: bool
    is_admin: bool


def clear_key_cache() -> None:
    _cache.clear()


async def authenticate_client_key(raw: str, db: AsyncSession) -> KeyPrincipal | None:
    key_hash = sha256_hex(raw)
    now = time.monotonic()
    hit = _cache.get(key_hash)
    if hit is not None and hit[0] > now:
        _cache.move_to_end(key_hash)
        return hit[1]

    key = (
        await db.exec(
            select(ClientKey).where(
                ClientKey.key_hash == key_hash, ClientKey.revoked_at.is_(None)
            )
        )
    ).first()
    if key is None:
        return None
    user = await db.get(User, key.user_id)
    if user is None or not user.is_active:
        return None

    principal = KeyPrincipal(
        key_id=key.id,
        user_id=user.id,
        priority=key.priority,
        privacy_mode=key.privacy_mode,
        is_admin=user.is_admin,
    )
    _cache[key_hash] = (now + _CACHE_TTL, principal)
    if len(_cache) > _CACHE_MAX:
        _cache.popitem(last=False)
    return principal


async def require_client_key(
    request: Request,
    db: AsyncSession = Depends(session_scope),
) -> KeyPrincipal:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise OpenAIAPIError(401, "Missing API key", "authentication_error", code="missing_key")
    raw = auth[len("bearer ") :].strip()
    principal = await authenticate_client_key(raw, db)
    if principal is None:
        raise OpenAIAPIError(401, "Invalid API key", "authentication_error", code="invalid_api_key")
    check_key_rate(principal.key_id)  # optional per-key cap (§11); no-op when disabled
    return principal
