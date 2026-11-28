"""**SPEC-R3** — a caller who hangs up stops the router's work.

Design test (#517): the ruling is the specification, and a red test here means the router does not do
what was asked, not that a test got stale.

Ruled in `docs/routing-principles.md`:

    A client that disconnects ends the router's work mid-attempt, not only while queued: no failover, no
    health penalty, and a `499` row rather than a transport failure.

**Decides:** a departed caller costs queue capacity and engine time to nobody, and a flaky client cannot
damage a server's standing. — #169, reversed by #322

`tests/test_client_cancel.py` is the careful file for this rule, and it boots real uvicorn with real
sockets. It is also, in every one of its cases, a fleet of **one** machine — and the ruling is not about
one machine:

* **"No failover."** The witness asserts `hits["asked"] == 1` on a single-engine fleet, which shows the
  walk did not ask *that* engine twice. The ruling's claim is about the *other* machines, and with one
  machine in the rig there is no other machine to ask. Failover is exactly what a caller's departure must
  not cause — the answer is already nobody — and it has never been measured.
* **"No health penalty."** The witness asserts `metrics_registry.peek(server_id) is None`. On a machine
  that has never served a successful turn, `peek` is `None` whatever the router does: that assertion
  cannot fail. The ruling's `Decides:` clause is the opposite shape — a flaky client must not damage
  standing a server *has* — which needs a machine with a real history first.
* **"Costs queue capacity to nobody."** Asserted as `sched.active == 0` within two seconds, which is the
  scheduler's counter. The consequence the ruling promises is the *next* caller getting in, and that is a
  different measurement.
* **"And the engine's own clock."** A booted engine was asked here, so it is worth saying what it cannot
  show. #322 cancels the router's side of the call and closes it, and then says plainly that "the engine's
  side of what follows is the engine's business" — a box is free to keep generating, and this rig's box
  does exactly that, finishing a 1.5 s turn after its caller left. So the measurable half is **whose clock
  the walk ran on**: the row's `latency_ms` is the attempt's real wall time, and under the ruling it is the
  caller's patience plus a poll, not the engine's turn. Measured against the same rig with #322's switch
  off, which books that abandoned turn as a `200` at the full turn cost, the difference is the rule.

So the boxes below are booted engines, the callers really vanish (a real socket closed mid-response by
the client's own timeout), and every claim is read from the engine's own log, the scheduler's queue, or
the ledger. `LONG_TURN_MS` is what makes the difference visible: the doomed turn outlives its caller, the
poll interval, and the caller that follows it.

Checked by mutation, four ways, each reddening a named test: counting the abandon as an engine fault
reddens the standing test; raising the disconnect as a transport error so the walk continues reddens the
no-failover test; not releasing the slot reddens the capacity test; booking the row as a `502` rather
than a `499` reddens the row test. A proof that stays green under those is rewritten, not kept. Two
controls run the other way, and both leave this file green: #361's gate-wait attribution (the *other*
place a vanished caller is recorded) neutered, and #169's queued cancel neutered. Every turn here is warm
and dispatched by the time its caller goes, so the file is reading #322's dispatch watch and neither
neighbour — which is the only way the four assertions above are about one rule.
"""
from __future__ import annotations

import asyncio
import contextlib
from typing import Any

import httpx
import pytest

from llm_router.models import CLIENT_CANCELLED
from llm_router.routing.metrics import metrics_registry
from llm_router.routing.scheduler import scheduler_registry
from sim_fleet import EngineSpec, KeySpec, ServerSpec, patched_settings, sim_fleet

pytestmark = pytest.mark.slow

# The doomed turn has to outlive three things at once: its caller's patience, the disconnect poll, and
# the caller that arrives after it. 1.5 s against a caller that gives up at a quarter of that makes each
# of the ruling's consequences a measurement rather than a race.
LONG_TURN_MS = 1500
GONE_TIMEOUT_S = 0.3

KNOBS = {
    # The poll cadence #322 watches a dispatched attempt at. Kept short so the test is not measuring
    # its own bound; the shipped value is pinned from the field default by `tests/test_docs_currency.py`.
    "client_disconnect_poll_s": 0.05,
    "warm_probe_timeout_s": 5.0,
    "warm_probe_wait_s": 5.0,
    "warm_wait_timeout_s": 5.0,
    # No queue refusal in any of these rigs: the point is who gets in, not who is refused.
    "queue_wait_timeout_s": 20.0,
}


