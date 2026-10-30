"""#234 Part 2, as amended by #233: what the route-gap memory can say about a gap it did not skip.

A remembered gap is skipped before the candidate's slot is taken (#233), so it logs no attempt row at
all. That is the prevention half of #234; the diagnosis half is the row that *is* written, and it has to
say why the router asked a host that cannot answer. `RouteGapTable.why_unknown` is the only place that
knows, so this file pins its whole vocabulary — including the two states that are easy to get wrong:

  * an entry that was dropped is not "nothing was ever recorded" — the next attempt must say which kind
    of drop it was, because the operator's question differs between an engine that moved and a refresh
    somebody pressed;
  * an engine that answered the route with something other than "no such route" leaves a *positive*
    marker, so a later gap blames the engine's change of mind (`route_answered`), not our memory.

The clock is injectable on purpose (it was added for #233's expiry test, and the drop ledger still wants
it), so nothing here waits. #233's decision to drop the timeout is asserted by
`test_a_gap_stands_for_the_process_lifetime`, and the events that do drop it are asserted through the
discovery cycle in `tests/test_gap_invalidation_events.py`.
"""
from __future__ import annotations

from llm_router.proxy.route_gaps import (
    GAP_FORGOT_REFRESH,
    GAP_FORGOT_RESET,
    GAP_FORGOT_VERSION,
    GAP_KNOWN,
    GAP_NEVER_TRIED,
    GAP_ROUTE_ANSWERED,
    RouteGapTable,
)

SERVER, OTHER_SERVER = 11, 12
PATH = "/v1/audio/speech"
OTHER_PATH = "/v1/chat/completions"


def _table() -> RouteGapTable:
    return RouteGapTable()


def test_a_route_that_was_never_answered_says_so():
    """The default answer for a pair with no history: nothing was known because nothing was asked."""
    table = _table()
    assert table.why_unknown(SERVER, PATH) == GAP_NEVER_TRIED
    assert table.why_unknown(OTHER_SERVER, PATH) == GAP_NEVER_TRIED
    # Paths are per route (#163): a gap on one door says nothing about the other.
    table.note(SERVER, PATH)
    assert table.why_unknown(SERVER, OTHER_PATH) == GAP_NEVER_TRIED


def test_a_remembered_gap_still_reports_a_discovery_before_the_skip():
    """`known` describes the narrow case where the answer arrived after the dispatch check.

    The HTTP walk skips on `has()`, so a row can only reach this state when a concurrent request noted
    the gap while the attempt was already in flight — the row must not claim the router was surprised.
    """
    table = _table()
    table.note(SERVER, PATH, now=100.0)
    assert table.has(SERVER, PATH)
    assert table.why_unknown(SERVER, PATH) == GAP_KNOWN


def test_a_gap_stands_for_the_process_lifetime():
    """The maintainer's decision on #233: nothing ages out, so an answer keeps saving the round trip.

    The timeout this memory first shipped with needed a `now` far enough past the answer to expire it.
    There is no such argument now, so the same two calls a simulated day apart must still read as
    believed: only an event moves an entry to the forgotten ledger.
    """
    table = _table()
    table.note(SERVER, PATH, now=100.0)
    assert table.has(SERVER, PATH)
    assert table.why_unknown(SERVER, PATH) == GAP_KNOWN
    assert table.forgotten_paths(SERVER) == {}


def test_forget_reports_the_pairs_it_dropped():
    """The count is what lets the discovery cycle log that it cleared something, and stay silent at zero."""
    table = _table()
    table.note(SERVER, PATH, now=100.0)
    table.note(SERVER, OTHER_PATH, now=101.0)
    assert table.forget(SERVER, reason=GAP_FORGOT_REFRESH, now=110.0) == 2
    assert table.forget(SERVER, reason=GAP_FORGOT_REFRESH, now=111.0) == 0
    assert table.forgotten_paths(SERVER) == {PATH: GAP_FORGOT_REFRESH, OTHER_PATH: GAP_FORGOT_REFRESH}


def test_re_learning_a_gap_replaces_the_reason_it_was_forgotten():
    """One row states one fact: after the router knows again, the next drop reports its own reason."""
    table = _table()
    table.note(SERVER, PATH, now=100.0)
    table.forget(SERVER, reason=GAP_FORGOT_REFRESH, now=110.0)
    assert table.why_unknown(SERVER, PATH) == GAP_FORGOT_REFRESH
    table.note(SERVER, PATH, now=120.0)
    assert table.forgotten_paths(SERVER) == {}
    assert table.why_unknown(SERVER, PATH) == GAP_KNOWN
    table.forget(SERVER, reason=GAP_FORGOT_VERSION, now=130.0)
    assert table.why_unknown(SERVER, PATH) == GAP_FORGOT_VERSION


