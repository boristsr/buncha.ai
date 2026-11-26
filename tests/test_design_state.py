"""**SPEC-S1** — the routing scores survive a restart.

Design test (#467). Ruled on 2026-11-25 (#386 comment 14113, ruling 5): ranking scores **should
survive a restart**. The reason is not durability for its own sake — the router's ranking of two
boxes doing the same model is a measurement, and a measurement that is thrown away at every deploy
means the fleet starts cold every time, and the first requests after a restart are the ones that pay
for rediscovering what was already known. `docs/routing.md` calls this cold start; #386 ruled it a
defect.

**Built by #490.** `routing/metrics.py::load_scores_from_db` seeds each live server's three EWMAs
from its newest `ServerMetrics` row at startup, and `main.py` writes one final snapshot during
shutdown beside `flush_pins()` (#396), so a deploy loses neither what it measured nor the interval
since its last snapshot. What still comes back cold is the 1 h error window — a ratio cannot
reconstruct the outcomes behind it.

**What this proof has to dodge, and what measuring it found.** Both boxes serve the same model, so
reading which box answered is *not* a clean read of the scores, and the first version of this file
proved less than it claimed:

* **A pin carries the answer.** The pin is keyed `(key, model)` (`routing/pins.py`) and it jumps to
  the front of the walk when eligible (#122). The first turn of a phase pins its key, and from then
  on that key's traffic follows the pin whatever the ranking says. Measured on this rig: the same
  ranking that served four turns from the fast box ordered the **slow** one first on the raw walk
  (0.75 vs 0.60) — the pin, not the score, was the reason the answer looked right.
* **Throughput outranks latency, at any size of latency gap.** `score_w_tps` (`0.35`) is larger than
  `score_w_lat` (`0.20`), and min-max normalisation over two candidates prices a throughput gap at
  full weight however small it is, while a 15× latency gap is worth the same as a 1 % one: it only
  decides which side of the min a candidate sits on. Measured: a box at **800 ms / 100 tok/s**
  outranked one at **54 ms / 92 tok/s**. That is a tuning question, and nothing here touches a weight.

So the proof does two things. It reads `metrics_registry` for the ruled fact — the measurement is
kept — and it asks the routing outcome through a path where **only** the scores can carry it: the
phase after the restart uses a second key, which holds no pin, and the seeds put the fast box ahead
on both measured terms, so losing the scores returns the tie that falls to the server-id tie-break —
the slow box, which is created first for exactly that reason.
"""
from __future__ import annotations

import pytest

from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

pytestmark = pytest.mark.slow

# The fast box answers in 50 ms, the slow one in 800 ms: a 16x gap that no scoring noise hides, so a
# router that knows which is which picks the fast one and a router that has forgotten picks by
# tie-break. `SLOW` is created first on purpose — the tie-break is by server id, so a router with no
# scores left hands the request to the box it measured as 16x slower rather than to either at random.
# The throughput seeds are spaced the same way (`SLOW_TPS < FAST_TPS` deliberately, not equal as the
# first version had them) because `score_w_tps` outweighs `score_w_lat`: equal throughput makes the
# latency term the only thing between the boxes, and real traffic then drags the box that was *used*
# below the figure the idle one was seeded with.
FAST_MS, SLOW_MS = 50, 800
FAST_TPS, SLOW_TPS = 90.0, 8.0


def _two_boxes() -> dict:
    """`a` is the slow box and is created first, so forgetting what the router knows sends it here.

    Two keys, not one: `agent` runs the phase before the restart and `stranger` runs the phase after,
    so the after-restart answer cannot come from a pin the before-restart traffic left behind.
    """
    return {
        "engines": [EngineSpec(name="a", models=("m1",), turn_ms=SLOW_MS),
                    EngineSpec(name="b", models=("m1",), turn_ms=FAST_MS)],
        "servers": [ServerSpec(name="a", engine="a"), ServerSpec(name="b", engine="b")],
        "keys": [KeySpec(label="agent"), KeySpec(label="stranger")],
        "settings": {"queue_wait_timeout_s": 10.0},
    }


async def _ask(fleet, *, key: str, chain: str, turns: int = 1) -> list[str]:
    """Issue `turns` turns on fresh conversations with `key`, and say which box answered each."""
    served = []
    for n in range(1, turns + 1):
        resp = await fleet.chat(key, "m1", chain=chain, turn=n)
        assert resp.status_code == 200, resp.text
        served.append(resp.json()["served_by"])
    return served


