"""#381's ruling (comment 27428): #475's start-vs-wait comparison given the acting edge — behind a
switch, off by default.

The gap #381's Phase 2 closes is one line of the candidate walk: when #333's rotation cooldown says a
single-model machine must not be made to swap right now, the walk passes that machine over and never asks
what either side of the choice costs. The maintainer ruled on 2026-12-20 that it may ask, and answered
"which price?" with #475's comparison — *wait for the machine that is warm on this model, or pay a start
elsewhere* — not residency's `_price_gate`, whose arguments would have meant inventing a `saved_ms` for a
machine that was never holding a conversation. What the ruling also did is gate it: an instrument does not
become a gate by being convenient (#66), so the promotion carries its own switch, **off** — "no deployment
changes behaviour when the code lands".

Three things the ruling pins, which these tests hold rather than re-argue:

* **The wait is the hold that is left**, not #362's drain projection. The shadow's spared machine is
  resident and running, so its drain *is* the wait; this pair is refused for a deadline. Pricing an idle
  held box by a one-second drain would have read every hold in the fleet as "waiting is cheap" and quietly
  switched #333 off.
* **The grace window is respected.** The price test joins the hold as an input; it does not replace or
  shorten it, and the quiet period is not priced at all — that reason already queues rather than refuses.
* **A defer means another server, not the bin.** When the price says start elsewhere, every remaining
  candidate is still tried (#876); `503 model_swap_cooldown` + `Retry-After` is only what a caller with no
  other answer gets.

The parked half rests on machinery #499 ruled and `tests/test_swap_guard_award.py` proves: the ping-pong
claim declines the *award*, so a caller kept on a held pair waits the hold out rather than being handed a
swap. What is new here is only that the walk sometimes keeps the candidate it used to skip.

Coverage: the helper's arithmetic both ways and its two absent-price answers, the switch's default and
tier, the shipped-off behaviour on a live dispatch, wait-cheaper keeping the machine and parking the
caller, start-cheaper and an unpriceable chain both refusing as before, the fall-through to a machine that
can start now, and the grace window running undisturbed with the switch on.
"""
from __future__ import annotations

import asyncio

import pytest
from sqlmodel import select

from buncha_ai import settings_catalog
from buncha_ai.auth.keys import KeyPrincipal
from buncha_ai.config import Settings, get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.models import ConnectMode, EngineType, KeyPriority, Server
from buncha_ai.proxy.router import _Ctx, _warm_wait_for_hold
from buncha_ai.routing import warm_wait, warmth
from buncha_ai.settings_runtime import RUNTIME_SETTINGS
from sim_fleet import EngineSpec, KeySpec, ServerSpec, patched_settings, sim_fleet

CHAT = "/v1/chat/completions"

# The unit rig's ids: above the range the rest of the suite's scratch ids reach, and nothing here
# registers a scheduler, so there is nothing to tear down.
UNIT_SERVER, UNIT_UNSAVED = 992_001, 992_002

# #165's shipped prefill rate is 250 ms/kchar, so these two chain lengths are 5,000 ms and ~0 ms of
# rebuild against a hold of 1.5 s: one side of the comparison each, with no rounding involved.
LONG_CHAIN = "x" * 20_000
SHORT_CHAIN = "y" * 8

HOLD_S = 1.5
SWAP_MS = 400
TURN_MS = 60


# --------------------------------------------------------------------------- the arithmetic
def _ctx(chain_chars: int | None) -> _Ctx:
    principal = KeyPrincipal(key_id=1, user_id=1, priority=KeyPriority.medium,
                             privacy_mode=False, is_admin=False)
    ctx = _Ctx(principal=principal, requested="m", request_priority=KeyPriority.medium,
               virtual_profile=None, path=CHAT)
    ctx.conv_chain_chars = chain_chars
    return ctx


def _held_server(server_id: int | None) -> Server:
    """An unpersisted row: the price names the machine it is holding, and `id` is that name."""
    return Server(
        id=server_id, owner_id=1, name=f"enforce-unit-{server_id}", connect_mode=ConnectMode.direct,
        engine_url="http://127.0.0.1:9", max_concurrent=1, single_model_mode=True,
    )


