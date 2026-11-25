"""**SPEC-S1** — the routing scores survive a restart.

Design test (#467). Ruled on 2026-11-25 (#386 comment 14113, ruling 5): ranking scores **should
survive a restart**. The reason is not durability for its own sake — the router's ranking of two
boxes doing the same model is a measurement, and a measurement that is thrown away at every deploy
means the fleet starts cold every time, and the first requests after a restart are the ones that pay
for rediscovering what was already known. `docs/routing.md` calls this cold start; #386 ruled it a
defect.

`routing/metrics.py` keeps the EWMA in memory. It *does* write a `ServerMetrics` row every 60 s, but
that snapshot exists for the dashboard: nothing reads it back, so the scores the router computed are
still lost. The corpus asserts the design and lets the measurement be the argument:

* the green test is the control — the router does measure, and does avoid the box it measured as
  slow, while the process lives;
* the red test asks the same question one line after a restart.

Both halves run on the same two-box fleet with the same traffic, so the only thing between them is
the restart.
"""
from __future__ import annotations

import pytest

from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet

pytestmark = pytest.mark.slow

# The fast box answers in 50 ms, the slow one in 800 ms: a 16x gap that no scoring noise hides, so a
# router that knows which is which picks the fast one and a router that has forgotten picks by
# tie-break. `SLOW` is created first on purpose — the tie-break is by server id, so a router with no
# scores left hands the request to the box it measured as 16x slower rather than to either at random.
FAST_MS, SLOW_MS = 50, 800


def _two_boxes() -> dict:
    """`a` is the slow box and is created first, so forgetting what the router knows sends it here."""
    return {
        "engines": [EngineSpec(name="a", models=("m1",), turn_ms=SLOW_MS),
                    EngineSpec(name="b", models=("m1",), turn_ms=FAST_MS)],
        "servers": [ServerSpec(name="a", engine="a"), ServerSpec(name="b", engine="b")],
        "keys": [KeySpec(label="agent")],
        "settings": {"queue_wait_timeout_s": 10.0},
    }


async def _ask(fleet, *, chain: str, turns: int = 1) -> list[str]:
    """Issue `turns` turns on fresh conversations and say which box answered each."""
    served = []
    for n in range(1, turns + 1):
        resp = await fleet.chat("agent", "m1", chain=chain, turn=n)
        assert resp.status_code == 200, resp.text
        served.append(resp.json()["served_by"])
    return served


async def _seed_scores(fleet, *, slow_ms: float, fast_ms: float) -> None:
    """Give both boxes a measured history, so the test is about **using** it.

    Seeding rather than earning the scores is deliberate and matches `test_routing_integration.py`:
    waiting for the router to measure both boxes means waiting for it to *choose* the cold one, and
    it has a warm-tier reason not to (#103). The ruling under test is whether a measurement the
    router has is kept, so the measurement is put in place and the question is asked cleanly.
    """
    from llm_router.routing.metrics import metrics_registry

    metrics_registry.get(fleet.server_ids["a"]).update(tps=100.0, latency_ms=slow_ms, ok=True)
    metrics_registry.get(fleet.server_ids["b"]).update(tps=100.0, latency_ms=fast_ms, ok=True)


async def _scores(fleet) -> dict[str, float | None]:
    """What the router currently believes about each box (ms), straight from `metrics_registry`.

    `ServerMetrics` is the dashboard's 60-second snapshot of the same numbers and is too slow for a
    test to read; the registry is the thing scoring actually uses, and reading it is the point —
    SPEC-S1 is about whether *this* survives a restart.
    """
    from llm_router.routing.metrics import metrics_registry

    out: dict[str, float | None] = {}
    for name in ("a", "b"):
        rt = metrics_registry.peek(fleet.server_ids[name])
        out[name] = round(rt.ewma_latency_ms, 1) if rt and rt.ewma_latency_ms else None
    return out


async def test_a_box_measured_slower_is_not_the_one_the_next_request_is_sent_to():
    """The control half: given two boxes whose measured latency differs 16×, the next request goes to
    the faster one.

    Here so the restart test below can name exactly what it loses — and as a guard on its own, since
    a scoring change that stopped reading the measured latency would otherwise show up only as a
    slower fleet.
    """
    async with sim_fleet(**_two_boxes()) as fleet:
        await _seed_scores(fleet, slow_ms=SLOW_MS, fast_ms=FAST_MS)
        served = await _ask(fleet, chain="scores-in-hand", turns=4)
        assert served.count("b") >= 3, (
            f"with both boxes scored ({await _scores(fleet)} ms) the traffic went {served}. "
            f"'a' is the slow box ({SLOW_MS} ms), 'b' the fast one ({FAST_MS} ms)."
        )


@pytest.mark.xfail(strict=False, reason=(
    "SPEC-S1 (#386 comment 14113, ruling 5): the ranking scores survive a restart. `routing/metrics.py` "
    "holds the EWMA in memory and snapshots it to `ServerMetrics` for the dashboard every 60 s; nothing "
    "loads it back, so the first request after a restart is decided without the measurement the process "
    "had already paid for. Measured: scores in hand the traffic settled on the fast box, and one "
    "simulated restart later the next turn went back to the slow one. Both answers are in the failure "
    "text."))
async def test_the_router_still_avoids_the_slow_box_after_a_restart():
    """Same fleet, same traffic, one restart between: the knowledge should survive.

    The restart is simulated as what it is to the routing path — the in-memory registries are dropped
    and the pin table is re-read from the database, which is what a process restart does. A restart
    that also lost the pins would be a different, and separately worse, failure.
    """
    async with sim_fleet(**_two_boxes()) as fleet:
        await _seed_scores(fleet, slow_ms=SLOW_MS, fast_ms=FAST_MS)
        before = await _ask(fleet, chain="before-restart", turns=4)
        scores_before = await _scores(fleet)

        await fleet.restart_metrics()
        scores_after = await _scores(fleet)
        after = await _ask(fleet, chain="after-restart", turns=1)

        assert after == ["b"], (
            f"SPEC-S1: with the scores live the traffic went {before} ({scores_before} ms); one "
            f"restart later (scores now {scores_after}) the next turn went {after}. The scores were "
            f"the only difference between the two answers, and the restart is the only thing between "
            f"them. Design: a measurement the router paid for is kept."
        )
