"""#535's ruling (comment 27380): a live residency claim is a steering signal, and only a steering signal.

The maintainer endorsed the 26354 proposal and characterised it in the same breath: *"it's not a sign of
priority, nor is it a sign that it can't go anywhere else, it's just one steering signal"*, and gave the
reason it is worth anything at all: *"Some systems persist Prefixes to disk, so still benefits from going
to the same machine."* So the rule built here is narrow: **the machine this conversation's prefix is
resident on ranks first among the candidates that could begin this turn now.** Not priority — it never
places a request in front of a waiter. Not exclusivity — a claimed machine that cannot start is not waited
for. And not a pin: Q3-C asked for no second per-conversation pin mechanism, and ruling ¶5 keeps the pin a
separate record that stays *first*, with this input beside it ("a second, softer conversation-scoped
steering input alongside the per-conversation pin").

What is pinned here, and why each part is where it is:

* **The ordering itself** belongs in this file rather than in a fleet rig, because the three rules are
  predicates over a candidate list and each one has its own mutation. `tests/test_design_start_now.py`
  owns what #314's order does under load; this owns what #535's aim may and may not do to that order.
* **No-overtake is a consequence, not a second mechanism** — the aim only promotes candidates
  `_startable_flags` calls startable, and #314's `queued > 0` clause inside that predicate is what makes
  "never in front of a waiter" true without a new rule. The test below pins the consequence, because a
  future edit that promoted on residency alone would break it silently.
* **The enforcement gate is the input's own boundary.** The pair table is filled by three switches
  (#446's shadow, #344's eviction shadow, enforcement) and two of them decide nothing; an order built off
  a measurement would make #66's rule untrue, so the aim asks `conv_residency_enabled` — the switch that
  says residency decides admission. The control leg below is the same rig with that switch the only
  difference, which is what makes the aim, and not the score, the thing being measured.
"""
from __future__ import annotations

import asyncio
import contextlib

import pytest

from buncha_ai.config import get_settings
from buncha_ai.models import ConnectMode, ModelStatus, Server, ServerModel
from buncha_ai.proxy.route_gaps import route_gaps
from buncha_ai.proxy.router import Choice, _aim_resident_claim
from buncha_ai.routing.conversation import ConvIdentity
from buncha_ai.routing.pins import pin_table
from buncha_ai.routing.residency import residency_planner
from buncha_ai.routing.scheduler import scheduler_registry
from sim_fleet import EngineSpec, KeySpec, ServerSpec, sim_fleet, wait_until

PATH = "/v1/chat/completions"
MODEL = "m535"

# This file's block: #314's file holds 990 000-990 060 and #876's holds 990 200-990 230.
ID_FAST, ID_MID, ID_BUSY, ID_QUEUED, ID_COLD, ID_GAPPED = (
    990_401, 990_402, 990_403, 990_404, 990_405, 990_406)


# --------------------------------------------------------------------------- the unit rig
def _server(server_id: int, *, residency: bool = True) -> Server:
    return Server(
        id=server_id, owner_id=1, name=f"aim-{server_id}", connect_mode=ConnectMode.direct,
        engine_url="http://127.0.0.1:9", max_concurrent=1, residency_enabled=residency,
    )


def _choice(server_id: int, *, status: ModelStatus = ModelStatus.ready, residency: bool = True) -> Choice:
    return Choice(_server(server_id, residency=residency), MODEL,
                  ServerModel(server_id=server_id, model_id=MODEL, status=status))


def _conv(conv_id: str) -> ConvIdentity:
    return ConvIdentity(conversation_id=conv_id, turn_no=2, prefix_blocks=1, chain_chars=4096)


@contextlib.contextmanager
def _scratch(server: Server, *, busy: bool = False, queued: int = 0):
    """A live scheduler for a machine that does not exist, dropped afterwards."""
    sched = scheduler_registry.get(server)
    if busy:
        sched.active = 1  # at `max_concurrent`: no grab succeeds here
    sched.queued = queued
    try:
        yield sched
    finally:
        scheduler_registry.drop(server.id)  # type: ignore[arg-type]