def test_the_wait_side_is_the_hold_left_to_run_and_the_cost_side_this_requests_own_chain():
    """Both figures are the decision's own, and each is the number the other branch would publish.

    The wait is what `Retry-After` would have said, so the keep-and-queue branch and the refuse branch
    cannot tell a caller two different stories about the same hold. The cost is #165's rate over the chain
    the conversation instrument measured for *this* request — the shadow's own `_prefix_cost_ms`, which is
    the ruling's point that no second arithmetic of the same comparison may exist (#476).
    """
    rate = get_settings().conv_prefill_ms_per_kchar

    obs = _warm_wait_for_hold(_ctx(len(LONG_CHAIN)), _held_server(UNIT_SERVER), 2)
    assert obs is not None
    assert obs.wait_ms == 2_000, "the guard's own deadline, in the ledger's unit"
    assert obs.cost_ms == int(len(LONG_CHAIN) / 1000.0 * rate), \
        "the same rate the shadow prices with, not a figure this path invented"
    assert obs.verdict == warm_wait.VERDICT_WAIT_CHEAPER

    cheap = _warm_wait_for_hold(_ctx(len(SHORT_CHAIN)), _held_server(UNIT_SERVER), 60)
    assert cheap.verdict == warm_wait.VERDICT_START_CHEAPER, \
        "a chain that rebuilds in a moment against a hold of a minute is the case the defer is for"
    assert cheap.wait_ms == 60_000 and cheap.cost_ms == int(len(SHORT_CHAIN) / 1000.0 * rate)


def test_a_tie_between_the_two_estimates_is_not_claimed_as_the_finding():
    """`observe`'s tie rule carries over unchanged, because this path borrows the rule, not a copy of it.

    `wait-cheaper` is the interesting verdict and the one a fleet would act on, so two estimates that
    happen to meet must not report it. Rounding a 4,000-character chain against a one-second hold is
    exactly how such a meeting arises.
    """
    tie_cost_chars = int(1_000 / get_settings().conv_prefill_ms_per_kchar * 1000)
    obs = _warm_wait_for_hold(_ctx(tie_cost_chars), _held_server(UNIT_SERVER), 1)
    assert obs is not None and obs.wait_ms == obs.cost_ms
    assert obs.verdict == warm_wait.VERDICT_START_CHEAPER


def test_an_absent_price_is_no_verdict_at_all():
    """No chain to rebuild, and no machine to name, both answer *nothing*, which is not *wait*.

    #66's discipline, and the reason the acting half can ship: a caller with no instrumented conversation
    has no saving to be measured against the hold, so the defer stands exactly as it did before this
    switch existed. Collapsing "absent" into either direction would make the default answer depend on
    which way a missing number was rounded.
    """
    assert _warm_wait_for_hold(_ctx(None), _held_server(UNIT_SERVER), 30) is None
    assert _warm_wait_for_hold(_ctx(len(LONG_CHAIN)), _held_server(None), 30) is None


def test_the_switch_is_off_at_boot_runtime_editable_and_demoted_to_advanced():
    """The ruling's whole gating condition, in the three places a deployment can check it.

    Off at boot is what makes "no fleet changes behaviour when the code lands" a property of the build
    rather than of a careful release; runtime-editable is what makes the ruling's "switchable per
    deployment" true without a restart; and the Advanced tier is where a knob that moves a request onto a
    queue on the strength of two estimates belongs, beside the cooldown it loosens.
    """
    assert Settings.model_fields["warm_wait_enforce_enabled"].default is False, \
        "an instrument becoming a gate is a ruling a deployment takes, not a default it inherits (#66)"
    assert "warm_wait_enforce_enabled" in RUNTIME_SETTINGS
    assert "warm_wait_enforce_enabled" in settings_catalog.ADVANCED_KEYS
    warm = next(group for group in settings_catalog.ROUTING_GROUPS if group[0] == "warm")
    assert "warm_wait_enforce_enabled" in warm[3], \
        "the lever has to sit on the same card as the windows it may loosen"
    assert settings_catalog.SETTING_MEANINGS["warm_wait_enforce_enabled"]


