"""Idle-time pre-warm (#334): loading the fleet's most-used model on a machine doing nothing else.

The rule this file pins is #313's answer, in the shape the maintainer gave it: a load for a model
with waiters happens because a waiter is standing there (#312), and a load for a model with **no**
waiters is allowed only while a machine is otherwise idle, targeting the model the fleet actually
served most. Everything else in the ticket is about what makes that safe to run against someone's
GPUs, so the tests below are mostly about refusals — the pre-warm not happening is the common case
and the one that must not be accidental:

* an empty backlog plus an idle machine does load the counted model, and records it;
* any waiter on that machine, or anywhere for that model, suppresses it;
* a resident model that is pinned or wanted is not evicted, and a swap-shaped pre-warm is declined by
  #333's cooldown;
* a pair with no measured load window is *unpriced* and skipped, and a priced window over the cap is
  skipped — an unknown cost is not a cheap one (#66);
* the switch off asks nothing at all, which is the shipped default;
* the router's own rows are invisible to every aggregate and visible in the listing, which is the
  reason they are written with their own `error_class`.

No engine is booted here: `warmth`'s probe client is replaced by a stub that records what was asked,
because the ticket's claims are about *whether* an engine was asked and what the ledger says
afterwards, not about an engine's timing. The engines stay opaque (`engine_type` unset) so Tier 1's
native read is not what answers — on a native engine the same gate would resolve from its state map.
"""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import uuid
from datetime import timedelta

import pytest
from sqlmodel import select

from buncha_ai import settings_catalog
from buncha_ai.auth.tokens import hash_token
from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.models import (
    PREWARM_LOAD,
    ClientKey,
    ConnectMode,
    ModelStatus,
    RequestLog,
    Server,
    ServerModel,
    ShareScope,
    User,
    utcnow,
)
from buncha_ai.monitor import analytics
from buncha_ai.proxy import upstream_clients
from buncha_ai.routing import prewarm, warmth
from buncha_ai.routing.log_writer import flush_logs, init_log_queue
from buncha_ai.routing.pins import pin_table
from buncha_ai.routing.scheduler import QueueEntry, scheduler_registry
from buncha_ai.settings_runtime import RUNTIME_SETTINGS

_seq = itertools.count(1)
OWNER_ID = 100

# The knobs the ticket proposes, pinned to round numbers so an assertion states the rule rather than
# a default. The price cap is 2 000 ms here: `2080ti`'s measured median gate (5.9 s) is the shipped
# 30 000, and these tests need a cap a fixture can sit either side of.
BASE = {
    "prewarm_enabled": True,
    "warm_guard_enabled": True,
    "prewarm_interval_s": 30.0,
    "prewarm_window_s": 3_600.0,
    "prewarm_max_warm_ms": 2_000,
    "warm_cooldown_s": 30.0,
    "warm_probe_wait_s": 5.0,
    "warm_valid_s": 300.0,
    "model_swap_cooldown_s": 60.0,
    "model_swap_cooldown_window_s": 300.0,
    "model_swap_cooldown_max_swaps": 4,
    # #400's quiet period is off for the same reason the price cap here is a round number rather than
    # the shipped one: these tests are about #334's decision to pre-warm, and a fixture that serves a
    # model and immediately asks for another would otherwise be deferred by a guard that is not under
    # test. The interaction with that guard has its own test below.
    "model_lease_idle_release_s": 0.0,
}


@contextlib.contextmanager
def _settings(**overrides):
    """Override live settings on the cached instance (restored afterwards)."""
    s = get_settings()
    merged = {**BASE, **overrides}
    prev = {k: getattr(s, k) for k in merged}
    for k, v in merged.items():
        setattr(s, k, v)
    try:
        yield
    finally:
        for k, v in prev.items():
            setattr(s, k, v)


class _StubClient:
    """The engine as `warmth` sees it: one post per probe, and an answer the test chooses."""

    def __init__(self, status: int, calls: list[dict]) -> None:
        self.status = status
        self.calls = calls

    async def post(self, path, *, json, **kwargs):
        self.calls.append({"path": path, "model": json["model"], "body": json})
        await asyncio.sleep(0)
        return _StubResponse(self.status)

    # #949: the warm probe reads its answer through the bounded reader, which asks the client for a
    # streamed response. One chunk of the same answer is enough — the probe's verdict is the status code,
    # and the stub still has to speak the surface the real client speaks.
    @contextlib.asynccontextmanager
    async def stream(self, method, path, *, json=None, **kwargs):
        yield await self.post(path, json=json or {}, **kwargs)

    async def aclose(self) -> None:
        pass


