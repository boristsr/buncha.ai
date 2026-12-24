"""#413: measuring what one model costs on one machine, on demand.

The whole point of the feature is that it asks rather than observes, so the tests below are arranged
around the two things that make an asked-for number trustworthy:

* **the protocol produces the differential.** Three identical round trips of one fixed prompt, and the
  figures are their differences — first − second is the load plus the prefix cache a hand-over throws
  away, third − second over the reported tokens is a decode rate. Nothing here reads a first token, so
  the test replaces the clock as well as the client and asserts exact figures: `prefill_ms_per_kchar`
  is `225.0`, not "greater than zero".
* **the guards hold, and every non-answer stays a non-answer.** Refused before the engine was asked —
  422 for a model this server does not advertise, 409 while it has anything in flight or queued, 429
  past the daily bound — stores **nothing**, because a refused press costs no engine time and a
  recording loop could otherwise exhaust the budget that bounds engine minutes. A run that reached the
  engine and was answered 5xx *is* stored, with `ok` false: "500 in 20 ms" is a fact about this pair.
  Anything a run did not measure is NULL, never 0 (#66), and a run real traffic interrupted is kept
  with its partial durations and `ok` false rather than passed off as a smaller benchmark.

Then the two properties the storage decision turns on: a benchmark writes **no ledger row** (it never
enters the proxy, so traffic aggregates are not the place its cost belongs — see the ticket comment),
and a figure is history, so `latest_benchmarks` answers per pair without pretending a week-old run is
current.

Last, the card: the *Measured* column is rendered through the real route with a stored row beside an
unfinished one. Every other test here stops at the runner or at the API response, so a column that
never printed a figure, or printed a completed press as `run incomplete`, would pass this file and
fail only the operator who pressed the button.

No engine is booted. `upstream_clients.build_client` is replaced by a stub that records the three asks and
advances a fake clock by a modelled latency, so durations are exact and "what was asked, in what order"
is a list to assert on.
"""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlmodel import delete, select

from buncha_ai.admin import servers as servers_api
from buncha_ai.admin.digest import digest_text, human_ms
from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ConnectMode,
    ModelBenchmark,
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
from buncha_ai.routing import benchmark
from buncha_ai.routing.scheduler import scheduler_registry
from buncha_ai.routing.startability import START_LOADABLE, START_RESIDENT
from buncha_ai.schemas.admin import BenchmarkRequest

_seq = itertools.count(1)
OWNER_ID = 700
OTHER_ID = 701

# The job, pinned to round numbers so an assertion states the rule rather than a shipped default, and
# put on the live settings by the autouse fixture below for every test here. Pinned for a specific
# reason: `benchmark_output_tokens` is what the third ask's `max_tokens` is built from, so a shipped
# default moving would silently change what the protocol test asserts *and* every derived figure beside
# it. Pinning the job makes each assertion state the rule.
PROMPT_CHARS = 4000
OUT_TOKENS = 64
BASE = {
    "benchmark_prompt_chars": PROMPT_CHARS,
    "benchmark_output_tokens": OUT_TOKENS,
    "benchmark_max_runs_per_day": 4,
    "warm_probe_timeout_s": 180.0,
    "upstream_connect_timeout": 5.0,
    "upstream_read_timeout": 300.0,
}

# The modelled engine: a cold first answer, a warm second, and a generation window. Every figure below is
# derived from these three numbers, which is what makes the assertions state a rule rather than a range.
#
# **All three are multiples of 125 ms, and that is not a coincidence.** `_ask` turns elapsed time into
# milliseconds with `int((perf_counter() - start) * 1000)`, and a fake clock that accumulates `0.9` and
# `0.3` gives back 299 for a 300 ms ask — the binary fraction drift that `int()` truncates downward. A
# multiple of 125 ms is an exact multiple of a power of two in seconds (⅛ s, ¼ s, ⅝ s), so every sum,
# every difference and every multiplication by 1000 below is exact, and a duration of 299 would be a bug
# arithmetic. The unit costs nothing: 125 is a perfectly ordinary time for an engine to take.
COLD_MS = 1000
WARM_MS = 250
GEN_MS = 750                       # the third ask: 500 ms of generation over the fixed output size
DECODE_MS = GEN_MS - WARM_MS
DECODE_TPS = round(OUT_TOKENS / (DECODE_MS / 1000.0), 1)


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


class _Clock:
    """A clock the engine drives, so a duration is a number a test chose.

    `_ask` brackets one round trip with `perf_counter`, and the only thing between the two reads is the
    request itself — so advancing this clock inside `post()` *is* the latency, to the millisecond. A
    suite that slept real time instead would be asserting on a range, and #413's figures are differences
    of two numbers that have to be exact for #381 to spend a lease ceiling on them. Exactness is why the
    latencies above are multiples of 125 ms: see the note there.
    """

    def __init__(self) -> None:
        self.t = 0.0

    def perf_counter(self) -> float:
        return self.t

    def advance_ms(self, ms: float) -> None:
        self.t += ms / 1000.0


class _Response:
    def __init__(self, status: int, *, prompt_tokens: int | None, completion_tokens: int | None) -> None:
        self.status_code = status
        self._payload = {
            "id": "chatcmpl-bench",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
        }
        # #949: the press now reads an engine's answer through `read_bounded`, which consults the declared
        # size and then the chunks. Stubbing both keeps the double honest about the surface it replaces;
        # the bytes are exactly the payload `json()` returns.
        self._body = json.dumps(self._payload).encode()
        self.headers = {"content-type": "application/json", "content-length": str(len(self._body))}

    def json(self) -> dict:
        return self._payload

    async def aiter_bytes(self):
        yield self._body


