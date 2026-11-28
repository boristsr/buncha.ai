"""**SPEC-C1** (#514) — a supplied parent is evidence for identity, and never a claim.

Design test. The ruling is the specification, and a red test here means the router does not do what
was asked, not that a test got stale.

Ruled on 2026-11-28 by the maintainer on #476, in the second half of that review:

    Should `previous_response_id` feed conversation identity? — Yes: a supplied parent counts as
    evidence. It is evidence, not proof, and it does not by itself make a hard route or a claim on a
    machine.

Three clauses, and this file proves each one on its own traffic rather than reading them off one row:

* **evidence** — a named parent corroborates the identity the message fingerprint reached, and supplies
  one where the body gave the fingerprint nothing to read. #442 is the finding behind it: the inferred
  identity can diverge from what the caller means, and a `/v1/responses` turn had no identity at all
  before #514 because #165's fingerprint read `messages` while that surface carries `input`.
* **not proof** — a parent does not outvote a chain the router itself recognised. The disagreement is
  recorded (`diverged`) rather than settled by a string the caller typed.
* **never a claim** — a parent moves no pin, no lease, no residency hold and no candidate. §6.8's hard
  route is decided in `routing/sticky.py` without consulting any verdict, and the residency machinery is
  handed the fingerprint's own id, because what a machine's cache holds is a physical fact and a name
  the router was told about is not evidence about it.

What already exists is careful, and it is not this. `tests/test_conversation_identity.py` measures the
fingerprint — what a message chain identifies — and never sees a `previous_response_id`.
`tests/test_conversation_telemetry.py` measures that identity rides into served and refused rows.
`tests/test_chain_shadow.py` and `tests/test_design_thrash.py` measure the parent as a **route**: which
machine a chain turn goes to, and what its body could be rebuilt on. None of them asks what the parent
says about *which conversation this is*, which is the half #476 ruled on and the half #514 built. See
`tests/sim_fleet.py`.
"""

from __future__ import annotations

import pytest

from llm_router.db import get_session_factory
from llm_router.models import RequestLog, ResponseState
from llm_router.routing.conversation import (
    PARENT_VERDICTS,
    ConvIdentity,
    ParentEvidence,
    resolve_identity,
)
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

pytestmark = pytest.mark.slow

# Long enough that a turn clears the residency floor this rig lowers, so the boundary proof below asks
# a real residency question rather than a `None` one (#66).
LONG = "x" * 1_200

KNOBS = {
    "conv_telemetry_enabled": True,
    # Small blocks so a two-item body is measurable in the columns rather than rounding to zero.
    "conv_block_chars": 400,
    # The shadow is the only reader that exposes which conversation the residency machinery is holding,
    # and `shadow_interrupt_id` is what the "never a claim" proof reads. Enforcement stays off: nothing
    # here may make a caller wait.
    "conv_shadow_enabled": True,
    "conv_residency_floor_chars": 400,
    "queue_wait_timeout_s": 20.0,
}


def _solo_fleet(**overrides) -> dict:
    """One box, one slot, two keys.

    One machine on purpose: every assertion below is about *which conversation the row names*, and a
    second box would only let a routing difference stand in for an identity one. The second key exists
    for the ownership proof — #141 makes another caller's response id unreadable as evidence, and that
    needs a real second credential rather than a stated one.
    """
    settings = dict(KNOBS)
    settings.update(overrides)
    return {
        "engines": [EngineSpec(name="solo", models=("m1",), turn_ms=40)],
        "servers": [ServerSpec(name="solo", engine="solo", max_concurrent=1)],
        "keys": [KeySpec(label="caller"), KeySpec(label="other")],
        "settings": settings,
    }


async def _rows_named(fleet, want: int) -> list:
    rows = await fleet.wait_rows(want)
    assert len(rows) >= want
    return rows