def test_a_re_probe_is_the_default_reason_for_forgetting():
    """Discovery owns this memory (it re-derives the engine verdict on the same cadence), so a forced
    re-probe is the reason written unless a caller says otherwise."""
    table = _table()
    table.note(SERVER, PATH, now=100.0)
    table.forget(SERVER)
    assert table.why_unknown(SERVER, PATH) == GAP_FORGOT_REFRESH
    assert not table.has(SERVER, PATH)


def test_a_version_change_is_named_apart_from_a_re_probe():
    """An engine whose family or version moved may have mounted the route, which is a different fact from
    "an operator asked for a fresh probe"; the two reasons send an operator to different questions."""
    table = _table()
    table.note(SERVER, PATH, now=100.0)
    table.forget(SERVER, reason=GAP_FORGOT_VERSION, now=110.0)
    assert table.why_unknown(SERVER, PATH) == GAP_FORGOT_VERSION


def test_a_deletion_says_reset_not_a_re_probe():
    """`admin/cascade.py` forgets when a server row is tombstoned; blaming the engine's probe cycle
    would send an operator looking for a refresh that never happened."""
    table = _table()
    table.note(SERVER, PATH, now=100.0)
    table.forget(SERVER, reason=GAP_FORGOT_RESET, now=110.0)
    assert table.why_unknown(SERVER, PATH) == GAP_FORGOT_RESET


def test_a_reset_leaves_no_history_at_all():
    """A new process has neither a gap nor a reason for one: the next attempt is a fresh discovery.

    Marking the drop as `forgotten_reset` on a restart would make the row explain a memory this process
    never had, and #148's per-module schema reset reuses server ids — so a leftover marker would describe
    a different server wearing the same id. `forgotten_reset` belongs to a deleted server row instead.
    """
    table = _table()
    table.note(SERVER, PATH, now=100.0)
    table.note(OTHER_SERVER, PATH, now=100.0)
    table.forget(OTHER_SERVER, reason=GAP_FORGOT_RESET, now=110.0)
    table.clear()
    assert not table.has(SERVER, PATH) and not table.has(OTHER_SERVER, PATH)
    for server in (SERVER, OTHER_SERVER):
        assert table.why_unknown(server, PATH) == GAP_NEVER_TRIED
        assert table.forgotten_paths(server) == {}


def test_a_forget_leaves_the_other_servers_memory_alone():
    table = _table()
    table.note(SERVER, PATH, now=100.0)
    table.note(OTHER_SERVER, PATH, now=100.0)
    table.forget(SERVER, now=110.0)
    assert table.has(OTHER_SERVER, PATH)
    assert table.why_unknown(OTHER_SERVER, PATH) == GAP_KNOWN


def test_answering_the_route_otherwise_is_positive_knowledge():
    """The case #234 must not get wrong: a gap remembered, then the route served, then a gap again.

    The last thing the router knew was that the engine *answers* this path, so the new gap row says
    `route_answered` — the engine changed — rather than repeating an older memory's drop reason.
    """
    table = _table()
    table.note(SERVER, PATH, now=100.0)
    table.forget(SERVER, reason=GAP_FORGOT_VERSION, now=110.0)
    assert table.why_unknown(SERVER, PATH) == GAP_FORGOT_VERSION

    table.route_answered(SERVER, PATH, now=120.0)
    assert table.why_unknown(SERVER, PATH) == GAP_ROUTE_ANSWERED
    assert table.paths(SERVER) == []  # the stale gap entry is gone, so the server is eligible again

    # Re-learning the gap after that clears the positive marker too: the reason is the newest fact.
    table.note(SERVER, PATH, now=130.0)
    assert table.forgotten_paths(SERVER) == {}


def test_answering_one_route_says_nothing_about_another():
    table = _table()
    table.note(SERVER, PATH, now=100.0)
    table.route_answered(SERVER, OTHER_PATH, now=110.0)
    assert table.has(SERVER, PATH)
    assert table.why_unknown(SERVER, OTHER_PATH) == GAP_ROUTE_ANSWERED