class _Engine:
    """The engine as #413 sees it: the asks it received, and a clock that says how long each took.

    `latencies` is consumed one ask at a time, which is what lets a test make the second ask *slower*
    than the first (an engine still settling after a load) and watch the derived figure go negative
    instead of being clamped to a clean zero. An entry is either a duration in ms, or a `(ms, status)`
    pair when that one ask should answer an error — the protocol's asymmetry is the point of the
    feature (ask 2 is what ask 1 is compared against), so being able to fail ask 2 alone is what lets
    the "what survives a partial run" tests be written at all.

    `sched` / `arrives_after` model the other half of the contract: real traffic landing on a machine
    that was supposed to be idle. `arrives_after=1` makes a caller appear the moment the first ask
    completes, `arrives_after=2` the moment the second does — the two interruption points #413 has an
    explicit rule for, and the only way to reach them is from inside a round trip.
    """

    def __init__(self, clock: _Clock, calls: list[dict], *, latencies: list,
                 status: int = 200, fail: bool = False, sched: Any = None,
                 arrives_after: int | None = None) -> None:
        self.clock = clock
        self.calls = calls
        self.latencies = latencies
        self.status = status
        self.fail = fail
        self.sched = sched
        self.arrives_after = arrives_after
        # What the warm gate's probe lock looked like during each ask, so "same-model arrivals wait
        # behind a benchmark" is an observation from inside the measurement rather than an assertion
        # about a lock nobody held.
        self.probe_held: list[bool] = []

    # The `timeout` kwarg is here because the real client has it and the runner passes it: the point of
    # the stub is that `upstream_clients.build_client` cannot tell the two apart.
    async def post(self, path, *, json, timeout=None, **kwargs):  # noqa: ASYNC109
        if self.sched is not None:
            self.probe_held.append(json["model"] in self.sched.probing)
        if self.latencies:
            entry = self.latencies.pop(0)
            ms, status = (entry, self.status) if isinstance(entry, (int, float)) else (entry[0], entry[1])
        else:  # an unexpected fourth ask: answer instantly, so the count assertion is the one that fires
            ms, status = 0.0, self.status
        self.calls.append({
            "path": path,
            "model": json["model"],
            "max_tokens": json["max_tokens"],
            "stream": json.get("stream"),
            "prompt_chars": len(json["messages"][0]["content"]),
        })
        self.clock.advance_ms(ms)
        if self.fail:
            raise httpx.ConnectError("connection refused")
        resp = (_Response(status, prompt_tokens=None, completion_tokens=None) if status >= 400
                else _Response(status, prompt_tokens=1000, completion_tokens=json["max_tokens"]))
        if self.sched is not None and self.arrives_after == len(self.calls):
            self.sched.active = 1
        return resp

    # #949: the press reads its answer through the bounded reader, which asks the client for a *streamed*
    # response rather than a buffered one. The stub offers the same shape — one chunk of the answer `post`
    # would have returned — because the seam under test is "the engine cannot tell the two apart", and
    # since #949 that includes how the body arrives.
    @contextlib.asynccontextmanager
    async def stream(self, method, path, *, json=None, timeout=None, **kwargs):  # noqa: ASYNC109
        yield await self.post(path, json=json or {}, timeout=timeout)

    async def aclose(self) -> None:
        pass


class _EngineFactory:
    """`upstream_clients.build_client` replaced with an engine.

    #529 moved the seam. `run_benchmark` used to hold its own client through `async with build_client(...)`,
    so the stub had to be a context manager; now the run asks the per-server cache, and the seam is the one
    builder the cache calls. It hands back the engine, because the engine *is* the client — and entering or
    releasing anything is the cache's business, not the stub's.
    """

    def __init__(self, engine: _Engine) -> None:
        self.engine = engine

    def __call__(self, server, protocol=None):  # the seam's signature; neither is read
        return self.engine


@contextlib.asynccontextmanager
async def _engine(*, latencies: list | None = None, status: int = 200, fail: bool = False,
                  sched: Any = None, arrives_after: int | None = None):
    """Run a block against a stub engine, and yield it: `engine.calls` is what it was asked, in order.

    The engine owns the fake clock as well, so `engine.clock` is there for the rare test that needs it.
    Replacing `upstream_clients.build_client` *and* `benchmark.time` is what makes "was an engine asked, and
    how long did it take" a list and a number rather than a sleep and a hope.

    Since #529 this has to be an async fixture, and it has to drop the cached client at both ends. The stub
    is installed for one block and the cache is keyed by server row, so a block that ran after another block
    on the same machine would otherwise be served the *previous* block's engine — an exhausted latency list,
    which measures a clean zero and quietly passes. `close_all()` is the module's own door: the block that
    stops being able to answer for the client gives it back rather than reaching into the cache.
    """
    latencies = [COLD_MS, WARM_MS, GEN_MS] if latencies is None else latencies
    clock = _Clock()
    calls: list[dict] = []
    engine = _Engine(clock, calls, latencies=latencies, status=status, fail=fail,
                     sched=sched, arrives_after=arrives_after)
    real_build = upstream_clients.build_client
    real_clock = benchmark.time
    await upstream_clients.close_all()
    upstream_clients.build_client = _EngineFactory(engine)  # type: ignore[assignment]
    benchmark.time = clock  # `time.perf_counter` only; the module reads nothing else from it
    try:
        yield engine
    finally:
        upstream_clients.build_client = real_build
        benchmark.time = real_clock
        await upstream_clients.close_all()


# --------------------------------------------------------------------------- fixtures
async def _user(user_id: int, username: str, *, is_admin: bool = False) -> int:
    factory = get_session_factory()
    async with factory() as session:
        if await session.get(User, user_id) is None:
            session.add(User(id=user_id, username=username, password_hash="unused",
                             is_active=True, is_admin=is_admin))
            await session.commit()
    return user_id


async def _machine(models: list[str], *, owner_id: int | None = None) -> int:
    """One live server advertising `models`, every row cold."""
    owner_id = OWNER_ID if owner_id is None else await _user(owner_id, f"bench-owner-{owner_id}")
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=f"bench-{next(_seq)}-{uuid.uuid4().hex[:6]}",
            connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:59999",
            max_concurrent=2, single_model_mode=True, share_scope=ShareScope.all,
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


async def _clear() -> None:
    """This file counts benchmark rows and ledger rows fleet-wide, so every test starts from zero.

    It also puts the two fixed user ids back to rights. One test deactivates an owner to get #292's 403,
    and because the ids here are fixed rather than random, leaving that row deactivated would make every
    later test's benchmark refuse — a failure that would read as a broken guard rather than as this
    file leaking state between its own tests.
    """
    factory = get_session_factory()
    async with factory() as session:
        await session.exec(delete(ModelBenchmark))
        await session.exec(delete(RequestLog))
        for uid in (OWNER_ID, OTHER_ID):
            user = await session.get(User, uid)
            if user is not None:
                user.is_active = True
                session.add(user)
        await session.commit()
    scheduler_registry.load_states.reset()