class _StubResponse:
    def __init__(self, status: int) -> None:
        self.status_code = status
        # What `read_bounded` (#949) reads before and while taking the body: an honest head for a body of
        # two bytes, so the cap is never what makes a probe here answer or not.
        self._body = b"{}"
        self.headers = {"content-type": "application/json", "content-length": str(len(self._body))}

    async def aiter_bytes(self):
        yield self._body


@contextlib.contextmanager
def _engine(status: int = 200):
    """Replace the client the probe asks the cache for, so "was an engine asked?" is a list to assert on.

    #529 moved the seam: `warmth` no longer builds a client of its own, so this patches the one builder the
    cache calls, and the warm probe is served the stub through the same path a dispatch attempt would use.
    The stub is the client itself — `shared_client` enters and releases the *handle*, never the client.
    """
    calls: list[dict] = []
    real = upstream_clients.build_client

    def build_client(server, protocol=None):
        return _StubClient(status, calls)

    upstream_clients.build_client = build_client
    try:
        yield calls
    finally:
        upstream_clients.build_client = real


async def _owner() -> int:
    factory = get_session_factory()
    async with factory() as session:
        user = await session.get(User, OWNER_ID)
        if user is None:
            session.add(User(id=OWNER_ID, username="prewarm-owner", password_hash="unused",
                             is_active=True))
            await session.commit()
    return OWNER_ID


async def _machine(models: list[str], *, single_model: bool = True,
                   max_concurrent: int = 2) -> int:
    """One live single-model server advertising `models`, every row cold (#227's verdict shape)."""
    owner = await _owner()
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner, name=f"prewarm-{next(_seq)}-{uuid.uuid4().hex[:6]}",
            connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:59999",
            max_concurrent=max_concurrent, single_model_mode=single_model,
            share_scope=ShareScope.all,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
        for model in models:
            session.add(ServerModel(server_id=server_id, model_id=model,
                                    status=ModelStatus.unloaded))
        await session.commit()
    return server_id


async def _served(server_id: int, model: str, *, count: int = 1,
                  warm_gate_ms: int | None = None, user_id: int | None = None) -> None:
    """Served attempts on this pair — the only rows #334 may read as demand or as a price.

    `warm_gate_ms` doubles as the price fixture: a served row whose gate ran is exactly what
    `median_warm_gate_ms` reads, so a test states the pair's history in one call. `user_id`
    attributes the traffic; the few tests that read the listing as an account need rows that
    really belong to somebody.
    """
    factory = get_session_factory()
    async with factory() as session:
        for _ in range(count):
            session.add(RequestLog(
                ts=utcnow(), server_id=server_id, user_id=user_id,
                model_requested=model, model_resolved=model,
                status=200, latency_ms=500, warm_gate_ms=warm_gate_ms, queue_wait_ms=0,
            ))
        await session.commit()


async def _fresh_ledger() -> None:
    """Empty the ledger and the writer's buffer — the whole file counts rows fleet-wide.

    `#354`'s per-module isolation gives this module a fresh schema but not a fresh test
    slate, and the fleet-wide reads here (`most_used_models`, `summary`) are exactly the
    views that a previous test's rows would contaminate. A test states its own traffic in
    one call, so every test starts from zero of them.
    """
    from sqlmodel import delete

    init_log_queue()
    factory = get_session_factory()
    async with factory() as session:
        await session.exec(delete(RequestLog))  # type: ignore[arg-type]
        await session.commit()


async def _rows(server_id: int | None = None) -> list[RequestLog]:
    factory = get_session_factory()
    async with factory() as session:
        conds = [] if server_id is None else [RequestLog.server_id == server_id]
        return list((await session.exec(
            select(RequestLog).where(*conds).order_by(RequestLog.id)  # type: ignore[arg-type]
        )).all())


async def _waiter(server_id: int, model: str) -> QueueEntry:
    """A genuinely queued waiter on that machine — the fact that makes a pre-warm unnecessary.

    A slot is taken by an *occupant* model first: `enqueue` hands out immediately whenever the
    machine could start this waiter, and a single-model server frees slots only to waiters of the
    model in flight (#98). With the occupant there, the waiter parks behind the drain — the shape
    #314's backlog reader exists to report — instead of being granted on arrival.
    """
    server = await _server_of(server_id)
    sched = scheduler_registry.get(server)
    assert sched.try_acquire(f"occupant-of-{model}"), "the machine must be busy before it can queue"
    entry = QueueEntry(
        rank=1, enqueue_time=asyncio.get_running_loop().time(), seq=next(_seq),
        future=asyncio.get_running_loop().create_future(), user_id=OWNER_ID, model=model,
    )
    sched.enqueue(entry)
    assert not entry.future.done(), "the waiter parks behind the model in flight, not granted"
    return entry


async def _server_of(server_id: int) -> Server:
    factory = get_session_factory()
    async with factory() as session:
        server = await session.get(Server, server_id)
        assert server is not None
        return server


