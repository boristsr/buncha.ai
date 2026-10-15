"""Optional per-client-key request-rate cap (§11).

A token bucket per authenticated client key. Capacity and refill both equal
``Settings.rate_limit_per_key_per_min`` (per minute); ``0`` disables the cap entirely.
Enforced in the ``/v1`` auth dependency, so it covers every OpenAI-compatible endpoint.
On excess it raises a ``429`` with the OpenAI error envelope and a ``Retry-After`` header.

State is process-local (single-process v1, §2.3). Updates run inside the event loop with
no intervening ``await``, so no lock is needed.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass

from ..config import get_settings
from .errors import OpenAIAPIError


@dataclass
class _Bucket:
    tokens: float
    updated: float


_buckets: dict[int, _Bucket] = {}


def reset_rate_limiter() -> None:
    """Drop all buckets (used by tests)."""
    _buckets.clear()


def check_key_rate(key_id: int) -> None:
    """Consume one token for ``key_id``; raise ``429`` if the bucket is empty.

    A cap of ``0`` (the default) disables enforcement and is a no-op.
    """
    limit = get_settings().rate_limit_per_key_per_min
    if limit <= 0:
        return

    now = time.monotonic()
    refill = limit / 60.0  # tokens per second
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