def _resident(server_id: int, model: str) -> None:
    """Say out loud what the press started with, the way warmth says it on a live fleet (#417).

    `start_state` is read from the load-state mirror, which nothing here feeds unless a test asks, so a
    run started without this call started with the router not knowing — which is itself a case with its
    own tests below.
    """
    scheduler_registry.load_states.note(server_id, model, START_RESIDENT)


async def _run(server_id: int, model: str, *, user_id: int | None = None) -> ModelBenchmark:
    factory = get_session_factory()
    async with factory() as session:
        server = await session.get(Server, server_id)
        return await benchmark.run_benchmark(
            session, server, model, user_id=OWNER_ID if user_id is None else user_id)


async def _rows(server_id: int | None = None) -> list[ModelBenchmark]:
    factory = get_session_factory()
    async with factory() as session:
        conds = [] if server_id is None else [ModelBenchmark.server_id == server_id]
        return list((await session.exec(select(ModelBenchmark).where(*conds))).all())


@pytest.fixture(autouse=True)
async def _clean():
    await _clear()
    yield
    await _clear()


@pytest.fixture(autouse=True)
def _job():
    """Every test here runs the pinned benchmark job, whatever the shipped defaults are.

    A test that read the shipped `benchmark_output_tokens` would be asserting on a number that
    `docs/routing.md` states rather than on a rule, and would go red for the wrong reason the day an
    operator retunes it. `_settings()` above still overrides individual keys per test.
    """
    with _settings():
        yield


# --------------------------------------------------------------------------- the protocol
async def test_three_identical_asks_of_one_fixed_prompt_in_one_order() -> None:
    """The protocol's shape is what makes the differences mean anything, so its shape is pinned.

    Three asks, one prompt size, two `max_tokens: 1` then one at the configured output size, all
    non-streaming. `max_tokens` order is the whole protocol: asking them in another order would make
    first − second measure something that is not the discarded prefix, and a streaming ask would make
    the figure depend on a second first-token parser this router deliberately did not write.
    """
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    async with _engine() as engine:
        row = await _run(server_id, "bench-model")
    calls = engine.calls

    assert len(calls) == 3, f"a run is three asks, not {len(calls)}"
    assert [c["max_tokens"] for c in calls] == [1, 1, OUT_TOKENS]
    assert {c["stream"] for c in calls} == {False}
    assert {c["path"] for c in calls} == {benchmark.CHAT_PATH}
    assert {c["model"] for c in calls} == {"bench-model"}
    # Same prompt every time, and its length is the configured size, not a caller's text.
    assert {c["prompt_chars"] for c in calls} == {PROMPT_CHARS}
    assert row.ok is True
    assert row.prompt_chars == PROMPT_CHARS
    assert row.output_tokens == OUT_TOKENS


async def test_figures_are_the_differences_of_the_three_answers() -> None:
    """Exact arithmetic on the modelled engine: prefill per kchar, the discarded prefix, decode tps.

    The press is planted on a pair the router believes is resident, because that is the condition under
    which a prefill rate exists at all (#417): on a cold pair the first answer is a load as much as a
    prefill, and the figure below would be withheld rather than this number.
    """
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    _resident(server_id, "bench-model")
    async with _engine():
        row = await _run(server_id, "bench-model")

    assert (row.first_answer_ms, row.resident_answer_ms, row.generate_ms) == (
        COLD_MS, WARM_MS, GEN_MS)

    facts = benchmark.derived(row)
    assert row.start_state == START_RESIDENT, "the claim planted above is what the rate below is read from"
    # first - second: what getting into the state the second ask found itself in cost - the cold prefix
    # here, load included on a press that started cold. #381's term either way.
    assert facts["discarded_prefill_ms"] == COLD_MS - WARM_MS
    # first over the prompt's size, in the unit #381 and #411 both price a lost prefix in: a prefill rate
    # because this pair started resident, which is the only condition that makes it one (#417).
    assert facts["prefill_ms_per_kchar"] == round(COLD_MS / (PROMPT_CHARS / 1000.0), 1)
    # third - second is the generation window; over the tokens the engine reports, its rate.
    assert facts["decode_ms"] == DECODE_MS
    assert facts["decode_tps"] == DECODE_TPS
    assert (row.prompt_tokens, row.completion_tokens) == (1000, OUT_TOKENS)


async def test_a_settling_engine_is_reported_as_negative_not_as_zero() -> None:
    """#66 applied to a difference: a second ask that was *slower* prints as slower.

    An engine still settling after a load answers the identical prompt more slowly the second time.
    Clamping the difference to 0 would report "nothing was discarded", which is a clean bill of health
    the measurement did not give.
    """
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    async with _engine(latencies=[WARM_MS, COLD_MS, COLD_MS]):
        row = await _run(server_id, "bench-model")
    assert row.ok is True
    assert benchmark.derived(row)["discarded_prefill_ms"] == WARM_MS - COLD_MS


async def test_an_unreachable_engine_stores_a_sentence_not_a_duration() -> None:
    """Transport failure: the run reached nothing, so no column is filled and the note says which."""
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    async with _engine(fail=True):
        row = await _run(server_id, "bench-model")
    assert row.ok is False
    assert (row.first_answer_ms, row.resident_answer_ms, row.generate_ms) == (None, None, None)
    assert row.status is None, "a tunnel that never opened is not the same sentence as a 500 (#66)"
    assert "never answered" in row.note
    assert len(await _rows(server_id)) == 1


async def test_an_engine_answered_5xx_is_stored_as_an_incomplete_measurement() -> None:
    """"The engine answered 500 in 125 ms" is a fact about this pair, so it comes back as a row.

    The run stopped at the first ask, and the two figures that depend on the second ask stay NULL.
    """
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    async with _engine(latencies=[125.0], status=500):
        row = await _run(server_id, "bench-model")
    assert row.ok is False
    assert row.status == 500
    assert row.first_answer_ms is None, "a 500 is not a measured answer, however fast it was"
    assert "500" in row.note


