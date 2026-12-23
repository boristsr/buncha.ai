"""In-memory memory of "this engine answered: no such route" (#233, #234).

An engine that does not mount ``/v1/audio/speech`` says so with a 404. Until #233 that answer went into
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
* **written through** :func:`note_gap`, which logs the mark (#924). The skip it causes is silent by
  design — no row, no queue time, no line — so the mark is the only moment this memory is visible in the
  log, and an operator staring at a machine that looks idle has to be able to see that the router stopped
  sending it this route. A gap that ends because the route answered goes the same way through
  :func:`note_route_answered`, which says so once, on the request that ended the skip. The memory itself
  also reads back per server at ``GET /admin/api/v1/servers/{id}/route-gaps``;
* **kept until something says the engine's route table may have moved** — the maintainer's decision on
  #233 (2026-10-30), replacing the 15-minute timeout this module first shipped with, **except for an
  error-body gap** (#925, ruled 2026-12-23): a 404-shaped ``unsupported_endpoint`` gap stays permanent,
  while a 200-with-error ``unsupported_error_body`` gap (the mid-swap lie #231/#340) expires after
  :data:`GAP_ERROR_BODY_TTL_S` (15 minutes) so the host is re-probed. Every gap is dropped when the
  engine verdict is re-derived and the engine family or version actually changed
  (``forgotten_version``), when a forced re-probe re-derives it with nothing changed
  (``forgotten_refresh``: an operator's *Refresh models*, or a tunnel agent reconnecting to its engine
  and re-probing), when the server row is deleted (``forgotten_reset``), when that path answers with
  something other than a gap (``route_answered``), or — error-body only — when its TTL runs out
  (``expired``). Nothing else ages out on a clock;
* kept *un-believed* rather than silently deleted: every drop records why it happened, so the attempt
  row that rediscovery produces can say whether the router had never tried this pair or had known and
  forgot it (#234 Part 2). That is what turns the Requests page into the answer to "why was this sent
  to a host that cannot do it";
* never written to disk. A restart forgets everything — the gaps and the reasons they were forgotten,
  since a new process has no history to explain (#234 Part 2). #248 decides where the durable version
  lives, and #254 records what to watch now that nothing ages out on a clock.
"""
from __future__ import annotations

import time

from ..logging_config import get_logger

log = get_logger("route_gaps")

# The ledger classes that mean "this engine has no such route" rather than "this engine is broken",
# spelled once here so routing writes and analytics reads cannot drift apart (#234). Both are failover
# triggers, neither is a health signal (`count_error=False`), and the analytics views that group by
# server count them as that server's `unsupported` number instead of its `errors` — a chat-only host
# asked for speech is not a failing host.
GAP_ENDPOINT = "unsupported_endpoint"      # the engine answered 404 / 405 / 406 / 501 (§7)
GAP_ERROR_BODY = "unsupported_error_body"  # #231: a 200 whose top-level body is an `error` object
GAP_ERROR_CLASSES = frozenset({GAP_ENDPOINT, GAP_ERROR_BODY})

# #925: only the 200+error lie expires on a clock (15 minutes, the timeout #233 replaced). A real
# 404 route-absent answer stays permanent as #233 ruled; a served 2xx still clears either for good.
GAP_ERROR_BODY_TTL_S = 15 * 60.0

# #234 Part 2 — why a gap attempt happened at all. A candidate whose gap is remembered is skipped
# before its slot is grabbed (#233), so it spends no round trip and logs **no row**: every gap row in
# the ledger is therefore an attempt that learned something new, and the question an operator asks at
# that row is not "what did the engine answer" (the status already says) but "why did the router ask
# in the first place". These are the possible answers, recorded on the attempt row's `gap_reason`.
#
# `known` is the remainder rather than the rule: both dispatch loops now check this table before they
# ask (the HTTP walk and the realtime turn), so a row can only read `known` when the gap answer arrived
# while that attempt was already in flight — the row describes a dispatch that started before the
# router knew.
GAP_KNOWN = "known"                          # the answer arrived while this attempt was already running
GAP_NEVER_TRIED = "never_tried"              # this server has never answered "no such route" on this path
GAP_ROUTE_ANSWERED = "route_answered"        # its last answer on this path was something else: the route
                                             # was there and is gone again (an engine change, not our memory)
