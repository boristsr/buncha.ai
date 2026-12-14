"""Optional request-rate caps by client key and by source address (§11, #212).

Three token buckets, all sharing one shape: capacity and refill both equal the setting's
per-minute figure, and ``0`` disables that cap entirely.

- **Per client key** — ``Settings.rate_limit_per_key_per_min``. The key's own entitlement,
  checked first so a legitimate client's rejection names its own cap. Default ``0`` (off).
- **Per source address, unauthenticated** — ``Settings.rate_limit_per_ip_unauth_per_min``.
  Charges requests that present no credential, or one that still needs a database lookup
  because it is unseen or does not resolve — the lookup is the cost being bounded, so the
  charge lands before it. A request whose credential turns out valid gets its token back, and
  a credential already in the key cache is never charged at all (a cache hit costs nothing),
  so a key-holder is not throttled for the address they come from. On by default. When
  ``allow_anonymous_access`` is on (#208) this bucket is also the only limiter on admitted
  keyless traffic — such a request is charged and never refunded — which is why the two
  settings are refused apart from each other.
- **Per source address, authenticated** — ``Settings.rate_limit_per_ip_per_min``. Off by
  default: one address may be a whole office behind a NAT or one proxy exit, so capping
  credentialed traffic by address is an explicit operator choice.

Precedence is deliberate: key bucket first, then the address bucket for the request's own
class — the unauthenticated one before the credential is resolved, the authenticated one
after it. A shared key cannot multiply its cap by arriving from many addresses, and one
address cannot multiply a key's cap.

Address buckets are keyed by whatever ``net.client_ip`` resolves, so the same trust rule applies
(#443): ``X-Forwarded-For`` is read only when the connection came from an address in
``trusted_proxy_cidrs``, and then from the right of the chain.

Excess is a ``429`` with the protocol-aware error envelope and a ``Retry-After`` header
(``proxy/errors.py`` renders the Anthropic shape on the ``/v1/messages`` door for free), with a
distinct ``code`` per bucket so an operator can tell which cap was hit. A throttled request is
logged rather than ledgered: auth-surface refusals (401/403 today, 429 now) never reach the
router's refusal-row path, which needs a model name from a body these requests are not parsed
for (#133's rows are admission refusals).

State is process-local (single-process v1, §2.3). Updates run inside the event loop with no
intervening ``await``, so no lock is needed. Address keys are unbounded in number, so both
address stores are bounded like the key cache and prune buckets idle beyond one refill window:
a rate limiter must not become a memory-exhaustion surface of its own.
"""
from __future__ import annotations

import math
import time
from collections import OrderedDict
from dataclasses import dataclass

from ..config import get_settings
from ..logging_config import get_logger
from .errors import OpenAIAPIError

log = get_logger("ratelimit")

# Same bound as the key cache's _CACHE_MAX (auth/keys.py): one entry per distinct address.
_MAX_IP_BUCKETS = 4096


@dataclass
class _Bucket:
    tokens: float
    updated: float


_buckets: dict[int, _Bucket] = {}
# OrderedDict so the address bound evicts the least-recently-used address, like the key cache.
_unauth_ip_buckets: OrderedDict[str, _Bucket] = OrderedDict()
_auth_ip_buckets: OrderedDict[str, _Bucket] = OrderedDict()


def reset_rate_limiter() -> None:
    """Drop all buckets (used by tests)."""
    _buckets.clear()
    _unauth_ip_buckets.clear()
    _auth_ip_buckets.clear()


def ip_bucket_count() -> int:
    """How many address buckets are currently held — the memory-bound assertion for tests."""
    return len(_unauth_ip_buckets) + len(_auth_ip_buckets)


def _refill_per_second(limit: int) -> float:
    return limit / 60.0


def _address_key(ip: str | None) -> str:
    """Bucket key for a client address.

    ``net.client_ip`` can return ``None`` when the transport gives no peer address. Bucketing
    those requests together under one sentinel key keeps the cap honest: failing open would mean
    an attacker gets an unlimited bucket by presenting an address the router cannot read.
    """
    return ip or "unknown"


def _prune_idle(store: OrderedDict[str, _Bucket], now: float) -> None:
    """Drop buckets idle longer than one refill window — they are full again, so they prove nothing.

    Capacity equals the per-minute figure and the refill is that figure per 60 seconds, so any
    bucket is back to full after 60 idle seconds whatever the cap is. The number of distinct
    addresses an attacker can present is unbounded, so pruning plus the LRU cap is what keeps the
    limiter from becoming the very DoS it exists to prevent.
    """
    stale = [ip for ip, bucket in store.items() if now - bucket.updated > 60.0]
    for ip in stale:
        store.pop(ip, None)


