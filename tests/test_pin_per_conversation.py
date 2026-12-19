"""#868 — a connection pin belongs to a conversation, so two conversations do not share one.

Ruled 2026-12-19 (comment 27103), on a ticket filed from a live fleet: *"we do actually want per
conversation pinning"*, *"Q2, trust the inference"*, *"Q3, start fresh"*. The symptom was one client key
bouncing between two machines every turn. Under the old key the two conversations that key carried had a
single `(key_id, model)` record to share, so each one's completion moved the other's affinity: the machine
conversation B last reached became the machine conversation A was pinned to, and A's next turn moved the
record back. The residency hold was already per-conversation (#439); the pin was the last affinity record
still keyed on the credential.

This file holds the two halves of the claim.

* **The table** (fast): one credential's two conversations hold two pins, and writing one does not move
  the other. That is the whole re-key stated in five lines, and it is the assertion the old key could not
  pass at any price — the pair *was* the primary key.
* **The fleet** (slow, `sim_fleet`): two conversations of one key on a two-box fleet, interleaved turn by
  turn, each staying on the box its own first turn reached. Read off the ledger and the table, not off a
  mock: the rows' own `conversation_id` and `server_id` are the router's answer to which conversation went
  where, and the pin count is the answer to whether the credential still has one record to fight over.
  Mutation: key the pin on the credential again — at `proxy/router.py`'s read in `_order_choices` and its
  two writes in `_complete_success`/`on_complete`, pass `f"key-{key_id}"` wherever they pass
  `conversation_id`, which is what #868 replaced — and the second conversation's turns follow the first,
  both land on one box, and the table holds one pin.

Where the identity comes from is decided elsewhere and only consumed here. `routing/conversation.py`
fingerprints the chain and `resolve_identity` merges a declared parent into it; the ruling's *"trust the
inference"* is that existing rule (`diverged` keeps the fingerprint's answer, `resolved` follows a parent
the fingerprint could not see), and this table adds no fallback of its own — a request with no resolved
conversation reads nothing and records nothing. See `tests/test_conversation_identity.py` for the identity
half and `tests/sim_fleet.py` for the rig.
"""
from __future__ import annotations

import pytest

from buncha_ai.routing.pins import PinTable, pin_table
from buncha_ai.routing.scheduler import scheduler_registry
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

_TWO_BOXES = {
    "engines": [EngineSpec(name="pinkeep-a", models=("m1",)),
                EngineSpec(name="pinkeep-b", models=("m1",))],
    "servers": [ServerSpec(name="pinkeep-a", engine="pinkeep-a", max_concurrent=1),
                ServerSpec(name="pinkeep-b", engine="pinkeep-b", max_concurrent=1)],
    "keys": [KeySpec(label="caller")],
}


# --------------------------------------------------------------------------- the table
def test_one_credential_s_two_conversations_hold_two_pins():
    """The re-key in one assertion: the pair a pin is keyed on no longer contains a credential.

    Three things have to be true for two conversations to stop fighting, and all three are here: a write
    for one leaves the other alone (it used to overwrite it — same key, same model, one row); each reads
    back its own machine; and the deferred persist queue (#396) carries two rows rather than coalescing
    them into one, because the queue is keyed on the row's primary key and that key is now the
    conversation's.
    """
    pins = PinTable()
    assert pins.set("conv-alpha", "m1", 11, 600, key_id=7) is True
    assert pins.set("conv-beta", "m1", 12, 600, key_id=7) is True, (
        "#868: a second conversation of the same credential did not get its own pin")
    assert pins.get("conv-alpha", "m1") == 11, "one conversation's completion moved the other's affinity"
    assert pins.get("conv-beta", "m1") == 12
    # The same conversation re-pinning to another machine is still a move — the re-key did not freeze
    # anything, it only changed whose affinity is being moved.
    assert pins.set("conv-alpha", "m1", 13, 600, key_id=7) is True
    assert pins.get("conv-alpha", "m1") == 13 and pins.get("conv-beta", "m1") == 12
    # Two queued rows for three writes: #396's coalescing key is the row's primary key, so the three
    # turns of `conv-alpha` collapse into the one row that expresses them and `conv-beta` keeps its own.
    assert len(pins.preview(limit=100).pins) == 2 and pins.preview(limit=100).pending == 2