@contextlib.contextmanager
def _residency(*, enforce: bool = True):
    """Residency enforcement on or off, with the pair table empty either way.

    Off is the control the fleet legs use too: the table is still *filled* while the shadows are on, so an
    inert aim with a live claim is the #66 boundary, not an empty table pretending there was nothing to aim
    at.
    """
    settings = get_settings()
    previous = (settings.conv_residency_enabled, settings.conv_residency_floor_chars,
                settings.conv_shadow_enabled)
    residency_planner.clear()
    settings.conv_shadow_enabled = True
    settings.conv_residency_enabled = enforce
    settings.conv_residency_floor_chars = 0
    try:
        yield
    finally:
        (settings.conv_residency_enabled, settings.conv_residency_floor_chars,
         settings.conv_shadow_enabled) = previous
        residency_planner.clear()


def _warm(server_id: int, conv_id: str, *,
          status: ModelStatus = ModelStatus.ready) -> Choice:
    """A candidate this conversation's prefix is resident on, earned through the planner's own writer.

    `status` is the stored load state, so a rig can say "warm for this conversation but not resident for
    anybody right now" — the distinction #314 draws, and the one the aim must not blur.
    """
    residency_planner.note_dispatch(server_id, MODEL, _conv(conv_id))
    return _choice(server_id, status=status)


def _ids(choices: list[Choice]) -> list[int]:
    return [int(c.server.id) for c in choices]


def test_a_live_claim_moves_its_machine_to_the_front_of_the_candidates_that_can_start():
    """The ruling's ¶1, and nothing beyond it: first among the machines that could begin now.

    `cold` stays last because it is not startable — promoting it would buy a model load with the caller's
    latency, which is #314's premise and the reason #475's trade stayed unpriced. Each list below is what §5
    hands over: ranked best-first inside the startable group, so the aim has something to beat.
    """
    with _residency(), _scratch(_server(ID_FAST)), _scratch(_server(ID_MID)), \
            _scratch(_server(ID_COLD)):
        choices = [_choice(ID_FAST), _warm(ID_MID, "conv-ours"),
                   _choice(ID_COLD, status=ModelStatus.unloaded)]
        aimed = _aim_resident_claim(choices, PATH, _conv("conv-ours"), None)
        assert _ids(aimed) == [ID_MID, ID_FAST, ID_COLD], (
            "the warm machine did not come first among the startable ones: this is the whole of ¶1"
        )
        assert aimed is choices, "the aim reorders the list it was given, it does not copy it"

        # Someone else's warm pair is #475's unpriced trade, ruled to stay unpriced. The machine a score
        # ranks first is almost always warm for somebody, so a signal that read those would rebuild the
        # stacking #535 exists to stop.
        other = [_choice(ID_FAST), _choice(ID_MID), _choice(ID_COLD, status=ModelStatus.unloaded)]
        assert _ids(_aim_resident_claim(other, PATH, _conv("conv-theirs"), None)) \
            == [ID_FAST, ID_MID, ID_COLD], (
            "another conversation's warm machine was promoted: that trade is #475's, ruled unpriced"
        )
        assert _aim_resident_claim(other, PATH, None, None) is other, (
            "a request with no conversation identity aims at nobody's prefix"
        )
        # A machine that has opted out of residency holds nothing, so it cannot be aimed at.
        opted = [_choice(ID_FAST), _warm(ID_MID, "conv-ours")]
        opted[1] = Choice(_server(ID_MID, residency=False), MODEL,
                          ServerModel(server_id=ID_MID, model_id=MODEL, status=ModelStatus.ready))
        assert _ids(_aim_resident_claim(opted, PATH, _conv("conv-ours"), None)) == [ID_FAST, ID_MID], (
            "a machine with residency switched off was treated as holding anybody's prefix"
        )