async def test_everything_a_run_did_not_measure_stays_null() -> None:
    """The second ask answered 500: the first figure survives, the two that need the second do not.

    This is the case the fixed protocol's ordering makes visible — the one ask that carries the answer
    to "what did the prefix cost" failing does not erase the ask that measured the cold round trip.
    """
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    _resident(server_id, "bench-model")
    async with _engine(latencies=[COLD_MS, (125, 500)]):
        row = await _run(server_id, "bench-model")
    assert row.ok is False
    assert row.status == 500
    assert row.first_answer_ms == COLD_MS, "a figure this run really paid for is not thrown away"
    assert row.resident_answer_ms is None
    assert row.generate_ms is None
    facts = benchmark.derived(row)
    assert facts["discarded_prefill_ms"] is None and facts["decode_ms"] is None
    # prefill per kchar is the one figure the first answer alone can give — on a pair the router knows
    # started resident, which is why the claim above is part of this test rather than decoration (#417).
    assert facts["prefill_ms_per_kchar"] == round(COLD_MS / (PROMPT_CHARS / 1000.0), 1)


# --------------------------------------------------------------------------- what a press may claim (#417)
async def test_a_press_that_cannot_show_it_started_resident_reports_no_prefill_rate() -> None:
    """#417: `first` is a prefill only when nothing else was paid for inside it.

    The 226× pair this ticket found was two presses on one machine, and the one fact that separated them
    — a 16.9 s model load — was nowhere in the row: 4,241 ms/kchar on a pair that had to load, 18.8 on a
    resident one, both printed under the same label, both fit to price #381's lease ceiling with. The row
    does carry the fact (`start_state`), so the rate is read from it: reported when the router believed
    the model was resident, absent when it believed anything else, and absent when it believed nothing at
    all. The hand-over cost stays measured on a cold press: "what this press cost to get here" is a real
    number there too, and it is the term #381 spends a ceiling on.
    """
    await _user(OWNER_ID, "bench-owner")

    unknown = await _machine(["bench-unknown"])
    async with _engine():
        row_unknown = await _run(unknown, "bench-unknown")  # a fresh container: the mirror says nothing

    loadable = await _machine(["bench-loadable"])
    scheduler_registry.load_states.note(loadable, "bench-loadable", START_LOADABLE)
    async with _engine():
        row_loadable = await _run(loadable, "bench-loadable")  # the engine said: not in memory

    assert row_unknown.start_state is None
    assert row_loadable.start_state == START_LOADABLE
    for row in (row_unknown, row_loadable):
        facts = benchmark.derived(row)
        assert facts["prefill_ms_per_kchar"] is None, (
            "a load-dominated first answer printed in a prefill unit is the mistake this ticket is")
        assert facts["discarded_prefill_ms"] == COLD_MS - WARM_MS, "the hand-over cost is still measured"
        assert facts["decode_ms"] == DECODE_MS and facts["decode_tps"] == DECODE_TPS


async def test_the_digest_names_the_start_a_withheld_prefill_rate_came_from() -> None:
    """The dash is not the whole answer: a pasted block has to say why a rate is missing (#417).

    `prefill -` beside `discarded prefill 16.9s` reads as a measurement that produced nothing, when what
    happened is that the press could not show what it started with. The line names the start instead.
    """
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-cold"])
    async with _engine():
        await _run(server_id, "bench-cold")

    since = utcnow() - timedelta(hours=1)
    async with get_session_factory()() as session:
        digest = await analytics.routing_digest(session, since=since, until=None, user_id=None)
        measured = await benchmark.measured_facts(session, since=since)
    text = digest_text(digest, period="in the last hour", measured=measured)

    assert "before: unknown" in text
    assert "prefill not measured (unknown start)" in text
    assert "ms/kchar" not in text, "no prefill rate may reach the block for this press"
    assert f"discarded prefill {human_ms(COLD_MS - WARM_MS)}" in text


# --------------------------------------------------------------------------- the guards
async def test_a_model_this_server_does_not_advertise_is_refused_and_stores_nothing() -> None:
    """422, and checked *before* the busy check, so a typo'd name hears about the name."""
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    with pytest.raises(benchmark.BenchmarkRefused) as exc:
        await _run(server_id, "no-such-model")
    assert exc.value.status_code == 422
    assert "does not advertise" in str(exc.value)
    assert await _rows(server_id) == []


async def _scheduler_of(server_id: int):
    """This machine's live `ServerScheduler`, creating it if nothing has routed to it yet.

    `run_benchmark` reads both the busy check and the probe lock off `scheduler_registry.peek()`, so a
    test that wants either has to make the scheduler exist first — which is what a real machine gets
    from its first admission.
    """
    factory = get_session_factory()
    async with factory() as session:
        return scheduler_registry.get(await session.get(Server, server_id))


def _probe_lock_released(server_id: int, model: str) -> bool:
    """The warm gate's probe lock this run borrowed is not left held."""
    sched = scheduler_registry.peek(server_id)
    return sched is None or model not in sched.probing


async def test_a_busy_machine_is_refused_and_stores_nothing() -> None:
    """409 while anything is in flight or queued — read from the scheduler, which is the live truth.

    `ServerMetrics` is a snapshot the metrics loop writes on a cadence and would be up to a minute
    stale, which is exactly the margin that would have a benchmark displace a caller's warm answer.
    """
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    sched = await _scheduler_of(server_id)
    try:
        sched.active = 1
        with pytest.raises(benchmark.BenchmarkRefused) as exc:
            await _run(server_id, "bench-model")
        assert exc.value.status_code == 409
        assert "in flight" in str(exc.value)

        # A queued waiter counts as busy on its own: it is about to occupy the slot.
        sched.active = 0
        sched.queued = 2
        with pytest.raises(benchmark.BenchmarkRefused) as exc:
            await _run(server_id, "bench-model")
        assert exc.value.status_code == 409
        assert "queued" in str(exc.value)
    finally:
        scheduler_registry.drop(server_id)
    assert await _rows(server_id) == [], "a refused press costs no engine time and records nothing"