def _consume(store: OrderedDict[str, _Bucket], ip: str, limit: int, *, code: str, message: str) -> None:
    now = time.monotonic()
    refill = _refill_per_second(limit)
    _prune_idle(store, now)

    bucket = store.get(ip)
    if bucket is None:
        if len(store) >= _MAX_IP_BUCKETS:
            store.popitem(last=False)  # least recently used
        # New address: start full so its first `limit` requests within the window succeed.
        bucket = _Bucket(tokens=float(limit), updated=now)
        store[ip] = bucket
    else:
        store.move_to_end(ip)

    bucket.tokens = min(float(limit), bucket.tokens + (now - bucket.updated) * refill)
    bucket.updated = now

    if bucket.tokens < 1.0:
        retry = max(1, math.ceil((1.0 - bucket.tokens) / refill))
        log.warning("ip_rate_limited", ip=ip, code=code, limit=limit, retry_after=retry)
        raise OpenAIAPIError(
            429,
            message,
            "rate_limit_error",
            code=code,
            headers={"retry-after": str(retry)},
        )
    bucket.tokens -= 1.0


def check_key_rate(key_id: int | None) -> None:
    """Consume one token for ``key_id``; raise ``429`` if the bucket is empty.

    A cap of ``0`` (the default) disables enforcement and is a no-op. ``None`` is a caller with no
    key at all (#208): there is no bucket to charge, and the mandatory unauthenticated
    address bucket is what bounds that traffic instead.
    """
    limit = get_settings().rate_limit_per_key_per_min
    if limit <= 0 or key_id is None:
        return

    now = time.monotonic()
    refill = _refill_per_second(limit)
    bucket = _buckets.get(key_id)
    if bucket is None:
        # New key: start full so its first `limit` requests within the window succeed.
        bucket = _Bucket(tokens=float(limit), updated=now)
        _buckets[key_id] = bucket

    bucket.tokens = min(float(limit), bucket.tokens + (now - bucket.updated) * refill)
    bucket.updated = now

    if bucket.tokens < 1.0:
        retry = max(1, math.ceil((1.0 - bucket.tokens) / refill))
        raise OpenAIAPIError(
            429,
            "Rate limit exceeded",
            "rate_limit_error",
            code="rate_limit_exceeded",
            headers={"retry-after": str(retry)},
        )
    bucket.tokens -= 1.0


def check_unauthenticated_ip_rate(ip: str | None) -> None:
    """Consume one token from the address's **unauthenticated** bucket; raise ``429`` if empty.

    Call this *before* resolving a credential: the database lookup a bad or absent key triggers
    is the cost being bounded, and checking after it would let an attacker pay nothing. A
    ``0`` limit is a no-op, but the shipped default is positive — a guard that ships off
    protects nobody (#212's decision).
    """
    limit = get_settings().rate_limit_per_ip_unauth_per_min
    if limit <= 0:
        return
    _consume(
        _unauth_ip_buckets,
        _address_key(ip),
        limit,
        code="rate_limit_exceeded_unauth_ip",
        message="Rate limit exceeded for unauthenticated requests from this address",
    )


def refund_unauthenticated_ip_rate(ip: str | None) -> None:
    """Give the token back when the credential turns out to be valid.

    This is what keeps the promise of the two-bucket shape: a request carrying a good key is
    never charged to the unauthenticated bucket, even though the bucket had to be charged
    before the lookup that proves it good. A refund never exceeds the bucket's capacity, and a
    missing bucket (the cap was disabled mid-request) is ignored.
    """
    limit = get_settings().rate_limit_per_ip_unauth_per_min
    if limit <= 0:
        return
    bucket = _unauth_ip_buckets.get(_address_key(ip))
    if bucket is not None:
        bucket.tokens = min(float(limit), bucket.tokens + 1.0)


def check_authenticated_ip_rate(ip: str | None) -> None:
    """Consume one token from the address's **authenticated** bucket; raise ``429`` if empty.

    Runs after the credential resolves and after the per-key cap, so a legitimate client's
    rejection still names its own key's entitlement first. Default ``0`` = off, because one
    address may be an entire office behind one exit; turning it on is an operator decision
    documented in ``docs/api.md`` §11.
    """
    limit = get_settings().rate_limit_per_ip_per_min
    if limit <= 0:
        return
    _consume(
        _auth_ip_buckets,
        _address_key(ip),
        limit,
        code="rate_limit_exceeded_ip",
        message="Rate limit exceeded for this source address",
    )