# --------------------------------------------------------------------------- the gap #514 closes
async def test_the_turn_that_opened_a_chain_now_has_an_identity():
    """A `/v1/responses` turn carries a conversation identity, and no verdict because it named none.

    This is the precondition the ruling's evidence half needs and the code did not have: #165's
    fingerprint read `messages`, so the surface that owns `previous_response_id` produced rows with no
    identity at all, and a chain had no first link for its children to continue.
    """
    async with sim_fleet(**_solo_fleet()) as fleet:
        first = await fleet.response("caller", "m1", chain="ev-open", turn=1)
        assert first.status_code == 200, first.text

        row = (await _rows_named(fleet, 1))[0]
        assert row.conversation_id is not None, (
            "a Responses turn still has no identity: `chain_from_body` is not reading `input` on the "
            "surface that defines it, so no later turn can be told it continues this one"
        )
        assert row.conv_turn_no == 1
        # Nothing was supplied, so nothing was corroborated. NULL is "not asked", never "the caller
        # agreed with the router" (#66) — the distinction the whole verdict vocabulary exists for.
        assert row.conv_parent_verdict is None


# --------------------------------------------------------------------------- evidence
async def test_a_turn_carrying_only_its_new_turn_is_resolved_by_its_parent():
    """A body that says nothing about what it continues, naming a parent, continues the parent.

    The caller sent one new turn and named the response it follows. The fingerprint can only see that
    one turn, so it reaches a brand-new identity with nothing under it — an *ambiguous* inference, not
    a competing one — and #476's evidence is what settles which conversation this is: the parent's, at
    the parent's turn number plus one.
    """
    async with sim_fleet(**_solo_fleet()) as fleet:
        first = await fleet.response("caller", "m1", chain="ev-res", turn=1)
        assert first.status_code == 200, first.text
        second = await fleet.response("caller", "m1", chain="ev-res", turn=2,
                                      previous_response_id=first.json()["id"])
        assert second.status_code == 200, second.text

        rows = await _rows_named(fleet, 2)
        opened, follow = rows[0], rows[1]
        assert follow.conv_parent_verdict == "resolved", (
            f"a turn that named its parent and carried only a new turn was not resolved by it "
            f"(verdict {follow.conv_parent_verdict!r})"
        )
        assert follow.conversation_id == opened.conversation_id, (
            "the follow-up names a different conversation than the turn that opened the chain: the "
            "parent is being read as a route and thrown away as evidence, which is the behaviour this "
            "ticket was filed to end"
        )
        assert follow.conv_turn_no == 2
        # What the row describes about the *body* is still the body's own: one turn, no known prefix
        # under it. The identity came from the parent; the size of what was sent did not.
        assert follow.conv_prefix_blocks == 0
        # And the route half is untouched: §6.8 still puts this turn where its chain lives, which is
        # the same machine it would have gone to with #514 absent.
        assert follow.pin_state == "sticky"


async def test_a_chain_counts_turns_no_fingerprint_ever_saw():
    """A chain advances through its own records, not through bodies the router could read.

    Three turns, each carrying only its new turn — the shape a Responses client actually sends. The
    fingerprint never sees turns 2 and 3 continue anything, so without #514 this would be three
    unrelated conversations; with it, one conversation at turns 1, 2 and 3.
    """
    async with sim_fleet(**_solo_fleet()) as fleet:
        first = await fleet.response("caller", "m1", chain="ev-count", turn=1)
        prev = first.json()["id"]
        for turn in (2, 3):
            resp = await fleet.response("caller", "m1", chain="ev-count", turn=turn,
                                        previous_response_id=prev)
            assert resp.status_code == 200, resp.text
            prev = resp.json()["id"]

        rows = await _rows_named(fleet, 3)
        assert [r.conv_turn_no for r in rows] == [1, 2, 3], (
            f"the chain did not count its own turns: {[r.conv_turn_no for r in rows]}"
        )
        assert len({r.conversation_id for r in rows}) == 1, (
            "one chain of three turns identified as three conversations — a turn resolved from its "
            "parent must hand the next turn the identity it resolved to, or the count restarts"
        )
        assert [r.conv_parent_verdict for r in rows] == [None, "resolved", "resolved"]
        # Every follow-up still reports the size of the body it actually carried — identical here,
        # because each one was a single new turn. The identity grew and the measured chain did not.
        assert rows[1].conv_chain_chars == rows[2].conv_chain_chars