async def test_the_daily_bound_counts_a_rolling_window_and_0_turns_it_off() -> None:
    """429 past the bound, and the bound is a rolling 24 h rather than a calendar day (#338's lesson)."""
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    with _settings(benchmark_max_runs_per_day=2):
        async with _engine():
            await _run(server_id, "bench-model")
        async with _engine():
            await _run(server_id, "bench-model")
        async with _engine():
            with pytest.raises(benchmark.BenchmarkRefused) as exc:
                await _run(server_id, "bench-model")
        assert exc.value.status_code == 429
        assert "last 24 hours" in str(exc.value)

        # A press from outside the window does not count against it — the reason the bound is rolling
        # rather than "4 per day": three presses at 23:00 must not buy four more at 01:00.
        factory = get_session_factory()
        async with factory() as session:
            oldest = (await session.exec(
                select(ModelBenchmark).order_by(ModelBenchmark.id))).first()
            oldest.at = utcnow() - timedelta(hours=25)
            session.add(oldest)
            await session.commit()
        async with _engine():
            await _run(server_id, "bench-model")
        assert len(await _rows(server_id)) == 3

        # 0 is the off value, in the direction #407 says every cap must have.
        with _settings(benchmark_max_runs_per_day=0):
            async with _engine():
                await _run(server_id, "bench-model")
            assert len(await _rows(server_id)) == 4


async def test_traffic_arriving_after_the_first_ask_stops_the_run_but_keeps_what_it_paid_for() -> None:
    """An interrupted run is not a smaller benchmark; it is a machine that stopped being idle.

    The attempt already paid for is kept as a duration and `ok` stays false, so the row explains why
    there is no decode figure instead of leaving it silently blank. The run stops rather than continuing
    to measure a machine that is no longer idle — three more asks would be a measurement of contention.
    """
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    sched = await _scheduler_of(server_id)
    try:
        async with _engine(latencies=[COLD_MS], sched=sched, arrives_after=1) as engine:
            row = await _run(server_id, "bench-model")
        assert row.ok is False
        assert row.first_answer_ms == COLD_MS
        assert row.resident_answer_ms is None and row.generate_ms is None
        assert "Interrupted by real traffic after the first ask" in row.note
        assert "1 in flight" in row.note
        assert len(engine.calls) == 1, "the run stopped rather than measuring a loaded machine"
    finally:
        scheduler_registry.drop(server_id)
    assert _probe_lock_released(server_id, "bench-model")


async def test_traffic_arriving_after_the_second_ask_keeps_both_prefill_figures_but_no_decode() -> None:
    """The second interruption point, and the one figure a reader still gets from a partial run.

    Both prefill asks answered, so `discarded_prefill_ms` — the term #381 wants — *is* computable, and
    it is reported on a row that says out loud that the run did not finish. That is the distinction the
    row exists to carry: the measurement is incomplete, not worthless.
    """
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    sched = await _scheduler_of(server_id)
    try:
        async with _engine(latencies=[COLD_MS, WARM_MS], sched=sched, arrives_after=2) as engine:
            row = await _run(server_id, "bench-model")
        assert row.ok is False
        assert (row.first_answer_ms, row.resident_answer_ms, row.generate_ms) == (
            COLD_MS, WARM_MS, None)
        facts = benchmark.derived(row)
        assert facts["discarded_prefill_ms"] == COLD_MS - WARM_MS
        assert facts["decode_ms"] is None and facts["decode_tps"] is None
        assert "before the generation ask" in row.note
        assert len(engine.calls) == 2, "the generation ask was never sent"
    finally:
        scheduler_registry.drop(server_id)
    assert _probe_lock_released(server_id, "bench-model")


async def test_the_run_holds_the_pair_on_the_warm_gate_lock_while_it_measures() -> None:
    """Same-model arrivals wait behind a benchmark rather than being refused by a full-looking box.

    #180's single-flight probe gate is the right lock to reuse: a second notion of "this machine is
    busy with the router's own work" is how #397's boundary got drawn in the first place. The engine's
    own view is what proves it — the stub looks at `sched.probing` from inside each round trip, so the
    assertion is about the lock being held *during the measurement*, not about a call having been made.
    """
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    sched = await _scheduler_of(server_id)
    try:
        async with _engine(sched=sched) as engine:
            await _run(server_id, "bench-model")
        assert engine.probe_held, "the engine saw every ask"
        assert all(engine.probe_held), "every ask ran with the pair held"
    finally:
        scheduler_registry.drop(server_id)
    assert _probe_lock_released(server_id, "bench-model")


# --------------------------------------------------------------------------- what it writes
async def test_a_benchmark_writes_no_ledger_row() -> None:
    """The storage decision, pinned: measured costs live in `modelbenchmark`, not in the traffic ledger.

    A benchmark probe uses `build_client` directly and never enters the proxy, so a ledger row would
    have needed a router-owned `error_class` and a filter in every aggregate to keep it out of the
    traffic numbers — and the headline figure is a *derived pair* of durations, which has no home in one
    ledger row at all. This test is the deviation from the ticket's drafted shape made executable.
    """
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    async with _engine():
        row = await _run(server_id, "bench-model")
    factory = get_session_factory()
    async with factory() as session:
        logs = len((await session.exec(select(RequestLog))).all())
    assert logs == 0
    assert row.id is not None


async def test_who_asked_and_what_the_router_believed_are_recorded_on_the_row() -> None:
    """A benchmark is not anonymous work like a pre-warm, and its figures need the state they ran in.

    `start_state` is what decides whether the first answer contains a model load at all, so storing the
    belief alongside the measurement is the only way the figure can be read later (#397's vocabulary).
    """
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    scheduler_registry.load_states.note(server_id, "bench-model", START_RESIDENT)
    scheduler_registry.load_states.note_load_ms(server_id, "bench-model", 4100)
    async with _engine():
        row = await _run(server_id, "bench-model")
    assert row.requested_by == OWNER_ID
    assert row.start_state == START_RESIDENT
    # Traffic's own median for this pair, read now and stored now: the comparison is between what
    # traffic said *then* and what this press said, not between two figures computed at different times.
    assert row.observed_load_ms == 4100


