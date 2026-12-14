"""Idle-time pre-warm (#334): load the model the fleet uses most on a machine doing nothing else.

The rule comes from #313's answer (2026-11-04): *"pre-warming should never be needed under active
queue conditions, but yes you can pre warm a server based on most used model when the queue is
empty"*. So the router splits its loads into two kinds. While a model has waiters, its load happens
because a waiter is standing there — #312's rules 2 and 3, with #313's react answer. A load paid for
a model with **no** waiters is allowed only while a machine is otherwise doing nothing, and then it
targets the model the fleet actually ran most inside `prewarm_window_s`.

That is a new kind of act rather than a clause inside #312's replication rule, because it spends
engine time for a request that has not arrived — the shape this router refuses everywhere else
(#64's "never guess", #317's tier rule, #319's trust boundary). Hence `prewarm_enabled` ships **off**.

What makes it safe, in the order the code checks:

* **Emptiness is read, not inferred.** The model's backlog comes from #314's `backlog_by_model()` —
  the only source — and the machine's own idleness from its scheduler: nothing in flight, nothing
  queued, no probe in flight, not closed. A waiter that appears mid-load is not cancelled: the load
  finishes and that waiter gets a warm machine, which is #312's normal cold path arriving early.
* **It never queues.** Admission is `sched.try_acquire`, so a pre-warm can take a free slot and can
  never consume queue capacity or a waiter's place in line. A machine that has no free slot is simply
  not idle.
* **Demand is measured, from served attempts only.** `monitor/analytics.most_used_models` counts
  served rows, so a refusal never ranks a model and the router's own pre-warm rows never rank their
  own model — otherwise a load the router paid for would report itself as demand and keep earning the
  next one. #165's conversation data is deliberately not consulted: a pre-warm that favoured one
  conversation is a policy change on a different axis.
* **The price is that pair's own history.** `median_warm_gate_ms` reads the median load window of
  real served loads for the exact (server, model) pair. A pair with no history is *unpriced* and is
  skipped, because an unknown cost is not a cheap one (#66) — that is what stops a first run from
  loading a 26 B model on a card that took two minutes last time.
* **It may not evict something the fleet still wants.** On a `single_model_mode` machine there is no
  room for a second copy (#98/#255), so a pre-warm there is a swap: the resident is declined when a
  live pin holds it, when a waiter anywhere wants it, or when the measured demand this pass is acting
  on ranks it too — evicting a more-used model to warm a less-used one is backwards, and the next
  pass would want it back. A swap that passes those checks is still judged by #333's cooldown, which
  is why #333 is a prerequisite rather than a companion. A machine is asked at most once per pass, so
  a pre-warm never swaps away the model it has just paid to bring up.
* **Only single-model engines.** `warmth.ensure_warm` is the gate #103 built for a machine that holds
  one model, and a successful probe demotes that machine's other models. On a host that genuinely
  holds several, that side effect would be wrong and there is no swap to protect against, so the
  pre-warm asks nothing of a multi-model engine.

A pass asks at most `_MAX_ACTS_PER_PASS` machines, and one machine per model, so a fleet with several
idle engines warms over several passes instead of putting every engine into a cold load at once — the
shape that would leave nothing able to answer if traffic arrived mid-pass.

The attempt is recorded as what it is (#334 scope 6): a `prewarm_load` log line naming the demand
count and the priced gate, and a ledger row carrying `error_class` `prewarm_load` so a report can tell
a pre-warm apart from a served cold load on the same machine. Every aggregate excludes those rows
(`monitor/analytics._window`), which is what keeps the router's housekeeping out of "requests per
minute"; only the row listing shows them.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..config import get_settings
from ..db import get_session_factory
from ..logging_config import get_logger
from ..models import PREWARM_LOAD, ModelStatus, Server, utcnow
from ..monitor.analytics import median_warm_gate_ms, most_used_models
from ..proxy import admission_cache
from ..proxy.eligibility import (
    candidates_for_model,
    inactive_owner_ids,
    is_live,
    owner_is_active,
)
from ..proxy.protocols import OPENAI
from ..proxy.router import _warm_probe_body
from .log_writer import enqueue_log
from .pins import pin_table
from .scheduler import scheduler_registry
from .warmth import (
    ensure_warm,
    load_failed,
    resident,
    resident_rivals,
    swap_guard_holds,
)

log = get_logger("prewarm")

# The surface a pre-warm probes: the chat floor, which every OpenAI-wire engine mounts. The probe
# payload is `warmth`'s 1-token body, so an opaque engine's probe *is* the load here exactly as it
# is under #103 — the difference is that nobody is waiting for it.
_PREWARM_PATH = "/v1/chat/completions"

_MAX_TARGETS = 5
"""How many ranked models one pass looks at. Past the top handful the count is a long tail whose
next request is minutes away, and each candidate costs a candidate query."""

_MAX_ACTS_PER_PASS = 3
"""Machines a single pass may put into a cold load. A pass that warmed every idle machine would
leave the fleet unable to answer anything until all of them finished, which is the opposite of the
ticket's promise that a pre-warm disturbs nothing."""