def _fleet(*, engines: tuple[EngineSpec, ...], servers: tuple[ServerSpec, ...]) -> dict:
    return {
        "engines": list(engines),
        "servers": list(servers),
        "keys": [KeySpec(label="caller")],
        "settings": dict(KNOBS),
    }


def _box(name: str, *, turn_ms: int = LONG_TURN_MS, **engine_kw) -> tuple[EngineSpec, ServerSpec]:
    """One engine and the machine that stands for it, at a chosen turn cost."""
    return (EngineSpec(name=name, models=("m1",), turn_ms=turn_ms, **engine_kw),
            ServerSpec(name=name, engine=name, max_concurrent=1))


def _chain(engine: Any, chain: str) -> list[dict]:
    """The asks this box received for one conversation.

    The chain is the marker the fake engine cuts from the request body, so this is "what was this box
    asked to do", read from the box itself rather than inferred from a status code somebody saw. A
    candidate that was never reached leaves no ledger row at all — which is why the no-failover proof
    below has to be read here.
    """
    return [e for e in engine.timeline if e["chain"] == chain]


async def _gone(fleet, chain: str, *, turn: int = 1) -> None:
    """Send one turn and let its **client** give up before the router answers.

    This is the real thing, not a mock: `httpx` closes the connection when its read timeout fires, the
    router's ASGI transport reports `http.disconnect`, and #322's poller decides what that means.
    """
    with contextlib.suppress(httpx.ReadTimeout):
        async with httpx.AsyncClient(base_url=fleet.base, timeout=GONE_TIMEOUT_S) as client:
            await fleet.chat("caller", "m1", chain=chain, turn=turn, history=True, client=client)


async def _sched(server_id: int):
    return scheduler_registry.peek(server_id)