async def test_latest_benchmarks_answers_newest_per_pair() -> None:
    """History, not state: the card reads the last press per (server, model), and a newer one wins."""
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["first-model", "second-model"])
    async with _engine():
        await _run(server_id, "first-model")
    async with _engine():
        await _run(server_id, "second-model")
    factory = get_session_factory()
    async with factory() as session:
        older = (await session.exec(
            select(ModelBenchmark).where(ModelBenchmark.model_id == "first-model"))).first()
        older.at = utcnow() - timedelta(days=3)
        session.add(older)
        await session.commit()
    async with _engine():
        await _run(server_id, "first-model")

    async with factory() as session:
        latest = await benchmark.latest_benchmarks(session, [server_id])
    assert set(latest) == {(server_id, "first-model"), (server_id, "second-model")}
    newest = latest[(server_id, "first-model")]
    assert (newest.first_answer_ms, newest.resident_answer_ms) == (COLD_MS, WARM_MS)
    assert newest.at > utcnow() - timedelta(minutes=1)

    # No machines asked about, no rows invented — the card calls this for an empty fleet.
    async with factory() as session:
        assert await benchmark.latest_benchmarks(session, []) == {}


async def test_the_card_reads_the_newest_row_by_at_not_by_insertion_order() -> None:
    """`latest` per pair follows `at`, which is the only freshness signal a history table has.

    The one row for this pair was inserted first and then backdated nine days, so an implementation
    that kept the last row it read, or the highest id, would hand the card a nine-day-old figure with no
    way for a reader to tell.
    """
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    async with _engine():
        await _run(server_id, "bench-model")
    factory = get_session_factory()
    async with factory() as session:
        row = (await session.exec(select(ModelBenchmark))).first()
        row.at = utcnow() - timedelta(days=9)
        row.first_answer_ms = 9_999
        session.add(row)
        await session.commit()
    async with factory() as session:
        latest = await benchmark.latest_benchmarks(session, [server_id])
    assert latest[(server_id, "bench-model")].first_answer_ms == 9_999


# --------------------------------------------------------------------------- the read surfaces
async def test_measured_facts_names_the_server_and_derives_the_figures() -> None:
    """The digest's block has to be readable as pasted text, which means no bare ids and no joins."""
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    _resident(server_id, "bench-model")
    async with _engine():
        await _run(server_id, "bench-model")
    factory = get_session_factory()
    async with factory() as session:
        facts = await benchmark.measured_facts(session, since=utcnow() - timedelta(hours=1))
        name = (await session.get(Server, server_id)).name
    assert len(facts) == 1
    fact = facts[0]
    assert fact["server"] == name
    assert fact["ok"] is True
    assert fact["discarded_prefill_ms"] == COLD_MS - WARM_MS
    assert fact["prefill_ms_per_kchar"] == round(COLD_MS / (PROMPT_CHARS / 1000.0), 1)


async def test_the_digest_prints_measured_and_observed_as_two_blocks() -> None:
    """The one property the whole feature turns on, in the surface a maintainer pastes into a chat."""
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    scheduler_registry.load_states.note_load_ms(server_id, "bench-model", 4100)
    _resident(server_id, "bench-model")
    async with _engine():
        await _run(server_id, "bench-model")

    since = utcnow() - timedelta(hours=1)
    async with get_session_factory()() as session:
        digest = await analytics.routing_digest(session, since=since, until=None, user_id=None)
        measured = await benchmark.measured_facts(session, since=since)
    text = digest_text(digest, period="in the last hour", measured=measured)

    assert "MEASURED - on-demand benchmarks (#413)" in text
    assert "never averaged" in text, "the block must state its own interpretation rule (#66's sibling)"
    assert f"first answer {human_ms(COLD_MS)}" in text
    assert f"{COLD_MS / (PROMPT_CHARS / 1000.0):,.1f} ms/kchar" in text
    assert f"{DECODE_TPS:,.1f} tok/s" in text
    # Traffic's own figure, printed on the same block rather than merged into it: the whole reason the
    # block exists is for a reader to see how far apart the two answers are.
    assert "observed load from traffic 4.1s" in text

    # And the absence is stated, not silently missing: "nobody asked" is not "the fleet is cheap".
    empty = digest_text(digest, period="in the last hour", measured=[])
    assert "no benchmark has been asked for" in empty


# --------------------------------------------------------------------------- the REST surface
async def test_the_rest_route_refuses_a_foreign_server_and_an_unadvertised_model() -> None:
    """Ownership first (404, not 403 — the same shape as every other server route), then the guards."""
    await _user(OWNER_ID, "bench-owner")
    await _user(OTHER_ID, "bench-stranger")
    server_id = await _machine(["bench-model"])
    factory = get_session_factory()
    async with factory() as session:
        owner = await session.get(User, OWNER_ID)
        stranger = await session.get(User, OTHER_ID)

        # Not yours: `_get_owned`'s 404, so a foreign server id and a nonexistent one agree (#206).
        with pytest.raises(HTTPException) as exc:
            await servers_api.benchmark_server_model(
                server_id, BenchmarkRequest(model="bench-model"), user=stranger, db=session)
        assert exc.value.status_code == 404

        # Yours, but a model the engine does not have: the refusal's own 422, not a 500.
        with pytest.raises(HTTPException) as exc:
            await servers_api.benchmark_server_model(
                server_id, BenchmarkRequest(model="no-such-model"), user=owner, db=session)
        assert exc.value.status_code == 422
        assert "does not advertise" in exc.value.detail


async def test_a_busy_machine_answers_the_route_with_its_own_refusal_status() -> None:
    """409 through the route, not 500: the three refusals mean different things to a caller.

    `BenchmarkRefused` carries its status code precisely so an automation that scripted a sweep can tell
    "ask again later" (409) from "raise the bound" (429) from "stop asking about that model" (422). A
    single 500 here would turn a busy fleet into a bug report.
    """
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    sched = await _scheduler_of(server_id)
    factory = get_session_factory()
    try:
        sched.active = 1
        async with factory() as session:
            owner = await session.get(User, OWNER_ID)
            with pytest.raises(HTTPException) as exc:
                await servers_api.benchmark_server_model(
                    server_id, BenchmarkRequest(model="bench-model"), user=owner, db=session)
        assert exc.value.status_code == 409
    finally:
        scheduler_registry.drop(server_id)
    assert await _rows(server_id) == []


