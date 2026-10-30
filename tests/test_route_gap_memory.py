"""#234 Part 2: what the route-gap memory can say about a gap it did not skip.

A remembered gap is skipped before the candidate's slot is taken (#233), so it logs no attempt row at
all. That is the prevention half of #234; the diagnosis half is the row that *is* written, and it has to
say why the router asked a host that cannot answer. `RouteGapTable.why_unknown` is the only place that
knows, so this file pins its whole vocabulary — including the two states that are easy to get wrong:

  * an entry that aged out is not "nothing was ever recorded" — the TTL re-check is deliberate, and the
    next attempt must say so;
  * an engine that answered the route with something other than "no such route" leaves a *positive*
    marker, so a later gap blames the engine's change of mind (`route_answered`), not our memory.

The clock and the TTL are injectable on purpose (they were added for #233's expiry test), so nothing
here waits.
"""
from __future__ import annotations

from llm_router.proxy.route_gaps import (
    GAP_FORGOT_FINGERPRINT,
    GAP_FORGOT_RESET,
    GAP_FORGOT_TTL,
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
    assert table.has(SERVER, PATH, now=101.0)
    assert table.why_unknown(SERVER, PATH, now=101.0) == GAP_KNOWN


def test_an_aged_gap_says_the_ttl_re_check_was_deliberate():
    """An entry that aged out is not a blank: `has()` drops it and records why it stopped believing."""
    table = _table()
    table.note(SERVER, PATH, now=100.0)
    assert not table.has(SERVER, PATH, now=100.0 + 901, ttl_s=900)
    assert table.why_unknown(SERVER, PATH, now=100.0 + 901, ttl_s=900) == GAP_FORGOT_TTL
    assert table.forgotten_paths(SERVER) == {PATH: GAP_FORGOT_TTL}


def test_re_learning_a_gap_replaces_the_reason_it_was_forgotten():
    """One row states one fact: after the router knows again, the next expiry reports `forgotten_ttl`."""
    table = _table()
    table.note(SERVER, PATH, now=100.0)
    table.forget(SERVER, now=110.0)
    assert table.why_unknown(SERVER, PATH, now=111.0) == GAP_FORGOT_FINGERPRINT
    table.note(SERVER, PATH, now=120.0)
    assert table.forgotten_paths(SERVER) == {}
    assert not table.has(SERVER, PATH, now=120.0 + 901, ttl_s=900)
    assert table.why_unknown(SERVER, PATH, now=120.0 + 901, ttl_s=900) == GAP_FORGOT_TTL


def test_the_fingerprint_cycle_is_the_default_reason_for_forgetting():
    """Discovery owns this memory (it re-derives the engine family on the same cadence), so that is the
    reason written unless a caller says otherwise."""
    table = _table()
    table.note(SERVER, PATH, now=100.0)
    table.forget(SERVER)
    assert table.why_unknown(SERVER, PATH) == GAP_FORGOT_FINGERPRINT
    assert not table.has(SERVER, PATH)


def test_a_deletion_says_reset_not_fingerprint():
    """`admin/cascade.py` forgets when a server row is tombstoned; blaming the engine's probe cycle
    would send an operator looking for an upgrade that never happened."""
    table = _table()
    table.note(SERVER, PATH, now=100.0)
    table.forget(SERVER, reason=GAP_FORGOT_RESET, now=110.0)
    assert table.why_unknown(SERVER, PATH, now=111.0) == GAP_FORGOT_RESET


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
        assert table.why_unknown(server, PATH, now=121.0) == GAP_NEVER_TRIED
        assert table.forgotten_paths(server) == {}


def test_a_forget_leaves_the_other_servers_memory_alone():
    table = _table()
    table.note(SERVER, PATH, now=100.0)
    table.note(OTHER_SERVER, PATH, now=100.0)
    table.forget(SERVER, now=110.0)
    assert table.has(OTHER_SERVER, PATH, now=111.0)
    assert table.why_unknown(OTHER_SERVER, PATH, now=111.0) == GAP_KNOWN


def test_answering_the_route_otherwise_is_positive_knowledge():
    """The case #234 must not get wrong: a gap remembered, then the route served, then a gap again.

    The last thing the router knew was that the engine *answers* this path, so the new gap row says
    `route_answered` — the engine changed — rather than repeating an older memory's expiry reason.
    """
    table = _table()
    table.note(SERVER, PATH, now=100.0)
    table.forget(SERVER, now=110.0)
    assert table.why_unknown(SERVER, PATH, now=111.0) == GAP_FORGOT_FINGERPRINT

    table.route_answered(SERVER, PATH, now=120.0)
    assert table.why_unknown(SERVER, PATH, now=121.0) == GAP_ROUTE_ANSWERED
    assert table.paths(SERVER) == []  # the stale gap entry is gone, so the server is eligible again

    # Re-learning the gap after that clears the positive marker too: the reason is the newest fact.
    table.note(SERVER, PATH, now=130.0)
    assert table.forgotten_paths(SERVER) == {}


def test_answering_one_route_says_nothing_about_another():
    table = _table()
    table.note(SERVER, PATH, now=100.0)
    table.route_answered(SERVER, OTHER_PATH, now=110.0)
    assert table.has(SERVER, PATH, now=111.0)
    assert table.why_unknown(SERVER, OTHER_PATH, now=111.0) == GAP_ROUTE_ANSWERED
