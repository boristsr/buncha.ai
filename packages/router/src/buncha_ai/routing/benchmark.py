"""What one model costs on one machine, asked rather than observed (#413).

The router already times load, prefill and generation on every served request
(`monitor/analytics._derived`, `speed_report`, #315's load rows), so this module is not the first place
these numbers exist. It is the only place they exist **for a pair nobody asked for**. Observed figures
have three holes and all three are load-bearing for the routing work:

* On a five-machine `single_model_mode` fleet, every model a machine *could* serve but does not hold
  has no load time, no prefill rate and no decode rate anywhere in the database. #397's question —
  could this machine start that model, and at what cost — is half answerable and half blank.
* An observed figure is conditional on everything else that was true when it was taken: queue depth,
  what else was resident, and how long that particular caller's reply happened to be. Good for "how did
  this fleet behave"; poor for "what will this hand-over cost".
* The term the maintainer's hand-over ruling names — *swap time **plus the prefill cache discarded*** —
  cannot be observed at all. It only exists if someone deliberately re-sends the same prompt across a
  state change, which traffic by definition never does. Today that term is
  `conv_prefill_ms_per_kchar` = 250 ms/kchar: a constant in a settings table standing in for a fact
  about the hardware.

So the measurement is deliberate, and it is a fixed job rather than a sample: the same fixed prompt and
the same fixed output size on every machine, so two numbers taken a week apart or on two boxes are
answers to the same question.

**The three round trips, and what each one is allowed to say.** All three ask the identical prompt, so
their differences are the quantities, not noise:

1. **first answer** — the fixed prompt with `max_tokens: 1`. On an engine that had to load the model
   this pays load + a cold prefill; on a resident one it pays a cold prefill of this prompt, which no
   caller's traffic ever put in the cache.
2. **resident answer** — the same request again, immediately. The model is loaded and the prompt is now
   cached, so this is the floor. **(1) − (2) is the cost of getting the model and its prefix into the
   state the second ask found itself in** — which on a pair known to be resident is precisely the
   discarded-prefill term #381 needs, and on a pair that had to load is load *plus* that term. Which of
   the two it is gets stated by `start_state`, never guessed at.
3. **generate answer** — the same prompt with the fixed output size. **(3) − (2)** is the generation
   window, and against `completion_tokens` that is a decode rate measured on a job both machines were
   given.

**The prefill rate is a rate only when the run started resident (#417).** `first` over the prompt's size
looks like a prefill rate, and it is one only when nothing else was paid for inside `first`: on a pair the
router knows was resident it pays a cold prefix and nothing else, on a pair that had to load it pays the
load as well. Two presses on one 2B model, two minutes apart, said 4,241 and 18.8 ms/kchar under the same
label that way. So the rate is reported when `start_state` says `resident` — the one fact the row has that
says what the press started with — and withheld otherwise. `discarded_prefill_ms` is not affected: it means
"what this hand-over cost", load included, which is what #381 spends a ceiling on either way.

**Measured is not observed and the two are never averaged.** A benchmark runs with nobody waiting, while
every figure #381 spends a hand-over on is a figure *about* contention. `observed_load_ms` — this pair's
median load from live traffic — is read and stored beside the measured ones so the contrast is legible
on the row itself, which is the same reason the digest prints them as two blocks (#66's
unknown-vs-zero rule, applied to measured-vs-observed).

**A press is a load, so the guardrails are the feature.** It takes the only slot of a single-slot engine
and asking for a model that is not resident *is* the eviction #410 argues about. Hence: refuse while the
machine has anything in flight or queued; hold the pair through the scheduler's own probe gate so
same-model arrivals wait rather than being refused; stop and mark the run unusable if real traffic
arrives mid-run; bound presses per machine per day; and never write a number the run did not measure —
an attempt that failed leaves its columns NULL, not 0 (#66).
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ..config import get_settings
from ..db import get_session_factory
from ..logging_config import get_logger
from ..models import ModelBenchmark, Server, ServerModel, utcnow
from ..proxy.body_limit import read_bounded
from ..proxy.upstream_clients import shared_client
from .scheduler import scheduler_registry
from .startability import START_RESIDENT

log = get_logger("benchmark")

# The door a benchmark speaks. Chat completions is the one shape every supported engine answers and the
# only one that carries both a prompt and a generation, which is what makes one round trip measure two
# things. Embedding doors have no decode phase to measure, and refusing to benchmark them is the honest
# answer rather than reporting a rate that would be a division by an absent window.
CHAT_PATH = "/v1/chat/completions"

# The fixed prompt is a passage of known size, repeated and then cut to the configured length so
# `prompt_chars` is exact. It is deliberately *not* engine text and never a caller's: a prompt traffic
# would not produce is the point - its prefix is cold, which is the half of (1) - (2) that #381 wants.
_BENCH_UNIT = (
    "The router is measuring this engine and needs a prompt of known size, so this sentence repeats "
    "until the prompt is long enough for prefill to be worth timing rather than lost inside the "
    "round trip. "
)


def benchmark_prompt(chars: int) -> str:
    """A deterministic prompt of exactly `chars` characters (#413)."""
    size = max(1, int(chars))
    repeated = _BENCH_UNIT * (size // len(_BENCH_UNIT) + 2)
    return repeated[:size]


class BenchmarkRefused(Exception):
    """A press that was turned down before the engine was asked anything.

    An exception rather than a result value because every caller — the web form and the admin route —
    has to answer it in its own idiom (a flash versus a JSON `detail`), and none of them may quietly
    turn "not measured" into a zero. The status code travels with it so the REST surface can be honest
    about *which* refusal happened: 409 for a machine that is busy, 429 for the daily bound, 422 for a
    model this server does not advertise.
    """

    def __init__(self, message: str, *, status_code: int = 409) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class _Attempt:
    """One round trip: how long it took, what the engine answered, and what it counted.

    `reached_engine` separates the two ways an ask produces no figure: an engine that answered 500 was
    reached and said so, while a tunnel that never opened means the machine was never asked at all. The
    ledger's `status` NULL-vs-number discipline (#66), carried into this row for the same reason.
    """

    ms: int | None
    status: int | None
    prompt_tokens: int | None
    completion_tokens: int | None
    reached_engine: bool


async def _ask(client: httpx.AsyncClient, model: str, prompt: str, max_tokens: int, *,
               read_timeout: float) -> _Attempt:
    """One non-streaming chat ask against the server this client is addressed to.

    Non-streaming on purpose. TTFT is the quantity a benchmark of prefill would ideally read directly,
    and the only TTFT the router measures comes from the client-facing SSE relay; a second, smaller
    first-chunk parser here would be a second answer to "when did the first token arrive", which is one
    of the questions #393's measurement history says this router must not duplicate. The differential
    protocol instead measures prefill as a *difference between two whole round trips* of the same
    prompt, which needs no new timing primitive and cancels the transport's own overhead.
    """
    settings = get_settings()
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "stream": False,
    }
    timeout = httpx.Timeout(
        connect=settings.upstream_connect_timeout,
        read=read_timeout,
        write=settings.upstream_connect_timeout,
        pool=settings.upstream_connect_timeout,
    )
    start = time.perf_counter()
    try:
        resp = await read_bounded(client, "POST", CHAT_PATH, json=body, timeout=timeout)
    except httpx.HTTPError:
        # Transport failure, connect failure, read timeout, or an answer over #266's cap (#949): the
        # engine was not answered. Measured time is kept on the row's caller side for the note, but no
        # duration column is filled from it — a host that replies 400 MB to a press is not a rate.
        return _Attempt(ms=None, status=None, prompt_tokens=None, completion_tokens=None,
                        reached_engine=False)
    ms = int((time.perf_counter() - start) * 1000)
    if resp.status_code >= 400:
        return _Attempt(ms=ms, status=resp.status_code, prompt_tokens=None, completion_tokens=None,
                        reached_engine=True)
    usage: dict[str, Any] = {}
    try:
        data = resp.json()
        if isinstance(data, dict):
            raw_usage = data.get("usage")
            if isinstance(raw_usage, dict):
                usage = raw_usage
    except ValueError:
        usage = {}

    def _tokens(key: str) -> int | None:
        # Only a real number counts. An engine that answers `"prompt_tokens": null`, or omits `usage`
        # entirely, leaves the column NULL rather than 0 (#66) — a measured 0 prefill would read as an
        # engine that thinks instantly.
        value = usage.get(key)
        return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    return _Attempt(ms=ms, status=resp.status_code, prompt_tokens=_tokens("prompt_tokens"),
                    completion_tokens=_tokens("completion_tokens"), reached_engine=True)


def off_limits_reason(server: Server) -> str | None:
    """Why a benchmark must not touch this machine, or None if it may (#413).

    The ticket's guardrail says *never against a machine held off-limits*; answered here as the
    router's own on/off columns: a **disabled** server — hand-disabled, or turned off by the
    engine-address / private-URL guard, which both write `enabled=False` — and a deleted one. A
    benchmark is the router dialling an engine on its own initiative, so it asks nothing of a machine
    the router has already been told not to use. (`enabled=False` under the guard is deliberately
    indistinguishable here: the guard's own reason is the refusal's sentence.)
    """
    if server.deleted_at is not None:
        return f"{server.name} has been deleted, so it is off-limits and nothing is benchmarked on it."
    if not server.enabled:
        if server.disabled_by_guard:
            return (f"{server.name} was turned off by the router's own address guard, so it is "
                    "off-limits and nothing is benchmarked on it. Fix the guard's finding and enable "
                    "the server first.")
        return (f"{server.name} is disabled, so it is off-limits and nothing is benchmarked on it. "
                "Enable the server first.")
    return None


# Tasks spawned by `schedule_auto_benchmark`: kept referenced until they finish, because asyncio only
# holds weak references and a garbage-collected task would abandon a run halfway (#413).
_auto_tasks: set[asyncio.Task[Any]] = set()


async def run_benchmark(db: AsyncSession, server: Server, model: str, *, user_id: int) -> ModelBenchmark:
    """Run one benchmark of one (server, model) pair, and store it as history (#413).

    Returns the stored row — including one that ran and failed, because "the engine answered 500 in
    20 ms" is an answer and a caller needs to see it. Refusals that never reached the engine raise
    `BenchmarkRefused` and store nothing: a refused press costs no engine time, so recording it would
    let a hammering loop exhaust the very budget that is supposed to bound engine minutes.
    """
    settings = get_settings()

    # 0. A machine held off-limits is not asked anything (#413): disabled, guard-stopped or deleted.
    # Checked before everything else because no measurement on such a machine is a thing the router
    # should have taken, whoever pressed.
    reason = off_limits_reason(server)
    if reason is not None:
        raise BenchmarkRefused(reason, status_code=409)

    # 1. The model has to be one this server advertises. Checked before the busy test so an operator who
    # typed (or scripted) a name this machine does not serve hears that, rather than "busy".
    advertised = (
        await db.exec(
            select(ServerModel.id).where(ServerModel.server_id == server.id,
                                         ServerModel.model_id == model,
                                         ServerModel.deleted_at.is_(None)).limit(1)
        )
    ).first()
    if advertised is None:
        raise BenchmarkRefused(
            f"{server.name} does not advertise {model}, so there is nothing to benchmark there. "
            "Refresh its models if the engine has changed.",
            status_code=422,
        )

    # 2. The daily bound. A rolling 24 hours rather than a calendar day, so an operator who presses
    # three times at 23:00 cannot press four more at 01:00 and get seven machines-minutes in two hours.
    limit = int(settings.benchmark_max_runs_per_day)
    if limit > 0:
        since = utcnow() - timedelta(hours=24)
        used = await db.scalar(
            select(func.count()).select_from(ModelBenchmark).where(
                ModelBenchmark.server_id == server.id, ModelBenchmark.at >= since)
        )
        if int(used or 0) >= limit:
            raise BenchmarkRefused(
                f"{server.name} has already been benchmarked {int(used)} times in the last 24 hours, "
                f"and the bound is {limit} (Settings → Model Thrash Prevention → "
                "\"Benchmark runs per machine per day\"; 0 removes the bound). A benchmark is a load.",
                status_code=429,
            )

    # 3. The machine has to be doing nothing. Read from the scheduler, which is the live truth, and not
    # from `ServerMetrics`, which is a snapshot the metrics loop writes on a cadence and would be up to
    # a minute stale — stale by exactly the margin that would have us displace a caller.
    sched = scheduler_registry.peek(server.id)
    if sched is not None:
        busy = sched.active + sched.queued
        if busy > 0:
            raise BenchmarkRefused(
                f"{server.name} is busy ({sched.active} in flight, {sched.queued} queued), so the "
                "benchmark was not started. A benchmark takes the machine's only slot, and it is the "
                "machine's owner's traffic that would pay for that.",
                status_code=409,
            )

    # 4. What the router believed about this pair beforehand, and what traffic says it costs. Both read
    # now and stored now: the comparison is between the fleet's answer at this moment and this press's
    # answer, not between two figures computed at different times.
    fact = scheduler_registry.load_states.claim(server.id, model)
    start_state = fact.state if fact is not None else None
    observed_load_ms = scheduler_registry.load_states.est_load_ms(server.id, model)

    prompt = benchmark_prompt(int(settings.benchmark_prompt_chars))
    out_tokens = int(settings.benchmark_output_tokens)
    row = ModelBenchmark(
        server_id=server.id, model_id=model, at=utcnow(), requested_by=user_id,
        prompt_chars=len(prompt), output_tokens=out_tokens,
        start_state=start_state, observed_load_ms=observed_load_ms,
    )

    # The scheduler's probe gate holds this pair while we measure it, exactly as the warm gate holds it
    # during a load (#180): same-model arrivals wait behind the run instead of being refused by a
    # machine that looks full. It is the right lock to reuse rather than inventing a benchmark lock —
    # a second notion of "this machine is busy with the router's own work" is how #397's boundary got
    # drawn in the first place.
    probing: str | None = None
    if sched is not None:
        sched.begin_probe(model)
        probing = model
    try:
        # #529: the run rides the server's shared client, like every other read the router makes of its own
        # accord. The three asks are one job, so the context manager is the right shape: the handle goes
        # back whether the run measured all three figures, stopped at a 4xx, or was interrupted by real
        # traffic between the asks.
        async with shared_client(server) as client:
            first = await _ask(client, model, prompt, 1, read_timeout=settings.warm_probe_timeout_s)
            if not first.reached_engine:
                row.note = "The engine never answered: the request failed before any reply, so nothing was measured."
                row.status = None
            elif first.status is not None and first.status >= 400:
                row.status = first.status
                row.note = (
                    f"The engine answered {first.status} to the first ask ({CHAT_PATH}), so the run "
                    "stopped there. A model this server cannot serve is often an embedding-only door."
                )
            else:
                row.first_answer_ms = first.ms
                row.prompt_tokens = first.prompt_tokens
                interrupted = _interrupted(sched)
                if interrupted is not None:
                    # The first answer *is* kept above, so the note has to say which figures are missing
                    # rather than claim the run produced nothing — the distinction is the whole point of
                    # storing an interrupted run at all.
                    row.note = (
                        f"Interrupted by real traffic after the first ask ({interrupted}); the first "
                        "answer above is kept, the prefill difference and the decode figure are not."
                    )
                else:
                    again = await _ask(client, model, prompt, 1, read_timeout=settings.warm_probe_timeout_s)
                    if again.status is None or (again.status or 0) >= 400:
                        row.status = again.status
                        row.note = (
                            "The engine never answered the second ask, so the prefill difference and the "
                            "decode figure are not measured."
                            if again.status is None
                            else f"The engine answered {again.status} to the second ask, so the prefill "
                                 "difference and the decode figure are not measured."
                        )
                    else:
                        row.resident_answer_ms = again.ms
                        interrupted = _interrupted(sched)
                        if interrupted is not None:
                            row.note = (
                                f"Interrupted by real traffic before the generation ask ({interrupted}); "
                                "the two prefill figures above are kept, the decode figure is not."
                            )
                        else:
                            gen = await _ask(client, model, prompt, out_tokens,
                                             read_timeout=settings.upstream_read_timeout)
                            if gen.status is None or (gen.status or 0) >= 400:
                                row.status = gen.status
                                row.note = (
                                    f"The engine answered {gen.status if gen.status is not None else 'nothing'} "
                                    "to the generation ask, so no decode figure was kept."
                                )
                            else:
                                row.generate_ms = gen.ms
                                row.completion_tokens = gen.completion_tokens
                                row.prompt_tokens = row.prompt_tokens or gen.prompt_tokens
                                row.ok = True
                                row.status = gen.status
    finally:
        if probing is not None:
            sched.end_probe(probing)

    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


def _interrupted(sched: Any) -> str | None:
    """Nothing, or a sentence about the traffic that arrived mid-run (#413).

    A run interrupted halfway is not a smaller benchmark; it is a benchmark measured against a machine
    that was no longer idle, which is the one thing these figures are supposed to exclude. The attempts
    already paid for are kept as durations and `ok` stays false, so the row tells someone *why* there
    is no decode rate rather than silently leaving it blank.
    """
    if sched is None:
        return None
    if sched.active:
        return f"{sched.active} in flight"
    if sched.queued:
        return f"{sched.queued} queued"
    return None


async def auto_benchmark(server_id: int, *, user_id: int) -> ModelBenchmark | None:
    """One automatic measurement of a server after it was added or its connection changed (#413).

    The maintainer's feedback of 2026-12-11: *"Benchmark servers button and on adding/updating"* — a
    newly registered server, or one whose connection settings changed, is benchmarked rather than
    only offerable by a press. One job per save, never a sweep: the first model the router already
    knows is resident is preferred (it costs no load and evicts nothing), and failing that the first
    advertised model in id order. The on-demand press's guards all still apply — an off-limits, busy
    or over-budget machine is refused — and since nobody pressed anything, a refusal here is a quiet
    `None` rather than an error; the card's existing *Benchmark* button is still the way to ask again.
    `user_id` is the account whose save triggered the run, recorded as the row's `requested_by`.
    """
    factory = get_session_factory()
    async with factory() as session:
        server = await session.get(Server, server_id)
        if server is None or off_limits_reason(server) is not None:
            return None
        models = list((await session.exec(
            select(ServerModel.model_id).where(
                ServerModel.server_id == server_id, ServerModel.deleted_at.is_(None)
            ).order_by(ServerModel.model_id)
        )).all())
        if not models:
            return None
        resident = [
            m for m in models
            if (fact := scheduler_registry.load_states.claim(server_id, m)) is not None
            and fact.state == START_RESIDENT
        ]
        model = resident[0] if resident else models[0]
        try:
            return await run_benchmark(session, server, model, user_id=user_id)
        except BenchmarkRefused:
            return None


def schedule_auto_benchmark(server_id: int, *, user_id: int) -> None:
    """Run `auto_benchmark` in the background, without holding the save response open (#413).

    A benchmark is three round trips against a machine that may have to load a model first — seconds
    to minutes the operator's save must not wait for. The task gets its own session (the request's
    session is closed when the response goes out); an unexpected fault is logged and swallowed so it
    can never surface as a failed request after the save itself succeeded.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _run() -> None:
        try:
            await auto_benchmark(server_id, user_id=user_id)
        except Exception as exc:  # a background measurement must never become an unhandled task error
            log.warning("benchmark_after_change_failed", server_id=server_id,
                        error=type(exc).__name__)

    task = loop.create_task(_run())
    _auto_tasks.add(task)
    task.add_done_callback(_auto_tasks.discard)


def derived(row: ModelBenchmark) -> dict[str, Any]:
    """What a run's three round trips say, computed at read time and never stored.

    Rates are derived rather than stored so there is one answer to "what is this pair's decode rate":
    `speed_report` derives the observed one from rows, and this derives the measured one from the fixed
    job, in the same shape. Missing inputs stay None: `not measured`, never 0 (#66).
    """
    out: dict[str, Any] = {
        "discarded_prefill_ms": None,
        "prefill_ms_per_kchar": None,
        "decode_ms": None,
        "decode_tps": None,
    }
    first, resident, gen = row.first_answer_ms, row.resident_answer_ms, row.generate_ms
    if first is not None and resident is not None:
        # A negative difference means the second ask was *slower*, which happens when the engine was
        # still settling after the load. Reporting it as 0 would invent a clean bill of health, so the
        # gap is reported as measured and the caller sees the oddity (#66).
        out["discarded_prefill_ms"] = first - resident
    if first is not None and row.prompt_chars > 0 and row.start_state == START_RESIDENT:
        # #417: this is a prefill rate only if nothing but the prefix was paid for. `start_state` is the
        # only fact the row carries about what the press started with, so when it does not say `resident`
        # the figure is absent rather than a load-dominated number wearing a prefill unit — which is the
        # number a lease ceiling gets set from (#66: no fabricated number).
        out["prefill_ms_per_kchar"] = round(first / (row.prompt_chars / 1000.0), 1)
    if gen is not None and resident is not None:
        out["decode_ms"] = gen - resident
    tokens = row.completion_tokens
    if out["decode_ms"] and tokens:
        out["decode_tps"] = round(tokens / (out["decode_ms"] / 1000.0), 1)
    return out


async def latest_benchmarks(db: AsyncSession, server_ids: list[int]) -> dict[tuple[int, str], ModelBenchmark]:
    """The newest run for every (server, model) pair among `server_ids` — the server card's read.

    Two queries regardless of fleet size: the rows in the window, then keep the latest per pair in
    Python. The number of pairs is bounded by advertised models on these machines, and the row count by
    the benchmark budget (a handful of presses per machine per day), so this is never the sort of walk
    #338 measured — unlike the same shape applied to the request log, which is exactly why #415 exists.
    """
    if not server_ids:
        return {}
    rows = (
        await db.exec(
            select(ModelBenchmark).where(ModelBenchmark.server_id.in_(server_ids)).order_by(
                ModelBenchmark.server_id, ModelBenchmark.model_id, ModelBenchmark.at.desc())
        )
    ).all()
    out: dict[tuple[int, str], ModelBenchmark] = {}
    for r in rows:
        key = (r.server_id, r.model_id)
        if key not in out:
            out[key] = r
    return out


async def measured_facts(db: AsyncSession, *, since, until=None, limit: int = 40) -> list[dict[str, Any]]:
    """Every benchmark run in the window, newest first, with its derived figures — the digest's block.

    Deliberately *all* runs rather than one per pair, and `ok` included: a digest that showed only
    successes would read as "these are the costs", when the interesting rows are often the engine that
    answered 500 or the run a caller interrupted.

    The server's name comes back on the row. `routing_digest` resolves names for its own sections, and
    a measured block that printed bare ids would make a reader join two sources to find out which
    machine a cost belongs to — the one thing a block meant to be pasted into a chat cannot ask for.
    """
    conds = [ModelBenchmark.at >= since]
    if until is not None:
        conds.append(ModelBenchmark.at <= until)
    rows = (
        await db.exec(
            select(ModelBenchmark, Server.name)
            .join(Server, Server.id == ModelBenchmark.server_id, isouter=True)
            .where(*conds).order_by(ModelBenchmark.at.desc()).limit(limit)
        )
    ).all()
    out = []
    for row, server_name in rows:
        item = {
            "server_id": row.server_id,
            "server": server_name or f"#{row.server_id}",
            "model": row.model_id,
            "at": row.at,
            "ok": row.ok,
            "status": row.status,
            "note": row.note,
            "start_state": row.start_state,
            "observed_load_ms": row.observed_load_ms,
            "first_answer_ms": row.first_answer_ms,
            "resident_answer_ms": row.resident_answer_ms,
            "generate_ms": row.generate_ms,
            "prompt_chars": row.prompt_chars,
            "output_tokens": row.output_tokens,
            "completion_tokens": row.completion_tokens,
        }
        item.update(derived(row))
        out.append(item)
    return out
