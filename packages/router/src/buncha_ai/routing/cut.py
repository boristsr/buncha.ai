"""#406: taking a live machine out of service — a disable is a **cut**, not a drain.

The maintainer ruled it on 2026-12-13, reversing #124's "the switch is an admission gate, not a cut":

> "Only the request in flight. Queued requests do NOT continue going through to the server. The server
> is not to be used. We just don't want to cause an error on the currently processing request."

Three things follow, and they live in three different stores, which is why this door exists:

* **the queue** (`routing/scheduler.py`) — a parked waiter used to keep its place and be handed the next
  slot this machine freed. That is the drain #124 pinned, and it is what made a switched-off engine stay
  in use. Now the machine dispatches nothing more, and the waiters it was holding are released: the ones
  with another live machine in their allowed set stay in the fleet's line and are awarded there (#497),
  the ones whose last allowed machine is this one stop paying `queue_wait_timeout_s` for it.
* **conversation residency** (`routing/residency.py`) — the claim that a given conversation still owns a
  pair's engine cache, which is what makes other callers wait for that pair. #570's owner-donor
  principle read the other way: a machine out of service donates nothing, so its claims end with it.
* **the request already running** — touched by none of this. No slot is taken away, no stream cancelled,
  no refusal written on its way out. That narrow protection is the whole of what the disable preserves.

What this door deliberately does **not** do is sever the connection or cancel anything. #245 stands: a
tunnel agent keeps its socket while its row is disabled, because `disable` is a routing switch and
`revoke` is the connection one. What the switch does stop is **asking** (#937, ruling A): the health loop
probes only an enabled server and is the router's only periodic discovery caller, so a disabled machine
receives no request, no probe and no model refresh, and its status, `last_seen_at` and model rows stop
moving rather than staying current. Nor does it touch pins, route verdicts,
or `warmth`'s engine facts: those describe the machine, and a reversible switch is not a reason to forget
what is loaded in it.

Every caller here is an administrator's act or a policy guard's, not a request's, so nothing on the
request path pays for this: the whole cost is one pass over the machine's waiters and its residency pairs.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..logging_config import get_logger
from .residency import residency_planner
from .scheduler import scheduler_registry

_log = get_logger("routing")


@dataclass(frozen=True)
class ServiceCut:
    """What one cut cost, in the three units an operator reads.

    The counts are the point. `released` and `kept` are the same event seen from either side of #497:
    "the switch ended N waits" and "N waits survived because another machine can still serve them" are
    different answers, and a log line that cannot tell them apart cannot be read against a fleet.
    """

    released: int
    kept: int
    residency_ends: int


def take_out_of_service(server_id: int, *, reason: str) -> ServiceCut:
    """Stop using machine `server_id` now, and say what that ended (#406).

    `reason` names the mechanism for the log line — `operator switch`, `administrator`,
    `private-engine guard`, `engine address check` — because a disabled card has three
    ways to get disabled and three different fixes (#348's badge says which, and this says it again for
    whoever is reading the log rather than the panel).

    Idempotent: a second cut of an already-cut machine releases nothing new and logs the same zeros. A
    machine with no scheduler at all is still worth calling for — its residency claims come from
    health-cycle reads (#366), so they exist on machines nothing has ever routed to.
    """
    released, kept = scheduler_registry.cut_server(
        server_id, ConnectionError(f"server taken out of service: {reason}"))
    residency_ends = residency_planner.forget_server(server_id)
    _log.info("server_out_of_service", server_id=server_id, reason=reason,
              released=released, kept=kept, residency_ends=residency_ends,
              rule="a disable cuts: queued work is released, residency ends, the in-flight request finishes (#406)")
    return ServiceCut(released=released, kept=kept, residency_ends=residency_ends)


def return_to_service(server_id: int) -> None:
    """Put the machine back in rotation after a cut (#406) — an enable is the reverse of a disable.

    Only the queue's flag is reversed: the waiters the cut released are gone (each got its own answer at
    the instant of the switch), and residency is a shadow the next dispatch rewrites. The engine facts in
    `warmth` were never dropped, so an enable needs no re-learn beyond the re-probe #328 already does.
    """
    scheduler_registry.return_to_service(server_id)