async def _key() -> int:
    factory = get_session_factory()
    async with factory() as session:
        key = ClientKey(user_id=OWNER_ID, name=f"pk-{uuid.uuid4().hex[:6]}",
                        key_hash=hash_token("prewarm-token"), key_prefix="pk-")
        session.add(key)
        await session.commit()
        await session.refresh(key)
        return int(key.id)


# --------------------------------------------------------------------------- the knobs themselves
def test_the_four_knobs_are_runtime_editable_and_split_by_tier():
    """#334 scope 5: the switch is a first-week knob, its three tuning values are not.

    The switch belongs on the warm card, visible without expanding anything: a pre-warm that is
    already running is something an operator has to be able to stop. Its cadence, window and price
    cap are tuning, so they sit behind #251's Advanced tier, and all four need a meaning line because
    every settings field is documented somewhere (#106).
    """
    for key in ("prewarm_enabled", "prewarm_interval_s", "prewarm_window_s", "prewarm_max_warm_ms"):
        assert key in RUNTIME_SETTINGS, key
        assert key in settings_catalog.SETTING_LABELS, key
        assert key in settings_catalog.SETTING_MEANINGS, key
        assert key not in settings_catalog.TUNING_DEFAULTS, key
    warm = next(g for g in settings_catalog.ROUTING_GROUPS if g[0] == "warm")
    for key in ("prewarm_enabled", "prewarm_interval_s", "prewarm_window_s", "prewarm_max_warm_ms"):
        assert key in warm[3], key
    assert "prewarm_enabled" not in settings_catalog.ADVANCED_KEYS, (
        "the switch that stops engine work for nobody must not hide behind a collapsed card"
    )
    for key in ("prewarm_interval_s", "prewarm_window_s", "prewarm_max_warm_ms"):
        assert key in settings_catalog.ADVANCED_KEYS, key
    assert "the queue is empty" in settings_catalog.SETTING_MEANINGS["prewarm_enabled"] or \
        "no waiters" in settings_catalog.SETTING_MEANINGS["prewarm_enabled"], (
        "the switch's copy has to say plainly that it spends engine time for a request nobody made"
    )


def test_the_switch_is_off_in_the_shipped_default():
    """Turning this on is an operator's choice per deployment (#334 scope 5)."""
    fields = _settings_fields()
    assert fields["prewarm_enabled"].default is False
    assert fields["prewarm_window_s"].default == 3_600.0
    assert fields["prewarm_interval_s"].default == 30.0
    assert fields["prewarm_max_warm_ms"].default == 30_000


def _settings_fields():
    from buncha_ai.config import Settings

    return Settings.model_fields


# --------------------------------------------------------------------------- off asks nothing
@pytest.mark.asyncio
async def test_switch_off_asks_nothing_and_records_nothing():
    """Off reproduces today exactly: no demand query, no engine round trip, no ledger row."""
    await _fresh_ledger()
    sid = await _machine(["popular"])
    await _served(sid, "popular", count=3, warm_gate_ms=500)
    with _settings(prewarm_enabled=False), _engine() as calls:
        assert await prewarm.prewarm_once() == 0
    assert calls == []
    assert await _rows(sid) == [row for row in await _rows(sid) if row.error_class != PREWARM_LOAD]
    assert prewarm.declined_pairs() == []


@pytest.mark.asyncio
async def test_the_loop_asks_nothing_while_the_switch_is_off():
    """The cadence reads the switch on every wake, so turning it off needs no restart."""
    with _settings(prewarm_enabled=False, prewarm_interval_s=1.0), _engine() as calls:
        task = asyncio.create_task(prewarm.prewarm_loop())
        try:
            await asyncio.sleep(1.2)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    assert calls == []


@pytest.mark.asyncio
async def test_the_guard_being_off_stops_the_pass():
    """`ensure_warm` answers `guard_off` when #103's guard is off, so no load can happen at all."""
    await _fresh_ledger()
    sid = await _machine(["popular"])
    await _served(sid, "popular", count=3, warm_gate_ms=500)
    with _settings(warm_guard_enabled=False), _engine() as calls:
        assert await prewarm.prewarm_once() == 0
    assert calls == []


