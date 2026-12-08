"""**#314's hop, end to end** — refused at candidate one, **served** by candidate two (#587 item 4).

`proxy/router.py` turns a `queue_full` refusal into a hop rather than an answer: a full queue is a
capacity problem the next machine may not have, nothing was spent at the box that refused — no slot
taken, no wait paid — and `504 queue_timeout` deliberately stays terminal because that caller has
already paid `queue_wait_timeout_s`. The outcome the ruling was written for, a caller one machine
could not admit being admitted by another, had **no witness anywhere**. Every file that mentions
`queue_full` asserts the refusal, its `Retry-After`, or the note that blames no server
(`tests/test_key_waiting_bound.py`, `tests/test_design_refusal_opacity.py`,
`tests/test_admission_note.py`, `tests/test_design_queue_shape.py`). None asserted the request going
through. This file does.

A naive version of this rig proves nothing, because "served by the second box" is also what a request
that was never tried at the first box looks like. Two mechanisms make the refusal observable rather
than assumed:

* **The candidate order is pinned by capability tier, not by luck.** `routing/scoring.py` sorts by
  `(cap_tier, warm_tier, -score, active, server.id)`, and §6.9 puts the capability tier ahead of every
  score term. The request carries `tools`; `full-first`'s engine answers `tools: true` (tier 0) and
  `full-second`'s answers nothing (tier 1 — silence ranks a box last, it does not exclude it, #64
  comment 5206). So `full-first` is candidate one whatever its throughput EWMA says, and the rig never
  hopes a score tie breaks its way.
* **The same caller against the same state is refused when it has nowhere else to go.** Before the hop,
  that caller asks `full-first` by name. Naming a machine leaves exactly one candidate, so the walk
  cannot hop and the answer must be `503 queue_full`, with #341's note naming `full-first` and the
  reason. That control run is refused at the door and enqueues nothing, so the state it measured is the
  state the hop then runs against.

The two boxes refuse and admit for reasons about the **same** fleet line, which is why the hop lands
rather than just moving the refusal along. The depth bound is the fleet's (SPEC-R1), and since #497 so
is the population a displacement may act on: one low-ranked waiter stands in the queue, parked at
`full-second` and allowed nowhere else, so `full-first` cannot displace it (`_may_award` refuses) and
is right to answer `queue_full`, while `full-second` can and admits the arrival in its place. #513's
victim half rides the same run — the displaced waiter goes back to the tail, keeps waiting, and is
served.
"""
from __future__ import annotations

import asyncio
import os

import httpx
import pytest

from buncha_ai.models import KeyPriority
from buncha_ai.routing.priority import priority_rank
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet, wait_scheduler

# Every test boots a router and several turns' worth of engine time.
pytestmark = pytest.mark.slow

ADMIN = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]

CHAT = "/v1/chat/completions"

# `full-first` is the box that must be tried and refuse; `full-second` the one that must take the
# caller the first refused. The turn lengths are not cosmetic: `full-first`'s blocker has to still hold
# its slot while the whole hop is decided, and `full-second`'s has to free while the arrival is still
# standing, or there is no award for it and the row names nothing.
_ENGINE_FIRST = EngineSpec(name="full-first", models=("m1",), turn_ms=4000, reports=("tools",))
_ENGINE_SECOND = EngineSpec(name="full-second", models=("m1", "onlyb"), turn_ms=800)

KNOBS = {
    # One waiter deep, so the fleet bound is the branch under test rather than a headroom accident.
    # `queue_displacement_enabled` is named rather than inherited: off, the second box refuses too,
    # which is the flat posture `tests/test_key_waiting_bound.py` already witnesses.
    "queue_global_depth": 1,
    "queue_displacement_enabled": True,
    "queue_wait_timeout_s": 20.0,
    "warm_probe_timeout_s": 2.0,
}

# `high` with the default request priority sits in the upper band; `low` in the bottom one. The bands
# are exactly what `_displace_for` compares, so the arrival outranks the waiter whatever the owner flag
# says — and both keys are the servers' own owner, which keeps the owner rung out of the comparison.
_KEYS = [
    KeySpec(label="blocker", priority=KeyPriority.medium),
    KeySpec(label="asker", priority=KeyPriority.high),
    KeySpec(label="pushed", priority=KeyPriority.low),
]