@pytest.mark.slow  # long set (#354): boots a router and two engines
async def test_two_conversations_of_one_key_keep_their_own_machines():
    """The live symptom, on a fleet: alternating turns must not move each other's pin.

    Two conversations, one client key, two boxes. Alpha's first turn reaches a box (the tie breaks on the
    lower id); beta's first turn is sent while that box's only slot is held, so the fleet has to answer it
    on the other one — which is the ordinary #122 fall-through, not a rig trick. From there the two
    conversations alternate like the reporter's client did, and the claim is about where each of them ends
    up: alpha's rows all name alpha's box, beta's all name beta's, and neither leaves its pin.

    With the credential as the key, beta's first turn re-pinned the *credential* to box B and alpha's next
    turn obeyed that pin, so both conversations ran on one box and the table held one pin.
    """
    async with sim_fleet(**_TWO_BOXES) as fleet:
        model = fleet.model("m1")
        alpha_home = (await fleet.chat("caller", "m1", chain="alpha", turn=1, history=True)
                      ).json()["served_by"]

        # Hold the box alpha is pinned to, so beta's first turn cannot go there and pins elsewhere.
        home_id = fleet.server_ids[alpha_home]
        sched = scheduler_registry.peek(home_id)
        assert sched is not None and sched.try_acquire(model), (
            f"{alpha_home} has no slot to hold, so beta would have had nowhere to go")
        try:
            beta_home = (await fleet.chat("caller", "m1", chain="beta", turn=1, history=True)
                         ).json()["served_by"]
        finally:
            sched.release(model)
        assert beta_home != alpha_home, (
            f"the rig failed: beta reached {beta_home} with {alpha_home} held, so there is only one box")

        # Alternate, turn by turn, like the ticket's client did. Each body carries its own history, which
        # is what makes it turn 3 of a conversation rather than a new conversation's turn 1.
        for turn in (2, 3):
            for chain in ("alpha", "beta"):
                answer = await fleet.chat("caller", "m1", chain=chain, turn=turn, history=True)
                assert answer.status_code == 200, answer.text

        rows = await fleet.rows()
        conversations = {r.conversation_id for r in rows if r.conversation_id}
        assert len(conversations) == 2, (
            f"two conversations were expected on the ledger, got {len(conversations)}: "
            f"{sorted(conversations)}")
        served = {cid: {r.server_id for r in rows if r.conversation_id == cid}
                  for cid in conversations}
        assert all(len(boxes) == 1 for boxes in served.values()), (
            f"#868: a conversation moved between machines: "
            f"{ {cid: sorted(b) for cid, b in served.items()} }")
        # The rows carry no chain marker, so alpha is the conversation the first completed row belongs to.
        alpha_cid = min(rows, key=lambda r: r.id or 0).conversation_id
        beta_cid = (conversations - {alpha_cid}).pop()
        assert served[alpha_cid] == {fleet.server_ids[alpha_home]}, (
            f"alpha left the box its own first turn reached: {served[alpha_cid]}")
        assert served[beta_cid] == {fleet.server_ids[beta_home]}, (
            f"beta left the box its own first turn reached: {served[beta_cid]}")
        assert {r.pin_state for r in rows if r.conversation_id} == {"created", "hit"}, (
            f"every turn after the first should be a pin hit, not "
            f"{sorted(r.pin_state for r in rows)}")

        live = [p for p in pin_table.preview(limit=100_000).pins if p.model == model]
        assert len(live) == 2, (
            f"#868: one credential's two conversations should hold two pins; the table says "
            f"{[(p.conversation_id, p.server_id) for p in live]}")
        assert {p.server_id for p in live} == {fleet.server_ids[alpha_home],
                                               fleet.server_ids[beta_home]}
