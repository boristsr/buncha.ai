"""Reachability: the router's own reason not to put a machine **first** (#556).

Two questions hide behind one word, and this module answers only the second.

* **May this machine be tried at all?** That is `proxy/eligibility.py::_is_live` — a disabled owner, a
  disabled row, the health loop's `degraded` mark, a tunnel whose agent is gone. It is a hard exclusion:
  the candidate is not in the pool, the request answers the #32 refusal instead, and nothing in this
  module changes that.
* **Should it be tried before another candidate?** That is here for the ordering half. `backoff` is a
  ranking fact: the machine stays in the pool and goes behind every candidate it is not. Since **#1111**
  (amending #556), a **`trip`** is also a hard dispatch exclusion, sole candidate included: no slot or
  engine attempt is made while its deadline is open, a request whose only candidates are tripped gets a
  fast `503 model_unavailable` with the remaining trip as `Retry-After` (admission note `tripped`), and
  the first request after expiry — or any successful discovery/health probe, which clears the trip — is
  its re-test.

Why not `routing/startability.py`. Startability's `refused` is #312's load-failure memory: *this machine
failed to bring this model up inside its window*, which ends when the load window does and says nothing
about whether the engine answers at all. The arrow runs the other way: an engine that does not answer
makes every load attempt on it fail, and a machine whose engine is dead but whose stored `ServerModel`
row still says `ready` (#556's 150 failed rows all carried `model_status=ready`) is startability-clean.
Making `refused` mean both would put two clocks with different endings on one state, which is exactly the
reason startability is a projection rather than a grab bag.

Two facts, one reading
----------------------
`backoff` — #32's window, opened by the **health cycle** (`record_probe_failure` after a failed probe,
`advance_backoff` for a cycle that could not probe at all) and closed by the first success. The router
wrote it when it decided to stop asking, so reading it is reading the router's own decision, not a
heuristic layered on top. `proxy/backoff.py::in_backoff_window` is the single definition of "open", shared
with `retry_after_seconds` since 35242a2, so the ordering and the refusal cannot disagree about whether a
machine is being avoided.

`trip` — the **dispatch path's** observation, since the health cycle does not always make one soon enough.
A machine that answers `GET /models` and fails every inference request — a model that will not load, an
engine that dies on generate, a proxy in front that only breaks on POST — is healthy by probe and useless
by traffic, and #32's window never opens for it. So the failures the request path already counted
(`ServerRuntime.update(ok=False)`, §7's fault count: transport errors, upstream 5xx, stream errors — not
the 4xx a client caused, which is recorded with `count=False`) trip the machine on their own. Where and
how long is `routing/metrics.py`'s to say; what is ruled here is that the trip is *reachability*, so the
same one reading answers every strategy's ordering and every load measure that would otherwise credit a
machine whose slots free themselves because attempts die in a tenth of a second. #1111's amendment moved
the trip from a rank-last preference to a hard dispatch skip after three counted failures, because a
sole-candidate machine had no other candidate to lose to and re-dialled a dead box on every request.
"""
from __future__ import annotations

from ..models import Server
from ..proxy.backoff import in_backoff_window
from .metrics import metrics_registry

# The two reasons, spelled once so a log line, a docstring and a test can name the same thing.
BACKOFF = "backoff"
TRIP = "trip"


def unreachable_reason(server: Server) -> str | None:
    """Why this machine should sort behind the candidates it is not, or `None`.

    `backoff` first: it is the fact the health cycle wrote, it is bounded by the same window the refusal
    quotes, and it is the older half of this reading. Only a machine the router has not yet been told to
    avoid can reach the trip.
    """
    if in_backoff_window(server):
        return BACKOFF
    rt = metrics_registry.peek(server.id)
    if rt is not None and rt.engine_tripped():
        return TRIP
    return None


def unreachable(server: Server) -> bool:
    """`bool` form, for sort keys that only need the fact and not the reason."""
    return unreachable_reason(server) is not None