# A conversation can be warm on a machine that must not be aimed at. Each case is its own test so each
# one is observed on its own: four assertions in one function only ever report the first, which is how a
# rig ends up proving one branch and assuming three.
UNSTARTABLE = (
    pytest.param("at its slot limit", ID_BUSY, {"busy": True}, ModelStatus.ready,
                 id="at-its-slot-limit"),
    pytest.param("with a waiter on it", ID_QUEUED, {"queued": 1}, ModelStatus.ready,
                 id="with-a-waiter-on-it"),
    pytest.param("cold", ID_COLD, {}, ModelStatus.unloaded, id="cold"),
    pytest.param("proven absent on this route", ID_GAPPED, {}, ModelStatus.ready,
                 id="proven-absent-on-this-route"),
)


@pytest.mark.parametrize(("reason", "server_id", "scratch", "status"), UNSTARTABLE)
def test_a_machine_that_cannot_begin_this_request_is_never_aimed_at(reason, server_id, scratch, status):
    """¶3's "not exclusivity" and ¶2's "never overtaking", one machine at a time.

    In every case the warm machine sits **behind** an idle one, because a promotion is what has to be
    impossible; a warm machine already at the front would pass whether the aim looked at startability or
    not. What each case rules out is a different rule:

    * **at its slot limit** — aiming here parks the caller behind whoever is already running, and the
      ruling's whole point is that a claim is a preference, not a hold;
    * **with a waiter on it** — #122 forbids the request landing in front of that waiter, and this is the
      mutation that would do it silently: `_can_start_now`'s `queued > 0` clause is what makes no-overtake
      a consequence of the aim rather than a rule the aim has to remember;
    * **cold** — a load is not a start, #314;
    * **proven absent on this route** — #233's memory, which the walk would `continue` past anyway.

    `test_a_live_claim_moves_its_machine_to_the_front_of_the_candidates_that_can_start` is the control that
    keeps these four from passing because the predicate answers `False` for everything: the same rig with a
    machine that really can begin now does promote it.
    """
    with _residency(), _scratch(_server(ID_FAST)), _scratch(_server(server_id), **scratch):
        if server_id == ID_GAPPED:
            route_gaps.note(server_id, PATH)
        try:
            choices = [_choice(ID_FAST), _warm(server_id, "conv-ours", status=status)]
            assert _ids(_aim_resident_claim(choices, PATH, _conv("conv-ours"), None)) \
                == [ID_FAST, server_id], (
                f"the warm machine was aimed at even though it is {reason}: the caller would have been put "
                "in front of somebody, or into a wait, for a preference"
            )
        finally:
            route_gaps.forget(server_id)


def test_the_pin_keeps_first_and_the_claim_ranks_beside_it():

    """¶5's "second, softer … alongside the per-conversation pin", as an order.

    When the pin has already jumped a machine that can start now, the aim puts its machine **next**, not in
    front: the pin is written when a turn completes there, so it is the fresher fact about where this
    conversation's bytes are, and #864's window exists to stop one client being moved twice. When the pin's
    machine cannot begin this instant — the case #535 was filed for, a pinned box with no headroom — §6.4
    already rules the pin falls through, and the claim takes the front: that is the bite this ticket adds.
    """
    with _residency(), _scratch(_server(ID_FAST)), _scratch(_server(ID_MID)), \
            _scratch(_server(ID_BUSY), busy=True):
        aimed = _aim_resident_claim([_choice(ID_FAST), _choice(ID_BUSY), _warm(ID_MID, "conv-ours")],
                                    PATH, _conv("conv-ours"), ID_FAST)
        assert _ids(aimed) == [ID_FAST, ID_MID, ID_BUSY], (
            "the claim jumped the pinned machine: ¶5 calls this input the softer of the two, and #864's "
            "window is undone by any order that did"
        )

        # The pinned box is at its limit, so it is not in the startable group at all: §6.4's pin falls
        # through and the claim leads what remains — with the pinned box still in the list as a fallback.
        aimed = _aim_resident_claim([_choice(ID_MID), _choice(ID_FAST), _warm(ID_BUSY, "conv-ours")],
                                    PATH, _conv("conv-ours"), ID_BUSY)
        assert _ids(aimed) == [ID_MID, ID_FAST, ID_BUSY], (
            "a pinned machine with no headroom left the warm machine behind it: §6.4 says that pin falls"
            " through, and this is the case #535 was filed for"
        )

        # Already aimed — the pin and the claim name the same machine, which is the common case.
        warm = _warm(ID_FAST, "conv-ours")
        assert _ids(_aim_resident_claim([warm, _choice(ID_MID)], PATH, _conv("conv-ours"), ID_FAST)) \
            == [ID_FAST, ID_MID], "the majority case must be a no-op, not a shuffle"


