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
from ..proxy.ratelimit import (
    check_authenticated_ip_rate,
    check_key_rate,
    check_unauthenticated_ip_rate,
    refund_unauthenticated_ip_rate,
)
from ..security import sha256_hex
from ..settings_runtime import anonymous_access_allowed
from .account_state import account_may_route

_CACHE_TTL = 60.0
_CACHE_MAX = 4096
_cache: OrderedDict[str, tuple[float, KeyPrincipal]] = OrderedDict()


@dataclass(frozen=True)
class KeyPrincipal:
    # A keyless request admitted under `allow_anonymous_access` (#208) has none of the first
    # three: no key row to identify it, no account to own servers or profiles, no entitlement to
    # queue on. Every rule that needs one of those must refuse it, not guess at it — which is why
    # they are nullable rather than a sentinel id that could accidentally resolve.
    key_id: int | None
    user_id: int | None
    priority: KeyPriority | None
    privacy_mode: bool
    is_admin: bool
    # #342's per-key lift, read off the key row beside `priority` so the queue bound is known on the hot
    # path without a second lookup. `None` inherits the router-wide `queue_per_key_depth`; a number is the
    # exception named for this credential, and a cached principal carries it for exactly as long as it
    # carries `priority` — 60 s — which is also why the admin route that changes it flushes the cache.
    waiting_bound: int | None = None
    # Resolved per request (never cached): the client address for allow-list checks and
    # the RequestLog. The cached principal keeps this as None.
    client_ip: str | None = None
    is_anonymous: bool = False


def anonymous_principal(client_ip: str | None) -> KeyPrincipal:
    """The caller a keyless request becomes when #208's switch is on.

    Deliberately empty rather than a reserved id or a "guest" account: a sentinel would be a key
    and an account that some future query could match, and the whole point of the anonymous tier
    is that there is nothing to grant. Not cached — there is no lookup to make the cache save.
    """
    return KeyPrincipal(
        key_id=None,
        user_id=None,
        priority=None,
        privacy_mode=False,
        is_admin=False,
        client_ip=client_ip,
        is_anonymous=True,
    )


def clear_key_cache() -> None:
    """Discard every cached principal. No self-service path calls this any more (#449): each of them now
    names the key or the account it changed. It remains for a change that genuinely is fleet-wide, and for
    test isolation, where "start from an empty cache" is the thing being asked for.
    """
    _cache.clear()


def evict_client_key(key_hash: str) -> bool:
    """Drop one credential from the cache and report whether anything was cached for it (#449).

    This is the eviction a single-key act deserves. A whole-cache flush from a route any active
    account may call — revoking one of your own keys — discards every other tenant's cached principal
    too, and each of those callers then pays a database read and is charged to the shared
    unauthenticated address bucket for the rest of the TTL. Mint-then-revoke is a loop every
    registration hands out, so the flush is amplification a normal account can drive. The revocation
    still takes effect on this worker immediately: it is the *other* accounts' entries that stop being
    collateral.
    """
    return _cache.pop(key_hash, None) is not None


def evict_user_keys(user_id: int) -> int:
    """Drop every cached principal belonging to one account; returns how many were cached (#449).

    The account-scoped half of the same finding: a password change with *revoke my credentials* ticked,
    an account deletion, an administrator suspending an account — each changes one account's keys and
    each used the whole-cache flush to do it. The cache is bounded at 4,096 entries and stores
    `user_id` on every principal it holds, so naming the account is a scan of that bound rather than a
    discard of it. Other accounts keep the read they already paid for.
    """
    stale = [h for h, (_until, principal) in _cache.items() if principal.user_id == user_id]
    for h in stale:
        _cache.pop(h, None)
    return len(stale)


def cached_client_key(raw: str) -> KeyPrincipal | None:
    """Look the credential up in the in-memory cache only — no database read (#212).

    This is what makes "a request carrying a valid key is never charged to its address" true
    without peeking at the answer first. A cached credential is a dict hit, so there is no cost
    to bound and no reason to consult the unauthenticated bucket; the bucket exists to price the
    lookup that an absent or unresolvable credential triggers.
    """
    hit = _cache.get(sha256_hex(raw))
    if hit is not None and hit[0] > time.monotonic():
        return hit[1]
    return None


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
    # #292: a deactivated account's inference keys keep refusing, and this is the half of the rule
    # that stays the other way round from sign-in. A cookie belongs to a person who needs to reach
    # their own machines; a key belongs to a client that keeps producing work on its own, with nobody
    # watching it. The answer stays the generic `invalid_api_key` either way — naming "the account was
    # disabled" to whoever holds the key is a state oracle, and #288's revocation path decided the
    # same thing about revoked keys for the same reason.
    if not account_may_route(user):
        return None
    # #288: an opt-in password change retired this account's bearer credentials, and this key was
    # minted before that stamp. The row is kept, so its statistics and its RequestLog attribution
    # survive — only the credential stops. The refusal answer stays the generic one: a caller who
    # holds a key that once worked can already tell it stopped working, and a door that announces
    # "this key was revoked" to whoever presents it is a revocation oracle for guesses that land on
    # a real hash. The person who ticked the box gets the counts from the change response instead.
    if user.credentials_invalidated_at is not None and key.created_at <= user.credentials_invalidated_at:
        return None

    principal = KeyPrincipal(
        key_id=key.id,
        user_id=user.id,
        priority=key.priority,
        privacy_mode=key.privacy_mode,
        is_admin=user.is_admin,
        waiting_bound=key.waiting_bound,
    )
    _cache[key_hash] = (now + _CACHE_TTL, principal)
    if len(_cache) > _CACHE_MAX:
        _cache.popitem(last=False)
    return principal


