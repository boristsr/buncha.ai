"""**Nothing serves a residency box without being asked about it** (#587 item 6, SPEC-H4).

SPEC-H4 is the ruling #531 was: the residency question belongs to the machine that will dispatch, not to
the machine the candidate walk happened to try first. It was found by reading a ledger by hand — the
`box-anon` window of 2026-11-30, where almost every row in a ten-minute slice had
`residency_wait_ms` **NULL**, not `0`, meaning the acting path had never been consulted about the box that
served. `scripts/queue_guard.py` now checks that shape on a live fleet (`check_residency_asked`, #541),
and `tests/test_queue_guard_residency_asked.py` pins the *reading* against rows written by hand. What
neither side did was produce the rows: no simulated fleet ever ran traffic through a residency-enabled box
under the guard's own read, so the check's `match` verdict on `router.example` was carried entirely by the live
fleet.

That is the property this file pins. `never_asked` is 0 on `router.example` today, and it is the kind of zero you
only notice when it stops being one: a regression in the acting gate does not throw, does not log, and does
not refuse anything — it just stops writing four columns on rows that keep being served correctly. The
guard would call it a gap 24 hours later; a fleet test can call it now.

**The rig is a fleet, not a shape.** One box with `residency_enabled` on and one with it off, each holding
one model, so every arrival is pinned to a machine by the model it asks for and the only difference between
the two boxes is the flag the census reads. Four turns at the warm box cover the three ways the gate
answers — nothing resident yet (asked, owes nothing), a continuation of the resident (asked, owes nothing),
a stranger arriving while another conversation's claim is live (asked, **held**), and an arriving stranger
whose claim has already spent its think-gap (asked, and waved through with a reason named). Two turns at
the cold box are the census's other half: every residency column NULL there is *correct*, and the check
must not count it as a gap.

The control leg is the flag itself: same traffic, `residency_enabled` off on both boxes, and the census
answers `nodata` rather than `match`, because there is no machine the rule could have been asked about.
Read together the two legs say the first leg's `match` was earned by a gate that answered — which is the
only thing `never_asked: 0` has ever meant.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from scripts.queue_guard import (
    MATCH,
    NODATA,
    _db_server_meta,
    _read_db,
    check_residency_asked,
)

from buncha_ai.models import KeyPriority
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

# Both legs boot a router and wait out a resident turn plus its think-gap.
pytestmark = pytest.mark.slow

_TURN_MS = 800
# A short think-gap: the third arrival only has to clear it, and a long grace would make the rig wait for
# nothing.
_GRACE_S = 0.4

# How long after the last warm turn finishes the final arrival asks. It has to clear the think-gap
# outright — inside it, that arrival would be held and this file's fourth shape would not exist.
_AFTER_GAP_S = 1.6

_KNOBS = {
    "conv_residency_enabled": True,
    "conv_shadow_enabled": True,
    # The floor is a fact about the resident's prefix. This file is about whether the box was asked at
    # all, so the size gate is switched out of the way rather than tuned to keep a hold alive.
    "conv_residency_floor_chars": 0,
    "conv_residency_grace_s": _GRACE_S,
    "conv_residency_window_s": 30,
    # Above every wait this rig can produce: no row here may end at the starvation floor, because a
    # `hold-cap-reached` row would be a fifth shape with its own witness elsewhere.
    "conv_residency_hold_cap_s": 10.0,
    "queue_wait_timeout_s": 20.0,
    "warm_probe_timeout_s": 2.0,
}


def _rig(*, residency_on: bool) -> dict:
    """Two boxes, identical except for the flag the census reads.

    `resid` carries the traffic the gate is asked about; `plain` carries the traffic that must stay silent
    on every residency column and must **not** be counted as a gap. Each engine advertises a model of its
    own, so the model name chooses the machine and the census's two halves never mix.
    """
    return {
        "engines": [
            EngineSpec(name="resid", models=("warm",), turn_ms=_TURN_MS, cold_chain_ms=300),
            EngineSpec(name="plain", models=("cold",), turn_ms=_TURN_MS, cold_chain_ms=300),
        ],
        "servers": [
            ServerSpec(name="resid", engine="resid", max_concurrent=1,
                       residency_enabled=residency_on),
            ServerSpec(name="plain", engine="plain", max_concurrent=1, residency_enabled=False),
        ],
        "keys": [KeySpec(label="client", user="admin", priority=KeyPriority.medium)],
        "settings": _KNOBS,
    }


async def _drive(fleet) -> None:
    """Six turns, in the order the shapes need.

    The order *is* the rig: each arrival is timed against the resident's state, because the answers the
    gate gives — nothing resident, a live claim, a claim whose think-gap has closed — are only reachable at
    three different moments. Fired concurrently these produce one shape and a queue.
    """
    first = await fleet.chat("client", "warm", chain="census-owner", turn=1)
    assert first.status_code == 200, await first.aread()

    # A continuation, left running so the stranger below arrives *inside* a live turn rather than after
    # one: that is the only moment the gate can hold somebody.
    cont = asyncio.create_task(
        fleet.chat("client", "warm", chain="census-owner", turn=2, history=True))
    await asyncio.sleep(0.15)
    held = await fleet.chat("client", "warm", chain="census-guest", turn=1)
    assert held.status_code == 200, await held.aread()
    assert await cont is not None

    # Past the think-gap: this arrival is asked about a claim that is still tracked and no longer worth
    # defending, which is the third way the gate answers.
    await asyncio.sleep(_AFTER_GAP_S)
    quiet = await fleet.chat("client", "warm", chain="census-third", turn=1)
    assert quiet.status_code == 200, await quiet.aread()

    for turn in (1, 2):
        cold = await fleet.chat("client", "cold", chain="census-cold", turn=turn,
                                history=turn > 1)
        assert cold.status_code == 200, await cold.aread()


async def _run(*, residency_on: bool) -> tuple:
    """The fleet, its rows, and the live guard's verdict over them."""
    async with sim_fleet(**_rig(residency_on=residency_on)) as fleet:
        await _drive(fleet)
        ledger = await fleet.rows()  # flushes the batched writer, which `_read_db` does not
        sids = [fleet.server_ids["resid"], fleet.server_ids["plain"]]
        now = datetime.now(UTC)
        rows = await _read_db(now - timedelta(seconds=60), now + timedelta(seconds=60), sids)
        meta = await _db_server_meta(sids)
        return check_residency_asked(rows, meta), ledger, fleet