def test_no_scratch_scheduler_survives_the_unit_rig():
    """The leak guard for this file's id block, as #876's file has one."""
    leaked = [server_id for server_id in range(ID_FAST, ID_GAPPED + 1)
              if scheduler_registry.peek(server_id) is not None]
    assert not leaked, f"schedulers left in the registry: {leaked}"


# --------------------------------------------------------------------------- the fleet
# Three boxes, each named for its role rather than its speed: `best` is the one the score ranks first and
# keeps idle, `home` is the one a conversation's prefix ends up on, and `away` exists so a leg can put a
# live pin somewhere other than the claim. `home` is deliberately the slowest box: a conversation held on
# `home` is held there by bytes, not by speed, and one turn of it is long enough to fill the box for a
# measured window. Latencies are earned below, so "the score wants `best`" is the router's own answer
# rather than this file's assertion.
BEST_MS, AWAY_MS, HOME_MS = 60, 240, 900
CONV = "conv-aim"

KNOBS = {
    "conv_telemetry_enabled": True,
    # #446's shadow fills the pair table either way, so the control leg and the aimed leg hold the claim
    # in common and differ only in whether the order is allowed to read it.
    "conv_shadow_enabled": True,
    "conv_residency_enabled": False,
    # Switched out rather than tuned, exactly as `tests/test_design_residency_slots.py` switches it out to
    # keep holds *alive*: here the aim is the thing under test, and a residency hold is a second mechanism
    # that moves a request. With no prefix above the floor the acting gate is asked and declines
    # (`resident-below-floor`), so every turn below is answered by the order rather than by a hold or the
    # fleet award that follows one. The claim the legs aim on is written by `note_dispatch`, which the
    # floor does not gate.
    "conv_residency_floor_chars": 1_000_000_000,
    # A pin from the warm-up turn is one second old, so every measured turn below is asked of a
    # conversation with a live residency claim and **no pin**. That gap is #535's own reason for existing —
    # "Some systems persist Prefixes to disk, so still benefits from going to the same machine" — and each
    # leg checks it rather than assuming it (`_premise`), so a green leg cannot be #868's pin doing the
    # steering. `test_a_live_pin_outranks_a_claim_on_another_machine` puts a live pin back.
    "pin_ttl_s": 1,
    # Where a request *is* parked it has to be served: a `504` can then only mean the walk chose to wait.
    "queue_wait_timeout_s": 20.0,
    "queue_per_key_depth": 32,
    "warm_probe_timeout_s": 5.0,
    "warm_probe_wait_s": 5.0,
    "warm_wait_timeout_s": 5.0,
}


def _fleet(*, enforce: bool) -> dict:
    """One model on three boxes that all boot holding it, each with a latency it earned.

    `residency_enabled` on every box: a claim is only ever made on a machine that takes part in residency,
    so a rig whose boxes opted out would exercise the predicate's `False` branch instead of the aim.
    Enforcement is the only difference this file ever sets between two fleets.
    """
    settings = dict(KNOBS)
    settings["conv_residency_enabled"] = enforce
    return {
        "engines": [
            EngineSpec(name=name, models=("m1",), turn_ms=turn_ms, swap_ms=0, loaded="m1",
                       native_load_state=True)
            for name, turn_ms in zip(("best", "away", "home"), (BEST_MS, AWAY_MS, HOME_MS), strict=True)
        ],
        "servers": [
            ServerSpec(name=name, engine=name, max_concurrent=1, residency_enabled=True)
            for name in ("best", "home", "away")
        ],
        "keys": [KeySpec(label="caller")],
        "settings": settings,
    }