GAP_FORGOT_VERSION = "forgotten_version"     # a re-fingerprint reported a different engine family or
                                             # version (#87): the deployment moved, so its route table
                                             # may have moved with it
GAP_FORGOT_REFRESH = "forgotten_refresh"     # a forced re-probe re-derived the engine verdict and found
                                             # the same engine: an operator's Refresh models, or a tunnel
                                             # agent reconnecting. The memory went because it was asked
                                             # to, not because anything moved
GAP_FORGOT_RESET = "forgotten_reset"         # the server row was deleted, so its memory went with it
GAP_EXPIRED = "expired"                      # #925: an unsupported_error_body gap reached its 15 min TTL
GAP_REASONS = frozenset({GAP_KNOWN, GAP_NEVER_TRIED, GAP_ROUTE_ANSWERED, GAP_FORGOT_VERSION,
                         GAP_FORGOT_REFRESH, GAP_FORGOT_RESET, GAP_EXPIRED})


class RouteGapTable:
    """Which upstream routes each server has answered "no such route" for, this process lifetime."""

    def __init__(self) -> None:
        # server_id -> {upstream path: monotonic time of the gap answer}
        self._by_server: dict[int, dict[str, float]] = {}
        # #925: which remembered pairs came from a 200+error lie (the only gaps that expire on a
        # clock); a pair re-noted as a real 404-shaped gap is removed from this set.
        self._error_body: dict[int, set[str]] = {}
        # #234 Part 2: gap answers that are no longer *believed*, with the reason they stopped being.
        # Dropping an entry silently is what made the ledger unable to answer "why was this sent to a
        # host that cannot do it", so the reason survives the drop. It says why this table was empty,
        # not that the route was missing all along — an engine that gained the route and lost it again
        # keeps the marker of the older answer until something re-answers the path.
        # server_id -> {upstream path: (reason, monotonic time it was dropped)}
        self._forgotten: dict[int, dict[str, tuple[str, float]]] = {}

    def note(self, server_id: int, path: str, *, error_class: str = GAP_ENDPOINT,
             now: float | None = None) -> None:
        """Record an engine's own "no such route" answer for ``path`` on ``server_id``.

        The dispatch path calls :func:`note_gap` rather than this, so the mark reaches the log too; this
        is the bare write, used by the tests that only need the memory filled.

        Re-learning a gap also clears the *forgotten* marker for that pair: from now on the router
        knows again, so a later drop reports its own reason afresh rather than repeating an older one
        (#66 — one row states one fact, not the history of how it got there). ``error_class`` records
        whether this is a 404-shaped gap (permanent) or a 200+error lie (expires after
        :data:`GAP_ERROR_BODY_TTL_S`, #925).
        """
        self._by_server.setdefault(server_id, {})[path] = now if now is not None else time.monotonic()
        self._forgotten.get(server_id, {}).pop(path, None)
        if error_class == GAP_ERROR_BODY:
            self._error_body.setdefault(server_id, set()).add(path)
        else:
            self._error_body.get(server_id, set()).discard(path)

    def _expire_if_due(self, server_id: int, path: str, now: float | None = None) -> bool:
        """Drop an error-body gap once its TTL has elapsed; return whether it is still believed."""
        seen = (self._by_server.get(server_id) or {}).get(path)
        if seen is None:
            return False
        if path in (self._error_body.get(server_id) or set()):
            current = now if now is not None else time.monotonic()
            if current - seen >= GAP_ERROR_BODY_TTL_S:
                self._drop(server_id, path, GAP_EXPIRED, current)
                return False
        return True

    def has(self, server_id: int, path: str, *, now: float | None = None) -> bool:
        """Whether this server is currently known to have no ``path``.

        A 404-shaped gap stands until an event drops it — a changed engine verdict, a forced re-probe,
        a deleted server row, or the path answering with something else (#233, maintainer's decision
        2026-10-30). A 200+error liar's gap expires after 15 minutes instead (#925). A skipped
        candidate logs no row, so the drop reason is what the next attempt reports through
        :meth:`why_unknown`.
        """
        return self._expire_if_due(server_id, path, now)

    def forget(self, server_id: int, *, reason: str = GAP_FORGOT_REFRESH,
               now: float | None = None) -> int:
        """Drop everything believed about one server, and return how many pairs went.

        Called from the discovery cycle (#233): the engine verdict is being re-derived, which is the
        only moment its route table can honestly be said to have moved. ``reason`` says which kind of
        re-derivation this was — :data:`GAP_FORGOT_VERSION` when the detected family or version differs
        from the stored one, :data:`GAP_FORGOT_REFRESH` when it did not and somebody simply asked for
        a fresh probe. The count exists so the cycle can log that it cleared something; zero is the
        ordinary case and records nothing.
        """
        current = now if now is not None else time.monotonic()
        dropped = 0
        for path in list(self._by_server.get(server_id, {})):
            self._drop(server_id, path, reason, current)
            dropped += 1
        return dropped

    def clear(self) -> None:
        """Drop everything this process believes, forgotten markers included.

        A restart is the real case: a new process has no routing memory *and* no history of having had
        one, so the next attempt on a pair must read `never_tried`, not `forgotten_reset` for a gap
        nobody in this process ever saw. The only route to `forgotten_reset` is a server row being
        deleted while the process still remembers it (`admin/cascade.py`).

        The test conftest calls this per module for the same reason #148 clears every other
        server-keyed registry: the schema is recreated, so ids restart from 1, and a marker left by the
        wiped database would otherwise describe a different server wearing the same id.
        """
        self._by_server.clear()
        self._error_body.clear()
        self._forgotten.clear()

    def route_answered(self, server_id: int, path: str, *, now: float | None = None) -> bool:
        """The engine answered ``path`` with something *other* than "no such route".

        A 2xx, a 4xx rejection or a cold-model 503 all mean the route is mounted — the engine took the
        request and had an answer about it — so the gap entry for this pair is stale and goes. The
        positive answer is itself recorded, so a later gap on the same pair reads `route_answered`
        ("the last time we asked, it answered") instead of the misleading `forgotten_*`: without this,
        a host whose route came and went would keep blaming its old memory for a gap it no longer had.

        Returns whether there *was* a remembered gap to drop, which is the difference between an
        ordinary request and the end of a skip (#924). Every answered request lands here, so the answer
        is what lets the caller log one line for the case that changes what the router does and none for
        the traffic that merely confirms what it already knew.
        """
        had_gap = path in (self._by_server.get(server_id) or {})
        self._by_server.get(server_id, {}).pop(path, None)
        self._error_body.get(server_id, set()).discard(path)
        self._forgotten.setdefault(server_id, {})[path] = (
            GAP_ROUTE_ANSWERED, now if now is not None else time.monotonic())
        return had_gap

    def why_unknown(self, server_id: int, path: str, *, now: float | None = None) -> str:
        """Why this pair was not being skipped at dispatch — the attempt row's `gap_reason` (#234).

        Read *before* the gap answer is `note`d, so it describes the router's state at the moment it
        chose to ask. `known` means the entry appeared after that check — a concurrent request learned
        it while this attempt was in flight — which is the honest reading of a row that says the engine
        was asked anyway. An expired error-body gap reads ``expired`` (#925).
        """
        if self._expire_if_due(server_id, path, now):
            return GAP_KNOWN
        marker = (self._forgotten.get(server_id) or {}).get(path)
        if marker is not None:
            return marker[0]
        return GAP_NEVER_TRIED

    def _drop(self, server_id: int, path: str, reason: str, now: float) -> None:
        """Stop believing one pair, and remember why."""
        gaps = self._by_server.get(server_id)
        if gaps is not None:
            gaps.pop(path, None)
            if not gaps:
                self._by_server.pop(server_id, None)
        error_body = self._error_body.get(server_id)
        if error_body is not None:
            error_body.discard(path)
            if not error_body:
                self._error_body.pop(server_id, None)
        self._forgotten.setdefault(server_id, {})[path] = (reason, now)

    def paths(self, server_id: int, *, now: float | None = None) -> list[str]:
        """What is currently remembered about one server — for tests and diagnostics only."""
        for path in list(self._by_server.get(server_id, {})):
            self._expire_if_due(server_id, path, now)
        return sorted(self._by_server.get(server_id, {}))

    def remembered(self, server_id: int, *, now: float | None = None) -> list[tuple[str, float]]:
        """What is remembered about one server, as ``(path, seconds since the answer)``, oldest first.

        :meth:`paths` gives the same set without the age. The admin view needs the age (#924) because
        "how long has the router been refusing this route?" is the next question an operator asks, and
        #233 rules out an expiry that would answer it — so the only honest answer is how old the mark is.
        Seconds are monotonic, which makes them this process's uptime rather than wall time: the memory
        dies with the process anyway.
        """
        current = now if now is not None else time.monotonic()
        for path in list(self._by_server.get(server_id, {})):
            self._expire_if_due(server_id, path, current)
        gaps = self._by_server.get(server_id) or {}
        return sorted(((path, current - seen) for path, seen in gaps.items()),
                      key=lambda item: item[1], reverse=True)

    def forgotten_paths(self, server_id: int) -> dict[str, str]:
        """The pairs this server used to know about, as ``path: reason`` (#234 Part 2 diagnostics)."""
        return {path: reason for path, (reason, _) in self._forgotten.get(server_id, {}).items()}