# --------------------------------------------------------------------------- the act itself
@pytest.mark.asyncio
async def test_an_idle_machine_with_an_empty_backlog_loads_the_counted_model():
    """Scope 1 + 2 + 6: emptiness read from #314's reader, target counted from the ledger, row written."""
    await _fresh_ledger()
    sid = await _machine(["popular", "rare"])
    await _served(sid, "popular", count=4, warm_gate_ms=600)
    await _served(sid, "rare", count=1, warm_gate_ms=600)
    with _settings(), _engine() as calls:
        assert await prewarm.prewarm_once() == 1
    assert [c["model"] for c in calls] == ["popular"], "the most-used model, not an advertised one"
    assert calls[0]["path"] == "/v1/chat/completions"
    assert calls[0]["body"]["max_tokens"] == 1, "the load is carried by #103's 1-token probe"
    await flush_logs()
    rows = await _rows(sid)
    mine = [r for r in rows if r.error_class == PREWARM_LOAD]
    assert len(mine) == 1
    row = mine[0]
    assert (row.status, row.model_status) == (200, ModelStatus.ready.value)
    assert (row.key_id, row.user_id, row.auth_source, row.client_ip) == (None, None, None, None)
    assert row.queue_wait_ms == 0, "a pre-warm never queued: 0 is a measurement, not a gap (#211)"
    assert row.warm_gate_ms == row.latency_ms, "the probe is the attempt, so one window covers both"
    assert row.model_resolved == "popular"


@pytest.mark.asyncio
async def test_a_multi_model_engine_is_left_alone():
    """The gate #103 builds is a one-resident-model mechanism, so a host that fits several is not asked.

    `warmth`'s probe demotes the machine's other models on success; on a host that genuinely holds
    several that would be a wrong verdict, and there is no eviction to protect against in the first
    place — which is the same scope #333 gives its own guards (#333 scope 4).
    """
    await _fresh_ledger()
    sid = await _machine(["popular"], single_model=False)
    await _served(sid, "popular", count=4, warm_gate_ms=600)
    with _settings(), _engine() as calls:
        assert await prewarm.prewarm_once() == 0
    assert calls == []


@pytest.mark.asyncio
async def test_a_machine_with_a_request_in_flight_is_not_idle():
    """Scope 1: "idle" is the scheduler's own counters, read at the moment of the decision."""
    await _fresh_ledger()
    sid = await _machine(["popular"])
    await _served(sid, "popular", count=4, warm_gate_ms=600)
    server = await _server_of(sid)
    sched = scheduler_registry.get(server)
    assert sched.try_acquire("popular")
    with _settings(), _engine() as calls:
        assert await prewarm.prewarm_once() == 0
    assert calls == []
    sched.release("popular")


@pytest.mark.asyncio
async def test_any_waiter_on_the_machine_suppresses_the_pre_warm():
    """Scope 8: a waiter for *any* model on that machine means that queue is not empty."""
    await _fresh_ledger()
    sid = await _machine(["popular", "other"])
    await _served(sid, "popular", count=4, warm_gate_ms=600)
    entry = await _waiter(sid, "other")
    with _settings(), _engine() as calls:
        assert await prewarm.prewarm_once() == 0
    assert calls == []
    entry.future.cancel()


@pytest.mark.asyncio
async def test_a_waiter_anywhere_for_the_target_suppresses_it():
    """Scope 1: the trigger is the model's backlog fleet-wide (#314), not the machine's queue alone."""
    await _fresh_ledger()
    idle_sid = await _machine(["popular"])
    busy_sid = await _machine(["popular"])
    await _served(idle_sid, "popular", count=4, warm_gate_ms=600)
    entry = await _waiter(busy_sid, "popular")
    with _settings(), _engine() as calls:
        assert await prewarm.prewarm_once() == 0
    assert calls == [], "a waiter is standing there, so this is #312's path, not a pre-warm"
    entry.future.cancel()


@pytest.mark.asyncio
async def test_a_refusal_or_gap_row_never_ranks_a_model():
    """Scope 2: demand is what clients actually ran. Five refused attempts rank below one served."""
    await _fresh_ledger()
    sid = await _machine(["chatty", "steady"])
    factory = get_session_factory()
    async with factory() as session:
        for _ in range(5):
            session.add(RequestLog(ts=utcnow(), server_id=sid, model_requested="chatty",
                                   model_resolved="chatty", status=503,
                                   error_class="model_warming", latency_ms=10))
        await session.commit()
    await _served(sid, "steady", count=1, warm_gate_ms=600)
    with _settings(), _engine() as calls:
        assert await prewarm.prewarm_once() == 1
    assert [c["model"] for c in calls] == ["steady"]


@pytest.mark.asyncio
async def test_no_served_traffic_in_the_window_means_no_pre_warm():
    """Nothing measured, nothing guessed (#64): an advertised model is not a demand signal."""
    await _fresh_ledger()
    await _machine(["popular"])
    with _settings(), _engine() as calls:
        assert await prewarm.prewarm_once() == 0
    assert calls == []