# `tools` is what fixes the candidate order. The fake engine answers the body whatever it carries, so
# the requirement exists only for §6.9's tier — exactly as it does for a real tool-calling client.
_TOOLS = {
    "tools": [{
        "type": "function",
        "function": {
            "name": "echo",
            "description": "Return the argument",
            "parameters": {"type": "object", "properties": {"text": {"type": "string"}}},
        },
    }]
}


def _fleet() -> dict:
    return {
        "engines": [_ENGINE_FIRST, _ENGINE_SECOND],
        "servers": [
            ServerSpec(name="full-first", engine="full-first", max_concurrent=1),
            ServerSpec(name="full-second", engine="full-second", max_concurrent=1),
        ],
        "keys": _KEYS,
        "settings": KNOBS,
    }


async def _ask(fleet, key_label: str, model: str, *, chain: str,
               extra: dict | None = None) -> httpx.Response:
    """One chat turn addressed with a *literal* model string: the pool name or `<server>/<model>`."""
    async with httpx.AsyncClient(base_url=fleet.base, timeout=60.0) as client:
        return await client.post(
            "/v1/chat/completions",
            json={"model": model, "messages": [{"role": "user", "content": f"{chain}|1"}],
                  **(extra or {})},
            headers={"Authorization": f"Bearer {fleet.keys[key_label]}"},
        )


