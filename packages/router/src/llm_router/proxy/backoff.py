"""Offline-server backoff (#32).

When a server is offline, degraded, or disabled its last-known models stay cached in
``ServerModel`` — discovery only rewrites those rows on a *successful* probe, so a failed probe
leaves the previous list intact. A request that resolves to one of those cached models, but whose
only authorized hosts are currently unavailable, gets a ``503`` with an exponentially growing
``Retry-After`` instead of a ``404``: the model is known, just not reachable right now.

The wait starts at ``backoff_base_s`` and doubles per consecutive failed health probe, capped at
``backoff_max_s`` (~5 minutes). A successful probe resets the streak, so the backoff only persists
"until the server becomes healthy again."
"""
from __future__ import annotations

import math
from datetime import timedelta

from ..config import get_settings
from ..db import get_session_factory
from ..models import Server, utcnow


def backoff_delay(attempt: int) -> float:
    """Exponential backoff for the Nth consecutive failure (1-based), capped at ``backoff_max_s``."""
    s = get_settings()
    attempt = max(1, attempt)
    delay: float = min(s.backoff_base_s * (2 ** (attempt - 1)), s.backoff_max_s)
    return delay


def retry_after_seconds(server: Server) -> int:
    """Seconds a client should wait before retrying a request this unavailable server would serve.

    Uses the server's scheduled next-retry time when it is still in the future; otherwise falls
    back to the delay implied by its current consecutive-failure count — a base delay for a server
    that has never been probed (e.g. one just disabled). Always clamped to ``[1, backoff_max_s]``.
    """
    s = get_settings()
    cap = max(1, int(s.backoff_max_s))
    if server.backoff_until is not None:
        remaining = (server.backoff_until - utcnow()).total_seconds()
        if remaining > 0:
            return max(1, min(cap, math.ceil(remaining)))
    return max(1, min(cap, math.ceil(backoff_delay(max(1, server.backoff_attempt)))))


async def record_probe_failure(server_id: int, attempt: int) -> None:
    """Persist a server's consecutive-failure count and its next-retry time after a failed probe."""
    delay = backoff_delay(attempt)
    factory = get_session_factory()
    async with factory() as session:
        server = await session.get(Server, server_id)
        if server is not None:
            server.backoff_attempt = attempt
            server.backoff_until = utcnow() + timedelta(seconds=delay)
            session.add(server)
            await session.commit()


async def advance_backoff(server_id: int) -> None:
    """Grow a server's backoff for a cycle in which it was unavailable but *not* probed — its
    tunnel WS is down, or it is disabled. Leaves the health probe-failure counter untouched (the
    endpoint owns tunnel liveness; a disabled server is intentionally off), so it does not feed the
    degraded threshold; it only advances the persisted backoff so requests to its cached models
    get a growing Retry-After (#32)."""
    factory = get_session_factory()
    async with factory() as session:
        server = await session.get(Server, server_id)
        if server is not None:
            attempt = max(1, server.backoff_attempt + 1)
            server.backoff_attempt = attempt
            server.backoff_until = utcnow() + timedelta(seconds=backoff_delay(attempt))
            session.add(server)
            await session.commit()


async def reset_backoff(server_id: int) -> None:
    """Clear a server's backoff after a successful probe — the server is healthy again."""
    factory = get_session_factory()
    async with factory() as session:
        server = await session.get(Server, server_id)
        if server is not None:
            server.backoff_attempt = 0
            server.backoff_until = None
            session.add(server)
            await session.commit()