@pytest.mark.asyncio
async def test_traffic_outside_the_window_does_not_rank_a_model():
    """The window is the ticket's second knob: an old burst is not a current popular model."""
    await _fresh_ledger()
    sid = await _machine(["popular"])
    factory = get_session_factory()
    async with factory() as session:
        session.add(RequestLog(ts=utcnow() - timedelta(hours=3), server_id=sid,
                               model_requested="popular", model_resolved="popular", status=200,
                               warm_gate_ms=600, latency_ms=400))
        await session.commit()
    with _settings(prewarm_window_s=60), _engine() as calls:
        assert await prewarm.prewarm_once() == 0
    assert calls == []


# --------------------------------------------------------------------------- the price
@pytest.mark.asyncio
async def test_a_pair_with_no_load_history_is_skipped_as_unpriced():
    """Scope 3: no measured window means unknown cost, and an unknown cost is not a cheap one."""
    await _fresh_ledger()
    sid = await _machine(["popular"])
    await _served(sid, "popular", count=4)  # served, but never through the gate: no price
    with _settings(), _engine() as calls:
        assert await prewarm.prewarm_once() == 0
    assert calls == []


@pytest.mark.asyncio
async def test_a_priced_gate_over_the_cap_is_skipped():
    """Scope 3: `prewarm_max_warm_ms` is what keeps a 26 B model off a card that took minutes."""
    await _fresh_ledger()
    sid = await _machine(["popular"])
    await _served(sid, "popular", count=4, warm_gate_ms=5_000)
    with _settings(prewarm_max_warm_ms=2_000), _engine() as calls:
        assert await prewarm.prewarm_once() == 0
    assert calls == []


@pytest.mark.asyncio
async def test_the_price_is_read_from_the_measured_median_of_that_pair_only():
    """The price is the exact (server, model) pair's median, so another pair cannot vouch for it."""
    await _fresh_ledger()
    sid_a = await _machine(["popular"])
    sid_b = await _machine(["popular"])
    # A cheap median on A, an expensive one on B: B is skipped, A is loaded.
    await _served(sid_a, "popular", count=3, warm_gate_ms=400)
    await _served(sid_b, "popular", count=3, warm_gate_ms=9_000)
    with _settings(), _engine() as calls:
        acted = await prewarm.prewarm_once()
    assert acted == 1
    assert len(calls) == 1, "one ask, and it is the priced pair's machine"
    # A zero-window row says "already resident", not "a load costs this much": the median is over
    # non-zero windows only, which is why a pair whose every gate was 0 is still unpriced.
    sid_c = await _machine(["cold"])
    await _served(sid_c, "cold", count=3, warm_gate_ms=0)
    with _settings(), _engine() as calls2:
        assert await prewarm.prewarm_once() == 0
    assert calls2 == []


@pytest.mark.asyncio
async def test_the_pre_warm_row_cannot_price_or_rank_itself():
    """No feedback loop: the router's own attempt is neither demand nor load history (#66)."""
    await _fresh_ledger()
    sid = await _machine(["popular"])
    await _served(sid, "popular", count=2, warm_gate_ms=600)
    with _settings(), _engine() as calls:
        assert await prewarm.prewarm_once() == 1
    await flush_logs()
    assert len(calls) == 1
    factory = get_session_factory()
    async with factory() as db:
        since = utcnow() - timedelta(hours=1)
        assert await analytics.most_used_models(db, since=since, limit=5) == [("popular", 2)], (
            "the pre-warm row is not a served attempt, so it does not earn the next pre-warm"
        )
        assert await analytics.median_warm_gate_ms(db, server_id=sid, model="popular",
                                                   since=since) == 600


# --------------------------------------------------------------------------- never disturbs anything
@pytest.mark.asyncio
async def test_a_pinned_resident_model_is_not_evicted():
    """Scope 4: a resident a live pin holds is not "unused" — its client's next turn expects this cache."""
    await _fresh_ledger()
    sid = await _machine(["popular", "other"])
    await _served(sid, "popular", count=4, warm_gate_ms=600)
    # #868 keys the pin on the conversation, so the pin this test needs is a conversation id and no
    # credential at all — `connection_pin` holds no key any more, which is why no `_key()` row is here.
    pin_table.set("conv-resident", "other", sid, 600)
    warmth.confirm(sid, "other", True)  # the machine now holds `other`
    assert warmth.resident(sid, "other") and warmth.resident_rivals(sid, "popular") == ["other"]
    with _settings(), _engine() as calls:
        assert await prewarm.prewarm_once() == 0
    assert calls == []


@pytest.mark.asyncio
async def test_a_wanted_resident_model_is_not_evicted():
    """Scope 4: a resident some waiter somewhere wants is being served by that waiter's own load."""
    await _fresh_ledger()
    sid = await _machine(["popular", "other"])
    peer = await _machine(["other"])
    await _served(sid, "popular", count=4, warm_gate_ms=600)
    warmth.confirm(sid, "other", True)
    entry = await _waiter(peer, "other")
    with _settings(), _engine() as calls:
        assert await prewarm.prewarm_once() == 0
    assert calls == []
    entry.future.cancel()