_MAX_DECLINED = 512
"""Bound on the decline memo below, so a long-running router cannot grow it without limit."""

# Pairs this module has already been refused by the engine, and when that expires (#334).
#
# Two of `ensure_warm`'s verdicts create no cooldown of their own, so without a memo here the loop
# would ask the same doomed question on every cadence forever: `probe_refused` means the engine
# answers HTTP but not this probe payload (an embeddings-only model), and `key_unreadable` means this
# router cannot read the server's stored credential (#247) — config, not warmth. Neither is worth
# re-asking more often than the warm guard's own cooldown window, which is the TTL used.
_declined: dict[tuple[int, str], float] = {}


def reset() -> None:
    """Drop the decline memo (tests; a new process starts with none)."""
    _declined.clear()


def declined_pairs() -> list[tuple[int, str]]:
    """The pairs currently memoized, after sweeping the expired ones (tests, and a cheap read-out)."""
    now = time.monotonic()
    for key in [k for k, until in _declined.items() if until <= now]:
        _declined.pop(key, None)
    return sorted(_declined)


def _declined_reason(server_id: int, model: str) -> str | None:
    """Why this pair was last refused by the engine, or None when it may be asked again."""
    until = _declined.get((server_id, model))
    if until is None:
        return None
    if until <= time.monotonic():
        _declined.pop((server_id, model), None)
        return None
    return "engine_declined"


def _note_declined(server_id: int, model: str) -> None:
    settings = get_settings()
    ttl = max(1.0, settings.warm_cooldown_s)
    if len(_declined) >= _MAX_DECLINED and (server_id, model) not in _declined:
        # Oldest-first eviction rather than a clear: the memo is a rate limiter, not state anything
        # depends on, and dropping the whole thing would re-ask every refused pair at once.
        oldest = min(_declined, key=lambda k: _declined[k])
        _declined.pop(oldest, None)
    _declined[(server_id, model)] = time.monotonic() + ttl


def _machine_is_idle(server_id: int) -> bool:
    """Is this machine doing nothing at all right now (#334 scope 1)?

    `peek` rather than `get`: a machine the router has never queued for has no scheduler, and that is
    the clearest possible idle case, not a fact to invent. A scheduler is idle only when it holds no
    in-flight request, has nothing queued, has no warm-up probe in flight (#180's engine-wide gate is
    visible as `probing`), and has not been closed by its server going away.
    """
    sched = scheduler_registry.peek(server_id)
    if sched is None:
        return True
    return not sched.closed and sched.active == 0 and sched.queued == 0 and not sched.probing


def _models_with_waiters() -> set[str]:
    """Every engine model that at least one live waiter is targeting, fleet-wide (#314's reader).

    The model-agnostic lane (`""`: a capability endpoint, or a pre-#98 caller) is not a model and
    ranks nothing; that waiter's own machine is already excluded by `_machine_is_idle`, which reads
    the queue on that machine.
    """
    return {b.model for b in scheduler_registry.backlog_by_model() if b.waiting > 0 and b.model}