route_gaps = RouteGapTable()


def note_gap(server_id: int, path: str, *, error_class: str, caller_named: bool,
             now: float | None = None) -> str:
    """Remember one "no such route" answer, in the memory **and** in the log, and return its `gap_reason`.

    This is the dispatch path's only way to mark a gap (#924), and the log line is the point of the
    function rather than a courtesy. A remembered gap makes every later request skip this server *before
    dispatch*, and a skip writes no ledger row, no queue time and no line (#233's design, which is what
    makes it cheap). So the mark is the single moment the fact exists anywhere an operator can read, and
    until now it existed nowhere: the 2026-12-20 blackout of a healthy machine read as an idle one for
    one hour and forty-nine minutes, and was found by reading the deployed code.

    It is one line per mark, not one per skip, and that is what keeps it at info level: a gap is learned
    once per (server, path) per process lifetime, because every later attempt on that pair is skipped
    before it dispatches.

    `error_class` says which answer arrived — :data:`GAP_ENDPOINT` for a 404-shaped one,
    :data:`GAP_ERROR_BODY` for a success status that answered `error` (#231) — and `caller_named` says
    whether the client's own model string chose this machine (`<server>/<model>`, #340). Those two are
    what separate "this engine has no speech route" from the case that cost the blackout: an engine
    mid-reload lying about a route its caller named.

    The `gap_reason` is read *here*, before the write, and returned for the attempt row (#234 Part 2).
    Five call sites each repeating that ordering was five chances to get it the wrong way round, which is
    a row that blames the router's memory for a gap the engine just reported.
    """
    reason = route_gaps.why_unknown(server_id, path, now=now)
    route_gaps.note(server_id, path, error_class=error_class, now=now)
    log.info(
        "route_gap_noted", server_id=server_id, path=path, error_class=error_class,
        caller_named=caller_named, gap_reason=reason,
    )
    return reason


def note_route_answered(server_id: int, path: str, *, now: float | None = None) -> None:
    """Stop believing a gap because the route answered, and say so when there was one to believe (#924).

    The dispatch path calls this on every request the engine answers about its route, so the bare write
    would have to be silent: a line per served request is the log buried under traffic, and for almost
    all of them nothing changed. What *is* worth a line is the moment a skip ends — the other half of the
    pair this ticket exists for. On 2026-12-20 the mark was invisible, and the clear came from a
    fingerprint cycle that logged (`discovery_gap_memory_cleared`); a route that came back through live
    traffic ended just as silently, and an operator watching for the machine to return had nothing.
    """
    if route_gaps.route_answered(server_id, path, now=now):
        log.info("route_gap_answered", server_id=server_id, path=path)