async def test_a_deactivated_owner_gets_no_measurement_at_all() -> None:
    """403 before the guards (#292): the router does not dial a suspended account's engine.

    Without this, every figure below would describe a call nobody made — and the run would spend
    benchmark budget on a machine whose owner cannot act on the answer.
    """
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    factory = get_session_factory()
    async with factory() as session:
        owner = await session.get(User, OWNER_ID)
        owner.is_active = False
        session.add(owner)
        await session.commit()
    async with factory() as session:
        owner = await session.get(User, OWNER_ID)
        with pytest.raises(HTTPException) as exc:
            await servers_api.benchmark_server_model(
                server_id, BenchmarkRequest(model="bench-model"), user=owner, db=session)
    assert exc.value.status_code == 403
    assert await _rows(server_id) == []


async def test_the_rest_route_returns_the_row_and_its_derived_figures() -> None:
    """The response carries the derived four beside the raw durations, and never a 0 for a gap."""
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    _resident(server_id, "bench-model")
    factory = get_session_factory()
    async with factory() as session:
        owner = await session.get(User, OWNER_ID)
        async with _engine():
            out = await servers_api.benchmark_server_model(
                server_id, BenchmarkRequest(model="bench-model"), user=owner, db=session)
    assert out.ok is True
    assert out.start_state == START_RESIDENT
    assert out.first_answer_ms == COLD_MS and out.resident_answer_ms == WARM_MS
    assert out.discarded_prefill_ms == COLD_MS - WARM_MS
    assert out.prefill_ms_per_kchar == round(COLD_MS / (PROMPT_CHARS / 1000.0), 1)
    assert out.decode_tps == DECODE_TPS
    assert out.decode_ms == DECODE_MS
    # The row's own identity and the account that asked ride along, not just the figures: the caller who
    # spent a machine's slot has a handle to re-read it by, and a measurement of someone's GPU time that
    # cannot say who asked is the anonymous work this feature is not.
    assert out.id is not None and out.id > 0
    assert out.requested_by == OWNER_ID
    # A figure this run did not produce would be `None` here too — the schema allows it and `derived`
    # returns None rather than 0, which is the #66 rule surviving the serialization boundary.
    assert out.note == ""


# --------------------------------------------------------------------------- the card
def test_the_measured_column_renders_figures_an_incomplete_run_and_the_press() -> None:
    """One press, stored, has to reach the operator as a figure rather than as a database row.

    Every other test here asserts on the runner or on the API response, so until this one the *Measured*
    column had never rendered a row it owned: the page-payload fixture fleet has no benchmarks, which
    means the figure branch, the `run incomplete` badge and the per-model *Benchmark* press had only ever
    been exercised as absent. A template mistake there — a typo'd filter, a key the cell does not
    receive, a tooltip that raises on a NULL — is invisible to the rest of this file and visible only to
    the operator who pressed the button, so it is asserted here instead.

    Rendered through the real route as the bootstrap admin, because the column is an owner/admin column
    and the cell is built by `_benchmark_cells`, not by the test: asserting a hand-built dict against a
    hand-written template would prove the template matches the test rather than the code.
    """
    async def _seed() -> tuple[int, str, str]:
        await _user(OWNER_ID, "bench-owner")
        server_id = await _machine(["bench-measured", "bench-unfinished", "bench-never"])
        _resident(server_id, "bench-measured")
        async with _engine():
            await _run(server_id, "bench-measured")
        async with _engine(latencies=[125.0], status=500):
            await _run(server_id, "bench-unfinished")
        async with get_session_factory()() as session:
            note = (await session.exec(
                select(ModelBenchmark).where(ModelBenchmark.model_id == "bench-unfinished")
            )).first().note
            name = (await session.get(Server, server_id)).name
        return server_id, name, note

    server_id, server_name, unfinished_note = asyncio.run(_seed())

    with TestClient(app) as client:
        client.get("/login")
        csrf = client.cookies.get("lr_csrf")
        assert client.post(
            "/login",
            data={"username": os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"],
                  "password": os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"],
                  "csrf_token": csrf},
            follow_redirects=False).status_code == 303
        html = client.get("/servers").text

    # The column exists, and the press that fills it exists on every model row of this card.
    assert ">Measured<" in html, "the Measured column header did not render"
    start = html.find(f"<strong>{server_name}</strong>")
    assert start != -1, f"{server_name} card missing from /servers"
    card = html[start:]
    for model in ("bench-measured", "bench-unfinished", "bench-never"):
        assert f'<input type="hidden" name="model" value="{model}">' in card, (
            f"no Benchmark press for {model}")
    assert f'action="/servers/{server_id}/benchmark"' in card, "the press must post to this machine"

    # The complete run: the same three figures, in the same units, the REST response gave.
    expected = f"{human_ms(COLD_MS)} · {round(COLD_MS / (PROMPT_CHARS / 1000.0), 1):g} · {DECODE_TPS:g}"
    assert expected in card, (
        f"measured cell did not print {expected!r} — the card and the API disagree about one press")

    # The incomplete run prints its own words rather than the two figures it happened to get, and the
    # stored sentence is what the reader hovers for the reason. Exactly one of them on the page: this
    # pair was the only unfinished press, and a second badge would mean a completed run rendered as one.
    assert "run incomplete" in card, "an unfinished press must not render as a number or as an em dash"
    assert unfinished_note in card, "the badge has to carry the reason it is not a figure"
    assert html.count(">run incomplete<") == 1, (
        "bench-never has no badge: nobody asked about it, which is a different sentence from asking "
        "and being answered 500")