async def _idle_candidates(db: AsyncSession) -> list[Server]:
    """Live single-model engines that are currently idle, in server-id order.

    This is the router's own fleet, so ownership is not a filter: `authorized_servers` is about what
    a *key* may use, and a pre-warm is not a request from anyone. The gates that do apply are the
    ones routing applies to the machine itself — its owner is live (#292), it is enabled, it is not
    degraded, and a tunnel server's agent is connected (#4). A disabled or degraded machine is not
    asked to load anything.
    """
    servers = (
        await db.exec(select(Server).where(Server.deleted_at.is_(None)))
    ).all()
    inactive = await inactive_owner_ids(db)
    out = [
        server for server in servers
        if server.id is not None and server.single_model_mode
        and is_live(server, owner_active=owner_is_active(server, inactive))
        and _machine_is_idle(server.id)
    ]
    return sorted(out, key=lambda s: s.id or 0)


def _record(server: Server, model: str, *, status: int, gate_ms: int,
            model_status: str | None) -> None:
    """One `prewarm_load` ledger row (#334 scope 6). Written only when an engine was actually asked.

    The shape mirrors the gate's own attempt row on the request path (#211's `warm_probe_failed`
    overlap): `warm_gate_ms` and `latency_ms` are the same window, because the probe *is* the attempt
    and the clock is not restarted for it. `queue_wait_ms` is 0 — a real zero, the pre-warm never
    queued — and the identity columns stay NULL: no key, no account, no client address, because there
    was none. That is precisely why `error_class` carries `prewarm_load` rather than staying empty:
    an identity-less row is otherwise indistinguishable from an old row nobody attributed (#208).

    `model_status` is the verdict this attempt established at the gate boundary, the same rule #227
    applies to a served attempt's row: `ready` when the engine answered the probe, `unloaded` when
    the load failed, and NULL when nothing was learned (`probe_refused` — the engine answered HTTP
    but not this payload).
    """
    enqueue_log({
        "ts": utcnow(),
        "server_id": server.id,
        "key_id": None, "user_id": None, "auth_source": None, "client_ip": None,
        "model_requested": model, "model_resolved": model, "virtual_profile": None,
        "status": status, "error_class": PREWARM_LOAD,
        "latency_ms": gate_ms, "ttft_ms": None,
        "warm_gate_ms": gate_ms, "queue_wait_ms": 0,
        "prompt_tokens": None, "completion_tokens": None, "cached_tokens": None,
        "key_priority": None, "request_priority": None, "streamed": False,
        "pin_state": None, "model_status": model_status,
    })


# What each `ensure_warm` verdict means as a ledger row. Absent from both maps = the verdict never
# touched an engine, so no row is written: a cooldown, a waited-out probe gate, or a cached warm are
# scheduling decisions, and a row for them would put an engine round trip in the ledger that no
# engine ever saw.
#
# `probe_refused` is 200 because the gate let the attempt through — the engine answered, just not to
# this payload — while `model_status` stays NULL because no warmth verdict came of it. `probe_failed`
# is 502 and `loading_timeout` 503 with the same statuses the client-facing refusals carry (#103), so
# one failure shape reads the same whether a waiter or the router asked.
_ROW_STATUS: dict[str, int] = {
    "probed": 200, "probe_4xx_warm": 200, "native_loaded": 200, "native_warmed": 200,
    "probe_refused": 200, "probe_failed": 502, "loading_timeout": 503,
}
_ROW_MODEL_STATUS: dict[str, str | None] = {
    "probed": ModelStatus.ready.value, "probe_4xx_warm": ModelStatus.ready.value,
    "native_loaded": ModelStatus.ready.value, "native_warmed": ModelStatus.ready.value,
    "probe_refused": None,
    "probe_failed": ModelStatus.unloaded.value, "loading_timeout": ModelStatus.unloaded.value,
}