@pytest.mark.asyncio
async def test_the_swap_cooldown_declines_a_swap_shaped_pre_warm():
    """Scope 8: #333 is the prerequisite — a pre-warm that would swap obeys the ping-pong hold."""
    await _fresh_ledger()
    sid = await _machine(["popular", "other"])
    await _served(sid, "popular", count=4, warm_gate_ms=600)
    # Make the router *cause* a swap away from `popular`, so #333 arms the hold on it: loading
    # `other` pushes `popular` out, which is exactly the shape the cooldown exists to bound.
    warmth.confirm(sid, "popular", True)
    warmth.confirm(sid, "other", True)
    assert not warmth.resident(sid, "popular")
    assert warmth.resident_rivals(sid, "popular") == ["other"]
    assert warmth.swap_guard_holds(await _server_of(sid), "popular") != ("", 0)
    with _settings(), _engine() as calls:
        assert await prewarm.prewarm_once() == 0
    assert calls == []


@pytest.mark.asyncio
async def test_the_swap_rate_cap_declines_a_pre_warm_too_not_only_the_ping_pong_hold():
    """#367: the maintainer's answer to "may a pre-warm exceed the cap" — "the budget is per engine".

    `swap_guard_holds` is called on the pre-warm path with nothing caller-specific in it, so one
    budget per engine was already the code's shape; what was missing was the assertion. The
    measurement that opened the question booked a **5th swap inside a window capped at 4**, and it
    got there because residency said the machine held nothing: no rival, so #333 scope 4 concluded
    there was no swap to bound and both arms of the guard stood aside. #366 fixed that blindness;
    this pins the half that follows it, which is the answer this ticket asked for.

    The ping-pong hold is deliberately disarmed (`model_swap_cooldown_s=0.0`) so the count is the
    only thing that can refuse: if a refactor ever exempts the router's own work from the rate axis,
    this fails rather than quietly letting a pre-warm spend a swap a caller would have been refused.
    """
    await _fresh_ledger()
    sid = await _machine(["popular", "other"])
    await _served(sid, "popular", count=4, warm_gate_ms=600)
    with _settings(model_swap_cooldown_s=0.0, model_swap_cooldown_max_swaps=1):
        # One router-caused swap, booked against the window: loading `other` pushed `popular` out.
        warmth.confirm(sid, "popular", True)
        warmth.confirm(sid, "other", True)
        assert warmth.resident_rivals(sid, "popular") == ["other"]
        reason, retry_after = warmth.swap_guard_holds(await _server_of(sid), "popular")
        assert reason == "rate", "the rate axis is what's under test, not the ping-pong hold"
        assert retry_after >= 1, "a refusal with no honest wait is the #362 mistake"
        with _engine() as calls:
            assert await prewarm.prewarm_once() == 0
        assert calls == [], "the declined swap is not offered to the engine either"


@pytest.mark.asyncio
async def test_a_resident_that_is_genuinely_unused_may_be_replaced():
    """The other half of scope 4: with nothing pinned, wanted or in flight, #333 alone decides."""
    await _fresh_ledger()
    sid = await _machine(["popular", "other"])
    await _served(sid, "popular", count=4, warm_gate_ms=600)
    warmth.confirm(sid, "other", True)
    with _settings(), _engine() as calls:
        assert await prewarm.prewarm_once() == 1
    assert [c["model"] for c in calls] == ["popular"]


@pytest.mark.asyncio
async def test_a_resident_this_machine_just_served_is_not_pre_warmed_over():
    """#400: a pre-warm is a load, and on a single-model engine a load is an eviction — so the quiet
    period defers it exactly as it defers a client's swap, whatever the ledger says about who is popular.

    Same fixture as the test above, where the pre-warm goes ahead: the only difference is that the quiet
    clock is switched on, which is the whole of #400's claim that recency of service outranks a price.
    The pass defers rather than loading, and the next pass on `prewarm_interval_s` gets its turn.
    """
    await _fresh_ledger()
    sid = await _machine(["popular", "other"])
    await _served(sid, "popular", count=4, warm_gate_ms=600)
    warmth.confirm(sid, "other", True)          # `other` served *now*, inside the period
    with _settings(model_lease_idle_release_s=10.0), _engine() as calls:
        assert await prewarm.prewarm_once() == 0
    assert calls == [], "the resident model keeps its machine until it has been quiet"


@pytest.mark.asyncio
async def test_a_model_already_resident_is_not_asked_again():
    """Nothing to load: the machine already holds the target, so the pass spends no round trip."""
    await _fresh_ledger()
    sid = await _machine(["popular"])
    await _served(sid, "popular", count=4, warm_gate_ms=600)
    warmth.confirm(sid, "popular", True)
    with _settings(), _engine() as calls:
        assert await prewarm.prewarm_once() == 0
    assert calls == []