async def test_a_body_that_carries_its_history_is_corroborated_not_replaced():
    """Parent and fingerprint agree, and the row says so rather than hiding the agreement.

    The follow-up re-sent its history under `input`, so the fingerprint resumed the chain on its own
    and the named parent matched it. The verdict is the point: a later reader can tell an identity two
    sources agree on from one the router guessed alone, which is what #442 asked to be able to see.
    """
    async with sim_fleet(**_solo_fleet()) as fleet:
        first = await fleet.response("caller", "m1", chain="ev-confirm", turn=1)
        assert first.status_code == 200, first.text
        second = await fleet.response(
            "caller", "m1", chain="ev-confirm", turn=2, previous_response_id=first.json()["id"],
            extra={"input": [{"role": "user", "content": "ev-confirm|1"},
                             {"role": "user", "content": "ev-confirm|2"}]},
        )
        assert second.status_code == 200, second.text

        rows = await _rows_named(fleet, 2)
        opened, follow = rows[0], rows[1]
        assert follow.conv_parent_verdict == "confirmed"
        assert follow.conversation_id == opened.conversation_id
        assert follow.conv_turn_no == 2
        # The fingerprint's own evidence is on the row and is bigger than the one-turn body's: this
        # turn carried its history, and `resolved` would have said otherwise.
        assert follow.conv_chain_chars > opened.conv_chain_chars


# --------------------------------------------------------------------------- not proof
async def test_a_firm_inference_is_not_outvoted_by_a_named_parent():
    """A chain the router recognised survives a parent that disagrees with it.

    The caller resumes a chat it has been having — the fingerprint recognises the re-sent history and
    places it at turn 3 with known prefix under it — while naming a response id from a different
    conversation. "Evidence, not proof" rules this edge: the parent corroborates and fills a gap, and a
    string the caller typed does not outvote a chain the router itself read, because #141 already
    settled that a response id is not a credential. The row records the disagreement, which is the
    measurement #442 wanted.
    """
    async with sim_fleet(**_solo_fleet()) as fleet:
        # A different conversation, on the surface that mints response ids.
        foreign = await fleet.response("caller", "m1", chain="ev-other-chain", turn=1)
        assert foreign.status_code == 200, foreign.text
        parent_id = foreign.json()["id"]

        # The caller's own chat, recognised by the fingerprint: turns 1 and 2, then turn 3 re-sending
        # all three messages.
        for turn in (1, 2):
            resp = await fleet.chat("caller", "m1", chain="ev-firm", turn=turn, history=True)
            assert resp.status_code == 200, resp.text
        rows_before = await _rows_named(fleet, 3)
        assert rows_before[1].conversation_id is not None and rows_before[1].conv_turn_no is not None
        assert rows_before[2].conv_turn_no == 2, (
            f"the premise is wrong: the caller's second chat turn was not recognised as a "
            f"continuation (turn_no {rows_before[2].conv_turn_no})"
        )

        contested = await fleet.chat("caller", "m1", chain="ev-firm", turn=3, history=True,
                                     extra={"previous_response_id": parent_id})
        assert contested.status_code == 200, contested.text

        rows = await _rows_named(fleet, 4)
        contested_row = rows[3]
        assert contested_row.conv_parent_verdict == "diverged", (
            f"a named parent was allowed to outvote a recognised chain (verdict "
            f"{contested_row.conv_parent_verdict!r}) — #476 ruled it evidence, not proof"
        )
        assert contested_row.conversation_id == rows_before[2].conversation_id, (
            "the row stopped naming the conversation the router recognised: the verdict describes a "
            "disagreement, it does not resolve one in the caller's favour"
        )
        assert contested_row.conv_turn_no == 3
        # `previous_response_id` is a route only on the surface that defines it (§6.8). On a chat turn
        # it supplies evidence and nothing else — no sticky route, no claim.
        assert contested_row.pin_state != "sticky", (
            "a parent named on a non-Responses surface became a hard route"
        )


# --------------------------------------------------------------------------- unseen
async def test_a_parent_the_router_has_no_record_of_supplies_nothing():
    """A name the router has never seen is a fact about the request, and not an identity.

    The inferred identity stands untouched and the verdict says the parent was unread. Inventing an
    identity from an unrecorded id would let any caller mint conversations, which is the same mistake
    #208 closed for keyless traffic.
    """
    async with sim_fleet(**_solo_fleet()) as fleet:
        plain = await fleet.chat("caller", "m1", chain="ev-unseen", turn=1)
        assert plain.status_code == 200, plain.text
        named = await fleet.chat("caller", "m1", chain="ev-unseen", turn=2,
                                 extra={"previous_response_id": "resp-the-router-never-saw"})
        assert named.status_code == 200, named.text

        rows = await _rows_named(fleet, 2)
        assert rows[0].conv_parent_verdict is None
        assert rows[1].conv_parent_verdict == "unseen"
        assert rows[1].conversation_id is not None
        assert rows[1].conversation_id != rows[0].conversation_id, (
            "an unrecorded parent supplied a conversation id it has no record of"
        )
        assert rows[1].conv_turn_no == 1, "a phantom parent advanced the turn count"


