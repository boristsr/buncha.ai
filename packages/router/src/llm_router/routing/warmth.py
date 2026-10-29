"""Warmth state machine for single-model servers (#103).

A single-model engine keeps one model resident; the first real request for a cold or
mid-swap model lands inside the window where the engine refuses *every* attempt in
milliseconds (the 2026-10-20 soak: 951 × 500 at ~11 ms on 2080ti). `ensure_warm` gates
that first request:

* Tier 1 — engines that publish native load state (`proxy.engine_state`) are read fresh
  (cached for `warm_state_cache_s`): loaded → admit; loading → wait-poll the state;
  not-loaded → probe.
* Tier 2 — opaque engines: run an internal `max_tokens: 1` probe first. On JIT engines
  the probe *is* the load — a 1-token generation answers in load-time + ε — and only the
  probe is exposed to the swap window, never client traffic.
* Tier 3 — feedback: a successful dispatch confirms warmth (and demotes the server's
  other models: serving X means the engine swapped away from them), an instant upstream
  5xx demotes the model so the next arrival re-checks before sending real traffic.

While a probe is in flight the scheduler's probing gate (#98's per-server queue) blocks
slot grants for that model, so same-model waiters queue through the load instead of
landing in it. The gate is per model, but the swap window is per engine: warm probes are
also single-flight per server (#180) — an arrival that wants to probe a *different* model
waits behind the in-flight probe (bounded by `warm_probe_wait_s`) and re-evaluates before
touching a busy engine; waiting out the bound yields a refusal with no engine attempt.
A probe failure sets a cooldown: further requests skip the candidate
without hammering the engine, and the client gets a 503 `model_warming` with
Retry-After instead of a storm of upstream 500s. An instant swap-signature probe failure
re-checks after the shorter `warm_busy_cooldown_s` (#181): "engine mid-swap" is not
"load broken".

All state is in-memory: a restart re-derives it from the engines (native state) or the
first probe (opaque). `warm_guard_enabled: False` is the kill switch.
"""
from __future__ import annotations

import asyncio
import math
import time

import httpx

from ..config import get_settings
from ..engine_keys import EngineKeyUnreadable
from ..logging_config import get_logger
from ..models import Server
from ..proxy.engine_state import LOADED, LOADING, load_state_map
from ..proxy.protocols import OPENAI
from ..proxy.transport import build_client
from .scheduler import scheduler_registry

log = get_logger("warmth")

# (server_id, model) → monotonic deadline. `_warm`: proven warm (probe/native/served).
# `_cooldown`: probe just failed — do not re-probe until the deadline.
_warm: dict[tuple[int, str], float] = {}
_cooldown: dict[tuple[int, str], float] = {}
# server_id → (monotonic fetch time, native map or None when the engine is opaque).
_native: dict[int, tuple[float, dict[str, str] | None]] = {}
_locks: dict[int, asyncio.Lock] = {}
# server_id → asyncio.Lock: the engine-wide probe gate (#180). One warm-up probe per engine
# may be in flight; arrivals probing other models wait behind it (warm_probe_wait_s).
_probe_gates: dict[int, asyncio.Lock] = {}


def reset() -> None:
    """Drop all learned state (test isolation / server removal)."""
    _warm.clear()
    _cooldown.clear()
    _native.clear()
    _locks.clear()  # locks bind to the loop they were created on; never reuse across tests
    _probe_gates.clear()


def _confirm(server_id: int, model: str, single_model: bool) -> None:
    settings = get_settings()
    _warm[(server_id, model)] = time.monotonic() + max(1.0, settings.warm_valid_s)
    if single_model:
        # Swap inference: a single-model engine hosts one model at a time, so serving
        # this one means the others were evicted. They must re-verify on their next
        # arrival instead of trusting a stale warm flag.
        for key in [k for k in _warm if k[0] == server_id and k[1] != model]:
            _warm.pop(key, None)


def confirm(server_id: int, model: str, single_model: bool) -> None:
    """Router hook: a dispatch succeeded → the engine is warm for `model`."""
    _confirm(server_id, model, single_model)


def demote(server_id: int, model: str) -> None:
    """Router hook (Tier 3): an instant upstream 5xx is the swap-window signature —
    forget the warm verdict so the next arrival re-checks (or probes) first."""
    _warm.pop((server_id, model), None)