async def _earn_latency(fleet) -> None:
    """Give every box a measured history, so the ranking the legs rely on is the router's own.

    Each turn names its machine: a hard route is one candidate (§6.8), so the door is not what puts these
    turns on these boxes, and each box's figures come from its own engine's `turn_ms`.
    """
    for box in ("best", "home", "away"):
        r = await fleet.chat("caller", "m1", chain=f"earn-{box}", turn=1,
                             extra={"model": fleet.direct_model(box, "m1")})
        assert r.status_code == 200, r.text


async def _busy(fleet, box: str, *, chain: str, turns: int) -> list[asyncio.Task]:
    """Occupy `box` for a while with hard-routed turns, and return once its own counters say it is full.

    One turn is not enough to hold a box: these engines finish a turn in 60-900 ms, so a box the rig means
    to be busy is idle again by the time the measured request is admitted, and the premise becomes a race.
    Several turns per box, and the wait is on the scheduler's `active` and `queued` rather than on a sleep,
    so the rig's premise is the router's state. Hard routes keep these turns on their boxes: a named turn
    is one candidate (§6.8), so neither #314's order nor #876's spread can move it.
    """
    tasks = [asyncio.create_task(
        fleet.chat("caller", "m1", chain=f"{chain}{n}", turn=1,
                   extra={"model": fleet.direct_model(box, "m1")}))
        for n in range(1, turns + 1)]
    server_id = fleet.server_ids[box]
    await wait_until(
        lambda: (sched := scheduler_registry.peek(server_id)) is not None
        and sched.active + sched.queued >= turns,
        timeout=10.0, message=f"{box}: {turns} hard-routed turns never filled its engine and queue")
    return tasks


async def _hold(fleet, box: str, *, chain: str, turn: int, history: bool) -> asyncio.Task:
    """Occupy `box` with one hard-routed turn of `chain`, and return once its engine is generating.

    Sent one at a time, never as a batch: the conversation identity is the router's inference from the body
    it receives, and bodies that reach it out of order look like forks. A rig that wants turns of one
    conversation stacked on one box has to send them in order.
    """
    task = asyncio.create_task(
        fleet.chat("caller", "m1", chain=chain, turn=turn, history=history,
                   extra={"model": fleet.direct_model(box, "m1")}))
    engine = fleet.engine(box)
    await wait_until(lambda: any(e["chain"] == chain and e["end"] is None for e in engine.timeline),
                     timeout=10.0, message=f"{box}: holder turn {chain!r} {turn} never reached the engine")
    return task


def _states(fleet) -> dict[str, tuple[int, int]]:
    """Each box's `(running, waiting)` counters — the router's own answer to who could begin a request."""
    out = {}
    for box, server_id in fleet.server_ids.items():
        sched = scheduler_registry.peek(server_id)
        out[box] = (0, 0) if sched is None else (sched.active, sched.queued)
    return out


def _conv_counts(fleet) -> dict[str, int]:
    """How many generations of CONV each box has reached, engine timelines read directly.

    The ledger cannot answer "which box answered *this* turn" in these rigs: the hard-routed holder turns
    write their rows whenever their turn ends, so the newest row of a fleet is often a holder's rather than
    the measured request's. An engine's own timeline is the record of what it was asked to generate, and it
    is written by the fake engine rather than by the router, so it answers the same question independently.
    """
    return {box: sum(1 for e in fleet.engine(box).timeline if e["chain"] == CONV)
            for box in fleet.server_ids}


async def _serve(fleet, *, turn: int) -> str:
    """One ordinary (unnamed) turn of CONV, and the box that generated it.

    Unnamed is the point: every measured request below is an ordinary three-candidate request whose order
    the door is free to change, unlike the hard-routed turns that build the premises. The box comes from
    which engine's count of this conversation grew while the turn was in flight.
    """
    before = _conv_counts(fleet)
    r = await fleet.chat("caller", "m1", chain=CONV, turn=turn, history=True)
    assert r.status_code == 200, r.text
    grew = [box for box, n in _conv_counts(fleet).items() if n > before[box]]
    assert len(grew) == 1, f"expected one box to generate {CONV!r} turn {turn}, saw {grew}"
    return grew[0]