async def test_the_guard_sees_every_arrival_at_the_residency_box_asked() -> None:
    """The zero the live fleet reports today, produced by a fleet this repo controls.

    Four turns served on a residency-enabled box, and the census accounts for all four: one paid a hold,
    three were asked and owed nothing. `never_asked` is 0 — and, because the four are named, that zero is
    not the emptier kind where nothing was ever consulted. The cold box's two turns are the other half of
    the reading: their residency columns are NULL and the check does not count them, which is what makes
    `served_on_residency_machines` 4 and not 6.
    """
    check, ledger, fleet = await _run(residency_on=True)
    warm = [r for r in ledger if r.server_id == fleet.server_ids["resid"]]
    cold = [r for r in ledger if r.server_id == fleet.server_ids["plain"]]

    assert check.verdict == MATCH, f"{check.verdict}: {check.summary}"
    m = check.metrics
    assert m["residency_enabled_machines"] == 1, m
    assert m["served_on_residency_machines"] == 4, (
        f"the census counted {m['served_on_residency_machines']} of 4 warm turns; the two turns served on "
        "the box with residency off must not be counted, and neither may a warm turn go uncounted")
    assert m["never_asked"] == 0, (
        f"{m['never_asked']} of 4 served conversations record no residency answer at all "
        f"({m['never_asked_by_machine']}) — SPEC-H4's own contradiction: the gate never spoke about the "
        "box that served them")
    assert m["asked_and_held"] == 1, (
        f"{m['asked_and_held']} row(s) paid a hold. The stranger that arrived mid-turn is supposed to be "
        "held by the resident's claim; if nothing paid, this census is a match over a rule that never "
        "acted, which is the vacuous shape #587 exists to rule out")
    assert m["asked_no_hold"] == 3, m
    assert m["residency_columns_written_in_window"] is True, m

    # The four shapes, named on their own rows, so the census's `match` is traceable to them rather than
    # merely agreeing with it: one held, one declined with a reason, two asked and owed nothing.
    held = [r for r in warm if (r.residency_wait_ms or 0) > 0]
    declined = [r for r in warm if r.residency_declined_by is not None]
    owed_nothing = [r for r in warm if r.residency_wait_ms == 0 and r.residency_declined_by is None]
    assert len(held) == 1, [(r.conversation_id, r.residency_wait_ms) for r in held]
    assert len(declined) == 1, [(r.conversation_id, r.residency_declined_by) for r in declined]
    assert len(owed_nothing) == 2, [(r.conversation_id, r.residency_wait_ms) for r in owed_nothing]
    assert all(r.residency_asked_server_id == fleet.server_ids["resid"] for r in warm), \
        [(r.conversation_id, r.residency_asked_server_id) for r in warm]

    # The cold box: correct silence, and it stays outside the census.
    assert len(cold) == 2, [(r.model_requested, r.server_id) for r in cold]
    assert all(r.residency_wait_ms is None and r.residency_declined_by is None
               and r.residency_asked_server_id is None for r in cold), \
        [(r.model_requested, r.residency_wait_ms, r.residency_declined_by) for r in cold]


async def test_the_same_traffic_with_the_flag_off_has_no_machine_to_ask() -> None:
    """The control: same engines, same servers but for the flag, same six turns, and no verdict.

    With residency off everywhere the census answers `nodata` — not because the gate misbehaved, but
    because there is no machine the rule could have been asked about. Every residency column is NULL on
    every row here, and that is *correct*: the same silence the first leg calls a contradiction if it
    appeared on its residency-enabled box. That is the difference the check makes, and the first leg's
    `match` only means something because this leg answers differently.
    """
    check, ledger, fleet = await _run(residency_on=False)
    served = [r for r in ledger if r.server_id is not None]

    assert len(served) == 6, [(r.model_requested, r.server_id) for r in ledger]
    assert check.verdict == NODATA, f"{check.verdict}: {check.summary}"
    assert check.metrics["residency_enabled_machines"] == 0, check.metrics
    assert check.metrics["served_on_residency_machines"] == 0, check.metrics
    assert all(r.residency_wait_ms is None and r.residency_declined_by is None
               and r.residency_asked_server_id is None
               and r.residency_reask_server_id is None for r in served), \
        [(r.model_requested, r.residency_wait_ms, r.residency_declined_by) for r in served]
    assert fleet  # the fleet is part of the read: `_db_server_meta` answered from its servers