@pytest.mark.asyncio
async def test_a_pair_remembered_as_a_failed_load_is_not_asked_again():
    """#312's memory outranks the cadence: a doomed load is not paid for twice for nobody."""
    await _fresh_ledger()
    sid = await _machine(["popular"])
    await _served(sid, "popular", count=4, warm_gate_ms=600)
    warmth.record_load_failure(sid, "popular", cause="probe_failed", latency_ms=4_000, probe=500)
    with _settings(), _engine() as calls:
        assert await prewarm.prewarm_once() == 0
    assert calls == []


@pytest.mark.asyncio
async def test_a_load_that_fails_is_recorded_as_a_failure_and_not_retried_next_pass():
    """A 5xx from the engine leaves a 502 row beside `prewarm_load`, and #312 remembers it."""
    await _fresh_ledger()
    sid = await _machine(["popular"])
    await _served(sid, "popular", count=4, warm_gate_ms=600)
    with _settings(), _engine(status=500) as calls:
        assert await prewarm.prewarm_once() == 1
        await flush_logs()
        rows = [r for r in await _rows(sid) if r.error_class == PREWARM_LOAD]
        assert len(rows) == 1
        assert (rows[0].status, rows[0].model_status) == (502, ModelStatus.unloaded.value)
        assert await prewarm.prewarm_once() == 0
    assert len(calls) == 1, "the load-failure window is what stops the next pass asking again"


@pytest.mark.asyncio
async def test_a_probe_the_engine_refuses_is_memoized_rather_than_re_asked():
    """A fast 4xx leaves no cooldown in `warmth`, so this module holds the pair itself (#334)."""
    await _fresh_ledger()
    sid = await _machine(["popular"])
    await _served(sid, "popular", count=4, warm_gate_ms=600)
    with _settings(), _engine(status=400) as calls:
        # The first pass does ask — the engine answered, just not with a load — so it is an act
        # and a row. The memo is what makes the *next* pass ask nothing.
        assert await prewarm.prewarm_once() == 1
        assert await prewarm.prewarm_once() == 0, "the decline memo is what stops the re-ask"
    assert len(calls) == 1
    assert prewarm.declined_pairs() == [(sid, "popular")]
    await flush_logs()
    rows = [r for r in await _rows(sid) if r.error_class == PREWARM_LOAD]
    assert len(rows) == 1
    assert rows[0].model_status is None, "the engine answered HTTP, not a warmth verdict (#227)"


@pytest.mark.asyncio
async def test_a_pass_warms_at_most_three_machines():
    """Every idle engine warming at once is the shape that answers nothing when traffic arrives.

    Four machines, one distinct ranked model each: one model yields only one act per pass by
    design (`_warm_one_for` stops at the first engine ask), so the cap needs four candidates
    and four models before it can bite.
    """
    await _fresh_ledger()
    # Equal counts, so `most_used_models` breaks ties on the model id: naming them in ascending
    # id order makes the first three of this list the three a pass is allowed to act on.
    models = ["m-aaa", "m-bbb", "m-ccc", "m-ddd"]
    for model in models:
        sid = await _machine([model])
        await _served(sid, model, count=2, warm_gate_ms=400)
    with _settings(), _engine() as calls:
        assert await prewarm.prewarm_once() == 3
    assert len(calls) == 3, "the fourth machine waits for the next cadence"
    assert {c["model"] for c in calls} == set(models[:3]), "the ranking decides who goes first"


@pytest.mark.asyncio
async def test_the_slot_is_returned_when_the_load_is_abandoned():
    """Scope 7: a cancelled pre-warm gives capacity back first and records its own cause."""
    await _fresh_ledger()
    sid = await _machine(["popular"])
    await _served(sid, "popular", count=4, warm_gate_ms=600)

    class _HangClient(_StubClient):
        async def post(self, path, *, json, **kwargs):
            self.calls.append({"path": path, "model": json["model"], "body": json})
            await asyncio.sleep(30)
            return _StubResponse(200)

    calls: list[dict] = []
    real = upstream_clients.build_client
    # `close_all()` first: the probe asks the cache, and an entry this machine left behind from an
    # earlier test would be handed over instead of the hanging stub, so the cancellation would have
    # nothing in flight to abandon.
    await upstream_clients.close_all()
    upstream_clients.build_client = lambda server, protocol=None: _HangClient(200, calls)  # type: ignore[assignment]
    try:
        with _settings():
            task = asyncio.create_task(prewarm.prewarm_once())
            # Cancel only once the engine ask is actually in flight: cancelling during the demand
            # query would test the DB read instead of the load, and no slot would exist to give back.
            for _ in range(100):
                await asyncio.sleep(0.01)
                if calls:
                    break
            assert calls, "the load must be in flight before the router abandons it"
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    finally:
        upstream_clients.build_client = real
    sched = scheduler_registry.peek(sid)
    assert sched is not None and sched.active == 0, "the slot must not outlive the abandoned load"
    await flush_logs()
    rows = [r for r in await _rows(sid) if r.error_class == PREWARM_LOAD]
    assert len(rows) == 1
    assert rows[0].status == 0, "the engine never answered — and no caller ever hung up (#322)"