async def _wait_row(fleet, *, wanted: int, where, timeout: float = 25.0):  # noqa: ASYNC109
    """Poll the ledger until `wanted` rows satisfy `where`, and return the newest one."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        found = [r for r in await fleet.rows() if where(r)]
        if len(found) >= wanted:
            return found[-1]
        if loop.time() > deadline:
            raise AssertionError(f"only {len(found)} of {wanted} expected rows appeared")
        await asyncio.sleep(0.05)


async def test_a_full_queue_hops_and_the_second_candidate_serves_the_caller() -> None:
    """One machine's full queue does not block failover to a peer that could have taken the request.

    The sequence, and what each step is for:

    1. A long turn occupies each box's single slot, so the arrival must queue rather than start.
    2. A `low`-tier caller asks `onlyb` — a model only `full-second` advertises — and parks there. The
       fleet's line is now at `queue_global_depth`, and its one waiter is one `full-first` is not
       allowed to displace.
    3. Control: the `high`-tier caller asks `full-first` by name. One candidate, so no hop is possible:
       `503 queue_full`, naming `full-first` for the reason, server NULL.
    4. The hop: the same caller asks `m1` bare, which both boxes advertise. Capability tier puts
       `full-first` first — and the answer is no refusal at all: 200, served by `full-second`, having
       waited, and having taken the low-ranked waiter's place (`queue_displacements = 1`).
    5. The victim is served afterwards with `queue_times_displaced = 1`, pushed by the arrival's rank:
       displacement re-queues, it does not evict.
    """
    async def _go() -> None:
        async with sim_fleet(**_fleet()) as fleet:
            first = fleet.server_ids["full-first"]
            second = fleet.server_ids["full-second"]

            held_first = asyncio.create_task(
                _ask(fleet, "blocker", fleet.direct_model("full-first", "m1"), chain="occ-first"))
            held_second = asyncio.create_task(
                _ask(fleet, "blocker", fleet.direct_model("full-second", "m1"), chain="occ-second"))
            await wait_scheduler(first, lambda s: s.active == 1,
                                 timeout=10.0, message="full-first to be holding a turn")
            await wait_scheduler(second, lambda s: s.active == 1,
                                 timeout=10.0, message="full-second to be holding a turn")

            parked = asyncio.create_task(
                _ask(fleet, "pushed", fleet.model("onlyb"), chain="pushed"))
            await wait_scheduler(second, lambda s: s.queued == 1,
                                 timeout=10.0, message="the low-tier waiter to be standing in the line")

            named = await _ask(fleet, "asker", fleet.direct_model("full-first", "m1"),
                               chain="control", extra=_TOOLS)
            assert named.status_code == 503, (
                f"the named single-candidate ask is the control that proves candidate one really "
                f"refuses this caller in this state; it answered {named.status_code}: {named.text}"
            )
            assert named.json()["error"]["code"] == "queue_full", named.text

            control = await _wait_row(fleet, wanted=1, where=lambda r: r.error_class == "queue_full")
            assert control.server_id is None, (
                "a queue refusal is the router's decision, not the machine's failure, so it stays "
                f"null-server (#133); read server_id={control.server_id!r}"
            )
            assert control.admission_note and f"{first}:queue_full" in control.admission_note, (
                f"this is the only run in which `full-first`'s refusal reaches the ledger at all "
                f"(#341), and it is what makes the hop below a hop rather than a request that was "
                f"never tried; read admission_note={control.admission_note!r}"
            )
            assert control.queue_displacements is None, (
                "a refusal at the door never met the line, so the displacement columns stay NULL "
                f"rather than reporting a place taken; read {control.queue_displacements!r}"
            )

            jumped = await _ask(fleet, "asker", fleet.model("m1"), chain="ask", extra=_TOOLS)
            assert jumped.status_code == 200, (
                "#314: a full queue is a hop, not an answer. Nothing was spent at the box that "
                "refused, so the walk should have moved on to `full-second` and served the caller "
                f"there; it got {jumped.status_code} instead: {jumped.text}"
            )

            await asyncio.gather(parked, held_first, held_second)

            hop_row = next(
                r for r in await fleet.rows() if r.queue_displacements == 1)  # only the arrival took a place
            assert hop_row.server_id == second, (
                f"the caller `full-first` refused should have been served by `full-second`; read "
                f"server_id={hop_row.server_id!r} ({fleet.server_name_of(hop_row.server_id)})"
            )
            assert (hop_row.status, hop_row.error_class) == (200, None)
            assert hop_row.queue_times_displaced == 0, (
                "this caller took a place and was never pushed out of one — #513's two directions "
                f"must not be conflated on the same row; read {hop_row.queue_times_displaced!r}"
            )
            assert hop_row.queue_wait_ms and hop_row.queue_wait_ms > 0, (
                f"the hop is a re-admission, and the wait it paid is the row's own; read "
                f"queue_wait_ms={hop_row.queue_wait_ms!r}"
            )

            victim = next(
                r for r in await fleet.rows() if r.queue_times_displaced == 1)
            assert victim.queue_pushed_by_rank == priority_rank(
                KeyPriority.high, KeyPriority.medium), (
                f"the row should name the rank that pushed it back, which is the arrival's; read "
                f"{victim.queue_pushed_by_rank!r}"
            )
            assert victim.server_id == second, (
                "the displaced waiter was standing at `full-second` and should still be served by it "
                "— displacement sends a waiter to the tail, it does not move it to another machine; "
                f"read server_id={victim.server_id!r}"
            )

            # #609's record half: the row the hop produced names the machine it hopped past. Before this
            # column the two assertions below were the only way to tell this row apart from a request that
            # was never tried at `full-first`, which is why the rig needed the engine's own log at all.
            assert hop_row.queue_full_skipped_ids == str(first), (
                "a served row is now the record of its own hop: it must name `full-first`, the machine "
                f"that refused it, and not the one that answered; read "
                f"queue_full_skipped_ids={hop_row.queue_full_skipped_ids!r} against "
                f"server_id={hop_row.server_id!r}"
            )
            assert first != hop_row.server_id, (
                "the machine hopped past cannot be the machine that served — #314 walks past the "
                f"candidate it refused; read {hop_row.server_id!r}"
            )
            quiet = [r for r in await fleet.rows()
                     if r.status < 400 and r.id != hop_row.id and r.queue_full_skipped_ids]
            assert not quiet, (
                "every other served row in this run reached its engine without being refused at a full "
                f"queue first, so the column must stay NULL on them rather than reporting a hop that "
                f"did not happen (#66); read {[(r.id, r.queue_full_skipped_ids) for r in quiet]}"
            )
            assert control.queue_full_skipped_ids is None, (
                "the out-of-queue refusal already names its full machine in #341's note, and the hop "
                "column is written on dispatch rows only, so one admission is not counted twice; read "
                f"{control.queue_full_skipped_ids!r}"
            )

            asked_first = {e["chain"] for e in fleet.engine("full-first").asked_on(CHAT)}
            assert "ask" not in asked_first, (
                "nothing was spent at the box that refused: the engine's own log is the independent "
                f"witness of that, against the ledger's; `full-first` was asked {sorted(asked_first)}"
            )

    await _go()
