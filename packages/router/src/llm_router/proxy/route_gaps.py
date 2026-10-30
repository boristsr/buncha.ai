"""In-memory memory of "this engine answered: no such route" (#233).

An engine that does not mount ``/v1/audio/speech`` says so with a 404. Until now that answer went into
the request log and was then forgotten, so every later request for that route on that server paid the
round trip again — and with the two-attempt budget two such engines could spend the whole budget and
never reach a third that did implement the route. Nothing else in the router can carry the fact: the
capability overlay (#64) describes *request shapes* a client can ask for (``tools``, ``vision``,
``audio`` content, ``embedding``, ``reasoning``, ``structured_output``), not which HTTP routes an engine
mounts, so an operator cannot declare a route gap today either — #248 owns making that knowledge
declarable and durable, and #197's feature-probe battery owns proving it at discovery.

So this is a convenience memory, not a fact, and it is deliberately small:

* keyed by ``(server, upstream path)`` — a route belongs to a server, and each wire has its own
  upstream path (#163), so a Messages gap says nothing about the OpenAI door;
* written only from the router's endpoint-gap failover branch, i.e. from an answer an engine actually
  gave. A refusal the router raised records nothing;
* read to skip a candidate before its slot is grabbed, so a known gap costs no queue time and no
  engine round trip;
* forgotten on the engine-fingerprint cycle — the same cadence that re-derives the engine family,
  #192's protocol claim and #64's door observations — because that is the moment the engine's
  deployment, and therefore its route table, is re-derived;
* also aged out by a TTL. A fingerprint cycle is rare (first discovery, or an operator's forced
  refresh), and an engine upgrade can add a route without anyone noticing, so the memory must not be
  the reason a working server stays excluded indefinitely;
* never written to disk. A restart forgets everything, which is the point: this is routing load
  shaving, not an observation worth a schema change (#248 decides where that lives).
"""
from __future__ import annotations

import time

# How long one engine's "no such route" answer is believed. Long enough that a chatty client hitting
# the same gap repeatedly stops paying for it, short enough that an engine which gained the route in an
# upgrade is tried again on its own without an operator forcing a re-probe.
GAP_TTL_S = 900

# The ledger classes that mean "this engine has no such route" rather than "this engine is broken",
# spelled once here so routing writes and analytics reads cannot drift apart (#234). Both are failover
# triggers, neither is a health signal (`count_error=False`), and the analytics views that group by
# server count them as that server's `unsupported` number instead of its `errors` — a chat-only host
# asked for speech is not a failing host.
GAP_ENDPOINT = "unsupported_endpoint"      # the engine answered 404 / 405 / 406 / 501 (§7)
GAP_ERROR_BODY = "unsupported_error_body"  # #231: a 200 whose top-level body is an `error` object
GAP_ERROR_CLASSES = frozenset({GAP_ENDPOINT, GAP_ERROR_BODY})


class RouteGapTable:
    """Which upstream routes each server has answered "no such route" for, this process lifetime."""

    def __init__(self) -> None:
        # server_id -> {upstream path: monotonic time of the gap answer}
        self._by_server: dict[int, dict[str, float]] = {}

    def note(self, server_id: int, path: str, *, now: float | None = None) -> None:
        """Record an engine's own "no such route" answer for ``path`` on ``server_id``."""
        self._by_server.setdefault(server_id, {})[path] = now if now is not None else time.monotonic()

    def has(self, server_id: int, path: str, *, now: float | None = None,
            ttl_s: int | None = None) -> bool:
        """Whether this server is currently known to have no ``path``.

        ``now`` / ``ttl_s`` are injectable so expiry is testable without waiting; production callers
        pass neither and get the wall clock plus ``GAP_TTL_S``.
        """
        gaps = self._by_server.get(server_id)
        if not gaps:
            return False
        seen = gaps.get(path)
        if seen is None:
            return False
        current = now if now is not None else time.monotonic()
        if current - seen > (ttl_s if ttl_s is not None else GAP_TTL_S):
            del gaps[path]
            if not gaps:
                self._by_server.pop(server_id, None)
            return False
        return True

    def forget(self, server_id: int) -> None:
        """Drop everything remembered about one server: its engine was just re-fingerprinted."""
        self._by_server.pop(server_id, None)

    def clear(self) -> None:
        self._by_server.clear()

    def paths(self, server_id: int) -> list[str]:
        """What is currently remembered about one server — for tests and diagnostics only."""
        return sorted(self._by_server.get(server_id, {}))


route_gaps = RouteGapTable()
