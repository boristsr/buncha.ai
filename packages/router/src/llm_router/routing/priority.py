"""Priority model (§6.1).

Combined rank from (key priority, request priority) → 9 levels, lower dispatches
first. Request priority comes from the `x-priority` header (default medium).
A request with no key has no key priority to combine, and queues below all nine
levels with its header ignored (#208).
"""
from __future__ import annotations

from ..models import KeyPriority

# (key_priority, request_priority) -> rank. Lower rank dispatches first (§6.1 table).
_RANK: dict[tuple[KeyPriority, KeyPriority], int] = {
    (KeyPriority.high, KeyPriority.high): 1,
    (KeyPriority.high, KeyPriority.medium): 2,
    (KeyPriority.medium, KeyPriority.high): 3,
    (KeyPriority.medium, KeyPriority.medium): 4,
    (KeyPriority.low, KeyPriority.high): 5,
    (KeyPriority.high, KeyPriority.low): 6,
    (KeyPriority.medium, KeyPriority.low): 7,
    (KeyPriority.low, KeyPriority.medium): 8,
    (KeyPriority.low, KeyPriority.low): 9,
}


# Below every credentialed combination (#208). The table above is the whole credentialed range,
# 1..9, whose bottom is `(low, low)`; the queue orders strictly by (rank, enqueue_time, seq), so a
# rank past 9 means a keyless request can never displace one that carries a key — it waits behind
# all of them and is the first traffic to time out when a server is saturated.
ANONYMOUS_RANK = 10


def priority_rank(key_priority: KeyPriority | None, request_priority: KeyPriority) -> int:
    """Return the 1..9 combined rank for a (key, request) priority pair, or the keyless tier.

    ``key_priority is None`` is #208's anonymous principal: no entitlement to combine with the
    header, so it lands on ``ANONYMOUS_RANK`` whatever the request asks for. Passing a None key
    here rather than a sentinel priority is the point — every rank computation goes through this
    one function, so a tier cannot be forgotten at a call site.
    """
    if key_priority is None:
        return ANONYMOUS_RANK
    return _RANK[(key_priority, request_priority)]


def parse_request_priority(value: str | None) -> KeyPriority:
    """Parse the `x-priority` header value; anything unrecognized defaults to medium."""
    if value is None:
        return KeyPriority.medium
    if isinstance(value, KeyPriority):
        return value
    try:
        return KeyPriority(str(value).strip().lower())
    except ValueError:
        return KeyPriority.medium