async def _rows(fleet, box: str, *, conversation_id: str | None = None) -> list:
    """This box's ledger rows, oldest first, optionally narrowed to one conversation."""
    rows = [r for r in await fleet.rows(models=["m1"]) if r.server_id == fleet.server_ids[box]]
    if conversation_id is not None:
        rows = [r for r in rows if r.conversation_id == conversation_id]
    return rows


async def _warm_on_home(fleet) -> tuple[str, list[asyncio.Task]]:
    """Land CONV's first turn on `home` through the ordinary walk, and return its conversation id.

    `best` and `away` are filled first, so `home` is the only box that can begin the turn. It arrives
    there through the same order the legs below measure rather than by a hard route: a named turn resolves
    to one candidate and the rig wants to see the door's own three-candidate order working, and it wants
    the conversation identity below to be the router's inference from an ordinary body.
    """
    holds = await _busy(fleet, "best", chain="hold-warm-best", turns=12)
    holds += await _busy(fleet, "away", chain="hold-warm-away", turns=2)
    states = _states(fleet)
    assert states["home"] == (0, 0) and all(sum(states[b]) for b in ("best", "away")), (
        f"`home` is not the only idle box before the warm-up turn: {states}"
    )
    box = await _serve(fleet, turn=1)
    assert box == "home", (
        f"the warm-up turn went to {box!r} while `best` and `away` were full: the rig has no warm pair to "
        "aim at, so every leg below would be measuring the score"
    )
    rows = await _rows(fleet, "home")
    assert rows and rows[-1].conversation_id is not None, (
        f"the warm turn left no conversation identity on {box!r}: residency has nothing to claim"
    )
    return str(rows[-1].conversation_id), holds


async def _premise(fleet, conv_id: str, warm_box: str) -> None:
    """Check the two facts every leg measures: the claim is live on `warm_box`, and there is no pin.

    Both are waits, not sleeps. `pin_ttl_s` is one second, so the pin the warm-up turn wrote lapses while
    this polls; the claim's window (`conv_ttl_s`, half an hour) is untouched. A leg that measured a
    conversation its pin still pointed at would be a witness for #868, not for #535.
    """
    model = fleet.model("m1")
    await wait_until(
        lambda: residency_planner.resident_conv(fleet.server_ids[warm_box], model) == conv_id,
        timeout=10.0, message=f"`{warm_box}` does not hold this conversation's residency claim")
    await wait_until(lambda: pin_table.get(conv_id, model) is None,
                     timeout=10.0, message="the conversation's pin has not aged out")


@pytest.mark.slow
async def test_a_conversation_is_aimed_at_the_machine_holding_its_prefix():
    """¶1 as a live dispatch: a warm box and a better-scoring idle box, and the warm box answers.

    The control leg is the same fleet with residency enforcement off — the claim is recorded, and the
    order simply does not read it — and it lands on `best`, the box the earned latencies rank first. The
    aimed leg lands on `home`, which holds this conversation's prefix and runs four times slower. One
    score decides both fleets: the traffic, the order of the turns, the box each holder sat on and the
    engines' speeds are identical in the two legs, so the difference between them is the aim.
    """
    async with sim_fleet(**_fleet(enforce=False)) as fleet:
        await _earn_latency(fleet)
        conv_id, holds = await _warm_on_home(fleet)
        await asyncio.gather(*holds)
        await _premise(fleet, conv_id, "home")
        box = await _serve(fleet, turn=2)
        assert box == "best", (
            f"the control answered from {box!r} instead of the best-scoring idle box, so the aimed leg "
            "below would be proving nothing about the aim"
        )

    async with sim_fleet(**_fleet(enforce=True)) as fleet:
        await _earn_latency(fleet)
        conv_id, holds = await _warm_on_home(fleet)
        await asyncio.gather(*holds)
        await _premise(fleet, conv_id, "home")
        box = await _serve(fleet, turn=2)
        assert box == "home", (
            f"answered from {box!r} with `best` idle: the claim on `home` did not steer, which is all ¶1 "
            "asks for"
        )


