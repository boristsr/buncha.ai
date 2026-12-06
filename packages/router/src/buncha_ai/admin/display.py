"""What a health status reads as on a page (#537), and nowhere else.

Three surfaces render one fact about a machine: the Servers card, the shared stats table on
Dashboard/Servers/Analytics (#204), and `static/dashboard.js` on its 5-second refresh. Before this
module the poll kept its own copy of both the word and its tooltip, so a translated page rendered the
translated sentence on first paint and English five seconds later. They live here so the word and the
sentence are one definition, read by the filter the templates call and by the payload the poll reads.

#115 is the ruling this keeps: **display-only**. Stored values, badge CSS classes, filter chips and the
admin API keep the internal ``degraded``, because a diagnostic that says *unreachable* loses the
difference between "the monitor cannot reach it" and "it is refusing my requests".

Both functions resolve their wording through the request's locale, so they are called at render and
never at import — a module-level call would freeze one language into the module before any request
exists.
"""
from __future__ import annotations

from typing import Any

from ..i18n import gettext

DEGRADED = "degraded"


def status_display(raw: Any) -> str:
    """The badge word for a ``ServerStatus``.

    ``degraded`` means the health monitor cannot reach the engine at all — it is excluded from routing
    and auto-recovers once a probe succeeds. To an operator, **unreachable** states that plainly, where
    "degraded" reads like a reachable-but-sick server that might still serve. ``online`` and
    ``offline`` pass through, and an unexpected value is returned as it came: a status this build has
    no word for must print the value rather than a guess. This axis is separate from ``enabled`` — an
    unreachable server may still be deliberately enabled and simply fail over.
    """
    if raw is None:
        return ""
    value = raw.value if hasattr(raw, "value") else str(raw)
    if value == DEGRADED:
        return gettext("unreachable")
    if value == "online":
        return gettext("online")
    if value == "offline":
        return gettext("offline")
    return value


def status_note(raw: Any) -> str | None:
    """The tooltip a degraded badge carries, or None when there is nothing to explain.

    The sentence names what the state does — excluded from routing — and that it recovers on its own,
    which is the difference between a machine to fix and a machine whose agent is down. The Servers
    card gives the owner a longer version with the next probe time; this is the short one the stats
    table and the live badge share, and it is the same text the poll sends so neither can re-word it
    on its own.
    """
    value = raw.value if hasattr(raw, "value") else str(raw)
    if value != DEGRADED:
        return None
    return gettext(
        "degraded: the health monitor cannot reach this engine, so it is excluded from routing"
    )
