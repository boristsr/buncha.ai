"""Client-key authentication for /v1 (§5 step 1): Bearer sk-lr-… → principal.

In-memory LRU (TTL 60 s) with a SQLite fallback. Returns a lightweight principal so
routing never needs the ORM objects on a cache hit.
"""
from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass, replace

from fastapi import Depends, Request
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..config import get_settings
from ..db import session_scope
from ..logging_config import get_logger
from ..models import ClientKey, KeyPriority, User
from ..net import client_ip, ip_in_allowlist
from ..proxy.errors import OpenAIAPIError
from ..proxy.ratelimit import check_key_rate
from ..security import sha256_hex

_CACHE_TTL = 60.0
_CACHE_MAX = 4096
_cache: OrderedDict[str, tuple[float, KeyPrincipal]] = OrderedDict()


@dataclass(frozen=True)
class KeyPrincipal:
    key_id: int
    user_id: int
    priority: KeyPriority
    privacy_mode: bool
    is_admin: bool
    # Resolved per request (never cached): the client address for allow-list checks and
    # the RequestLog. The cached principal keeps this as None.
    client_ip: str | None = None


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
    # #163 Phase 7 (docs/anthropic.md §7): Anthropic-style clients carry the credential in
    # `x-api-key`, so a router key is accepted there too and Claude Code needs zero client-side
    # reconfiguration. Bearer keeps precedence when present (shipped behavior, empty-token edge
    # case included); the credential is client-side only either way — _DROP_REQUEST_HEADERS
    # keeps it off the engine hop, where protocol-aware injection supplies the engine's own key.
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        raw = auth[len("bearer ") :].strip()
    else:
        raw = request.headers.get("x-api-key", "").strip()
        if not raw:
            raise OpenAIAPIError(401, "Missing API key", "authentication_error", code="missing_key")
    principal = await authenticate_client_key(raw, db)
    if principal is None:
        raise OpenAIAPIError(401, "Invalid API key", "authentication_error", code="invalid_api_key")

    # IP allow list (§11): gate the client address before any routing work. An empty list
    # allows every address; a configured list fails closed on an unknown/unmatchable one.
    settings = get_settings()
    ip = client_ip(request, trust_forwarded_for=settings.trust_forwarded_for)
    if not ip_in_allowlist(ip, settings.ip_allowlist):
        get_logger("auth").warning("client_ip_blocked", ip=ip, key_id=principal.key_id)
        raise OpenAIAPIError(
            403, "Source address is not in the allow list", "permission_error",
            code="ip_not_allowed",
        )

    check_key_rate(principal.key_id)  # optional per-key cap (§11); no-op when disabled
    return replace(principal, client_ip=ip)