def invalidate_server(server_id: int) -> None:
    """#132: forget every learned verdict about one server — warmth, cooldowns, cached
    native state. A server that was degraded/offline and is rediscovered online may sit
    on a restarted engine (nothing resident) while a pre-outage `_warm` entry still
    claims it is loaded; that stale flag would let the guard admit the first dispatch
    straight into the cold swap window the guard exists to shield. After this call the
    next arrival re-derives from native state or pays a probe."""
    warm = [key for key in _warm if key[0] == server_id]
    cooldown = [key for key in _cooldown if key[0] == server_id]
    for key in warm:
        _warm.pop(key, None)
    for key in cooldown:
        _cooldown.pop(key, None)
    native = _native.pop(server_id, None)
    if warm or cooldown or native is not None:
        log.info("warmth_invalidated", server_id=server_id, dropped_warm=len(warm),
                 dropped_cooldown=len(cooldown), dropped_native=native is not None)


def retry_after(server_id: int, model: str, reason: str) -> int:
    """Retry-After hint for the 503 `model_warming` refusal."""
    if reason == "cooldown":
        return max(1, math.ceil(_cooldown.get((server_id, model), 0.0) - time.monotonic()))
    return 5


async def _native_map(server: Server) -> dict[str, str] | None:
    """Fresh-enough native load-state map, shared across concurrent admissions: one
    fetch per `warm_state_cache_s` per server, serialized by a lock so a queue of
    waiting requests cannot turn admission into a GET storm."""
    settings = get_settings()
    lock = _locks.setdefault(server.id, asyncio.Lock())
    async with lock:
        now = time.monotonic()
        fetched, states = _native.get(server.id, (0.0, None))
        if now - fetched >= max(settings.warm_state_cache_s, 0.25):
            states = await load_state_map(server)
            _native[server.id] = (time.monotonic(), states)
        return states


async def _probe(
    server: Server, model: str, path: str, probe_body: dict, protocol: str = OPENAI
) -> tuple[bool, str]:
    """Tier 2 (and Tier 1 not-loaded): an internal 1-token request that carries the
    engine through the load. The caller holds this request's scheduler slot across the
    probe; the scheduler's probing gate keeps same-model waiters queued until it ends.

    #180: B6 showed the per-model gate cannot see probe-vs-probe collisions — two cold
    models probing at once land in the same swap window (194 instant 500s, 749 cascade
    refusals). The engine-wide `_probe_gates` lock makes the probe single-flight per
    server: an arrival for another model waits behind the in-flight probe up to
    `warm_probe_wait_s`, then re-evaluates (`_probe_under_gate`); waiting the bound out
    yields `probe_busy` — 503 model_warming + Retry-After with no engine attempt (no 502
    warm_probe_failed row)."""
    settings = get_settings()
    gate = _probe_gates.setdefault(server.id, asyncio.Lock())
    try:
        async with asyncio.timeout(max(0.1, settings.warm_probe_wait_s)):
            await gate.acquire()
    except TimeoutError:
        log.info("warm_probe_waited_out", server_id=server.id, model=model,
                 waited_s=settings.warm_probe_wait_s)
        return False, "probe_busy"
    try:
        return await _probe_under_gate(server, model, path, probe_body, protocol)
    finally:
        gate.release()