async def test_another_callers_parent_supplies_nothing_to_this_one():
    """#141: a response id is not a credential, so it cannot name someone else's conversation.

    Key `other` opens a chain; key `caller` names its id on a chat turn, where §6.8's ownership check
    never runs. The evidence read refuses it on its own, so the caller's row keeps its own inferred
    identity and records `unseen` — the ownership rule applies to identity exactly as it does to the
    route.
    """
    async with sim_fleet(**_solo_fleet()) as fleet:
        theirs = await fleet.response("other", "m1", chain="ev-mine", turn=1)
        assert theirs.status_code == 200, theirs.text
        mine = await fleet.chat("caller", "m1", chain="ev-notmine", turn=1,
                                extra={"previous_response_id": theirs.json()["id"]})
        assert mine.status_code == 200, mine.text

        rows = await _rows_named(fleet, 2)
        theirs_row, mine_row = rows[0], rows[1]
        assert theirs_row.conversation_id is not None
        assert mine_row.conv_parent_verdict == "unseen", (
            "another key's response id supplied an identity to this caller"
        )
        assert mine_row.conversation_id != theirs_row.conversation_id


async def test_a_chain_written_before_the_evidence_columns_still_routes_and_says_nothing():
    """A chain row with nothing recorded on it still routes, and says nothing about identity.

    `ResponseState` gained `conversation_id` and `conv_turn_no` in #514's revision, so every chain
    recorded before it has NULL there. This is that shape read by the post-#514 router: a real chain
    turn whose evidence columns are emptied, exactly as they would be on a row the old router wrote.
    The hard route works as it always did, and the evidence read finds nothing to say — `unseen`, with
    the body's own inferred identity on the row.
    """
    async with sim_fleet(**_solo_fleet()) as fleet:
        opened = await fleet.response("caller", "m1", chain="ev-old", turn=1)
        assert opened.status_code == 200, opened.text
        parent_id = opened.json()["id"]

        factory = get_session_factory()
        async with factory() as session:
            state = await session.get(ResponseState, parent_id)
            assert state is not None, "the chain this fleet opened was never recorded"
            state.conversation_id = None
            state.conv_turn_no = None
            session.add(state)
            await session.commit()

        resp = await fleet.response("caller", "m1", chain="ev-old", turn=2,
                                    previous_response_id=parent_id)
        assert resp.status_code == 200, resp.text

        rows = await _rows_named(fleet, 2)
        assert rows[1].pin_state == "sticky", "the route half stopped honouring a chain written before #514"
        assert rows[1].conv_parent_verdict == "unseen"
        assert rows[1].conversation_id is not None
        assert rows[1].conv_turn_no == 1, "a pre-#514 row's NULL turn was read as turn 0 and incremented"