# --------------------------------------------------------------------------- the dispatch
def _box(*, extra_box: bool = False, settings: dict | None = None) -> dict:
    """One single-model box with two models, in the shape #333's ping-pong hold exists in.

    `swap_ms` makes an eviction cost the router something, and `engine_type` states the family that cannot
    be asked what it holds — the one #375's residency inference is ruled for, and the one `swap_guard_holds`
    can therefore see a rival in. Both quiet-period switches are off so the reason the walk meets is
    `ping_pong`: #400's lease has its own tests and its own treatment, and this rig is about the axis that
    *refuses*.

    `extra_box=True` adds a second machine that already has `m1` resident and can start it now, which is
    the half of the ruling ¶4 needs: a defer has somewhere to go.
    """
    engines = [EngineSpec(name="a", models=("m1", "m2"), turn_ms=TURN_MS, swap_ms=SWAP_MS)]
    servers = [ServerSpec(name="a", engine="a", max_concurrent=1, single_model_mode=True,
                          engine_type=EngineType.omlx.value)]
    if extra_box:
        engines.append(EngineSpec(name="b", models=("m1",), turn_ms=TURN_MS, swap_ms=0, loaded="m1"))
        servers.append(ServerSpec(name="b", engine="b", max_concurrent=1))
    knobs = {
        "warm_guard_enabled": True,
        "model_lease_s": 0.0,
        "model_lease_idle_release_s": 0.0,  # off: the hold under test is #333's, not the lease's
        "model_swap_cooldown_s": HOLD_S,
        "model_swap_cooldown_window_s": 300.0,
        "model_swap_cooldown_max_swaps": 100,
        "queue_wait_timeout_s": 30.0,
        "warm_probe_timeout_s": 2.0,
    }
    knobs.update(settings or {})
    return {
        "engines": engines,
        "servers": servers,
        "keys": [KeySpec(label="caller")],
        "settings": knobs,
    }


async def _book_a_hold(fleet, *, tag: str) -> None:
    """Serve `m1`, then evict it with `m2`: the pair `(box, m1)` now has #333's ping-pong hold on it."""
    assert (await fleet.chat("caller", "m1", chain=f"keep-{tag}")).status_code == 200
    assert (await fleet.chat("caller", "m2", chain=f"swap-{tag}")).status_code == 200


def _refusals(rows) -> list:
    return [row for row in rows if row.error_class == "model_swap_cooldown"]


@pytest.mark.slow
async def test_off_the_hold_defers_on_clocks_alone_exactly_as_before():
    """The shipped default, pinned: the cooldown passes the machine over and the caller is refused.

    This is the claim "no deployment changes behaviour when the code lands" reduces to in one request. The
    refusal keeps #362's honest hint (¶4 names it as still the answer when nothing else can take the
    request), stays a router-side row with no machine on it, and pays no queue time — the pass-over is
    before the slot, and the price test never runs.
    """
    async with sim_fleet(**_box()) as fleet:
        assert get_settings().warm_wait_enforce_enabled is False

        await _book_a_hold(fleet, tag="off")
        r = await fleet.chat("caller", "m1", chain=LONG_CHAIN)

        assert r.status_code == 503, r.text
        assert r.json()["error"]["code"] == "model_swap_cooldown"
        assert int(r.headers["retry-after"]) >= 1, "the hint is the rest of the hold, in seconds"

        rows = await fleet.wait_rows(2, models=["m1"])
        refusals = _refusals(rows)
        assert len(refusals) == 1
        assert refusals[0].server_id is None, "a pass-over is the router's decision, not the engine's"
        assert refusals[0].queue_wait_ms is None, "refused before the slot, so it never waited"