@pytest.mark.slow
async def test_a_claim_does_not_wait_for_a_busy_warm_machine():
    """¶3's "not exclusivity", measured: a full warm box costs the caller no queue turn.

    `home` is filled with two of CONV's own turns rather than another conversation's, because a residency
    claim is per machine and model: a holder from anywhere else would overwrite the pair this leg is about
    and the leg would be measuring a box with nothing warm about it. With `home` at its slot limit and
    queued behind its own conversation's traffic, `best` is idle, and the measured turn is answered there
    with no wait at all.

    The pin on `home` that those completions write is part of what this leg shows: §6.4 already rules a
    saturated pin falls through, and a saturated warm pin is the case #535 was filed for. A claim that
    held the caller out of the idle machine instead would be #475's unpriced trade on the acting side,
    which the ruling refuses.
    """
    async with sim_fleet(**_fleet(enforce=True)) as fleet:
        await _earn_latency(fleet)
        conv_id, holds = await _warm_on_home(fleet)
        await asyncio.gather(*holds)
        await _premise(fleet, conv_id, "home")

        on_home = [await _hold(fleet, "home", chain=CONV, turn=2, history=True),
                   await _hold(fleet, "home", chain=CONV, turn=3, history=True)]
        states = _states(fleet)
        assert sum(states["home"]) and states["best"] == (0, 0), (
            f"the rig is not testing a full warm box with an idle peer: {states}"
        )
        box = await _serve(fleet, turn=4)
        await asyncio.gather(*on_home)
        assert box == "best", (
            f"answered from {box!r}: the aim treated a full warm box as a reason to wait, which is #475's "
            "trade on the acting side and ¶3 rules against"
        )

        answered = await _rows(fleet, "best", conversation_id=conv_id)
        assert answered, f"no ledger row for {conv_id} on {box!r}, so the answer above is not measured"
        row = answered[-1]
        assert row.queue_wait_ms == 0, (
            f"the caller paid {row.queue_wait_ms} ms of queue for what is only a preference: the walk "
            "queued them at the warm box it was only meant to prefer"
        )


@pytest.mark.slow
async def test_a_live_pin_outranks_a_claim_on_another_machine():
    """¶5's "second, softer", measured on a live dispatch: the pin wins where both could start.

    The claim stays on `home`; the pin is moved to `away`, which is idle and startable. In production that
    disagreement arrives through #643 — a displaced turn whose pin write the flip window held keeps its old
    machine while its new box takes the residency claim — and `tests/test_pin_flip_hold.py` is that path's
    own proof. Seeding the table here instead is deliberate: re-deriving #352's outranking choreography in
    this file would measure the displacement planner, while what is at risk is one line of the order —
    whether the aim puts its machine in front of a pinned one that can start.
    """
    async with sim_fleet(**_fleet(enforce=True)) as fleet:
        await _earn_latency(fleet)
        conv_id, holds = await _warm_on_home(fleet)
        await asyncio.gather(*holds)
        model = fleet.model("m1")
        assert pin_table.set(conv_id, model, fleet.server_ids["away"], 600), (
            "the pin write was refused, so the rig has no live pin to weigh the claim against"
        )
        await wait_until(lambda: pin_table.get(conv_id, model) == fleet.server_ids["away"],
                         timeout=10.0, message="the pin did not land on `away`")
        assert residency_planner.resident_conv(fleet.server_ids["home"], model) == conv_id, (
            "the claim is not on `home`, so there is nothing for the pin to outrank"
        )

        box = await _serve(fleet, turn=2)
        assert box == "away", (
            f"answered from {box!r}: the claim jumped the pinned machine, which ¶5's 'second, softer' "
            "forbids and #864's flip window exists to prevent"
        )