async def _probe_under_gate(
    server: Server, model: str, path: str, probe_body: dict, protocol: str = OPENAI
) -> tuple[bool, str]:
    """The probe proper, run engine-exclusively. The world may have moved while this
    arrival queued behind the gate, so re-derive the verdict before touching the engine:
    warm → admit, cooling → refuse, native LOADED (warmed meanwhile) → admit."""
    settings = get_settings()
    key = (server.id, model)
    now = time.monotonic()
    cd_until = _cooldown.get(key)
    if cd_until is not None:
        if cd_until > now:
            return False, "cooldown"
        _cooldown.pop(key, None)
    if _warm.get(key, 0.0) > now:
        return True, "warm"
    states = await _native_map(server)
    if states is not None and states.get(model) == LOADED:
        _confirm(server.id, model, single_model=server.single_model_mode)
        return True, "native_loaded"
    sched = scheduler_registry.get(server)
    sched.begin_probe(model)
    start = time.monotonic()
    status: int | None = None
    key_unreadable = False
    try:
        client = build_client(server, protocol)
        try:
            resp = await client.post(
                path,
                json=probe_body,
                timeout=httpx.Timeout(
                    connect=settings.upstream_connect_timeout,
                    read=settings.warm_probe_timeout_s,
                    write=settings.upstream_connect_timeout,
                    pool=settings.upstream_connect_timeout,
                ),
            )
            status = resp.status_code
        finally:
            await client.aclose()
    except EngineKeyUnreadable:
        # #247: the probe never reached the engine because this router cannot read the server's
        # stored credential (`decrypt_failed` is already logged naming the server). Keep it apart
        # from a load failure so neither the cooldown nor the client's 503 says "warming".
        key_unreadable = True
        status = None
    except Exception:
        status = None
    latency_ms = int((time.monotonic() - start) * 1000)
    try:
        if status is not None and status < 400:
            _confirm(server.id, model, single_model=True)
            log.info("warm_probe_ok", server_id=server.id, model=model, latency_ms=latency_ms)
            return True, "probed"
        if status is not None and status < 500:
            if latency_ms > settings.warm_instant_failure_ms:
                # The engine spent time on the warmup payload: the model loaded, it only
                # rejected the synthetic body. Warm enough for real traffic.
                _confirm(server.id, model, single_model=True)
                log.info("warm_probe_4xx_warm", server_id=server.id, model=model,
                         status=status, latency_ms=latency_ms)
                return True, "probe_4xx_warm"
            # A fast 4xx means the engine answers HTTP but not this probe route/payload
            # (e.g. an embeddings-only model). Not a warmth verdict — let the real
            # request through so the engine can answer the client directly.
            log.debug("warm_probe_refused", server_id=server.id, model=model, status=status)
            return True, "probe_refused"
        # 5xx / transport failure: the load itself failed (or the engine is swapping).
    finally:
        sched.end_probe(model)
    if key_unreadable:
        # Nothing was learned about the model and nothing is cooled down: the engine was never
        # touched. The caller records the attempt as `decrypt_failed` and answers config, not
        # "warming" (#247).
        return False, "key_unreadable"
    _warm.pop((server.id, model), None)
    # #181: classify the failure. An instant 5xx is the swap-window signature — the same
    # `warm_instant_failure_ms` rule Tier 3 applies to dispatch answers: the engine said
    # "I am mid-swap", not "this load failed". Re-check after the short busy cooldown.
    # A failure that spent real time (slow 5xx, read timeout, transport error) is a real
    # failure signal and keeps the long one.
    busy = status is not None and status >= 500 and latency_ms <= settings.warm_instant_failure_ms
    cooldown_s = settings.warm_busy_cooldown_s if busy else settings.warm_cooldown_s
    _cooldown[(server.id, model)] = time.monotonic() + cooldown_s
    log.warning("warm_probe_failed", server_id=server.id, model=model, probe=status,
                latency_ms=latency_ms, cooldown_s=cooldown_s, busy=busy)
    return False, "probe_failed"


async def ensure_warm(
    server: Server, model: str, path: str, probe_body: dict, protocol: str = OPENAI
) -> tuple[bool, str]:
    """May this request be handed to the engine now?

    Returns ``(ok, reason)``. When ok is False the caller must skip this candidate
    (failover semantics, no client-visible attempt happened); the reason drives the
    client-facing 503 `model_warming` fallback and its Retry-After when no candidate
    could serve — except `key_unreadable` (#247), which is not a warmth verdict at all and
    is answered as a named configuration fault. ``protocol`` (#163 Phase 2) shapes the
    probe's credentials: a Messages probe reaches a keyed Anthropic engine the way that
    engine expects to be authenticated.
    """
    settings = get_settings()
    if not settings.warm_guard_enabled:
        return True, "guard_off"
    key = (server.id, model)
    now = time.monotonic()
    cd_until = _cooldown.get(key)
    if cd_until is not None:
        if cd_until > now:
            return False, "cooldown"
        _cooldown.pop(key, None)
    if _warm.get(key, 0.0) > now:
        return True, "warm"

    states = await _native_map(server)
    if states is not None:
        state = states.get(model)
        if state == LOADED:
            _confirm(server.id, model, single_model=server.single_model_mode)
            return True, "native_loaded"
        if state == LOADING:
            # The engine is already swapping (external load, or one we triggered that
            # outlived its probe): wait the load out by polling state — probing now
            # would only poke the swap window.
            deadline = time.monotonic() + settings.warm_wait_timeout_s
            interval = max(0.25, settings.warm_state_cache_s)
            while time.monotonic() < deadline:
                await asyncio.sleep(interval)
                states = await _native_map(server)
                if states is not None and states.get(model) == LOADED:
                    _confirm(server.id, model, single_model=server.single_model_mode)
                    log.info("warm_native_warmed", server_id=server.id, model=model)
                    return True, "native_warmed"
            return False, "loading_timeout"
        # state == NOT_LOADED, or the model is absent from the native map: probe.

    return await _probe(server, model, path, probe_body, protocol)