async def _rows_until(fleet, predicate, *, timeout: float = 6.0,  # noqa: ASYNC109
                     message: str = "a matching row"):
    """Poll the ledger until `predicate(rows)` holds, and hand back the rows.

    Two waits have to be told apart here. `fleet.rows()` flushes the batched writer, so it never misses
    a row the router has already handed over — but the router writes #322's refusal a poll cycle *after*
    the caller's own timeout fires, and `_gone` returns the instant the caller gives up. A read taken
    then is early by a few tens of milliseconds, which is enough to make a correct router look like a
    silent one. This waits for the record to exist, and says what it was waiting for when it does not.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        rows = await fleet.rows(models=["m1"])
        if predicate(rows):
            return rows
        if loop.time() >= deadline:
            raise AssertionError(
                f"timed out after {timeout}s waiting for {message}; ledger holds "
                f"{[(r.status, r.error_class, r.server_id, r.latency_ms) for r in rows]}")
        await asyncio.sleep(0.02)


async def test_a_vanished_caller_ends_the_walk_and_its_row_names_the_machine_it_held():
    """The walk ends on the caller's clock, not the engine's — and the ledger says so.

    A warm box is asked for a 1.5 s turn by a caller that gives up after 0.3 s. The ruling's obligation is
    "ends the router's work mid-attempt", and #322 states the boundary exactly: the router cancels the
    step, closes the response and the client, releases the slot, records `499` and raises — "the engine's
    side of what follows is the engine's business". So what is measured here is **whose clock the walk
    ran on**: the row's `latency_ms` is the attempt's real wall time, which must be the caller's patience
    plus a poll, not the engine's 1.5 s.

    The same shape through #322's kill switch is the contrast, and it is not decorative: with the watch
    off the router waits for an answer nobody awaits, books it as a successful `200` at the full turn
    cost, and holds the slot for it. That is #321's ghost work in one row, and it is what separates "the
    router stopped working on it" from "the engine happened to answer anyway".

    (The booted engine's own `end` is deliberately not asserted: this engine's handler is not cancelled
    by a client close, and under the ruling that is not the router's failure.)
    """
    engine_spec, server_spec = _box("box")
    async with sim_fleet(**_fleet(engines=(engine_spec,), servers=(server_spec,))) as fleet:
        box = fleet.engine("box")
        sid = fleet.server_ids["box"]

        # Earn residency and a real served row first: without a warm box the doomed turn would be
        # standing in the warm gate, which is #361's path, not this rule's.
        warm = await fleet.chat("caller", "m1", chain="keep", turn=1, history=True)
        assert warm.status_code == 200, warm.text
        assert len(_chain(box, "keep")) == 1

        await _gone(fleet, "gone")
        assert len(_chain(box, "gone")) == 1, (
            "the doomed ask never reached the engine, so there was nothing here for the router to stop")

        # The row is the caller's own class, naming the machine it held (#321's ledger half — unlike
        # #169's queued refusal, which names none), at the attempt's real wall time.
        rows = await _rows_until(
            fleet, lambda r: [x for x in r if x.error_class == CLIENT_CANCELLED],
            message="#322's `499 client_cancelled` row for the turn whose caller left")
        rows = [r for r in rows if r.error_class == CLIENT_CANCELLED]
        assert len(rows) == 1, f"expected one refusal row, found {[(r.status, r.error_class) for r in rows]}"
        row = rows[0]
        assert (row.status, row.error_class) == (499, CLIENT_CANCELLED), (
            f"a caller leaving is recorded as {row.status}/{row.error_class}: the ruling says 499, not "
            "a transport failure, or the box would be blamed for it")
        assert row.server_id == sid, (
            "the row names no machine: #321's run burned 900 s of a two-slot engine on requests like "
            "this one, and a null-server row cannot say whose capacity it was")
        assert row.queue_wait_ms == 0, "it never queued; it was dispatched and then abandoned"
        # The clock the walk ran on. The caller gave up at `GONE_TIMEOUT_S`, the watch notices it a poll
        # later: an attempt whose latency is the engine's turn cost is a walk that kept going.
        assert row.latency_ms < LONG_TURN_MS / 2, (
            f"the row reports {row.latency_ms} ms for an attempt its caller left after "
            f"{GONE_TIMEOUT_S * 1000:.0f} ms and the watch polls every "
            f"{KNOBS['client_disconnect_poll_s'] * 1000:.0f} ms: the walk ran on to the engine's own "
            f"{LONG_TURN_MS} ms instead of ending with its caller")

        # Contrast, same box and same shape, #322's switch off: the router finishes a turn for a caller
        # that is gone and books it as a success. That row is #321's ghost work — engine time spent, and
        # an engine that looks perfectly healthy afterwards, because as far as the ledger is concerned
        # somebody was answered.
        seen_before = {r.id for r in await fleet.rows(models=["m1"])}
        with patched_settings(cancel_inflight_on_disconnect=False):
            await _gone(fleet, "unwatched")
            # A few poll cycles after the caller left, the watch-off router has written nothing: it is
            # still sitting on the attempt. This is the state #321 measured as 93 % of a machine's
            # engine time, and the assertion is that the refusal class the ruling asks for is *absent*.
            await asyncio.sleep(KNOBS["client_disconnect_poll_s"] * 4)
            early = [r for r in await fleet.rows(models=["m1"]) if r.id not in seen_before]
            assert not early, (
                f"with #322's switch off the router still wrote {[(r.status, r.error_class) for r in early]}"
                "a poll after the caller left: the switch is supposed to restore the pre-#322 wait, not "
                "a different refusal path")
            await asyncio.sleep(LONG_TURN_MS / 1000.0 + 0.4)
        unwatched = [r for r in await fleet.rows(models=["m1"]) if r.id not in seen_before]
        assert [(r.status, r.error_class) for r in unwatched] == [(200, None)], (
            f"with the watch off the abandoned turn was booked as "
            f"{[(r.status, r.error_class) for r in unwatched]}: the contrast is meant to show what #322 "
            "prevents — an engine answer delivered to nobody, recorded as a success — and if the router "
            "refuses it anyway, the 499 above proves nothing about this rule")
        assert unwatched[0].latency_ms > LONG_TURN_MS / 2, (
            f"the watch-off attempt ended after {unwatched[0].latency_ms} ms of a {LONG_TURN_MS} ms turn: "
            "the router did not hold the attempt to its end, so the clock comparison above is not "
            "measuring #322")


async def test_an_abandoned_turn_is_never_asked_of_the_machine_that_was_idle():
    """"No failover", checked against the machine that could have been asked.

    Two boxes advertise the model; both are idle. A caller takes one of them and vanishes a second into
    a 1.5 s turn. The walk has a candidate left, a free slot, and nothing but an error in hand — which
    is precisely the shape it fails over on for every *other* class of failure. The ruling says a
    departed caller is not one of those: there is nobody left to answer, so the spared box pays nothing.

    A one-machine rig cannot state this at all, and a candidate never reached writes no ledger row, so
    the measurement is the spared box's own log.
    """
    a_spec, a_server = _box("a")
    b_spec, b_server = _box("b", turn_ms=120)
    async with sim_fleet(
            **_fleet(engines=(a_spec, b_spec), servers=(a_server, b_server))) as fleet:
        await _gone(fleet, "gone")

        asked = {name: len(_chain(fleet.engine(name), "gone")) for name in ("a", "b")}
        assert sum(asked.values()) == 1, (
            f"the abandoned turn was asked of {asked}: 'no failover' means the caller's departure ends "
            "the walk, and a second ask is the router spending a second machine on a request nobody is "
            "left to receive")

        spared = "b" if asked["a"] else "a"
        spare = fleet.engine(spared)
        assert not _chain(spare, "gone") and spare.agent_turn_count() == 0, (
            f"the idle peer {spared} carried traffic for a request it was never asked to answer: "
            f"{spare.timeline}")

        rows = await _rows_until(
            fleet, lambda r: len(r) >= 1,
            message="#322's row for the abandoned turn: exactly one, because the walk did not fail over")
        assert [(r.status, r.error_class) for r in rows] == [(499, CLIENT_CANCELLED)], (
            f"the ledger shows {[(r.status, r.error_class) for r in rows]} for one vanished caller: a "
            "failover leaves a second row behind, and the walk was supposed to end")
        assert rows[0].server_id == fleet.server_ids["b" if asked["b"] else "a"]

        # Both schedulers idle: the abandoned attempt held a slot on one machine and returned it.
        for name in ("a", "b"):
            sched = await _sched(fleet.server_ids[name])
            assert sched is None or (sched.active == 0 and sched.queued == 0), (
                f"{name} is still holding a slot for a caller that left: active={sched.active}")


async def test_a_flaky_caller_cannot_damage_the_standing_a_machine_earned():
    """The `Decides:` clause on a machine that actually has standing.

    The witness's version — `metrics_registry.peek(server_id) is None` — is measured on a box that has
    never served anything, where `None` is the state whatever the router does. This rig gives the box two
    served turns first, so it arrives at its caller's departure with a real EWMA latency and a non-empty
    outcome window, and then hangs up on it three times.

    What must survive is the *numbers*: the same EWMA to the millisecond, and no failure added to the
    window that `error_rate_1h` — and therefore the score — is a ratio of. A caller closing a socket says
    nothing about an engine, and the proof is that the machine's figures do not move.
    """
    engine_spec, server_spec = _box("box", turn_ms=LONG_TURN_MS)
    async with sim_fleet(**_fleet(engines=(engine_spec,), servers=(server_spec,))) as fleet:
        sid = fleet.server_ids["box"]

        for n in (1, 2):
            served = await fleet.chat("caller", "m1", chain=f"keep{n}", turn=1, history=True)
            assert served.status_code == 200, served.text
        before = metrics_registry.peek(sid)
        assert before is not None, "the box earned no standing at all: the rig has nothing to preserve"
        ewma_before, counts_before = before.ewma_latency_ms, before.window_counts()
        assert counts_before[0] >= 1, f"no served turn entered the window either: {counts_before}"

        for n in range(3):
            await _gone(fleet, f"flaky{n}")

        after = metrics_registry.peek(sid)
        assert after is not None
        assert after.ewma_latency_ms == ewma_before, (
            f"an abandoned attempt moved the EWMA latency from {ewma_before} to "
            f"{after.ewma_latency_ms}: a truncated attempt is not a latency, and #322's rule is that "
            "nothing is sampled from it")
        assert after.window_counts() == counts_before, (
            f"the outcome window went {counts_before} -> {after.window_counts()}: a hang-up is counted "
            "in the fault rate, and `error_rate_1h` is what the score is built from")

        # Standing is only useful if it is still being used: the machine keeps taking traffic.
        served = await fleet.chat("caller", "m1", chain="still_here", turn=1, history=True)
        assert served.status_code == 200, served.text
        assert served.json()["served_by"] == "box", (
            f"after three hang-ups the machine it had earned was put aside for {served.json()['served_by']!r}")

        # The hang-ups are still failed requests — the operator's error column must not lose them.
        rows = await _rows_until(
            fleet, lambda r: len([x for x in r if x.error_class == CLIENT_CANCELLED]) >= 3,
            message="all three hang-ups in the ledger")
        cancel_rows = [r for r in rows if r.error_class == CLIENT_CANCELLED]
        assert len(cancel_rows) == 3, f"only {len(cancel_rows)} of the three hang-ups were recorded"
        assert all(r.server_id == sid for r in cancel_rows), (
            "a hang-up row names no machine: the box held a slot for each of these, and an operator "
            "reading the errors column should be able to see which one")


async def test_the_slot_a_vanished_turn_held_is_the_next_callers():
    """"Costs queue capacity to nobody", measured as the caller who gets in.

    One slot, one 1.5 s turn, and its caller gone a quarter of the way through. A second, connected
    caller arrives while the engine is still generating the abandoned turn. #322's promise is that the
    slot came back when the caller did, so what is measured is how long the second caller waited for it:
    inside a few poll intervals means the departed turn cost it nothing, and a wait of the whole
    generation is #321's ghost work — the 900 engine-seconds that reversed #169's boundary.

    Asserted on the second caller's queue wait rather than on `sched.active`, because "the counter went
    to zero" and "the next caller got in" are different claims and only the second one is the ruling.
    """
    engine_spec, server_spec = _box("box")
    async with sim_fleet(**_fleet(engines=(engine_spec,), servers=(server_spec,))) as fleet:
        box = fleet.engine("box")
        sid = fleet.server_ids["box"]

        warm = await fleet.chat("caller", "m1", chain="keep", turn=1, history=True)
        assert warm.status_code == 200, warm.text

        await _gone(fleet, "gone")
        assert len(_chain(box, "gone")) == 1, (
            "the doomed turn never reached the engine, so no slot was ever owed back here")

        # The box may still be generating the abandoned turn at this moment; that is the point. The
        # only thing between this caller and a wait of the whole generation is whether the router took
        # the slot back when the caller left.
        next_in = await fleet.chat("caller", "m1", chain="next", turn=1, history=True)
        assert next_in.status_code == 200, next_in.text
        assert len(_chain(box, "next")) == 1, "the next caller was never served, so it waited for nothing"

        # `rows()` is oldest first, so the served row after the hang-up row is this caller's.
        def _both_written(ledger: list) -> bool:
            gone = [i for i, r in enumerate(ledger) if r.error_class == CLIENT_CANCELLED]
            return bool(gone) and any(r.error_class is None for r in ledger[gone[-1] + 1:])

        rows = await _rows_until(fleet, _both_written,
                                 message="the hang-up row and the served row that followed it")
        gone_at = next(i for i, r in enumerate(rows) if r.error_class == CLIENT_CANCELLED)
        assert rows[gone_at].server_id == sid, (
            "the hang-up row names no machine, so there is no capacity here that was owed back to anyone")
        following = [r for r in rows[gone_at + 1:] if r.error_class is None]
        assert following, f"nothing is recorded after the hang-up: {[(r.status, r.error_class) for r in rows]}"
        nxt = following[0]
        assert nxt.queue_wait_ms is not None and nxt.queue_wait_ms < LONG_TURN_MS / 2, (
            f"the caller after a departed one waited {nxt.queue_wait_ms} ms for a slot the router should "
            f"have freed inside {(KNOBS['client_disconnect_poll_s'] * 1000):.0f} ms: that is #321's "
            "ghost work — engine capacity spent on a request nobody awaits")
