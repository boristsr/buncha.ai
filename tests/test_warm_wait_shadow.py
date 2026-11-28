"""#475: the start-now / wait-for-warm trade, put on the ledger and acted on by nothing.

SPEC-Q2 (#314) says a request is queued only where no eligible candidate can begin it this instant, and
`proxy/router.py::_prefer_startable` implements exactly that: the candidates that could start now go
first, each group keeping its own ranked order. A machine holding this model **resident** while it
finishes someone else's turn therefore loses to an idle one — which is right when the alternative to
waiting is a model load, the case #312's premise was written about, and never examined when the
alternative is **one turn**. The maintainer named that gap while reviewing `docs/routing-principles.md`
("Waiting 1 turn might be better than paying a prefill on another machine. Not sure how to balance this")
and ruled on 2026-11-28 that it is measured before it is balanced: record both sides of the choice, print
one number, change no dispatch. #475 is that measurement, and the balance it feeds is still open (#475's
second half needs #397's startability projection and #438's measured prefill rate before either figure is
a price).

The instrument is deliberately narrow. A machine counts as *spared* only when #314 put someone else ahead
of it **and** this model is `ready` on it — a machine that already has the model and lost only for being
busy. Counting a machine that would have to load the model would bury the case the ruling is looking for
among verdicts where waiting was obviously wrong, which is the distinction the unit rig in this file holds
with a not-resident candidate deliberately rigged to win if the filter is dropped.

Both figures are estimates, and their errors run in **opposite** directions: the wait is #362's own
`Retry-After` projection, which counts what is queued ahead and not the turn already running (optimistic
about waiting), and the cost is #165's one fleet-wide prefill rate (optimistic about starting, per #438).
The wait also carries its own confidence — `warm_wait_drain_measured`, false when the figure is the
one-second floor rather than a projection — because a ratio over comparisons made against the shortest
wait the estimate may claim is not the same evidence as one over measured drains.

Coverage: the verdict vocabulary and the tie rule, the knob's tier, the columns' nullability and the
no-foreign-key ruling on the machine they name, the migration's own round trip, the spared-machine filter
against a candidate that is not resident, and four simulated-fleet shapes — the trade recorded with both
sides, a chain priced above the wait, a turn the conversation instrument cannot price, and nothing
recorded when no warm box was spared. The switch-off half of the e2e runs in the same fleet as the
recording half, so "records nothing and routes the same" is a comparison inside one fleet rather than two
claims about two fleets.

What this does **not** prove is the balance itself: whether waiting would have been cheaper for the fleet
is #475's open half, and it needs the two numbers above to stop being estimates.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import os

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Boolean, Column, Integer, MetaData, String, Table, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateTable

from llm_router import settings_catalog
from llm_router.auth.keys import KeyPrincipal
from llm_router.config import Settings, get_settings
from llm_router.models import ConnectMode, KeyPriority, ModelStatus, RequestLog, Server, ServerModel
from llm_router.proxy.router import Choice, _Ctx, _shadow_warm_wait
from llm_router.routing import warm_wait
from llm_router.routing.metrics import metrics_registry
from llm_router.routing.scheduler import scheduler_registry
from llm_router.settings_runtime import RUNTIME_SETTINGS
from sim_fleet import EngineSpec, KeySpec, ServerSpec, patched_settings, sim_fleet, wait_until

pytestmark = pytest.mark.slow

VERSIONS_DIR = os.path.abspath(
    os.path.join(__file__, "..", "..", "packages", "router", "alembic", "versions")
)
WARM_WAIT_REVISION_FILE = "a7d4e6c9b2f8_warm_wait_ledger_columns.py"
WARM_WAIT_COLUMNS = (
    "warm_wait_verdict", "warm_wait_spared_server_id", "warm_wait_ms", "warm_wait_cost_ms",
    "warm_wait_drain_measured",
)

CHAT = "/v1/chat/completions"

# The unit rig's ids. Above the range the rest of the suite's scratch ids reach, and each test names its
# own box, so a scheduler left behind by one file cannot satisfy another's assertion.
FREE, WARM_BUSY, LOAD_NEEDED = 991_001, 991_002, 991_003


# --------------------------------------------------------------------------- the verdict
def test_the_verdict_names_which_side_was_cheaper_and_an_unpriced_side_is_not_a_verdict():
    """The whole vocabulary, including the tie and the absent price.

    A tie goes to `start-cheaper` deliberately. `wait-cheaper` is the finding — an admission that bought
    nothing with the time it saved — so claiming it on two estimates that happen to meet would be
    inventing the finding out of rounding. The two sides of that choice stay readable because `wait_ms`
    and `cost_ms` are stored unbinned, which is also why there is no `too-close` verdict: how much
    estimation error to tolerate is a policy, and #475 asked for a count.
    """
    def _observe(**kw):
        return warm_wait.observe(spared_server_id=7, **kw)

    assert _observe(wait_ms=1000, cost_ms=3000, drain_measured=True).verdict == \
        warm_wait.VERDICT_WAIT_CHEAPER
    assert _observe(wait_ms=3000, cost_ms=1000, drain_measured=True).verdict == \
        warm_wait.VERDICT_START_CHEAPER
    assert _observe(wait_ms=1500, cost_ms=None, drain_measured=False).verdict == \
        warm_wait.VERDICT_UNPRICED, "a side not read is not a side that lost"

    tie = _observe(wait_ms=1000, cost_ms=1000, drain_measured=True)
    assert tie.verdict == warm_wait.VERDICT_START_CHEAPER, \
        "a tie between two estimates must not be reported as the finding"
    assert (tie.wait_ms, tie.cost_ms) == (1000, 1000), "the unbinned pair stays readable on the row"

    priced = _observe(wait_ms=None, cost_ms=3000, drain_measured=True)
    assert priced.verdict == warm_wait.VERDICT_UNPRICED, "a wait never read cannot be the cheaper side"

    assert set(warm_wait.VERDICTS) == {warm_wait.VERDICT_START_CHEAPER, warm_wait.VERDICT_WAIT_CHEAPER,
                                       warm_wait.VERDICT_UNPRICED}


def test_the_confidence_flag_travels_with_the_observation_and_never_changes_the_verdict():
    """`drain_measured` qualifies the wait; it does not multiply the vocabulary.

    Folding "the wait was only a floor" into the verdict would make the population #475 prints a
    verdict-class rather than a comparable set, and the flag is a property of one side of the comparison,
    not an answer to the question being asked. So the same numbers answer the same way whichever flag
    accompanies them.
    """
    for measured in (True, False):
        obs = warm_wait.observe(spared_server_id=9, wait_ms=1000, cost_ms=3000,
                                drain_measured=measured)
        assert obs.verdict == warm_wait.VERDICT_WAIT_CHEAPER, measured
        assert obs.drain_measured is measured
        assert obs.spared_server_id == 9


def test_the_knob_is_runtime_editable_and_demoted_like_the_other_shadows():
    """A switch on an instrument that acts on nothing is not a first-week knob (#251's tier), and its
    subject is the admission decision, so it belongs on the queueing card beside #315's."""
    assert "warm_wait_shadow_enabled" in RUNTIME_SETTINGS
    assert "warm_wait_shadow_enabled" in settings_catalog.ADVANCED_KEYS
    assert Settings.model_fields["warm_wait_shadow_enabled"].default is True, \
        "the ruling's evidence has to come from rows a live fleet produced, not from an operator who "\
        "remembered to click"
    queueing = next(g for g in settings_catalog.ROUTING_GROUPS if g[0] == "queueing")
    assert "warm_wait_shadow_enabled" in queueing[3]
    assert settings_catalog.SETTING_MEANINGS["warm_wait_shadow_enabled"]


# --------------------------------------------------------------------------- the schema
def test_the_columns_are_nullable_with_no_default_and_no_foreign_key():
    """Absent must stay distinguishable from every answer (#66), and the machine the row names must not
    become a link: `warm_wait_spared_server_id` follows `flip_pinned_server_id`'s ruling — a bare id for
    grouping a counterfactual, never joined to render a name, never something a server removal maintains.
    """
    columns = {c.name: c for c in RequestLog.__table__.columns}
    for name in WARM_WAIT_COLUMNS:
        assert name in columns, name
        assert columns[name].nullable is True, f"{name} must read NULL rather than a default verdict"
        assert columns[name].default is None, f"{name} would write a value the dispatch never produced"
    assert columns["warm_wait_spared_server_id"].foreign_keys == set(), \
        "an id into a counterfactual must not outlive, or constrain, the machine it names"
    assert isinstance(columns["warm_wait_drain_measured"].type, Boolean), \
        "the confidence is a measured-or-floor fact, not a category"


def _revision_module():
    spec = importlib.util.spec_from_file_location(
        "warm_wait_migration", os.path.join(VERSIONS_DIR, WARM_WAIT_REVISION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_database_written_before_the_columns_upgrades_to_rows_that_read_null(tmp_path):
    """Round trip on the revision's own operation: an old row reads NULL — *no trade was weighed* — and
    a new row can store a meaningful zero cost, which is a real answer about a one-character chain (#66).
    Downgrade drops all five."""
    module = _revision_module()
    engine = sa.create_engine(make_url(f"sqlite:///{tmp_path / 'warm_wait.db'}"))
    legacy = Table("requestlog", MetaData(),
                   Column("id", Integer, primary_key=True),
                   Column("model_requested", String, nullable=False),
                   Column("status", Integer, nullable=False))
    with engine.begin() as conn:
        conn.execute(CreateTable(legacy))
        conn.execute(legacy.insert().values(id=1, model_requested="old/row", status=200))

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()
        columns = {c["name"]: c for c in inspect(conn).get_columns("requestlog")}
        for name in WARM_WAIT_COLUMNS:
            assert name in columns and columns[name]["nullable"] is True, name
        assert conn.execute(sa.text(
            "SELECT warm_wait_verdict, warm_wait_ms, warm_wait_drain_measured FROM requestlog"
            " WHERE id = 1"
        )).all() == [(None, None, None)], "a row ordered by a router that never asked this reads a verdict"

        conn.execute(sa.text(
            "INSERT INTO requestlog (id, model_requested, status, warm_wait_verdict,"
            " warm_wait_spared_server_id, warm_wait_ms, warm_wait_cost_ms, warm_wait_drain_measured)"
            " VALUES (2, 'new/row', 200, 'start-cheaper', 4, 1000, 0, 0)"
        ))
        conn.commit()
        assert conn.execute(sa.text(
            "SELECT warm_wait_spared_server_id, warm_wait_ms, warm_wait_cost_ms,"
            " warm_wait_drain_measured FROM requestlog WHERE id = 2"
        )).all() == [(4, 1000, 0, False)], \
            "a zero rebuild price is a measurement, not the absence of one"

    with engine.connect() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        conn.commit()
        left = {c["name"] for c in inspect(conn).get_columns("requestlog")}
        assert not (left & set(WARM_WAIT_COLUMNS)), "downgrade left a column the code no longer reads"


# --------------------------------------------------------------------------- the spared-machine filter
def _bare_server(server_id: int, *, slots: int = 1) -> Server:
    """An unpersisted row: the startability read consults `id`, and the registry is keyed by it."""
    return Server(
        id=server_id, owner_id=1, name=f"warm-unit-{server_id}", connect_mode=ConnectMode.direct,
        engine_url="http://127.0.0.1:9", max_concurrent=slots,
    )


def _model_row(server_id: int, model: str, status: ModelStatus = ModelStatus.ready) -> ServerModel:
    return ServerModel(server_id=server_id, model_id=model, status=status)


@contextlib.contextmanager
def _scratch_state(server: Server, *, queued: int = 0, ewma_ms: float | None = None):
    """A scheduler and a metrics entry for a machine that does not exist in the database.

    `queue_full_hint` reads both, and #362's floor-vs-measured answer turns on exactly these two, so a
    rig that could not set them could not prove which figure landed on the row.
    """
    sched = scheduler_registry.get(server)
    sched.queued = queued
    if ewma_ms is not None:
        metrics_registry.get(server.id).update(latency_ms=ewma_ms, ok=True)
    try:
        yield sched
    finally:
        scheduler_registry.drop(server.id)
        metrics_registry.drop(server.id)


def _ctx(chain_chars: int | None) -> _Ctx:
    principal = KeyPrincipal(key_id=1, user_id=1, priority=KeyPriority.medium,
                             privacy_mode=False, is_admin=False)
    ctx = _Ctx(principal=principal, requested="m", request_priority=KeyPriority.medium,
               virtual_profile=None, path=CHAT)
    ctx.conv_chain_chars = chain_chars
    return ctx


def test_the_spared_machine_is_the_warm_one_and_not_the_one_a_load_would_be_needed_for():
    """The filter that keeps this instrument answering the question that was ruled.

    Three candidates in the order #314 left them: one that can start now, one that **has the model** and
    lost only for having two waiters ahead of it, and one that does not have the model and has a shorter
    projected wait. The rule #475 measures is "was it ever cheaper to wait on a machine that already holds
    your conversation", so the machine that would need a load is not a candidate for the answer — it is
    #312's premise, and counting it here would make the ratio say *no* about a trade nobody was offered.

    The un-startable pair is set up so the not-resident machine would win the "soonest to free" choice if
    the residency filter were dropped: its projected drain is 1 s against the warm box's 2 s. That is what
    makes this a proof rather than a photograph.
    """
    choices = [
        Choice(_bare_server(FREE), "m", _model_row(FREE, "m")),
        Choice(_bare_server(WARM_BUSY), "m", _model_row(WARM_BUSY, "m")),
        Choice(_bare_server(LOAD_NEEDED), "m", _model_row(LOAD_NEEDED, "m", ModelStatus.unloaded)),
    ]
    with _scratch_state(_bare_server(FREE)), \
            _scratch_state(_bare_server(WARM_BUSY), queued=2, ewma_ms=800.0), \
            _scratch_state(_bare_server(LOAD_NEEDED), queued=1, ewma_ms=200.0):
        ctx = _ctx(chain_chars=4000)  # 4,000 chars at 250 ms/kchar = 1,000 ms to rebuild
        _shadow_warm_wait(ctx, choices, CHAT)

    assert ctx.warm_wait_spared_server_id == WARM_BUSY, \
        "the machine passed over is the resident one, never one that would have to load the model"
    assert ctx.warm_wait_ms == 2_000, "2 waiters × the box's 800 ms measured mean, in #362's whole seconds"
    assert ctx.warm_wait_drain_measured is True, "depth and a served sample both existed, so this is a projection"
    assert ctx.warm_wait_cost_ms == 1_000, "#165's rate over the chain this request carries"
    assert ctx.warm_wait_verdict == warm_wait.VERDICT_START_CHEAPER, \
        "a 2 s wait against a 1 s rebuild: paying the rebuild was the cheap side"


def test_nothing_is_recorded_when_the_first_candidate_could_not_start_anyway():
    """`_prefer_startable` reorders only when something could start; where it did not, nobody was spared.

    A verdict here would be a claim about a choice the router never made: with nothing startable the walk
    order is #314's untouched ranking and the request queued behind the machine it asked first.
    """
    choices = [
        Choice(_bare_server(WARM_BUSY), "m", _model_row(WARM_BUSY, "m")),
        Choice(_bare_server(WARM_BUSY + 1), "m", _model_row(WARM_BUSY + 1, "m")),
    ]
    with _scratch_state(_bare_server(WARM_BUSY), queued=1, ewma_ms=800.0), \
            _scratch_state(_bare_server(WARM_BUSY + 1), queued=1, ewma_ms=800.0):
        ctx = _ctx(chain_chars=4000)
        _shadow_warm_wait(ctx, choices, CHAT)

    assert (ctx.warm_wait_verdict, ctx.warm_wait_spared_server_id, ctx.warm_wait_ms,
            ctx.warm_wait_cost_ms, ctx.warm_wait_drain_measured) == (None,) * 5


def test_the_switch_off_asks_the_question_nowhere_in_the_unit_rig_too():
    """Off means the columns stay NULL rather than being written with a neutral answer, which is what
    keeps a deployment that never measured this apart from one that measured and agreed (#66)."""
    with patched_settings(warm_wait_shadow_enabled=False):
        choices = [
            Choice(_bare_server(FREE), "m", _model_row(FREE, "m")),
            Choice(_bare_server(WARM_BUSY), "m", _model_row(WARM_BUSY, "m")),
        ]
        with _scratch_state(_bare_server(FREE)), \
                _scratch_state(_bare_server(WARM_BUSY), queued=2, ewma_ms=800.0):
            ctx = _ctx(chain_chars=4000)
            _shadow_warm_wait(ctx, choices, CHAT)
    assert ctx.warm_wait_verdict is None and ctx.warm_wait_spared_server_id is None


# --------------------------------------------------------------------------- the fleet
def _two_boxes() -> dict:
    """Two idle boxes, one model, one slot each: the smallest fleet in which a warm box can be spared.

    `turn_ms` is long enough that the second request definitely arrives while the first still holds its
    box — the trade is a property of a dispatch, and a rig that raced it would be asserting timing.
    """
    return {
        "engines": [EngineSpec(name="a", models=("m1",), turn_ms=1800),
                    EngineSpec(name="b", models=("m1",), turn_ms=1800)],
        "servers": [ServerSpec(name="a", engine="a", max_concurrent=1),
                    ServerSpec(name="b", engine="b", max_concurrent=1)],
        "keys": [KeySpec(label="holder"), KeySpec(label="asker")],
    }


async def _wait_for_one_busy_box(fleet) -> str:
    """Block until exactly one box has been asked since this call began, and name it.

    `asked_on` is stamped when the engine is asked, not when it answers, so this sees the in-flight turn
    rather than waiting for it to finish. The count is taken as a delta because a fleet that has served a
    round already has one ask per box on the record: what matters is the request now holding a slot.
    """
    before = {name: len(fleet.engine(name).asked_on(CHAT)) for name in ("a", "b")}

    def _one() -> bool:
        return sum(1 for n in ("a", "b") if len(fleet.engine(n).asked_on(CHAT)) > before[n]) == 1

    await wait_until(_one, timeout=10.0, message="one of the two boxes to be holding a turn")
    return next(n for n in ("a", "b") if len(fleet.engine(n).asked_on(CHAT)) > before[n])


def _warm(row: RequestLog) -> tuple:
    return (row.warm_wait_verdict, row.warm_wait_spared_server_id, row.warm_wait_ms,
            row.warm_wait_cost_ms, row.warm_wait_drain_measured)


def test_the_row_carries_both_sides_of_the_choice_when_a_warm_box_is_passed_over():
    """The instrument on a real dispatch, and the same dispatch with the switch off asking nothing.

    A key holds one box on a long turn; a second key — with no pin of its own — asks the same model, and
    #314 sends it to the idle box. That is today's behaviour with or without the shadow, so the second
    half of this test is not a claim about the first: it is the same fleet, the same shape, and a row
    that says nothing.

    The spared machine is named by the ledger rather than by the rig: the row the holder wrote is the one
    whose `server_id` the asker's row names as spared, which is the assertion that makes the trade
    observable without the test having to know which box the router picked.
    """
    async def _go() -> None:
        async with sim_fleet(**_two_boxes()) as fleet:
            held = asyncio.create_task(fleet.chat("holder", "m1", chain="hold"))
            await _wait_for_one_busy_box(fleet)
            r = await fleet.chat("asker", "m1", chain="ask")
            assert r.status_code == 200, r.text
            await held

            # The same shape again with the shadow off, in the same fleet.
            with patched_settings(warm_wait_shadow_enabled=False):
                held2 = asyncio.create_task(fleet.chat("holder", "m1", chain="hold2"))
                await _wait_for_one_busy_box(fleet)
                r2 = await fleet.chat("asker", "m1", chain="ask2")
                assert r2.status_code == 200, r2.text
                await held2

            rows = await fleet.wait_rows(4, models=["m1"])
            on_holder, on_asker, off_holder, off_asker = rows

            # Both requests went to the box that was not busy; the shadow changed nothing about that.
            for asker, holder in ((on_asker, on_holder), (off_asker, off_holder)):
                assert asker.server_id is not None and holder.server_id is not None
                assert asker.server_id != holder.server_id, \
                    "#314 sends the request to the box that can start it now, switch or no switch"

            assert _warm(on_holder) == (None,) * 5, \
                "the request that took the box gave nothing up, so it records nothing"

            verdict, spared, wait_ms, cost_ms, measured = _warm(on_asker)
            assert spared == on_holder.server_id, \
                "the starved side is the box still mid-turn — named from the ledger, not the rig"
            assert spared != on_asker.server_id, "the starved side is never the machine that answered"
            rate = get_settings().conv_prefill_ms_per_kchar
            assert cost_ms == int(on_asker.conv_chain_chars / 1000.0 * rate), \
                "the cost column is #165's rate over the chain the instrument measured, nothing else"
            assert cost_ms < wait_ms, "a one-line chain rebuilds for far less than the floor wait"
            assert wait_ms == 1_000, "#362's floor: nobody queued ahead of this caller on that box"
            assert measured is False, "and the row says so, rather than let a floor read as a projection"
            assert verdict == warm_wait.VERDICT_START_CHEAPER

            assert _warm(off_asker) == (None,) * 5, "off asks nothing"
            assert _warm(off_holder) == (None,) * 5

    asyncio.run(_go())


def test_a_chain_priced_above_the_projected_wait_reads_as_the_case_the_ruling_is_looking_for():
    """`wait-cheaper` — an admission that paid a rebuild to avoid a shorter wait — is reachable, and only
    because the chain the conversation instrument measured is long enough to outweigh the floor.

    This is the shape #475's number counts. It is a rare shape by construction here: the wait side is
    #362's one-second floor, so a chain has to carry at least `1000 ms / conv_prefill_ms_per_kchar`
    characters before the comparison can come out the other way. Stating it that way is the point — with
    #165's rate one global figure and the wait optimistic, the population of `wait-cheaper` rows is a
    lower bound on how often waiting was the cheap side, never an estimate of it.
    """
    long_chain = "x" * 5000

    async def _go() -> None:
        async with sim_fleet(**_two_boxes()) as fleet:
            held = asyncio.create_task(fleet.chat("holder", "m1", chain="hold"))
            await _wait_for_one_busy_box(fleet)
            r = await fleet.chat("asker", "m1", chain=long_chain)
            assert r.status_code == 200, r.text
            await held

            rows = await fleet.wait_rows(2, models=["m1"])
            asker = next(row for row in rows if row.warm_wait_verdict is not None)
            assert asker.warm_wait_spared_server_id == next(
                row for row in rows if row.warm_wait_verdict is None).server_id
            assert asker.conv_chain_chars and asker.conv_chain_chars > 4_000
            expected = int(asker.conv_chain_chars / 1000.0 * get_settings().conv_prefill_ms_per_kchar)
            assert asker.warm_wait_cost_ms == expected, \
                "the cost column is #165's rate over the chain the instrument measured, nothing else"
            assert asker.warm_wait_ms == 1_000 < asker.warm_wait_cost_ms
            assert asker.warm_wait_verdict == warm_wait.VERDICT_WAIT_CHEAPER

    asyncio.run(_go())


def test_a_turn_the_conversation_instrument_cannot_price_is_recorded_as_unpriced():
    """The population with no price is kept, and kept apart.

    With the conversation instrument off there is no chain to price, so the verdict cannot say which side
    was cheaper — but the trade happened and the spared machine is still the fact #475 wants counted.
    Folding these rows into either verdict, or dropping them, would make the ratio a number over a
    subset nobody chose (#66).
    """
    async def _go() -> None:
        settings = _two_boxes()
        settings["settings"] = {"conv_telemetry_enabled": False}
        async with sim_fleet(**settings) as fleet:
            held = asyncio.create_task(fleet.chat("holder", "m1", chain="hold"))
            await _wait_for_one_busy_box(fleet)
            r = await fleet.chat("asker", "m1", chain="ask")
            assert r.status_code == 200, r.text
            await held

            rows = await fleet.wait_rows(2, models=["m1"])
            asker = next(row for row in rows if row.warm_wait_verdict is not None)
            assert asker.conv_chain_chars is None, "the instrument is off, so there is nothing to price"
            assert asker.warm_wait_cost_ms is None
            assert asker.warm_wait_ms == 1_000, "the wait side was still read, and is still recorded"
            assert asker.warm_wait_drain_measured is False
            assert asker.warm_wait_verdict == warm_wait.VERDICT_UNPRICED

    asyncio.run(_go())


def test_nothing_is_recorded_when_no_warm_box_was_spared():
    """Both boxes idle, one request: the order had nothing to pass over, and the row says so.

    Without this, a reader cannot tell an instrument that fires on every admission from one that reports
    a trade only where a trade happened — and the count #475 prints is a share of the admissions where a
    warm machine was actually left standing.
    """
    async def _go() -> None:
        async with sim_fleet(**_two_boxes()) as fleet:
            r = await fleet.chat("asker", "m1", chain="solo")
            assert r.status_code == 200, r.text
            rows = await fleet.wait_rows(1, models=["m1"])
            assert len(rows) == 1
            assert _warm(rows[0]) == (None,) * 5

    asyncio.run(_go())