@pytest.mark.slow
async def test_on_and_waiting_cheaper_keeps_the_machine_and_the_caller_pays_its_queue_turn():
    """The acting edge in one dispatch: a hold priced as cheaper than the rebuild becomes a wait, not a 503.

    The same box, the same hold, and a chain long enough that rebuilding it (#165's rate) costs several
    times what the hold has left to run. The candidate is kept, `acquire_slot` finds the pair declined and
    parks the caller (#499's award rule, which this change does not touch), and the dispatcher hands over
    when the hold lapses. So: 200, a real `queue_wait_ms`, and no refusal row — #400's treatment, reached
    through a price instead of through the grace window.
    """
    async with sim_fleet(**_box()) as fleet:
        await _book_a_hold(fleet, tag="wait")

        with patched_settings(warm_wait_enforce_enabled=True):
            r = await fleet.chat("caller", "m1", chain=LONG_CHAIN)
            assert r.status_code == 200, r.text

        rows = await fleet.wait_rows(2, models=["m1"])
        assert not _refusals(rows), "a hold the price test kept never produces the cooldown refusal"
        served = [row for row in rows if row.error_class is None and row.server_id is not None]
        assert served, "and the request was served"
        parked = served[-1]
        assert parked.conv_chain_chars and parked.conv_chain_chars > 10_000, \
            "the row the price was taken from is the row that was served"
        assert parked.queue_wait_ms is not None and parked.queue_wait_ms >= 1_000, (
            f"the wait was paid in the router's queue: `queue_wait_ms` {parked.queue_wait_ms} on a hold "
            f"of {HOLD_S} s — under a second means the caller was never parked, which means the award "
            "does not honour the hold and this machine was made to swap anyway"
        )
        assert warmth.swap_counters(fleet.server_ids["a"])["swap_refusals"] == 0, (
            "#333's own refusal counter says this machine was never passed over — a kept candidate is not "
            "a refusal, in the ledger or anywhere else"
        )


@pytest.mark.slow
async def test_on_and_starting_cheaper_refuses_exactly_as_the_clocks_did():
    """The switch is allowed to defer a hold *less* often, never to soften the refusal it keeps.

    A chain that rebuilds for almost nothing against the same hold says the caller should go elsewhere.
    With nothing else in the fleet that is the same answer the clocks gave before this existed: 503 with
    the hold's own hint, one refusal row, no queue time.
    """
    async with sim_fleet(**_box()) as fleet:
        await _book_a_hold(fleet, tag="cheap")

        with patched_settings(warm_wait_enforce_enabled=True):
            r = await fleet.chat("caller", "m1", chain=SHORT_CHAIN)

        assert r.status_code == 503, r.text
        assert r.json()["error"]["code"] == "model_swap_cooldown"
        assert int(r.headers["retry-after"]) >= 1

        rows = await fleet.wait_rows(2, models=["m1"])
        refusals = _refusals(rows)
        assert len(refusals) == 1
        assert refusals[0].queue_wait_ms is None
        assert warmth.swap_counters(fleet.server_ids["a"])["swap_refusals"] == 1, \
            "the machine is counted as passed over exactly as it was before the switch existed"


@pytest.mark.slow
async def test_on_but_with_no_conversation_to_price_the_defer_stands():
    """The unpriced answer keeps the old behaviour, which is the reason the third verdict was kept.

    The conversation instrument off means no chain size, so there is no rebuild to compare the hold with.
    Reading that as "waiting is cheap" would have made the acting half decide by the absence of a
    measurement — and with the instrument on, the same request's row shows exactly what was missing.
    """
    async with sim_fleet(**_box(settings={"conv_telemetry_enabled": False})) as fleet:
        await _book_a_hold(fleet, tag="unpriced")

        with patched_settings(warm_wait_enforce_enabled=True):
            r = await fleet.chat("caller", "m1", chain=LONG_CHAIN)

        assert r.status_code == 503, r.text
        assert r.json()["error"]["code"] == "model_swap_cooldown"

        rows = await fleet.wait_rows(2, models=["m1"])
        assert len(_refusals(rows)) == 1
        assert rows[-1].conv_chain_chars is None, \
            "and the row says there was nothing to price, rather than leaving it looking like a verdict"