async def _seed_scores(fleet, *, slow_ms: float, fast_ms: float,
                       slow_tps: float, fast_tps: float) -> None:
    """Give both boxes a measured history, so the test is about **using** it.

    Seeding rather than earning the scores is deliberate and matches `test_routing_integration.py`:
    waiting for the router to measure both boxes means waiting for it to *choose* the cold one, and
    it has a warm-tier reason not to (#103). The ruling under test is whether a measurement the
    router has is kept, so the measurement is put in place and the question is asked cleanly.
    """
    from llm_router.routing.metrics import metrics_registry

    metrics_registry.get(fleet.server_ids["a"]).update(tps=slow_tps, latency_ms=slow_ms, ok=True)
    metrics_registry.get(fleet.server_ids["b"]).update(tps=fast_tps, latency_ms=fast_ms, ok=True)


async def _snapshot(fleet) -> dict[str, tuple[float | None, float | None]]:
    """What the router currently believes about each box — `(latency ms, tokens/s)`, from the registry.

    `ServerMetrics` is the dashboard's 60-second snapshot of the same numbers and is too slow for a
    test to read; the registry is the thing scoring actually uses, and reading it is the point —
    SPEC-S1 is about whether *this* survives a restart.
    """
    from llm_router.routing.metrics import metrics_registry

    out: dict[str, tuple[float | None, float | None]] = {}
    for name in ("a", "b"):
        rt = metrics_registry.peek(fleet.server_ids[name])
        out[name] = (
            round(rt.ewma_latency_ms, 3) if rt and rt.ewma_latency_ms else None,
            round(rt.ewma_tps, 3) if rt and rt.ewma_tps else None,
        )
    return out


async def test_a_box_measured_slower_is_not_the_one_the_next_request_is_sent_to():
    """The control half: given two boxes whose measured latency differs 16×, the next request goes to
    the faster one.

    Here so the restart test below can name exactly what it loses — and as a guard on its own, since
    a scoring change that stopped reading the measured latency would otherwise show up only as a
    slower fleet.
    """
    async with sim_fleet(**_two_boxes()) as fleet:
        await _seed_scores(fleet, slow_ms=SLOW_MS, fast_ms=FAST_MS,
                           slow_tps=SLOW_TPS, fast_tps=FAST_TPS)
        served = await _ask(fleet, key="agent", chain="scores-in-hand", turns=4)
        assert served.count("b") >= 3, (
            f"with both boxes scored ({await _snapshot(fleet)}) the traffic went {served}. "
            f"'a' is the slow box ({SLOW_MS} ms, {SLOW_TPS} tok/s), 'b' the fast one "
            f"({FAST_MS} ms, {FAST_TPS} tok/s)."
        )


async def test_the_router_still_avoids_the_slow_box_after_a_restart():
    """Same fleet, same traffic, one restart between: the knowledge should survive.

    The restart is simulated as what it is to the routing path — the in-memory registries are dropped
    and the pin table and the scores are re-read from the database, which is what a process restart
    does. A restart that also lost the pins would be a different, and separately worse, failure.

    The first assertion is the ruled fact read directly: the registry holds the same figures after
    the reload as before it. The second is the behaviour, and it is deliberately asked through a key
    that holds no pin — see this file's header for why the pin and the throughput weight both had to
    be taken out of the way. With the scores gone both boxes tie on every term and the server-id
    tie-break sends the request to the slow box, which is the failure SPEC-S1 was ruled against.
    """
    async with sim_fleet(**_two_boxes()) as fleet:
        await _seed_scores(fleet, slow_ms=SLOW_MS, fast_ms=FAST_MS,
                           slow_tps=SLOW_TPS, fast_tps=FAST_TPS)
        before = await _ask(fleet, key="agent", chain="before-restart", turns=4)
        held = await _snapshot(fleet)

        await fleet.restart_metrics()
        restored = await _snapshot(fleet)
        assert restored == held, (
            f"SPEC-S1: the router measured {held} ms/tok-s before the restart and believes "
            f"{restored} after it. The snapshot table had the figures; nothing read them back."
        )

        after = await _ask(fleet, key="stranger", chain="after-restart", turns=1)
        assert after == ["b"], (
            f"SPEC-S1: with the scores live the traffic went {before} ({held}); one restart later "
            f"(scores now {restored}) the next turn of a key that holds no pin went {after}. The "
            f"scores were the only difference between the two answers, and the restart is the only "
            f"thing between them. Design: a measurement the router paid for is kept."
        )