async def _load(server: Server, model: str, *, demand: int, priced_ms: int) -> str:
    """Take a free slot, run the gate, give the slot back first (#334 scope 7).

    Returns the verdict name. Capacity is charged back before the row is written (#264's order), so a
    fault in the bookkeeping cannot strand the slot, and a real request that arrives while the load
    runs finds the machine free as soon as the gate ends rather than waiting on the row.
    """
    sched = scheduler_registry.get(server)
    if not sched.try_acquire(model):
        # No free slot between the idle read and here, or the single-model gate is shut on another
        # model: the machine is not idle after all. Nothing is queued — this is the whole point of
        # `try_acquire` rather than the admission path's wait.
        log.debug("prewarm_skipped", server_id=server.id, model=model, reason="no_slot")
        return "no_slot"
    start = time.monotonic()
    try:
        ok, reason = await ensure_warm(
            server, model, _PREWARM_PATH, _warm_probe_body(_PREWARM_PATH, model), OPENAI
        )
    except asyncio.CancelledError:  # pragma: no cover - shutdown, or the machine went away
        # Abandoned by the router itself — shutdown, or the machine going away mid-load. The slot
        # goes back capacity-first, then the row records the router's own cause: status 0 is this
        # ledger's "the engine never answered", and #322's `client_cancelled` stays reserved for a
        # caller who hung up. There was no caller.
        sched.release(model)
        _record(server, model, status=0, gate_ms=int((time.monotonic() - start) * 1000),
                model_status=None)
        log.warning("prewarm_abandoned", server_id=server.id, model=model, cause="cancelled")
        raise
    gate_ms = int((time.monotonic() - start) * 1000)
    sched.release(model)
    if reason in ("key_unreadable", "probe_refused"):
        # Neither verdict leaves a cooldown behind in `warmth`, so this module remembers the pair
        # itself: otherwise the loop re-asks a model this engine will never answer, every cadence.
        _note_declined(server.id, model)
    if reason in ("warm", "guard_off"):
        # Nothing was asked of the engine: the pair was already warm, or the guard is off (the loop
        # refuses to run at all in that case). No row, because there was no attempt.
        log.debug("prewarm_skipped", server_id=server.id, model=model, reason=reason)
        return reason
    if reason not in _ROW_STATUS:
        # A decline that cost the engine nothing — a cooldown still running, or the probe gate busy
        # with someone else's load. Nothing was asked, so nothing is recorded (#66's discipline: no
        # row for a round trip that never happened).
        log.debug("prewarm_skipped", server_id=server.id, model=model, reason=reason,
                  priced_ms=priced_ms, demand=demand)
        return reason
    # The engine was asked, so this is a row and a named line. A failure is spelled apart from a
    # success: this machine spent the window and got nothing, which is what an operator reads next to
    # a warm-looking row on the same host. `probe_refused` belongs with the failures in that sense —
    # the gate let the attempt through, but the engine answered HTTP rather than loading anything.
    failed = not ok or reason == "probe_refused"
    log.info("prewarm_failed" if failed else "prewarm_load",
             server_id=server.id, model=model, reason=reason, gate_ms=gate_ms,
             priced_ms=priced_ms, cap_ms=get_settings().prewarm_max_warm_ms, demand=demand)
    _record(server, model, status=_ROW_STATUS[reason], gate_ms=gate_ms,
            model_status=_ROW_MODEL_STATUS[reason])
    return reason


