"""Offline-server backoff (#32).

When a server is offline, degraded, or disabled its last-known models stay cached in
``ServerModel`` — discovery only rewrites those rows on a *successful* probe, so a failed probe
leaves the previous list intact. A request that resolves to one of those cached models, but whose
only authorized hosts are currently unavailable, gets a ``503`` with an exponentially growing
``Retry-After`` instead of a ``404``: the model is known, just not reachable right now.

The wait starts at ``backoff_base_s`` and doubles per consecutive failed health probe, capped at
``backoff_max_s`` (~5 minutes). A successful probe resets the streak, so the backoff only persists
"until the server becomes healthy again."

Both the arithmetic and the persisted counter are bounded (#128): the doubling saturates at the cap,
and ``backoff_attempt`` is clamped to the crossover attempt where the delay already equals the cap —
a server down across many restarts could otherwise grow the column without limit until ``2 ** attempt``
overflows float conversion and raises, which used to abort the whole health cycle.
"""
from __future__ import annotations

import math
from datetime import timedelta

from ..config import get_settings
from ..db import get_session_factory
from ..models import Server, utcnow

# Hard ceiling on the doubling exponent (#128): 2**64 dwarfs any sane backoff cap, so beyond this
# point the delay saturates at backoff_max_s and the clamp is behaviorally invisible — but it keeps
# the float arithmetic safe for a `backoff_attempt` poisoned by older, unbounded code.
_EXPONENT_CLAMP = 64


def _attempt_ceiling(base: float, cap: float) -> int:
    """The consecutive-failure count at which the delay first reaches ``cap``.

    ``backoff_attempt`` exists only to feed ``backoff_delay``; once the delay saturates, further
    growth is pointless and drifts toward the float ceiling that caused #128. Persisted attempts
    stop at this crossover instead.
    """
    if cap <= base:
        return 1
    return math.ceil(math.log2(cap / base)) + 1


def backoff_delay(attempt: int) -> float:
    """Exponential backoff for the Nth consecutive failure (1-based), capped at ``backoff_max_s``.

    The exponent is clamped (#128): an old ``backoff_attempt`` of 1000+ must return the cap, not
    raise ``OverflowError: int too large to convert to float`` the way the unclamped doubling did.
    """
    s = get_settings()
    attempt = max(1, attempt)
    delay: float = min(s.backoff_base_s * (2 ** min(attempt - 1, _EXPONENT_CLAMP)), s.backoff_max_s)
    return delay


def backoff_remaining_s(server: Server) -> float:
    """Seconds left in this server's backoff window, or `0.0` when no window is open.

    One definition of "the router is currently avoiding this machine", shared by the refusal that
    tells a client when to come back (`retry_after_seconds`) and the ordering that decides whether
    to send it there in the first place (#556). Those two must agree: a router that ranks a machine
    first while its own refusal says "wait 64 seconds for this one" is contradicting itself at the
    expense of the request.
    """
    if server.backoff_until is None:
        return 0.0
    remaining = (server.backoff_until - utcnow()).total_seconds()
    return remaining if remaining > 0 else 0.0


def in_backoff_window(server: Server) -> bool:
    """Is this server inside its offline-backoff window right now (#32)?

    The window is the router's own verdict that the machine is not answering: the health cycle opens
    it after a failed probe (`record_probe_failure`) or on a cycle it could not probe at all — its
    tunnel is down, or it is disabled (`advance_backoff`) — and closes it on the first success
    (`reset_backoff`). It says nothing about *why* the engine is silent and asks nothing of the
    engines: it is a fact the router already recorded and already persists.
    """
    return backoff_remaining_s(server) > 0


def retry_after_seconds(server: Server) -> int:
    """Seconds a client should wait before retrying a request this unavailable server would serve.

    Uses the server's scheduled next-retry time when it is still in the future; otherwise falls
    back to the delay implied by its current consecutive-failure count — a base delay for a server
    that has never been probed (e.g. one just disabled). Always clamped to ``[1, backoff_max_s]``.
    """
    s = get_settings()
    cap = max(1, int(s.backoff_max_s))
    remaining = backoff_remaining_s(server)
    if remaining > 0:
        return max(1, min(cap, math.ceil(remaining)))
    return max(1, min(cap, math.ceil(backoff_delay(max(1, server.backoff_attempt)))))


async def record_probe_failure(server_id: int, attempt: int) -> None:
    """Persist a server's consecutive-failure count and its next-retry time after a failed probe.

    The persisted attempt is clamped to ``_attempt_ceiling`` (#128): the delay it drives is already
    capped there, so storing anything larger only serves to march the column toward the overflow
    this fix prevents.
    """
    s = get_settings()
    ceiling = _attempt_ceiling(s.backoff_base_s, s.backoff_max_s)
    attempt = min(max(1, attempt), ceiling)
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
    get a growing Retry-After (#32).

    The counter stops growing at ``_attempt_ceiling`` (#128): the Retry-After it produces is
    already ``backoff_max_s`` there, so growing past that point was the unbounded drift that
    overflowed the delay math and killed the health loop. A row already poisoned by the old code
    self-heals on its next advance.
    """
    s = get_settings()
    ceiling = _attempt_ceiling(s.backoff_base_s, s.backoff_max_s)
    factory = get_session_factory()
    async with factory() as session:
        server = await session.get(Server, server_id)
        if server is not None:
            attempt = min(max(1, server.backoff_attempt + 1), ceiling)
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
