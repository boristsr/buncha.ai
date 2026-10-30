"""Priority model (§6.1).

Combined rank from (key priority, request priority) → 9 levels, lower dispatches
first. Request priority comes from the `x-priority` header (default medium).
A request with no key has no key priority to combine, and queues below all nine
levels with its header ignored (#208).
"""
from __future__ import annotations

from ..models import KeyPriority

# Below every credentialed combination (#208). The table above is the whole credentialed range,
# 1..9, whose bottom is `(low, low)`; the queue orders strictly by (rank, enqueue_time, seq), so a
# rank past 9 means a keyless request can never displace one that carries a key — it waits behind
# all of them and is the first traffic to time out when a server is saturated.
ANONYMOUS_RANK = 10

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
    # Every pair touching the keyless tier resolves to it (#208). Nothing can mint this priority —
    # the REST key schema, the admin key form and the `x-priority` parser all refuse it — so these
    # rows exist for the one way a key row can end up holding it: a direct database edit. A row in
    # that state belongs below the credentialed table rather than raising at admission.
    (KeyPriority.anonymous, KeyPriority.anonymous): ANONYMOUS_RANK,
    (KeyPriority.anonymous, KeyPriority.high): ANONYMOUS_RANK,
    (KeyPriority.anonymous, KeyPriority.medium): ANONYMOUS_RANK,
    (KeyPriority.anonymous, KeyPriority.low): ANONYMOUS_RANK,
    (KeyPriority.high, KeyPriority.anonymous): ANONYMOUS_RANK,
    (KeyPriority.medium, KeyPriority.anonymous): ANONYMOUS_RANK,
    (KeyPriority.low, KeyPriority.anonymous): ANONYMOUS_RANK,
}


def priority_rank(key_priority: KeyPriority | None, request_priority: KeyPriority) -> int:
    """Return the 1..9 combined rank for a (key, request) priority pair, or the keyless tier.

    ``key_priority is None`` is #208's anonymous principal: no entitlement to combine with the
    header, so it lands on ``ANONYMOUS_RANK`` whatever the request asks for. Passing a None key
    here rather than a sentinel priority is the point — every rank computation goes through this
    one function, so a tier cannot be forgotten at a call site. A key row that *does* carry
    ``KeyPriority.anonymous`` (a database edit, since no write path mints it) resolves the same way
    through the table.
    """
    if key_priority is None:
        return ANONYMOUS_RANK
    return _RANK[(key_priority, request_priority)]


def parse_request_priority(value: str | None) -> KeyPriority:
    """Parse the `x-priority` header value; anything unrecognized defaults to medium.

    `anonymous` is unrecognized *on purpose*: it is the keyless tier, and a client that presents a
    credential must not be able to demote itself into it. The tier comes from having no key, which
    `priority_rank` reads from the principal — never from a header.
    """
    if value is None:
        return KeyPriority.medium
    if isinstance(value, KeyPriority):
        return value if value is not KeyPriority.anonymous else KeyPriority.medium
    try:
        parsed = KeyPriority(str(value).strip().lower())
    except ValueError:
        return KeyPriority.medium
    return KeyPriority.medium if parsed is KeyPriority.anonymous else parsed