# --------------------------------------------------------------------------- #1038: foreign admin press
async def test_a_foreign_benchmark_records_every_press_and_announces_once_per_day(monkeypatch):
    """#1038: an admin may benchmark a foreign server, with #243's durable row and batched notice."""
    from buncha_ai.admin import server_authority
    from buncha_ai.models import ServerEdit

    await _user(OWNER_ID, "bench-owner")
    await _user(702, "bench-admin", is_admin=True)
    server_id = await _machine(["bench-model"])
    _resident(server_id, "bench-model")
    emitted: list[object] = []
    monkeypatch.setattr(server_authority, "emit", lambda event: emitted.append(event))
    factory = get_session_factory()
    async with _engine():
        async with factory() as session:
            admin = await session.get(User, 702)
            await servers_api.benchmark_server_model(
                server_id, BenchmarkRequest(model="bench-model"), user=admin, db=session)
            await servers_api.benchmark_server_model(
                server_id, BenchmarkRequest(model="bench-model"), user=admin, db=session)
    assert len(emitted) == 1, "two presses in one day produce one notification, not two"
    async with factory() as session:
        edits = list((await session.exec(
            select(ServerEdit).where(ServerEdit.server_id == server_id).order_by(ServerEdit.id)
        )).all())
        assert len(edits) == 2, "every accepted foreign press has its own durable actor row"
        assert all(e.actor_name == "bench-admin" and "bench-model" in e.changes_json for e in edits)
        # Age the earlier row beyond the 24 h batch window; a later press announces again.
        for e in edits:
            e.at = utcnow() - timedelta(hours=25)
            session.add(e)
        await session.commit()
    async with _engine():
        async with factory() as session:
            admin = await session.get(User, 702)
            await servers_api.benchmark_server_model(
                server_id, BenchmarkRequest(model="bench-model"), user=admin, db=session)
    assert len(emitted) == 2, "after a day the owner hears about the foreign press again"

    # An owner's own press writes no actor row and announces nothing.
    async with factory() as session:
        owner = await session.get(User, OWNER_ID)
        async with _engine():
            await servers_api.benchmark_server_model(
                server_id, BenchmarkRequest(model="bench-model"), user=owner, db=session)
        count = len((await session.exec(
            select(ServerEdit).where(ServerEdit.server_id == server_id)
        )).all())
    assert count == 3 and len(emitted) == 2


async def test_the_server_card_shows_who_asked_for_the_benchmark():
    """#1038: `requested_by` reaches the owner's card as the requester's username."""
    from buncha_ai.admin.web import _benchmark_cells

    await _user(OWNER_ID, "bench-owner")
    await _user(702, "bench-admin", is_admin=True)
    server_id = await _machine(["bench-model"])
    _resident(server_id, "bench-model")
    factory = get_session_factory()
    async with _engine():
        async with factory() as session:
            admin = await session.get(User, 702)
            await servers_api.benchmark_server_model(
                server_id, BenchmarkRequest(model="bench-model"), user=admin, db=session)
    async with factory() as session:
        cells = await _benchmark_cells(session, [server_id])
    cell = cells[(server_id, "bench-model")]
    assert cell["requested_by"] == 702
    assert cell["requested_by_name"] == "bench-admin"


# --------------------------------------------------------------------------- #413 follow-ups
async def test_a_disabled_machine_is_held_off_limits_and_stores_nothing() -> None:
    """The ticket's guardrail, answered: disabled, guard-stopped or deleted is off-limits.

    The 2026-12-15 review left *never against a machine held off-limits* open. It is the router's own
    on/off columns: `enabled` false — by hand or by the engine-address guard — and a tombstone. A
    benchmark is the router dialling an engine on its own initiative, so it asks nothing of a machine
    it was told not to use, whoever pressed.
    """
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    factory = get_session_factory()
    async with factory() as session:
        server = await session.get(Server, server_id)
        server.enabled = False
        session.add(server)
        await session.commit()

    with pytest.raises(benchmark.BenchmarkRefused) as exc:
        await _run(server_id, "bench-model")
    assert exc.value.status_code == 409
    assert "off-limits" in exc.value.message
    assert await _rows(server_id) == []

    # Guard-stopped is the same column with the guard's fingerprint set; the refusal names the guard.
    async with factory() as session:
        server = await session.get(Server, server_id)
        server.disabled_by_guard = "engine_address"
        session.add(server)
        await session.commit()
    with pytest.raises(benchmark.BenchmarkRefused) as exc:
        await _run(server_id, "bench-model")
    assert "address guard" in exc.value.message
    assert await _rows(server_id) == []


async def test_auto_benchmark_measures_one_model_after_a_change() -> None:
    """On add/update: one background job, the resident model preferred, attributed to the saver."""
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["a-model", "b-model"])
    _resident(server_id, "b-model")
    async with _engine():
        row = await benchmark.auto_benchmark(server_id, user_id=OWNER_ID)
    assert row is not None and row.ok
    assert row.model_id == "b-model", "the resident model is preferred: no load, no eviction"
    assert row.requested_by == OWNER_ID
    rows = await _rows(server_id)
    assert [r.model_id for r in rows] == ["b-model"], "one job per save, never a sweep"


async def test_auto_benchmark_is_a_quiet_no_op_for_an_off_limits_or_busy_machine() -> None:
    """Nobody pressed anything, so a refusal is a quiet `None` — and stores nothing, like a press."""
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    sched = await _scheduler_of(server_id)
    try:
        sched.active = 1
        async with _engine():
            assert await benchmark.auto_benchmark(server_id, user_id=OWNER_ID) is None
    finally:
        scheduler_registry.drop(server_id)
    assert await _rows(server_id) == []

    factory = get_session_factory()
    async with factory() as session:
        server = await session.get(Server, server_id)
        server.enabled = False
        session.add(server)
        await session.commit()
    async with _engine():
        assert await benchmark.auto_benchmark(server_id, user_id=OWNER_ID) is None
    assert await _rows(server_id) == []


async def test_schedule_auto_benchmark_runs_in_the_background_and_stores_a_row() -> None:
    """The save path does not await the run; the task finishes on its own session and keeps a ref."""
    await _user(OWNER_ID, "bench-owner")
    server_id = await _machine(["bench-model"])
    async with _engine():
        benchmark.schedule_auto_benchmark(server_id, user_id=OWNER_ID)
        for _ in range(400):
            if await _rows(server_id):
                break
            await asyncio.sleep(0.01)
    rows = await _rows(server_id)
    assert [r.model_id for r in rows] == ["bench-model"]
    assert rows[0].ok