# --------------------------------------------------------------------------- never a claim
async def test_a_resolved_identity_is_never_what_the_residency_machinery_holds():
    """A parent-supplied identity never becomes a claim on a machine.

    A residency hold defends the conversation physically warm on a (machine, model) pair. Here the row
    names the parent's conversation while the body the engine actually ran was a different one, so the
    pair's residency must track the *fingerprint's* identity. `shadow_interrupt_id` is the residency
    machinery's own words — the conversation a load would have interrupted — so the test reads the
    machinery rather than restating it.

    The control rig runs the same traffic with no parent named, where the row's identity and the
    fingerprint's are the same by construction. If both rigs' residency agreed with the row, the
    assertion below would be measuring nothing.
    """
    async with sim_fleet(**_solo_fleet()) as fleet:
        opened = await fleet.response("caller", "m1", chain="claim-a", turn=1,
                                      extra={"input": LONG})
        assert opened.status_code == 200, opened.text
        parent_id = opened.json()["id"]
        rows = await _rows_named(fleet, 1)
        parent_conv = rows[0].conversation_id

        # A different body — the fingerprint reaches a conversation of its own — but the caller names
        # the parent, so the row is resolved to the parent's conversation.
        follow = await fleet.response("caller", "m1", chain="claim-b", turn=1,
                                      previous_response_id=parent_id,
                                      extra={"input": LONG + "|b"})
        assert follow.status_code == 200, follow.text
        rows = await _rows_named(fleet, 2)
        assert rows[1].conv_parent_verdict == "resolved"
        assert rows[1].conversation_id == parent_conv, (
            "the rig's premise is wrong: this turn was not resolved from its parent, so the "
            "assertion below has nothing to distinguish"
        )

        # A third conversation arrives next: whose prefix would a load interrupt?
        arrival = await fleet.chat("caller", "m1", chain="claim-c", turn=1,
                                   extra={"messages": [{"role": "user", "content": LONG + "|c"}]})
        assert arrival.status_code == 200, arrival.text
        rows = await _rows_named(fleet, 3)
        assert rows[2].shadow_interrupt_id is not None, (
            "the residency question was never asked, so the boundary below is not measured (#66)"
        )
        assert rows[2].shadow_interrupt_id != parent_conv, (
            f"residency is holding the conversation the parent supplied ({parent_conv}): a name the "
            "router was told about became a claim on a machine, which #476's ruling forbids"
        )

    # Control: the same traffic with no parent named, where the row's identity is the fingerprint's.
    async with sim_fleet(**_solo_fleet()) as fleet:
        await fleet.response("caller", "m1", chain="claim-a", turn=1, extra={"input": LONG})
        follow = await fleet.response("caller", "m1", chain="claim-b", turn=1,
                                      extra={"input": LONG + "|b"})
        assert follow.status_code == 200, follow.text
        rows = await _rows_named(fleet, 2)
        assert rows[1].conv_parent_verdict is None
        arrival = await fleet.chat("caller", "m1", chain="claim-c", turn=1,
                                   extra={"messages": [{"role": "user", "content": LONG + "|c"}]})
        assert arrival.status_code == 200, arrival.text
        rows = await _rows_named(fleet, 3)
        assert rows[2].shadow_interrupt_id == rows[1].conversation_id, (
            "with no parent in play residency lost track of the conversation the row names, so the "
            "rig above is distinguishing nothing"
        )


# --------------------------------------------------------------------------- the record
def test_the_verdict_columns_are_nullable_with_no_default():
    """A row that asked nothing comes back absent, never as a verdict it did not reach (#66)."""
    for model, name in ((RequestLog, "conv_parent_verdict"),
                        (ResponseState, "conversation_id"), (ResponseState, "conv_turn_no")):
        column = model.__table__.columns[name]
        assert column.nullable is True, name
        assert column.default is None and column.server_default is None, name


def test_the_verdict_is_about_this_request_not_about_the_chain():
    """A parent record that exists but was not named decides nothing.

    The resolution takes `named_parent` separately from the evidence for exactly this reason: whether
    *this* request supplied a parent is the question the verdict answers, and a fleet that happens to
    hold a chain is not an answer about a request that never mentioned one.
    """
    inferred = resolve_identity(None, ParentEvidence("abc123def4567890", 3), named_parent=False)
    assert inferred.parent_verdict is None
    assert inferred.conversation_id is None and inferred.turn_no is None


def test_the_verdict_vocabulary_is_closed_and_each_verdict_is_reachable():
    """Four verdicts, no fifth: a new one would need a documented meaning before it needs a name.

    Each entry is produced by the resolver rather than asserted to exist, so a verdict that stopped
    being reachable stops this test rather than quietly disappearing from the ledger.
    """
    parent = ParentEvidence("abc123def4567890", 3)
    reached = {
        # A fingerprint that reached the parent's conversation, and one that reached a brand-new
        # identity with nothing known under it: the two cases the resolver tells apart.
        resolve_identity(ConvIdentity(parent.conversation_id, 4, 1, 900), parent,
                         named_parent=True).parent_verdict,
        resolve_identity(ConvIdentity("d" * 16, 1, 0, 900), parent, named_parent=True).parent_verdict,
        resolve_identity(None, None, named_parent=True).parent_verdict,
    }
    assert reached == {"confirmed", "resolved", "unseen"}, reached
    assert "diverged" in PARENT_VERDICTS, (
        "`diverged` is ruled by #476's 'evidence, not proof' and needs a fleet to reach — see "
        "test_a_firm_inference_is_not_outvoted_by_a_named_parent"
    )
    assert set(PARENT_VERDICTS) == reached | {"diverged"}
