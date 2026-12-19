"""**SPEC-R4** — a refusal never exposes another tenant's machine.

Design test (#520). Ruled in `docs/routing-principles.md`:

    A refusal explains the caller's own options — wait, retry, try later — and never names a shared
    server's load state or blames a machine. The machines ride the log line.

**Decides:** `queue_full` is explained without revealing which host is full; a note may name a machine
only when it is the one this caller should wait on. — #206

Both entries `docs/routing-spec.md` cited for this run **one tenant**: in
`tests/test_admission_note.py` the admin owns the machines *and* holds the key, so they show that a
refusal row is null-server and that `admission_note` (#341) says which host was declined. They cannot
answer the question this entry is actually about — whether a refusal reads the same when the machine it
declined belongs to somebody else — and nothing checks the two ways it could break:

* a refusal assembled from the candidate list could name the machine it blamed, by stored name, by id,
  or by the engine's `host:port` (a tunnel engine's address is private information by #289's rule);
* the operator-side record — #341's reasons, #381's `shadow_lease_owner` — could reach the caller's body.

So every rig here is **two-tenant**: `alice` has a box of her own, `bob` has one shared to everyone, and
`carol` (in the naming proof) has one shared to nobody. Each proof compares what the *caller* is told
with what the *row* records, because the ruling places the same fact on exactly one of those sides — the
caller gets their own options, the machine goes on the row.

Checked by mutation, nine ways: naming the full machines in `queue_full`; dropping its `Retry-After`,
because the other half of the ruling is that a refusal explains the caller's own options; blanking the
queue-full row's `admission_note`, which is where those machines are supposed to appear; naming the machine
a timed-out waiter sat behind; dropping #381's residency from that waiter's row; building the route-gap
sentence from *every* host of the model rather than this caller's authorized ones; naming the parked server
in `owner_disabled`; naming the unreachable engine's address in the `502`; and naming the model a machine is
being kept on in the swap-cooldown refusal. Each reddens exactly one named proof and nothing else. Four
controls stay green: #342's per-key queue bound neutered (the fleet bound is what refuses here), #381's
verdict column neutered (this file reads the lease's owner, not its verdict), #344's eviction verdict column
neutered, and the queue-full log line stopped naming the machines (no proof here reads logs). A proof that
noticed any of those would be measuring that mechanism, not this ruling, and would be rewritten rather than
kept.

`slow`: each test boots a router and its engines.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence

import pytest
from sqlmodel import select

from buncha_ai.db import get_session_factory
from buncha_ai.models import ShareScope, User
from buncha_ai.proxy.eligibility import clear_owner_gate_cache
from buncha_ai.routing.metrics import metrics_registry
from buncha_ai.routing.scheduler import scheduler_registry
from sim_fleet import (
    EngineSpec,
    KeySpec,
    ServerSpec,
    patched_settings,
    sim_fleet,
    wait_scheduler,
    wait_until,
)

pytestmark = pytest.mark.slow

# A wait is what produces the rungs below; the shipped patience is 600 s (#409), so a rig that let a
# refused caller sit in the queue for ten minutes would be measuring a timeout that never arrives.
TENANT_KNOBS = {"queue_wait_timeout_s": 2.0}


# --------------------------------------------------------------------------- the leak scan
def _machine_markers(fleet, server_names: Sequence[str]) -> list[str]:
    """Every string that identifies one of these machines to a caller.

    Three forms matter, and a proof that checks only one of them can be satisfied by a router that leaks
    another: the **stored name** (what #327's route refusal deliberately puts in a sentence), the
    **engine address** (a tunnel box's private host and port, which #289 keeps off every caller-facing
    surface), and the **server id** as a word — a bare `7` inside a model id is not a disclosure, so the
    id is matched on word boundaries rather than as a substring.
    """
    markers: list[str] = []
    for name in server_names:
        markers += [f"{fleet.uid}-{name}", name, f"server {fleet.server_ids[name]}"]
        engine = fleet.engines[fleet.server_engine[name]]
        markers += [engine.base, f"127.0.0.1:{engine.port}", str(engine.port)]
    return markers


def _names_a_machine(fleet, body: str, server_names: Sequence[str] | None = None) -> list[str]:
    """Which of a machine's identifiers actually appear in a caller's refusal body."""
    wanted = list(server_names if server_names is not None else fleet.server_ids)
    found = [marker for marker in _machine_markers(fleet, wanted) if marker in body]
    for name in wanted:
        if re.search(rf"\b{fleet.server_ids[name]}\b", body):
            found.append(f"{name}#id={fleet.server_ids[name]}")
    return found


def _normalise(fleet, body: str) -> str:
    """The body with this fleet's uid cut out, so two fleets' wording can be compared byte for byte."""
    return body.replace(fleet.uid, "<uid>")


def _code(resp) -> str | None:
    return resp.json().get("error", {}).get("code")


# --------------------------------------------------------------------------- rigs
def _two_boxes(*, guest_owner: str) -> dict:
    """Two one-slot boxes serving one model each, `alice` holding one and `guest_owner` the other.

    The *only* difference between the two fleets this rig builds is who owns the second box: same
    engines, same model, same slots, same traffic. That is what makes a byte comparison of the two
    refusals a measurement of the tenant boundary rather than of anything else.
    """
    return {
        "engines": [
            EngineSpec(name="ownbox", models=("m1",), turn_ms=900),
            EngineSpec(name="guestbox", models=("m1",), turn_ms=900),
        ],
        "servers": [
            ServerSpec(name="ownbox", engine="ownbox", owner="alice", max_concurrent=1),
            ServerSpec(name="guestbox", engine="guestbox", owner=guest_owner, max_concurrent=1),
        ],
        "keys": [KeySpec(label="alice", user="alice"), KeySpec(label="guest", user=guest_owner)],
        "settings": dict(TENANT_KNOBS),
    }


# How long one holder may take to take a slot before the fill calls a stall. The engines' `turn_ms`
# is 900, so a holder that is going to be admitted holds within about a second; this bounds the poll,
# it is not the assumption that the state arrived — the state is read, never guessed (#226).
_FILL_GATE_S = 3.0


def _holding(fleet) -> int:
    """How many of this fleet's machines are actively holding a slot right now."""
    return sum(
        1 for sid in fleet.server_ids.values()
        if (sched := scheduler_registry.peek(sid)) is not None and sched.active == 1
    )


async def _wait_holding_above(fleet, floor: int, *, message: str) -> None:
    """Wait until more than `floor` machines hold a slot — the gate that makes the next holder's
    award see the slot this one took."""
    await wait_until(lambda: _holding(fleet) > floor, timeout=_FILL_GATE_S, message=message)


async def _no_room_left(fleet, key_label: str):
    """Fill every slot in the fleet, then send the arrival the fleet has no room for.

    `queue_global_depth=0` is the fleet-wide bound (§6.9's `queue_full` rung), not a per-machine cap:
    #386 retired the per-machine gate, so the refusal here is the router saying *the fleet* is full —
    which is exactly the answer whose wording must not name a host.
    """
    # The proof is about the *fleet-full* refusal, so its precondition is that no slot is free when the
    # arrival arrives — and #226 rules that a sleep cannot establish that. Engine, router and client all
    # run on this one event loop, so `sleep(0.25)` is a guess about how loaded the machine is; when the
    # guess is short the arrival walks into an idle slot and every assertion below reads a different rung
    # (#551, measured green run alone and red inside a full run). The corpus's own answer is to poll the
    # live scheduler until the state is actually there, as `test_design_displacement.py` and
    # `test_design_queue_shape.py` do.
    #
    # The fill holds each holder back until the previous one *holds a slot* before sending the next
    # (#870, measured). Two holders scored in the same instant can both be awarded to one machine — the
    # second queues behind the first there while the other machine never gets a scheduler at all — so a
    # simultaneous dispatch leaves "every machine holding its slot" waiting for a state the router does
    # not always pass through: 6 rounds in 44 never reached it. Held in hand, the next arrival is scored
    # against the taken slot and goes to the machine with headroom instead (measured 6/6).
    #
    # #876 makes the simultaneous form viable as well, since a holder that arrives at a machine which
    # filled after it was ranked now steps past it rather than queueing there. The held-in-hand fill is
    # kept anyway, and that is a decision rather than a leftover: this rig is about the wording of a
    # refusal, and a premise that only holds while a routing rule behaves is a premise about that rule.
    holders: list[asyncio.Task] = []
    holding = 0
    for attempt in (1, 2):
        holders.append(asyncio.create_task(fleet.chat(key_label, "m1", chain=f"hold{attempt}")))
        try:
            await _wait_holding_above(fleet, holding, message=f"holder {attempt} taking a slot")
        except AssertionError as exc:
            raise AssertionError(
                f"the fill stalled at holder {attempt}: {_holding(fleet)} of "
                f"{len(fleet.server_ids)} machines hold a slot ({exc})"
            ) from exc
        holding = _holding(fleet)
    await asyncio.gather(*(
        wait_scheduler(fleet.server_ids[name], lambda s: s.active == 1, message=f"{name} holding its slot")
        for name in fleet.server_ids
    ))
    with patched_settings(queue_global_depth=0):
        refused = await fleet.chat(key_label, "m1", chain="arrival")
    await asyncio.gather(*holders)
    return refused


async def _set_active(db_user_name: str, active: bool) -> None:
    """Move an account's #292 switch, and drop the gate cache that would hide the change.

    `inactive_owner_ids` is read from a ≤60 s cache, so a test that flips `is_active` and immediately
    routes would be measuring the cache rather than the account. `clear_owner_gate_cache` is the same
    flush the admin route performs after a suspension.

    Restoring matters beyond tidiness: the design corpus shares one database across the session, so a
    parked account left parked makes the *next* test's server undiscoverable — which is what this gate
    does to a fleet, and a witness that leaves it set poisons its neighbours.
    """
    factory = get_session_factory()
    async with factory() as session:
        user = (await session.exec(select(User).where(User.username == db_user_name))).first()
        assert user is not None
        user.is_active = active
        session.add(user)
        await session.commit()
    clear_owner_gate_cache()


# --------------------------------------------------------------------------- same words either way
async def test_a_full_machine_another_tenant_owns_refuses_in_the_same_words_as_one_you_own():
    """SPEC-R4's central claim: a refusal is about the caller's situation, not about whose machine it was.

    Two fleets, identical except for the owner of the second box. If the router named the full host — in
    any of the three forms the scan looks for — the two bodies would differ, because only one of the two
    fleets has a machine alice does not own. They are byte-identical, and neither carries `Retry-After`
    *and* a machine: the wait is the caller's own option, so it stays, and the machines go to the row.

    The row is the other half of the ruling. It is null-server (#133) and its `admission_note` (#341)
    says which hosts were full — so the operator can tell "one machine at its cap" from "the fleet is
    full", which is the difference between adding capacity and retrying.
    """
    async with sim_fleet(**_two_boxes(guest_owner="bob")) as shared:
        refused = await _no_room_left(shared, "alice")
        assert (refused.status_code, _code(refused)) == (503, "queue_full"), refused.text
        assert int(refused.headers.get("retry-after", "0")) >= 1, (
            "the ruling is that a refusal explains the caller's own options, and 'try again in N' is "
            "the option this one gives: #362's hint is the soonest any full candidate may open"
        )
        leaked = _names_a_machine(shared, refused.text)
        assert leaked == [], (
            f"SPEC-R4: a queue-full refusal named a machine to the caller: {leaked}. Which host was "
            "full is a shared server's load state and rides the log line (#206)."
        )
        shared_body = _normalise(shared, refused.text)
        shared_note = (await _refusal_row(shared, "queue_full")).admission_note

    async with sim_fleet(**_two_boxes(guest_owner="alice")) as own:
        refused2 = await _no_room_left(own, "alice")
        assert (refused2.status_code, _code(refused2)) == (503, "queue_full"), refused2.text
        own_body = _normalise(own, refused2.text)

    assert shared_body == own_body, (
        "SPEC-R4: the same refusal reads differently when one of the full machines belongs to another "
        f"tenant.\n stranger's fleet: {shared_body}\n own fleet: {own_body}"
    )
    assert shared_note and all(f"{sid}:queue_full" in shared_note for sid in shared.server_ids.values()), (
        f"the mirror half: the caller names nothing, so the row has to say which hosts were full, and "
        f"it read {shared_note!r} against fleet {shared.server_ids}"
    )


async def _refusal_row(fleet, error_class: str):
    rows = [r for r in await fleet.rows() if r.error_class == error_class and r.server_id is None]
    assert rows, f"no null-server {error_class} refusal row appeared"
    return rows[-1]


# --------------------------------------------------------------------------- what the machine is holding
async def test_a_wait_that_ran_out_behind_a_strangers_residency_names_the_hold_on_the_row_only():
    """The disclosure with the most substance in it: *what a shared machine is resident on*.

    Alice's turn makes bob's box resident on `m1`. She then wants `m2` from the same box — a swap — and
    the router keeps the residency rather than paying the load (#333, #478), so she waits and the wait
    runs out. `shadow_lease_owner` on her row is the model bob's box is being kept on, and
    `shadow_lease_hold_ms` how much of the hold is left: #381 put those there deliberately, because they
    are the answer to "why was I refused while a machine sits idle". They must stop at the row. A body
    that quoted them would tell alice what another account's machine is holding — a load state she has
    no way to see any other way, and the reason this proof reads the resident model's own name rather
    than a generic sentence.
    """
    rig = {
        "engines": [EngineSpec(name="guestbox", models=("m1", "m2"), turn_ms=60, swap_ms=400)],
        "servers": [
            ServerSpec(name="guestbox", engine="guestbox", owner="bob", max_concurrent=1, single_model_mode=True)
        ],
        "keys": [KeySpec(label="alice", user="alice"), KeySpec(label="bob", user="bob")],
        "settings": {
            **TENANT_KNOBS,
            "model_swap_cooldown_s": 30.0,
            "model_swap_cooldown_window_s": 60.0,
            "model_swap_cooldown_max_swaps": 12,
        },
    }
    async with sim_fleet(**rig) as fleet:
        served = await fleet.chat("alice", "m1", chain="alice-m1")
        assert served.status_code == 200, served.text

        refused = await fleet.chat("alice", "m2", chain="alice-m2")
        assert (refused.status_code, _code(refused)) == (504, "queue_timeout"), refused.text
        leaked = _names_a_machine(fleet, refused.text)
        assert leaked == [], f"SPEC-R4: the queue-timeout body named a machine: {leaked}"
        resident = fleet.model("m1")
        assert resident not in refused.text and "m1" not in refused.text, (
            f"SPEC-R4: the refusal told the caller what the machine is resident on ({resident!r}). "
            "That is the shared server's load state, and #381's lease read belongs on the row."
        )

        row = await _refusal_row(fleet, "queue_timeout")
        assert row.admission_note and str(fleet.server_ids["guestbox"]) in row.admission_note, (
            f"the machines ride the log line: the row should name the machine this wait ended on and "
            f"read {row.admission_note!r}"
        )
        assert row.shadow_lease_owner == resident, (
            f"and the same row should carry the residency that made the wait, not just the machine: "
            f"shadow_lease_owner read {row.shadow_lease_owner!r}, expected {resident!r}"
        )


# --------------------------------------------------------------------------- what a machine is kept on
async def test_a_swap_nobody_allows_is_refused_without_saying_what_the_machine_holds():
    """#333's refusal is the sharpest disclosure available: *which model a shared box is kept on*.

    Alice's second ask makes bob's box swap to `m2`; her third ask wants `m1` back, which is the second
    half of the thrash shape, and the ping-pong guard declines it before the slot. The honest reason —
    "this machine is being kept on m2, and the swap would cost N ms" — is bob's load state, so the
    sentence says only that machines are being kept on what they hold, and the specifics go on the row:
    #381's lease read (`shadow_lease_owner` is the resident model) and #344's eviction verdict beside the
    machine the note names.

    This proof is the one the corpus would most like to soften, because naming the resident model would
    genuinely help the refused caller. The ruling says the help belongs on the operator's side, and the
    body says nothing that tells alice what bob's box is doing.
    """
    rig = {
        "engines": [EngineSpec(name="guestbox", models=("m1", "m2"), turn_ms=60, swap_ms=300)],
        "servers": [
            ServerSpec(name="guestbox", engine="guestbox", owner="bob", max_concurrent=1, single_model_mode=True)
        ],
        "keys": [KeySpec(label="alice", user="alice"), KeySpec(label="bob", user="bob")],
        # The idle release is off so the swap actually happens: without it the second ask waits and
        # nothing becomes resident, and there is no ping-pong hold to refuse the third ask with.
        "settings": {**TENANT_KNOBS, "model_lease_idle_release_s": 0.0},
    }
    async with sim_fleet(**rig) as fleet:
        assert (await fleet.chat("alice", "m1", chain="first")).status_code == 200
        swapped = await fleet.chat("alice", "m2", chain="second")
        assert swapped.status_code == 200, swapped.text
        resident = fleet.model("m2")
        assert fleet.engine("guestbox").served_models()[-1] == resident, (
            "the rig depends on bob's box being resident on m2 now; if it is not, the guard below has "
            "nothing to hold and the refusal would be a different rung"
        )

        refused = await fleet.chat("alice", "m1", chain="third")
        assert (refused.status_code, _code(refused)) == (503, "model_swap_cooldown"), refused.text
        assert int(refused.headers.get("retry-after", "0")) >= 1, refused.text
        assert _names_a_machine(fleet, refused.text) == [], (
            f"SPEC-R4: the swap-cooldown refusal named a machine: {refused.text}"
        )
        assert resident not in refused.text, (
            f"SPEC-R4: the refusal told the caller which model the machine is being kept on "
            f"({resident!r}) — #206 withholds that, and #381 put it on the row instead: {refused.text}"
        )

        row = await _refusal_row(fleet, "model_swap_cooldown")
        assert row.admission_note and str(fleet.server_ids["guestbox"]) in row.admission_note, (
            f"the machines ride the log line: expected the held machine in the note, read {row.admission_note!r}"
        )
        assert row.shadow_lease_owner == resident, (
            f"and the row has to carry what it was kept on, which is the whole answer to why this "
            f"caller waited for nothing: shadow_lease_owner read {row.shadow_lease_owner!r}, "
            f"expected {resident!r}"
        )


# --------------------------------------------------------------------------- the naming exception's edge
async def test_a_refusal_may_name_servers_this_key_may_use_and_never_one_shared_to_nobody():
    """Where naming *is* allowed, the boundary is this caller's authorization, not the fleet.

    #327 ruled that a route refusal has to say which servers its verdict ruled out and what re-asks the
    engine — *Refresh models* — because a machine that vanishes from routing with no explanation sends an
    operator hunting for a bug that does not exist. That is a deliberate exception to SPEC-R4's wording,
    and it is safe only while the names come from `authorized_servers`. Build it from every host of the
    model instead — which is the natural way to write "which servers host this" — and a box shared to
    nobody shows up in a stranger's sentence.

    Three tenants, one box of each sharing shape: alice's shared to nobody, bob's shared to everyone,
    carol's shared to nobody. What each key may name is then determined rather than assumed — bob sees
    only bob's box, carol sees bob's and her own, alice sees her own and bob's — and no key ever names a
    box it cannot route to.
    """
    rig = {
        "engines": [
            EngineSpec(name="alicebox", models=("m1",), no_routes=("responses",)),
            EngineSpec(name="guestbox", models=("m1",), no_routes=("responses",)),
            EngineSpec(name="privbox", models=("m1",), no_routes=("responses",)),
        ],
        "servers": [
            ServerSpec(name="alicebox", engine="alicebox", owner="alice", share=ShareScope.owner),
            ServerSpec(name="guestbox", engine="guestbox", owner="bob", share=ShareScope.all),
            ServerSpec(name="privbox", engine="privbox", owner="carol", share=ShareScope.owner),
        ],
        "keys": [
            KeySpec(label="alice", user="alice"),
            KeySpec(label="bob", user="bob"),
            KeySpec(label="carol", user="carol"),
        ],
    }
    async with sim_fleet(**rig) as fleet:
        seen: dict[str, list[str]] = {}
        for label, allowed in (
            ("alice", ["alicebox", "guestbox"]),
            ("bob", ["guestbox"]),
            ("carol", ["guestbox", "privbox"]),
        ):
            gap = await fleet.response(label, "m1", chain=f"gap-{label}")
            assert (gap.status_code, _code(gap)) == (404, "endpoint_not_supported"), gap.text
            for name in allowed:
                assert f"{fleet.uid}-{name}" in gap.text, (
                    f"#327's ruling is that this refusal names the servers its verdict ruled out; "
                    f"{label}'s answer did not name {name}: {gap.text}"
                )
            hidden = [n for n in fleet.server_ids if n not in allowed]
            assert _names_a_machine(fleet, gap.text, hidden) == [], (
                f"SPEC-R4: {label}'s refusal named {hidden}, which {label} cannot use — the names came "
                f"from the fleet rather than from this key's view: {gap.text}"
            )
            seen[label] = sorted(n for n in fleet.server_ids if f"{fleet.uid}-{n}" in gap.text)
        assert seen == {"alice": ["alicebox", "guestbox"], "bob": ["guestbox"], "carol": ["guestbox", "privbox"]}, seen


# --------------------------------------------------------------------------- a state, not an identity
async def test_a_parked_account_is_answered_as_a_state_the_caller_can_act_on():
    """#292's answer is honest about *why* without handing a stranger an identity.

    A model hosted only on a suspended account must not come back as a retryable 503 — retrying cannot
    un-suspend anybody — and the caller does not need to know which machine, or whose. The code is
    `owner_disabled`, the sentence names the account *state* and the remedy (an administrator), and the
    server id and the username stay out. No `Retry-After` either: a number the caller can act on would be
    a lie when only an administrator can change the answer.
    """
    rig = {
        "engines": [EngineSpec(name="guestbox", models=("m1",))],
        "servers": [ServerSpec(name="guestbox", engine="guestbox", owner="bob")],
        "keys": [KeySpec(label="alice", user="alice"), KeySpec(label="bob", user="bob")],
        "settings": dict(TENANT_KNOBS),
    }
    async with sim_fleet(**rig) as fleet:
        warm = await fleet.chat("alice", "m1", chain="before")
        assert warm.status_code == 200, f"alice should be able to use bob's shared box: {warm.text}"

        await _set_active("bob", False)
        try:
            refused = await fleet.chat("alice", "m1", chain="after-parked")
        finally:
            await _set_active("bob", True)
        assert (refused.status_code, _code(refused)) == (403, "owner_disabled"), refused.text
        assert _names_a_machine(fleet, refused.text) == [], (
            f"SPEC-R4: the parked-account refusal named the machine: {refused.text}"
        )
        assert "bob" not in refused.text, f"a username is not something to hand to a stranger (#292): {refused.text}"
        assert "administrator" in refused.text, (
            f"the caller's option here is not waiting; the answer has to say who can change it: {refused.text}"
        )
        assert not refused.headers.get("retry-after"), (
            "#292: no Retry-After on this code — retrying cannot reactivate an account, so a wait "
            "the caller can act on would be false comfort"
        )


# --------------------------------------------------------------------------- the transport answer
async def test_an_engine_that_cannot_be_reached_is_reported_without_saying_where_it_lives():
    """The last rung names the *kind* of transport failure, and nothing else about it.

    This rung used to be the one refusal whose text came from an exception the router did not write:
    `Upstream request failed: {last_error}`. That was safe only by accident. httpx's connect failure
    happens to say "all connection attempts failed" and no address; `httpx.HTTPStatusError`, the exception
    a `raise_for_status()` hands up, spells the full request URL in its message (the trap #274 documents
    for the notify path); and the tunnel transport's own failures say `tunnel failed for server 12`, an
    internal id on a caller-facing surface. #613 closed the accident: the sentence names the kind of
    failure and quotes no transport, so there is nothing for a future exception type to leak through it.

    The machine does ride the log line, exactly as the ruling says: the attempt row this request left
    names the server, while the caller's 502 names nothing.
    """
    rig = {
        "engines": [EngineSpec(name="guestbox", models=("m1",), turn_ms=60)],
        "servers": [ServerSpec(name="guestbox", engine="guestbox", owner="bob", max_concurrent=1)],
        "keys": [KeySpec(label="alice", user="alice"), KeySpec(label="bob", user="bob")],
        "settings": dict(TENANT_KNOBS),
    }
    async with sim_fleet(**rig) as fleet:
        warm = await fleet.chat("alice", "m1", chain="warm")
        assert warm.status_code == 200, warm.text

        await fleet.bring_down("guestbox")
        refused = await fleet.chat("alice", "m1", chain="after-down")
        assert refused.status_code == 502, refused.text
        # docs/api.md §7 lists `upstream_error` in the **code** column, so the envelope has to fill it:
        # until #554 this refusal carried the transport word in `type` and left `code` null, which meant a
        # client written against the table was switching on a field the router never wrote.
        assert _code(refused) == "upstream_error", refused.text
        assert refused.json()["error"]["type"] == "upstream_error", refused.text
        # The sentence is the router's, not the transport's: httpx's text for this failure is "All
        # connection attempts failed", and the two share no wording, which is what makes the no-host
        # assertion a property of the router's sentence rather than of which exception happened to be caught.
        message = refused.json()["error"]["message"]
        assert message == "Upstream request failed: the engine could not be reached", message
        leaked = _names_a_machine(fleet, refused.text)
        assert leaked == [], f"SPEC-R4: the transport refusal carried a machine's identity: {leaked} in {refused.text}"
        assert "127.0.0.1" not in refused.text, refused.text

        attempts = [r for r in await fleet.rows() if r.error_class == "transport_error"]
        assert attempts and all(r.server_id == fleet.server_ids["guestbox"] for r in attempts), (
            f"the machine belongs on the row: {[r.server_id for r in attempts]} for {fleet.server_ids}"
        )


# --------------------------------------------------------------------------- the wait that has no words
async def test_a_direct_wait_that_ran_out_says_what_it_was_waiting_for():
    """#613's shape, ruled: a box the router dials itself takes the request and answers inside no window.

    The rig makes one fact happen on a box that is warm and healthy, by tightening
    `upstream_read_timeout` below the box's own `turn_ms`, so nothing about the machine changed between
    the calls except the window the caller was held to. Everything this proof asserts is the ruling
    (maintainer, 2026-12-13): a direct read timeout with no first byte is **the same fact** as a tunnel
    head timeout — `upstream_timeout`, 504, charged to nobody — because #432's ruling was about the
    engine's silence, not the transport, and the router can prove per attempt that no response began.

    Three things are pinned, and the third is the one a regression would silence. The first is the
    wording guard this file exists for: the sentence names the kind of failure and *this mode's own
    knob* — a longer `upstream_read_timeout` is not "raise the tunnel head timeout" — with no number
    (the read window rides on no exception, and quoting the live setting could name a window the
    request was never held to, #432), and no host, port or server id. It is also not the empty refusal
    this ticket was filed from: `httpx.ReadTimeout` has an empty `str()`, and the sentence used to
    interpolate it, which rendered as `Upstream request failed: `. The second is the streamed wording,
    which says what the streamed tunnel refusal says — the engine took the request and sent nothing.
    The third is the ledger and the charge: the attempt row keeps this machine and status 0, its class
    is the wait's own, and the machine's bad count stays 0 — the identical wait over a tunnel charged
    nothing since #432, and one llama.cpp box no longer gets blamed or excused depending on how the
    router reached it. A stall *after* the answer began is the other fact and stays the machine's
    (`test_an_engine_that_cannot_be_reached_...` holds the connect half; the stream-stall half is held
    by the `stream_error` proofs in `test_failover_backoff.py`).
    """
    rig = {
        "engines": [EngineSpec(name="slowbox", models=("m1",), turn_ms=1500)],
        "servers": [ServerSpec(name="slowbox", engine="slowbox", owner="bob", max_concurrent=1)],
        "keys": [KeySpec(label="alice", user="alice"), KeySpec(label="bob", user="bob")],
        "settings": dict(TENANT_KNOBS),
    }
    async with sim_fleet(**rig) as fleet:
        served = await fleet.chat("alice", "m1", chain="warm")
        assert served.status_code == 200, served.text

        with patched_settings(upstream_read_timeout=0.3):
            refused = await fleet.chat("alice", "m1", chain="late")
            late_stream = await fleet.chat("alice", "m1", chain="late-stream",
                                           extra={"stream": True})

        # The non-streamed leg: 504, `upstream_timeout`, and the direct mode's own sentence.
        assert refused.status_code == 504, refused.text
        assert _code(refused) == "upstream_timeout", refused.text
        message = refused.json()["error"]["message"]
        assert message == (
            "No server began its answer within the router's upstream read timeout. The engine was "
            "reached and had not begun, so this is an answer that did not fit the window rather "
            "than a machine that failed: retry as a streamed request, or raise the upstream read "
            "timeout"), message
        # Not the empty refusal this ticket was filed from, and no figure: the window is
        # runtime-editable and rides on no exception, so a number here could be one the request was
        # never held to (#432's rule for a figure a caller is told).
        assert message.rstrip() != "Upstream request failed:", message
        assert not any(ch.isdigit() for ch in message), message
        leaked = _names_a_machine(fleet, message)
        assert leaked == [], f"SPEC-R4: the read-window refusal carried a machine's identity: {leaked}"
        assert "127.0.0.1" not in message, message
        assert "tunnel" not in message, f"the direct refusal named the wrong knob: {message}"

        # The streamed leg: the same class, and the wording a streamed refusal can honestly use —
        # the engine took the request and produced nothing.
        assert late_stream.status_code == 504, late_stream.text
        assert _code(late_stream) == "upstream_timeout", late_stream.text
        streamed_message = late_stream.json()["error"]["message"]
        assert streamed_message == (
            "No server sent any data after accepting this request; its engine may be busy or "
            "wedged. The wait closed on the router's upstream read timeout"), streamed_message
        assert not any(ch.isdigit() for ch in streamed_message), streamed_message

        server_id = fleet.server_ids["slowbox"]
        rows = await fleet.rows()
        attempts = [r for r in rows if r.error_class == "upstream_timeout"]
        assert [(r.status, r.server_id) for r in attempts] == [(0, server_id), (0, server_id)], (
            [(r.status, r.error_class, r.server_id) for r in rows])
        assert not [r for r in rows if r.error_class == "transport_error"], (
            "the ruled wait must not also be written as the fault class it replaced: "
            f"{[(r.status, r.error_class) for r in rows]}")

        # The charge the ruling named: `window_counts()` is the (ok, bad) pair `error_rate_1h` is a
        # ratio of, and the routing score is discounted by that rate. A bad count of 0 is the machine
        # no longer being blamed for a wait — the line that read `== 1` was #613's pin on the open
        # question, and turning it over is what the ruling landing looks like here.
        runtime = metrics_registry.peek(server_id)
        counts = runtime.window_counts() if runtime is not None else (0, 0)
        assert counts[1] == 0, f"the direct wait was charged to the machine: {counts}"
        assert counts[0] >= 1, f"the served turn should still be the machine's record: {counts}"
