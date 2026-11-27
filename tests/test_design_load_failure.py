"""**SPEC-R2** — a cold load is waited out, and a doomed load is paid once.

Design tests (#467). Ruled in `docs/routing-principles.md`: "a failed load is remembered for that
server-and-model, so the queue pays it once", settling that **a line of waiters does not each
trigger the same doomed load** (#312).

The behaviour is built — `routing/warmth.py` records the failure and the candidate walk drops the
machine *before the slot* (`proxy/router.py`), so a waiter behind a failed load costs no queue time,
no warm-up probe and no engine attempt. What this corpus adds is the half the unit witnesses cannot
show, because the proof is not in the router's numbers:

* **Every router-side read looks the same whether the engine was asked once or five times.** Four
  callers all get a 503 with a `Retry-After`; nothing in the ledger distinguishes a router that
  saved the fleet four loads from one that paid all four. The measurement has to come from the
  engine, which is why `EngineSpec.unloadable_models` exists.
* **The unit witnesses drive Tier 1** — an LM Studio whose native state says `loading` forever,
  which the router learns about by waiting `warm_wait_timeout_s` out. This file drives **Tier 2**: an
  opaque engine whose warm-up probe *is* the load (on a JIT box a 1-token generation answers in
  load-time), which is the shape most of the real fleet has. `load_fail_ms` is deliberately above
  `warm_instant_failure_ms` so the refusal is read as a failed load rather than #181's mid-swap
  signature — a rig that refused instantly would earn the 3 s busy cooldown and no memory at all,
  and would be measuring a different rule.

`slow`: each test boots a router and its engines.
"""
from __future__ import annotations

import asyncio

import pytest

from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

pytestmark = pytest.mark.slow

# Four waiters behind the one that learns the load cannot happen. Enough that a router paying the
# load per waiter is unmistakable, short enough that the run costs one probe's delay.
WAITERS = 4


def _stuck_box(*, unloadable: str = "m2") -> dict:
    """One single-model box that can bring `m1` up and cannot bring `m2` up.

    `single_model_mode` is the switch the warm gate reads: without it the router sends traffic
    straight to the engine and there is no load to remember. The box is a Tier-2 opaque engine —
    the fake publishes no native load state, so the probe is what the engine's answer is read from.
    """
    return {
        "engines": [EngineSpec(name="stuck", models=("m1", "m2"), turn_ms=60, swap_ms=300,
                               unloadable_models=(unloadable,), load_fail_ms=300)],
        "servers": [ServerSpec(name="stuck", engine="stuck", single_model_mode=True)],
        "keys": [KeySpec(label="agent")],
    }


# --------------------------------------------------------------------------- paid once
async def test_a_doomed_load_is_paid_once_by_the_line_behind_it():
    """SPEC-R2's practical claim, measured on the engine rather than in the refusal.

    The first caller pays the load: it probes, the engine spends real time failing, and it is
    refused `model_warming` — the honest answer to the only caller who actually watched a load
    happen. Everything behind it must be refused without touching the engine at all. Measured as
    the engine's own count of refused loads, because four identical 503s cannot tell the two
    routers apart.
    """
    async with sim_fleet(**_stuck_box()) as fleet:
        engine = fleet.engine("stuck")

        first = await fleet.chat("agent", "m2", chain="doomed")
        assert first.status_code == 503, first.text
        assert first.json()["error"]["code"] == "model_warming", first.text
        assert first.headers.get("retry-after"), "the refusal that paid the load must say when to come back"
        assert engine.failed_loads() == 1, "the first caller should have asked the engine exactly once"

        behind = await asyncio.gather(*(
            fleet.chat("agent", "m2", chain="doomed", turn=n) for n in range(2, WAITERS + 1)))

        asked = engine.failed_loads()
        assert asked == 1, (
            f"SPEC-R2: {WAITERS} callers wanted a model this box cannot load, and the engine was "
            f"asked {asked} times. A doomed load is paid once: the first caller learns it and the "
            f"memory holds the answer, so the line behind it never spends another load on it."
        )
        classes = [r.json()["error"]["code"] for r in behind]
        assert all(code == "model_load_failed" for code in classes), (
            f"SPEC-R2: the callers behind a failed load should be refused `model_load_failed` — "
            f"the class that promises the engine has *failed* a load, not one in progress — but got "
            f"{classes}. A `model_warming` here means they walked all the way to the warm gate "
            f"instead of being dropped before the slot."
        )
        assert all(r.headers.get("retry-after") for r in behind), (
            "the ruling is that a refusal says when coming back is worth it, and the window's "
            "remaining seconds are the number the caller can act on"
        )


async def test_the_memory_is_the_pair_not_the_machine():
    """The remembered failure is keyed `(server, model)`, so it cannot blackhole a healthy box.

    This is the other half of "remembered for that server-and-model", and it is the half a simple
    implementation gets wrong: blacklisting the *machine* after a failed load is one line shorter,
    and takes a box that serves `m1` perfectly well out of the fleet because a different model does
    not fit. So the control is the same box's other model, served after the failure was remembered.
    """
    async with sim_fleet(**_stuck_box()) as fleet:
        doomed = await fleet.chat("agent", "m2", chain="doomed")
        assert doomed.status_code == 503, doomed.text
        assert fleet.engine("stuck").failed_loads() == 1

        healthy = await fleet.chat("agent", "m1", chain="other")
        assert healthy.status_code == 200, (
            f"SPEC-R2: the box failed to load `m2`, and `m1` — which it can load and serve — "
            f"answered {healthy.status_code} instead. The load-failure memory is per "
            f"server-and-model; letting it fall on the whole machine takes healthy capacity out "
            f"of the fleet. Response: {healthy.text}"
        )
        assert fleet.engine("stuck").failed_loads() == 1, (
            "serving the healthy model must not re-ask the engine about the model it already refused"
        )

        again = await fleet.chat("agent", "m2", chain="doomed")
        assert again.status_code == 503, again.text
        assert again.json()["error"]["code"] == "model_load_failed", again.text
        assert fleet.engine("stuck").failed_loads() == 1