async def require_client_key(
    request: Request,
    db: AsyncSession = Depends(session_scope),
) -> KeyPrincipal:
    """Resolve the caller's key, then apply the source-address and per-key caps (§11, #212).

    Order is the contract, because it decides which cap a client is told about:

    1. the credential is looked up **in the cache only**. A hit costs nothing, so it is never
       charged to the address bucket at all — that is what keeps a key-holder from being
       throttled for the address they arrive from;
    2. a cache miss means a database read, which is the cost the **unauthenticated address
       bucket** bounds, so it is charged *before* the read. If the credential turns out valid the
       token is refunded;
    3. the **allow list** gates the address (§11, unchanged);
    4. the **key's own cap** — a legitimate client's rejection names its entitlement;
    5. the **authenticated address bucket**, off by default (`rate_limit_per_ip_per_min`).

    Precedence at 4/5 means a shared key cannot multiply its cap by arriving from many addresses,
    and one address cannot multiply a key's cap. The one thing this shape cannot promise: an
    address whose unauthenticated bucket is already empty answers `429` for a credential that is
    not yet cached, so a flood has to come from that same address to disturb a key-holder, and it
    can only reach the first request per key per cache TTL. The default cap is generous for that
    reason.

    A request with **no credential at all** takes one of two paths (#208): the usual
    `401 missing_key`, or — only when `allow_anonymous_access` is on *and* the unauthenticated
    bucket is above zero, which `anonymous_access_allowed` checks as a pair — an anonymous
    principal. It is still charged to that bucket and never refunded, because the bucket is the
    abuse control for keyless traffic; the allow list still gates its address; and steps 4 and 5
    do not apply, since there is no key to cap and an "authenticated address" bucket is a bucket
    for traffic that authenticated.
    """
    # #163 Phase 7 (docs/anthropic.md §7): Anthropic-style clients carry the credential in
    # `x-api-key`, so a router key is accepted there too and Claude Code needs zero client-side
    # reconfiguration. Bearer keeps precedence when present (shipped behavior, empty-token edge
    # case included: a `Bearer ` header with nothing after it is a credential that does not
    # resolve, not an absent one); the credential is client-side only either way —
    # _DROP_REQUEST_HEADERS keeps it off the engine hop, where protocol-aware injection supplies
    # the engine's own key.
    auth = request.headers.get("authorization", "")
    bearer = auth.lower().startswith("bearer ")
    raw = auth[len("bearer ") :].strip() if bearer else request.headers.get("x-api-key", "").strip()

    settings = get_settings()
    # Resolved once and reused by the allow list, both address buckets and the RequestLog row.
    ip = client_ip(request, trust_forwarded_for=settings.trust_forwarded_for)

    principal = cached_client_key(raw)
    if principal is None:
        check_unauthenticated_ip_rate(ip)
        if not bearer and not raw:
            if not anonymous_access_allowed(settings):
                raise OpenAIAPIError(401, "Missing API key", "authentication_error", code="missing_key")
            # #208: admitted as a caller with no key and no account. The unauthenticated token is
            # *not* refunded — a key-holder gets it back because their credential resolves, while
            # this request is the traffic that bucket exists to bound.
            principal = anonymous_principal(ip)
        else:
            principal = await authenticate_client_key(raw, db)
            if principal is None:
                # Charged, not refunded: the lookup it triggered is the cost this bucket bounds.
                raise OpenAIAPIError(
                    401, "Invalid API key", "authentication_error", code="invalid_api_key"
                )
            refund_unauthenticated_ip_rate(ip)

    # IP allow list (§11): gate the client address before any routing work. An empty list
    # allows every address; a configured list fails closed on an unknown/unmatchable one.
    # Keyless traffic is gated here too (#208): the allow list is about the address, so a caller
    # without a credential is no exception to it.
    if not ip_in_allowlist(ip, settings.ip_allowlist):
        get_logger("auth").warning(
            "client_ip_blocked", ip=ip, key_id=principal.key_id, anonymous=principal.is_anonymous
        )
        raise OpenAIAPIError(
            403, "Source address is not in the allow list", "permission_error",
            code="ip_not_allowed",
        )

    if not principal.is_anonymous:
        # Both remaining buckets describe a credential: the key's own entitlement, and the
        # authenticated-address cap (#212, opt-in). A keyless request is bounded by the
        # mandatory unauthenticated bucket instead — which is why that cap is the pair rule's
        # other half, and why inventing a second anonymous limit would only add a knob that
        # says the same thing twice.
        check_key_rate(principal.key_id)  # optional per-key cap (§11); no-op when disabled
        check_authenticated_ip_rate(ip)  # optional per-address cap (#212); no-op when disabled
    return replace(principal, client_ip=ip)