# --------------------------------------------------------------------------- the ledger's vocabulary
@pytest.mark.asyncio
async def test_router_work_is_invisible_to_every_aggregate_and_visible_in_the_listing():
    """Scope 6: a pre-warm must not read as traffic no client made, and must not be masked as a stranger."""
    await _fresh_ledger()
    sid = await _machine(["popular"])
    await _served(sid, "popular", count=2, warm_gate_ms=600)
    with _settings(), _engine():
        assert await prewarm.prewarm_once() == 1
    await flush_logs()
    since = utcnow() - timedelta(hours=1)
    factory = get_session_factory()
    async with factory() as db:
        total = (await db.exec(select(RequestLog))).all()
        assert len(total) == 3, "two served rows plus the router's own row"
        summary = await analytics.summary(db, since=since, user_id=None)
        assert summary["total"] == 2, "the router's housekeeping is not traffic"
        assert summary["errors"] == 0
        models = await analytics.usage_by_model(db, since=since, user_id=None)
        assert sum(int(m["count"]) for m in models) == 2
        classes = await analytics.errors_by_class(db, since=since, user_id=None)
        assert all(c["error_class"] != PREWARM_LOAD for c in classes)
        listed = await analytics.recent_requests(db, since=since, user_id=None, limit=20)
        mine = [r for r in listed if r["router_work"]]
        assert len(mine) == 1
        assert mine[0]["masked"] is False, "there is no account to withhold, so nobody is named"
        assert mine[0]["username"] is None and mine[0]["key_name"] is None
        assert mine[0]["error_class"] == PREWARM_LOAD


@pytest.mark.asyncio
async def test_a_failed_pre_warm_is_visible_in_the_errors_listing_but_not_in_the_counts():
    """The listing keeps a 502 the router caused; the fleet's failure rate does not."""
    await _fresh_ledger()
    sid = await _machine(["popular"])
    await _served(sid, "popular", count=2, warm_gate_ms=600)
    with _settings(), _engine(status=500):
        assert await prewarm.prewarm_once() == 1
    await flush_logs()
    since = utcnow() - timedelta(hours=1)
    factory = get_session_factory()
    async with factory() as db:
        summary = await analytics.summary(db, since=since, user_id=None)
        assert (summary["total"], summary["errors"]) == (2, 0)
        listed = await analytics.recent_requests(db, since=since, user_id=None, limit=20,
                                                 errors_only=True)
        assert [r["error_class"] for r in listed] == [PREWARM_LOAD]


@pytest.mark.asyncio
async def test_a_server_owner_sees_the_router_work_row_without_a_stranger_being_named():
    """#206's masking must not invent a stranger on a row the router wrote about itself."""
    await _fresh_ledger()
    sid = await _machine(["popular"])
    await _served(sid, "popular", count=2, warm_gate_ms=600, user_id=OWNER_ID)
    factory = get_session_factory()
    async with factory() as session:
        other = User(id=400, username="viewer-400", password_hash="unused", is_active=True)
        session.add(other)
        await session.commit()
    # A stranger's request on the same machine, so the same listing holds both kinds of
    # identity-less decision and only one of them may be masked.
    async with factory() as session:
        session.add(RequestLog(ts=utcnow(), server_id=sid, user_id=400, model_requested="popular",
                               model_resolved="popular", status=200, latency_ms=500))
        await session.commit()
    with _settings(), _engine():
        assert await prewarm.prewarm_once() == 1
    await flush_logs()
    since = utcnow() - timedelta(hours=1)
    # The viewer is the machine's owner (#206): they see load that ran on their engine, and the
    # router's own row is not somebody else's request.
    async with factory() as db:
        rows = await analytics.recent_requests(db, since=since, user_id=OWNER_ID, limit=20)
        mine = [r for r in rows if r["router_work"]]
        assert len(mine) == 1
        assert mine[0]["masked"] is False
        assert mine[0]["username"] != analytics.OTHER_USER, (
            "a pre-warm ran on this viewer's server, and it was not another user's request"
        )
        stranger = [r for r in rows if r.get("username") == analytics.OTHER_USER]
        assert len(stranger) == 1, "an account that really is somebody else stays masked"
