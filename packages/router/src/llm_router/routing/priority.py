"""Priority model (§6.1).

Combined rank from (key priority, request priority) → 9 levels, lower dispatches
first. Request priority comes from the `x-priority` header (default medium).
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


def priority_rank(key_priority: KeyPriority, request_priority: KeyPriority) -> int:
    """Return the 1..9 combined rank for a (key, request) priority pair."""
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