@pytest.mark.slow
async def test_a_defer_goes_to_the_machine_that_can_start_now_and_not_to_the_bin():
    """Ruling ¶4: passing a held machine over is a step to another candidate, not an early answer.

    A second box has `m1` resident and can begin immediately, and the held box's pair is still under a
    30-second cooldown. The request is the continuation of the conversation served on the held box, and its
    chain rebuilds for almost nothing, so the price test says *go elsewhere* — the branch where the ruling
    is strictest. The walk must reach the second box and serve the turn, `503 model_swap_cooldown` must
    stay home, and the cooldown must still be running when this is read.

    What this rig cannot show is the walk standing on the held box and then stepping past it: #314's
    ordering sends the request to the box that can start now before the cooldown is ever consulted, and a
    box that needs a load is never the startable one. That is fine for the ruling — ¶4 is about the
    pass-over, and this commit leaves that branch byte-for-byte as #876 left it — so the claim carried here
    is the one that can be measured: with the switch on, a machine that can start the request still does,
    and the cooldown refusal stays home.
    """
    async with sim_fleet(**_box(extra_box=True, settings={"model_swap_cooldown_s": 30.0})) as fleet:
        await _book_a_hold(fleet, tag="fallthrough")
        held_id, other_id = fleet.server_ids["a"], fleet.server_ids["b"]

        with patched_settings(warm_wait_enforce_enabled=True):
            # The continuation of the conversation that was served on the held box, so its pin and the
            # router's residency memory both point at that machine; its chain is short, which is what
            # makes the price test say *go elsewhere*. Whether the walk asks the held box first is the
            # ordering's business — the assertion below is what shows the hold was live.
            r = await fleet.chat("caller", "m1", chain="keep-fallthrough", turn=2)

        assert r.status_code == 200, r.text

        rows = await fleet.wait_rows(2, models=["m1"])
        assert not _refusals(rows), "a defer that found somewhere to go never writes the cooldown refusal"
        assert rows[-1].server_id == other_id, (
            f"answered from the box that could start now ({other_id}), not the held one ({held_id})"
        )

        # The shape was real: this machine was still under #333's hold when the request was answered
        # elsewhere, so what happened is a deferral with somewhere to go, not a cooldown that never
        # arrived. Read from the router's own guard rather than asserted from the rig.
        factory = get_session_factory()
        async with factory() as session:
            held_row = (await session.exec(select(Server).where(Server.id == held_id))).one()
        assert warmth.swap_guard_holds(held_row, fleet.model("m1"))[0] == "ping_pong", (
            "the held pair was still held while another machine served the turn — that is ¶4's fall-"
            "through; if this reads empty, no defer was on the table and this test proved nothing"
        )


@pytest.mark.slow
async def test_the_grace_window_keeps_its_way_with_the_switch_on():
    """¶3: the price test joins the hold, it does not replace or shorten it.

    With the lease's idle grace switched back on, the reason the walk meets is `quiet`, and that reason is
    never priced — it already queues rather than refusing. The chain here is deliberately short, so the
    price test would have said *go elsewhere* had it been asked: the request still waits the window out,
    which is the proof that the grace is the thing in charge and not the comparison.
    """
    grace_s = 1.2
    async with sim_fleet(**_box(settings={"model_lease_idle_release_s": grace_s})) as fleet:
        assert (await fleet.chat("caller", "m1", chain="keep-grace")).status_code == 200

        with patched_settings(warm_wait_enforce_enabled=True):
            started = asyncio.get_running_loop().time()
            r = await fleet.chat("caller", "m2", chain=SHORT_CHAIN)
            waited = asyncio.get_running_loop().time() - started

        assert r.status_code == 200, r.text
        assert waited >= grace_s * 0.75, (
            f"the grace window ran: {waited:.2f} s elapsed against a {grace_s} s window"
        )
        rows = await fleet.wait_rows(2)
        assert not _refusals(rows), "the grace window never produces the cooldown refusal"
        served = [row for row in rows if row.error_class is None and row.server_id is not None]
        assert served[-1].queue_wait_ms is not None and served[-1].queue_wait_ms >= 800, \
            "the wait is recorded where the router imposed it, in its own queue"
        assert warmth.swap_counters(fleet.server_ids["a"])["swap_refusals"] == 0, (
            "the grace window is never a pass-over, priced or not: if this reads non-zero the price test "
            "has been given the quiet reason, which ¶3 rules it may not have"
        )