async def prewarm_once() -> int:
    """One pass: warm at most a few idle machines on the model the fleet used most.

    Returns the number of loads attempted. Every decline is a log line naming its reason, never a
    ledger row: a row is the record of an engine being asked, and a decline asks nothing.
    """
    settings = get_settings()
    if not settings.prewarm_enabled:
        return 0
    # The load itself is the warm gate's probe, so with the guard off `ensure_warm` answers
    # `guard_off` and no engine is touched. Running the pass then would spend a demand query and log
    # nothing, which is why the switch that stops client traffic entering the swap window also stops
    # the router from entering it on its own initiative.
    if not settings.warm_guard_enabled:
        return 0
    window_s = max(60.0, settings.prewarm_window_s)
    since = utcnow() - timedelta(seconds=window_s)
    factory = get_session_factory()
    async with factory() as db:
        demand = await most_used_models(db, since=since, limit=_MAX_TARGETS)
        if not demand:
            # Nothing was served in the window: there is no measured model to warm, and inventing one
            # from the advertised list is the guess #313's answer rejected (#64).
            log.debug("prewarm_skipped", reason="no_demand", window_s=window_s)
            return 0
        servers = await _idle_candidates(db)
        if not servers:
            log.debug("prewarm_skipped", reason="no_idle_machine", machines=len(demand))
            return 0
        # #839: this loop reaches the admission cache's model rows through `candidates_for_model` with a
        # server list it loaded itself, so unlike a client request it never passes `_fleet_rows`, which is
        # where every admission checks the shared generation. One check per pass is what keeps a write in
        # another worker — a model tombstoned (#88), an availability-mode flip (#99) — from leaving the
        # pre-warm loading a machine that stopped being a candidate.
        await admission_cache.verify_shared_epoch(db)
        waiting = _models_with_waiters()
        # The models this pass itself wants. A machine holding one of them is not holding an unused
        # model: the fleet keeps asking for it, so pushing it out to warm a less-used model would
        # spend the warm copy for nothing, and the next pass would want it back. That is the churn
        # #333 exists to bound, and reading the demand list here is what stops it before it happens.
        wanted = {model for model, _ in demand}
        warmed: set[int] = set()
        acts = 0
        for model, count in demand:
            if acts >= _MAX_ACTS_PER_PASS:
                break
            if model in waiting:
                # A waiter is standing there, so this is #312's react path, not a pre-warm.
                log.debug("prewarm_skipped", model=model, reason="backlog", demand=count)
                continue
            acts += await _warm_one_for(db, servers, model, demand=count, since=since,
                                        waiting=waiting, wanted=wanted, warmed=warmed)
    return acts


async def _warm_one_for(db: AsyncSession, servers: list[Server], model: str, *, demand: int,
                        since: datetime, waiting: set[str], wanted: set[str],
                        warmed: set[int]) -> int:
    """One act for one model: the first idle candidate that is allowed to be loaded, else 0.

    Candidates come from `eligibility.candidates_for_model`, so the model must be advertised, in the
    server's availability mode, and not ruled out for the chat route by a trusted verdict (#311,
    #327, #330) — the same gates a real request passes. Capability (#64) asks nothing of it: the
    probe carries no capability demand, so nothing is denied. The list arrives ranked, and a pair
    that is already warm is skipped rather than counted as an act, so one pass warms one cold machine
    per model and the rest follow on later passes.
    """
    settings = get_settings()
    for server, _sm in await candidates_for_model(
        db, servers, model, protocol=OPENAI, engine_path=_PREWARM_PATH
    ):
        if server.id is None:
            continue
        if server.id in warmed:
            # This pass has already spent a cold load here. Asking it again would swap away the
            # model it just paid to bring up.
            log.debug("prewarm_skipped", server_id=server.id, model=model,
                      reason="warmed_this_pass", demand=demand)
            continue
        if _declined_reason(server.id, model) is not None:
            log.debug("prewarm_skipped", server_id=server.id, model=model,
                      reason="engine_declined", demand=demand)
            continue
        if load_failed(server.id, model):
            # #312's memory of a load that failed: asking again on the next cadence would pay it a
            # second time for nobody, and the window is what says when it is worth re-asking.
            log.debug("prewarm_skipped", server_id=server.id, model=model,
                      reason="load_failed", demand=demand)
            continue
        if resident(server.id, model):
            # Already the warm model here. Nothing to ask, and no row to write.
            log.debug("prewarm_skipped", server_id=server.id, model=model,
                      reason="resident", demand=demand)
            continue
        if not _eviction_allowed(server, model, waiting=waiting, wanted=wanted):
            continue
        priced = await median_warm_gate_ms(db, server_id=server.id, model=model, since=since)
        if priced is None:
            # Unpriced, not free: this router has never loaded this model on this machine on a real
            # request, so it has no idea what that costs (#66).
            log.debug("prewarm_skipped", server_id=server.id, model=model,
                      reason="unpriced", demand=demand)
            continue
        if priced > settings.prewarm_max_warm_ms:
            log.debug("prewarm_skipped", server_id=server.id, model=model, reason="over_cap",
                      priced_ms=priced, cap_ms=settings.prewarm_max_warm_ms, demand=demand)
            continue
        verdict = await _load(server, model, demand=demand, priced_ms=priced)
        if verdict in _ROW_STATUS:
            warmed.add(server.id)
        # One engine ask per model per pass, whatever that ask's outcome was: a machine that refused
        # the probe or failed the load has spent its round trip, and moving on to another host in the
        # same pass would put several cold loads on the fleet at once. The decline memo is what makes
        # the refused pair not worth re-asking on the next pass.
        return 1 if verdict in _ROW_STATUS else 0
    return 0


