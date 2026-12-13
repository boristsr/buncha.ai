"""**#712** — a virtual model's list does not widen a private key's privacy envelope.

Ruled by the maintainer 2026-12-13 (Option A): *"the private key wins — a private key's requests only
ever hit the user's own servers, whatever the virtual model lists."* Privacy is a property of the
caller, and a model list is not a place to renegotiate it: pointing at somebody's pool is not an honest
way to reach their hardware when your key says it must not. The honest paths stay the honest paths —
turn the key's privacy setting off, which #748 made editable and now warns on, or have the owner share
with you explicitly.

The mechanism is worth naming, because it is why these proofs are cheap: the confinement is #141's rule
inside `authorized_servers`, and a pool is resolved *from that list* rather than from the whole fleet.
A pool therefore never contributes a machine merely because its entries name one — the entries select
models inside the caller's envelope, and when nothing inside the envelope serves one of them the request
is refused. #691's blacklist, when it lands, is the same shape inside the same envelope: private key
first, then the blacklist, then what the model lists.

Every refusal here is paired with a control arm, because a 404 from a pool nobody could reach looks
identical to a 404 from the privacy rule: the same pool, on a key of the same account without the
privacy flag, is served by the stranger's machine. Both rigs are two-tenant — `alice` owns one box,
`bob` owns one shared to everyone — and every proof reads the ledger as well as the response, since a
request that must never reach a machine is proven by no row on it, not by a status code alone.
"""
from __future__ import annotations

import json
import re

import httpx
import pytest

from buncha_ai.db import get_session_factory
from buncha_ai.models import ShareScope, VirtualProfile
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

pytestmark = pytest.mark.slow


async def _add_pool(fleet, *, owner_name: str, name: str, models: list[str]) -> None:
    """A shared pool over the given models, owned by `owner_name`.

    Pools are written as rows rather than built through the admin surface: #712 asks how a pool
    resolves, and going through the form would test the form as well.
    """
    async with get_session_factory()() as session:
        session.add(VirtualProfile(
            owner_id=fleet.users[owner_name], name=name, share_scope=ShareScope.all,
            entries_json=json.dumps([{"model": m} for m in models]),
        ))
        await session.commit()


def _rig() -> dict:
    """Alice's box and Bob's box, both shared to everyone; Bob holds one private key and one plain key."""
    return {
        "engines": [
            EngineSpec(name="alicebox", models=("alice-model",)),
            EngineSpec(name="bobbox", models=("bob-model",)),
        ],
        "servers": [
            ServerSpec(name="alicebox", engine="alicebox", owner="alice"),
            ServerSpec(name="bobbox", engine="bobbox", owner="bob"),
        ],
        "keys": [
            KeySpec(label="alice", user="alice"),
            KeySpec(label="bob_private", user="bob", privacy_mode=True),
            KeySpec(label="bob_open", user="bob"),
        ],
    }


async def _ask(fleet, key_label: str, model: str):
    """One request naming `model` exactly as spelled — the pool spellings are the subject here."""
    async with httpx.AsyncClient(base_url=fleet.base, timeout=60.0) as client:
        return await client.post(
            "/v1/chat/completions",
            json={"model": model, "messages": [{"role": "user", "content": "hello"}]},
            headers={"Authorization": f"Bearer {fleet.keys[key_label]}"})


def _error(resp) -> tuple[int, str | None, str]:
    err = resp.json().get("error", {})
    return resp.status_code, err.get("code"), err.get("message", "")


def _alice_markers(fleet) -> list[str]:
    """Everything that would identify Alice's machine inside a sentence: stored name, id, engine address.

    The caller's own request string is deliberately not scanned — a pool named `alice-only-pool` puts
    that word in the refusal because the caller typed it, which is not the router disclosing a machine.
    """
    engine = fleet.engines[fleet.server_engine["alicebox"]]
    return [fleet.model("alicebox"), engine.base, f"127.0.0.1:{engine.port}"]


def _names_the_id(fleet, message: str) -> bool:
    """Is Alice's server id in the sentence? Matched on word boundaries: a bare `1` inside a pool's
    uid-namespaced name is not a disclosure, the same rule #206's own scan follows."""
    return re.search(rf"\b{fleet.server_ids['alicebox']}\b", message) is not None


