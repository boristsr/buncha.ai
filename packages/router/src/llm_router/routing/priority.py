"""Priority model (§9).

Combined rank from (key priority, request priority) → 9 levels, lower dispatches
first. **The key's tier bounds the rank; the request's `x-priority` header (default
medium) orders within that tier and can never lift a caller above the entitlement
their credential carries** (#402). A request with no key has no key priority to
bound it, and queues below all nine levels with its header ignored (#208).
"""
from __future__ import annotations

from ..models import KeyPriority

# Below every credentialed combination (#208). The table above is the whole credentialed range,
# 1..9, whose bottom is `(low, low)`; the queue orders strictly by (rank, enqueue_time, seq), so a
# rank past 9 means a keyless request can never displace one that carries a key — it waits behind
# all of them and is the first traffic to time out when a server is saturated.
ANONYMOUS_RANK = 10

# The bottom tier of the queue ladder (#494, #386 comment 14113 ruling 2): the first rank that
# `low`-tier traffic can reach, so the ladder's bands divide at it. The ladder is
# `Owner High > Owner Medium > Other High > Other Medium > Owner Low > Other Low`, i.e. the upper two
# tiers are one band and ownership orders inside it, and the low tier is the next band — which is why
# an owner's Medium outranks a stranger's High while an owner's Low cannot outrank a stranger's
# Medium: ownership lifts a request one rung, and a rung is a tier, not a rank. `ANONYMOUS_RANK` is
# in the bottom band and can never carry the owner flag, so the keyless caller stays last (#208).
LOW_TIER_RANK = 7


def ladder_band(rank: int) -> int:
    """Which band of the queue ladder a rank sits in: 0 above the bottom tier, 1 in it.

    The award key uses this as its leading field so ownership can order inside a band without ever
    lifting a request out of one (`routing/scheduler.py::_ladder_order`). Split out here rather than
    written in the scheduler because the band boundary is a fact about the rank table, and a caller
    that reads the ladder — #352's displacement counter, the tests, `scripts/queue_guard.py` — must
    agree with the dispatcher about where the rungs are.
    """
    return 0 if rank < LOW_TIER_RANK else 1

# (key_priority, request_priority) -> rank. Lower rank dispatches first (§9 table).
#
# #402 makes the key's tier the **leading digit** of the rank and the header the trailing one, so a
# credential bounds where its traffic sits: the front of a tier is the most urgent that tier can be, and
# every rank in a higher tier stays ahead of it. A medium-tier key sending `x-priority: high` reaches 4,
# the head of its tier, and cannot reach ranks 1-3 — which are reachable only by a high-tier key. A low-tier key
# shouting as loud as it can reaches 7 and cannot pass a high-tier caller that asked politely for `low`,
# at 3. Before #402 the table was a cross product, which is how `(low, high)` reached 5, ahead of
# `(high, low)` at 6: a caller could mint urgency they had not been issued.
#
# Inside a tier the header still orders, which is the half of the rule that keeps "this one can wait"
# distinguishable from "this one is urgent" without either one reaching outside its entitlement: 7, 8, 9
# are all low-tier traffic, at three different speeds.
_RANK: dict[tuple[KeyPriority, KeyPriority], int] = {
    (KeyPriority.high, KeyPriority.high): 1,
    (KeyPriority.high, KeyPriority.medium): 2,
    (KeyPriority.high, KeyPriority.low): 3,
    (KeyPriority.medium, KeyPriority.high): 4,
    (KeyPriority.medium, KeyPriority.medium): 5,
    (KeyPriority.medium, KeyPriority.low): 6,
    (KeyPriority.low, KeyPriority.high): 7,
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

    The rank is tier-major (#402): the key's tier picks which block of three the request lands in, and
    the header picks its place inside that block. So no header value can move a request above the block
    its credential entitles it to — that is the whole of the ticket — while a caller can still ask for
    the front of their own tier or deliberately queue at the back of it.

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