def _eviction_allowed(server: Server, model: str, *, waiting: set[str], wanted: set[str]) -> bool:
    """May this machine be made to hold `model`, given what it holds now (#334 scope 4)?

    On a single-model engine a load with something else resident *is* an eviction, so the resident
    model's own state decides. A resident is not free when:

    * a live pin holds it — that client's next turn expects this machine's cache, and pushing the
      model out spends it (#344's same rule);
    * a waiter anywhere wants it — that waiter's load happens because it is standing there, which is
      the case this ticket is not about (#314);
    * the measured demand this pass is acting on wants it too. The targets are walked most-used
      first, so a resident that appears in that ranking is at least as wanted as the model being
      pre-warmed now: evicting it would spend the warmer copy to load the less-used one, and the next
      pass would want it back. That is the churn #333 exists to bound, caught here before it happens.

    A resident that is genuinely unused may be replaced, and then only if #333's cooldown allows the
    swap. Both checks bind on exactly the shape #333 scopes itself to: a single-model machine with
    something else resident. #165's residency window is not consulted — the ticket keeps conversation
    data out of this act, so a pre-warm cannot favour one client over another.
    """
    rivals = resident_rivals(server.id, model)
    if not rivals:
        return True
    for rival in rivals:
        if pin_table.holds(server.id, rival):
            log.debug("prewarm_skipped", server_id=server.id, model=model,
                      reason="resident_pinned", resident=rival)
            return False
        if rival in waiting:
            log.debug("prewarm_skipped", server_id=server.id, model=model,
                      reason="resident_wanted", resident=rival)
            return False
        if rival in wanted:
            log.debug("prewarm_skipped", server_id=server.id, model=model,
                      reason="resident_more_used", resident=rival)
            return False
    reason, retry_after = swap_guard_holds(server, model)
    if reason:
        log.debug("prewarm_skipped", server_id=server.id, model=model, reason=f"swap_{reason}",
                  retry_after_s=retry_after)
        return False
    return True


async def prewarm_loop() -> None:
    """Background cadence: look for an idle machine every `prewarm_interval_s` (#334).

    The interval is read on every wake, so a Settings edit takes effect on the next pass, and the
    switch is re-read there too: turning the pre-warm off mid-run stops the next pass rather than
    needing a restart. `prewarm_interval_s` changes only how often the same decision is re-asked,
    never the decision.
    """
    while True:
        settings = get_settings()
        await asyncio.sleep(max(1.0, settings.prewarm_interval_s))
        if not settings.prewarm_enabled:
            continue
        try:
            await prewarm_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("prewarm_pass_failed", error=str(exc))