async def test_a_pool_of_another_account_s_machines_is_refused_not_reached():
    """The ruling's main case, in both spellings a client can send, with the control beside it."""
    async with sim_fleet(**_rig()) as fleet:
        stranger_only = fleet.model("alice-only-pool")
        cross = f"{fleet.uid}-cross"
        await _add_pool(fleet, owner_name="alice", name=stranger_only,
                        models=[fleet.model("alice-model")])
        await _add_pool(fleet, owner_name="alice", name=cross,
                        models=[fleet.model("alice-model")])
        alice = fleet.server_ids["alicebox"]

        # Bare name: the pool resolves, its one member is outside the envelope, so nothing is a candidate.
        status, code, message = _error(await _ask(fleet, "bob_private", stranger_only))
        assert status == 404 and code == "model_not_found", (status, code, message)
        assert "restricted to its owner" in message, message
        # #206: the answer explains the caller's own restriction and never names the machine it is
        # declining — whose hardware the pool pointed at is not the caller's to learn from an error.
        assert not [m for m in _alice_markers(fleet) if m in message], message
        assert not _names_the_id(fleet, message), message

        # The `username/profile` spelling resolves through a different branch of the same walk, and is
        # refused for the same reason.
        status, code, message = _error(await _ask(fleet, "bob_private", f"alice/{cross}"))
        assert status == 404 and code == "model_not_found", (status, code, message)
        assert not [m for m in _alice_markers(fleet) if m in message], message
        assert not _names_the_id(fleet, message), message

        # The ledger side of "never reached a machine". A 404 the router answered before it chose a
        # host writes no row (#133), so the honest assertion is that this key has nothing on record
        # against Alice's box — and the control below is what proves a row *would* appear there.
        assert not [r for r in await fleet.rows() if r.server_id == alice], (
            [(r.model_requested, r.server_id, r.status) for r in await fleet.rows()])

        # Control: the pool is reachable — Bob's plain key is served by Alice's box, which is what a
        # privacy rule that had merely failed to resolve the pool could not produce.
        served = await _ask(fleet, "bob_open", stranger_only)
        assert served.status_code == 200, served.text
        assert any(r.server_id == alice and r.status == 200 for r in await fleet.rows()), (
            "the control arm never reached Alice's box, so the refusals above prove nothing")


async def test_a_mixed_pool_keeps_a_private_key_on_its_own_machine():
    """The narrow case: the pool lists both accounts' models, and the private key may only take its own.

    One turn would prove it by luck, so this sends several and reads every row: a pool order that put
    Alice's entry first would show as a row on her box, and the ruling says no ordering reaches it.
    """
    async with sim_fleet(**_rig()) as fleet:
        pool = fleet.model("mixed-pool")
        await _add_pool(fleet, owner_name="alice", name=pool,
                        models=[fleet.model("alice-model"), fleet.model("bob-model")])
        alice = fleet.server_ids["alicebox"]
        bob = fleet.server_ids["bobbox"]

        for turn in range(1, 7):
            r = await fleet.chat("bob_private", "mixed-pool", chain="c", turn=turn, history=True)
            assert r.status_code == 200, r.text

        rows = [r for r in await fleet.rows(models=["mixed-pool"]) if r.status == 200]
        assert len(rows) == 6, f"expected six served turns, got {len(rows)}"
        assert {r.server_id for r in rows} == {bob}, (
            "a private key left its owner's machines: "
            f"{[fleet.server_name_of(r.server_id or 0) for r in rows]}")

        # And the pool still offers Alice's machine to a key that never asked for privacy: the rule
        # confined one caller rather than removing a member from the pool for everyone.
        for n in range(1, 9):
            r = await fleet.chat("bob_open", "mixed-pool", chain=f"o{n}")
            assert r.status_code == 200, r.text
        private_key_id = rows[0].key_id
        reached = {r.server_id for r in await fleet.rows(models=["mixed-pool"])
                   if r.status == 200 and r.key_id != private_key_id}
        assert alice in reached, f"the pool lost Alice's member for every caller: {reached}"
