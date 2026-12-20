"""Conversation residency enforcement (#439 Phase 3): a decision that holds.

#165 shipped the residency planner as an instrument — `decide` answers what a residency window would
have protected and what it would have cost, and the answer rides the log row touching nothing. This
file covers the acting half: the same rule applied at the dispatch boundary, behind two switches —
`conv_residency_enabled` fleet-wide **and** `Server.residency_enabled` per machine. It is per-server
because #438 measured the economics per box: one machine in the reference fleet retained no prefix at
all, so a hold there added waiting and defended nothing, against a 1.97× interruption penalty on
another that retains a prefix and loses it under contention.

Covered, in the order the risk sits:

* **Off is byte-identical.** Neither switch on: the acting path never asks, the planner keeps no
  state, and the enforcement columns stay NULL.
* **The four refusals.** A hold is worth making only where the prefix is real, so the answer names
  which rule stopped it: `resident-below-floor`, `over-capacity`, `window-elapsed`, `price`. A refusal
  is an answer and is recorded as one; only "never asked" stays NULL (#66). Each one says whose
  conversation it measured, because the column is read as an answer to "why was *this caller* not
  held?" (#465) — the floor is the resident's size, and the name now carries the resident in it.
* **The capacity gate in both directions.** A prefix larger than the context window the engine
  reported protects nothing; an engine that reported no window declines nothing, because refusing on
  a guess would be inventing a fact.
* **A slot the machine has free is used, not defended (#896).** The acting path hands the planner
  `spare_slot` — does this arrival have somewhere to go — and a `True` answers `spare-slot` ahead of the
  floor, the capacity gate and the price question. `None` means the queue could not be asked, and an
  unknown is never a no: the answer is the one this rule's absence gave.
* **The starvation floor.** `conv_residency_hold_cap_s` is what a hold can never exceed.
* **The yield rule (#480, as rewritten by #664).** A conversation's run ends when
  `conv_residency_window_s` of unbroken ownership **and** `conv_residency_min_replies` replies
  have both been met — an AND, so the clock alone cannot end a run of one slow exchange and no turn count
  can end a fast one that is still inside its window. Where the clock fires under the floor, the run
  keeps the pair and the waiter is bounded by the owner's turn or grace — never by the ceiling.
* **Waiters are counted, not obeyed (#446, read differently since #664).** The row says which bound
  produced the wait (`residency_wait_bound`) and how many were standing for the pair
  (`residency_pair_waiters`, excluding the owner and the caller asking), and that count no longer shortens
  a run. The invented per-turn re-prefill figure that used to price an unmeasured wait is gone: such a
  wait names its own ceiling.
* **The wait is taken before `acquire_slot`, not inside one.** This is the placement the design rests
  on: a held caller occupies no engine, so a hold cannot manufacture the queue pressure its own cost
  side is measured against. Asserted against a busy single-slot machine, where the two placements
  produce different `queue_wait_ms` — the failure a future refactor would introduce.
* **The ledger can answer the A/B.** `residency_wait_ms` / `residency_saved_ms` /
  `residency_declined_by` distinguish held, admitted-and-asked, and never-asked.
* **#141's direction on the new flag.** An admin may switch residency off on a foreign server and not
  on: a hold spends that owner's other callers' waiting time.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import time
import uuid
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from sqlmodel import select

from buncha_ai.admin.server_authority import reduction_refusal
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app as router_app
from buncha_ai.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    ShareScope,
    User,
)
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.routing.conversation import ConvIdentity
from buncha_ai.routing.log_writer import flush_logs
from buncha_ai.routing.residency import (
    DECLINED_BY,
    DECLINED_BY_LEGACY,
    HOLD_BOUND_BORROWER,
    HOLD_BOUND_CAP,
    HOLD_BOUND_GRACE,
    HOLD_BOUND_TURN,
    HOLD_BOUND_WINDOW,
    HOLD_DECLINED_BELOW_FLOOR,
    HOLD_DECLINED_BORROWER,
    HOLD_DECLINED_CAP_SPENT,
    HOLD_DECLINED_CAPACITY,
    HOLD_DECLINED_CLAIM_EXPIRED,
    HOLD_DECLINED_CONTENDED,
    HOLD_DECLINED_GRACE,
    HOLD_DECLINED_HOLD_CAP,
    HOLD_DECLINED_PRICE,
    HOLD_DECLINED_PRICE_IN_FLIGHT,
    HOLD_DECLINED_RESIDENT_BELOW_FLOOR,
    HOLD_DECLINED_SPARE_SLOT,
    HOLD_DECLINED_TURNS,
    HOLD_DECLINED_WINDOW,
    HOLD_WAIT_BOUNDS,
    ResidencyHold,
    residency_planner,
)
from buncha_ai.routing.scheduler import scheduler_registry
from sim_fleet import admin_id, bare_server, drop_waiters, park_waiter, wait_scheduler

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]

# The context window passed to the planner in tests that are not about the capacity gate. Wide
# enough that a 40,000-character chain is comfortably inside it, so the gate never fires by accident
# in a test about something else.
_CTX_WINDOW = 128_000
# A window narrow enough to put a 40,000-character chain clearly past it at 4 chars/token — the
# capacity gate's own test value.
_SMALL_WINDOW = 4_096
# The slow model's engine-side delay, and the floor above which a chain is residency-sized.
_SLOW_MS = 900
_FLOOR = 1_000

engine_app = FastAPI()


@engine_app.get("/v1/models")
async def _models(request: Request):
    port = request.url.port
    return {"object": "list", "data": [
        {"id": f"chat-{port}", "object": "model", "owned_by": "mock", "context_length": _CTX_WINDOW},
        {"id": f"slow-{port}", "object": "model", "owned_by": "mock", "context_length": _CTX_WINDOW},
        # A model whose engine says nothing about its window: the capacity gate's other half.
        {"id": f"bare-{port}", "object": "model", "owned_by": "mock"},
    ]}


@engine_app.post("/v1/chat/completions")
async def _chat(request: Request):
    body = await request.json()
    model = body.get("model") or ""
    if model.startswith("slow-"):
        await asyncio.sleep(_SLOW_MS / 1000.0)
    return {
        "id": "c", "object": "chat.completion", "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


# --------------------------------------------------------------------------- harness
@contextlib.contextmanager
def _settings(**overrides):
    """Override live settings on the cached instance (restored afterwards)."""
    s = get_settings()
    prev = {k: getattr(s, k) for k in overrides}
    for k, v in overrides.items():
        setattr(s, k, v)
    try:
        yield
    finally:
        for k, v in prev.items():
            setattr(s, k, v)


@contextlib.contextmanager
def _planner(**overrides):
    """Planner state isolated to one test, with the enforcement knobs pinned to given values."""
    residency_planner.clear()
    with _settings(**overrides):
        yield
    residency_planner.clear()


def _conv(conv_id: str, chain_chars: int) -> ConvIdentity:
    return ConvIdentity(conversation_id=conv_id, turn_no=1, prefix_blocks=0, chain_chars=chain_chars)


def _run_turns(turns: int, conv_id: str = "big", chars: int = 40_000, *,
               start: float = 1_000.0, turn_s: float = 1.0, gap_s: float = 1.0,
               ok: bool = True, server: int = 1, model: str = "m") -> float:
    """One conversation taking `turns` back-to-back turns on a pair, and the instant it finished.

    #480's slice is counted in **replies**, so the slice tests need a way to say "this run has had N
    of them" without each test re-writing the dispatch/completion dance. A turn is dispatch then
    completion — `owner_since` therefore stays at `start` across the whole run, which is the point the
    run-of-ownership tests below depend on.
    """
    now = start
    for _ in range(turns):
        residency_planner.note_dispatch(server, model, _conv(conv_id, chars), now=now)
        now += turn_s
        residency_planner.note_completion(server, model, conv_id, ok=ok,
                                          latency_ms=int(turn_s * 1_000), now=now)
        now += gap_s
    return now


def _enforce(**overrides) -> dict:
    """The enforcement knobs with everything else pinned to known values.

    `enforce_ratio` 0 and `credit_turns` 1 are the shipped defaults, so a test that does not name
    them is testing the behaviour an operator gets without tuning anything.
    """
    base = {
        "conv_residency_enabled": True, "conv_shadow_enabled": False,
        "model_evict_shadow_enabled": False,
        "conv_residency_floor_chars": _FLOOR, "conv_residency_window_s": 4,
        # #664's yield rule at the shipped defaults, so a test that does not name them is testing what
        # an operator gets: a run ends when the window above AND this many replies are both met, and the
        # reply cap #480 used to end it early is gone.
        "conv_residency_min_replies": 3,
        "conv_residency_deficit_turns": 0, "conv_residency_hold_cap_s": 300,
        # #632 (#570's ruled owner clause) at the shipped value rather than switched off: the tests in
        # this file hand in no accounts, so the bound cannot apply to any of them, and pinning it to what
        # an operator gets means a predicate that started firing without accounts present would be caught
        # here instead of on a live fleet. The borrower-cap tests name their own values.
        "conv_residency_borrower_cap_s": 20,
        "conv_prefill_ms_per_kchar": 250.0, "conv_residency_enforce_ratio": 0.0,
        "conv_residency_credit_turns": 1.0, "conv_ttl_s": 1_800,
    }
    return {**base, **overrides}


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def _start(app: FastAPI, port: int):
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            return server, task
        await asyncio.sleep(0.05)
    raise RuntimeError(f"server on port {port} failed to start")


async def _shutdown(*pairs) -> None:
    for server, task in pairs:
        if server is not None:
            server.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5)
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass


async def _admin_id() -> int:
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return admin.id


async def _create_key(user_id: int) -> str:
    raw = generate_client_key()
    factory = get_session_factory()
    async with factory() as session:
        session.add(ClientKey(user_id=user_id, name="enforce-key", key_hash=hash_token(raw),
                              key_prefix="sk-lr-test", priority=KeyPriority.medium))
        await session.commit()
    return raw


async def _create_direct_server(owner_id: int, engine_port: int, *, name: str,
                                residency_enabled: bool = False,
                                max_concurrent: int = 1) -> int:
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", share_scope=ShareScope.owner,
            residency_enabled=residency_enabled, max_concurrent=max_concurrent,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    await discover_server(server_id)
    return server_id


async def _send(router_port: int, key: str, model: str, marker: str) -> httpx.Response:
    async with httpx.AsyncClient(timeout=60) as client:
        return await client.post(
            f"http://127.0.0.1:{router_port}/v1/chat/completions",
            json={"model": model, "messages": [{"role": "user", "content": marker}]},
            headers={"authorization": f"Bearer {key}"},
        )


async def _rows(model: str) -> list[RequestLog]:
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        return list((await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model).order_by(RequestLog.id)
        )).all())


# --------------------------------------------------------------------------- off is zero work

def test_enforcement_knobs_are_runtime_tunable():
    from buncha_ai.settings_runtime import RUNTIME_SETTINGS

    assert {"conv_residency_enabled", "conv_residency_enforce_ratio",
            "conv_residency_credit_turns", "conv_residency_window_s",
            "conv_residency_min_replies"} <= set(RUNTIME_SETTINGS)


def test_enforcement_off_never_asks_and_keeps_no_state():
    # Both shadows off and enforcement off: the pair table stays empty, so there is nothing for an
    # acting path to hold on to, and the answer is "not asked" (None) rather than a verdict.
    with _planner(conv_residency_enabled=False, conv_shadow_enabled=False,
                  model_evict_shadow_enabled=False):
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_000.0)
        assert residency_planner._pairs == {}
        assert residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_001.0) is None


def test_the_global_switch_alone_fills_state_but_holds_nothing():
    # Enforcement on, the shadow off: the pair table still fills, because the acting path is the
    # reader a missing row would silently defeat — an operator who switched residency on without the
    # shadow would otherwise get a machine that never holds anything.
    with _planner(**_enforce(conv_shadow_enabled=False)):
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_000.0)
        assert (1, "m") in residency_planner._pairs


# --------------------------------------------------------------------------- the refusals

def test_a_continuation_of_the_resident_is_never_held():
    with _planner(**_enforce()):
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_000.0)
        residency_planner.note_completion(1, "m", "big", ok=True, latency_ms=1_000, now=1_001.0)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("big", 42_000), context_length=_CTX_WINDOW, now=1_002.0)
        assert h is not None
        assert h.wait_ms is None and h.declined_by is None


def test_a_resident_below_the_floor_declines_by_name():
    with _planner(**_enforce()):
        residency_planner.note_dispatch(1, "m", _conv("small", _FLOOR - 1), now=1_000.0)
        residency_planner.note_completion(1, "m", "small", ok=True, latency_ms=500, now=1_001.0)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_002.0)
        assert h is not None and h.wait_ms is None
        assert h.declined_by == HOLD_DECLINED_RESIDENT_BELOW_FLOOR


def test_the_floor_verdict_measures_the_pair_never_the_caller():
    """#465: the floor compares `conv_residency_floor_chars` with the chain *holding* the pair, and
    SPEC-H2 rules that a reason written on this caller's row may not read as a verdict on this caller.

    Measured on the live fleet: 51 of 1,387 residency rows said `below-floor`, and on the 1-slot
    machine #465 drove, a 33,658-character conversation was told its own hold was declined by a floor
    it was nowhere near, because a stranger's 81-character request happened to be resident. So the
    name carries its subject, and two callers on opposite sides of the floor get the same answer from
    the same pair — which is the only way a reader can tell the verdict was never about them.
    """
    with _planner(**_enforce()):
        residency_planner.note_dispatch(1, "m", _conv("small", _FLOOR - 1), now=1_000.0)
        residency_planner.note_completion(1, "m", "small", ok=True, latency_ms=500, now=1_001.0)
        long_chain = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 4 * _FLOOR), context_length=_CTX_WINDOW, now=1_002.0)
        short_chain = residency_planner.hold_before_dispatch(
            1, "m", _conv("tiny", 20), context_length=_CTX_WINDOW, now=1_002.0)
        assert long_chain.declined_by == short_chain.declined_by
        assert long_chain.declined_by == HOLD_DECLINED_RESIDENT_BELOW_FLOOR
        # The retired spellings are vocabulary for reading history, not for writing: nothing in the
        # writable set can produce a reason that reads as a verdict on the arrival's own size, and
        # nothing can produce #480's turn cap or #446's queue ending either (#664).
        assert HOLD_DECLINED_BELOW_FLOOR not in DECLINED_BY
        assert HOLD_DECLINED_TURNS not in DECLINED_BY
        assert HOLD_DECLINED_CONTENDED not in DECLINED_BY
        assert DECLINED_BY_LEGACY == (
            HOLD_DECLINED_BELOW_FLOOR, HOLD_DECLINED_TURNS, HOLD_DECLINED_CONTENDED,
        )


def test_over_the_engine_s_reported_window_declines_by_name():
    # 40,000 canonical characters at 4 chars/token is 10,000 tokens, past even the 1.25x margin on a
    # 4,096-token window. Defending it would hold a machine for a KV state that cannot exist.
    with _planner(**_enforce()):
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_000.0)
        residency_planner.note_completion(1, "m", "big", ok=True, latency_ms=1_000, now=1_001.0)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_SMALL_WINDOW, now=1_002.0)
        assert h is not None and h.wait_ms is None
        assert h.declined_by == HOLD_DECLINED_CAPACITY


def test_an_engine_that_reported_no_window_declines_nothing():
    # Unknown is not "too big". Refusing a hold on a guess would invent a fact the engine never said.
    with _planner(**_enforce()):
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_000.0)
        residency_planner.note_completion(1, "m", "big", ok=True, latency_ms=1_000, now=1_001.0)
        for unknown in (None, 0):
            h = residency_planner.hold_before_dispatch(
                1, "m", _conv("other", 40_000), context_length=unknown, now=1_002.0)
            assert h is not None and h.wait_ms is not None
            assert h.declined_by is None


def test_a_prefix_inside_the_margin_is_protected():
    # The gate wants a clear overshoot: 12,000 characters is 3,000 tokens, under a 4,096 window.
    with _planner(**_enforce()):
        residency_planner.note_dispatch(1, "m", _conv("big", 12_000), now=1_000.0)
        residency_planner.note_completion(1, "m", "big", ok=True, latency_ms=1_000, now=1_001.0)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_SMALL_WINDOW, now=1_002.0)
        assert h is not None and h.wait_ms is not None and h.declined_by is None


def test_an_elapsed_window_declines_and_fair_interleaving_resumes():
    # The clock releases — but only a run #480 has given its floor of replies. Three turns from 1_000
    # clear the shipped 3-reply floor, so at 1_004 a 1 s window that fired at 1_001 is the whole story.
    with _planner(**_enforce(conv_residency_window_s=1)):
        _run_turns(3)
        # 1 s horizon from 1_000; three replies in, and nothing further extends it.
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_004.0)
        assert h is not None and h.wait_ms is None
        assert h.declined_by == HOLD_DECLINED_WINDOW


def test_the_price_gate_refuses_only_when_it_is_asked_to():
    # 40,000 characters prices at 10,000 ms of avoided prefill. The horizon is 10 s from the resident's
    # last completion, so at t+1 s of that the hold is 9,000 ms left plus the resident's 1,000 ms
    # in-flight turn = 10,000 ms of wait. Ratio 2.0 demands 10,000 >= 2 x 10,000, and that fails.
    overrides = _enforce(conv_residency_enforce_ratio=2.0, conv_residency_window_s=10)
    with _planner(**overrides):
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_000.0)
        residency_planner.note_completion(1, "m", "big", ok=True, latency_ms=1_000, now=1_001.0)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_002.0)
        assert h is not None
        assert h.saved_ms == 10_000
        assert h.wait_ms is None and h.declined_by == HOLD_DECLINED_PRICE
        assert h.interrupt_id == "big"  # the row still names who it would have protected

    # The same traffic at ratio 0: eligibility alone decides, which is the shipped default. #438
    # measured a fixed 2.0 to be unreachable on a decode-dominated fleet, so the constant used to
    # return this verdict before the traffic had been looked at.
    with _planner(**_enforce(conv_residency_enforce_ratio=0.0)):
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_000.0)
        residency_planner.note_completion(1, "m", "big", ok=True, latency_ms=1_000, now=1_001.0)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_002.0)
        assert h is not None and h.wait_ms is not None and h.declined_by is None


def test_credit_turns_moves_the_price_verdict():
    # Crediting the horizon's turns rather than one re-prefill compares like with like, and is what
    # makes the ratio above meaningful instead of pricing a three-turn cost against a one-turn gain.
    with _planner(**_enforce(conv_residency_enforce_ratio=2.0, conv_residency_window_s=10,
                             conv_residency_credit_turns=3.0)):
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_000.0)
        residency_planner.note_completion(1, "m", "big", ok=True, latency_ms=1_000, now=1_001.0)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_002.0)
        assert h is not None
        assert h.saved_ms == 30_000
        assert h.wait_ms is not None and h.declined_by is None


def test_the_hold_cap_is_the_starvation_floor():
    # A resident still generating, behind an ownership window nobody could ask a caller to wait out:
    # the cap is what bounds it, and it bounds it exactly. No mid-turn preemption happens here — the
    # wait is bounded, the resident's message is never cut off.
    with _planner(**_enforce(conv_residency_window_s=600)):
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_000.0)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_002.0)
        assert h is not None and h.wait_ms == 300_000

    # The same conversation one turn later, having finished: the wait is now the grace, and reaching
    # the ceiling at all is the defect #441 is about. Measured on the live fleet, every hold was a
    # ceiling hold, because the hold was priced from the resident's turn cost rather than from what
    # was actually still in flight.
    with _planner(**_enforce(conv_residency_window_s=600, conv_residency_grace_s=5)):
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_000.0)
        residency_planner.note_completion(1, "m", "big", ok=True, latency_ms=1_000, now=1_001.0)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_002.0)
        assert h is not None and h.wait_ms == 4_000


def test_a_finished_resident_holds_only_across_its_grace():
    """#441's half-rule: the machine is defended while a turn runs and while its owner thinks.

    Not #165's horizon, and that is the point of the difference: a conversation that has answered and
    gone quiet was defending a cache nobody had come to collect, and the arrival in front of it paid
    for that defence in full.
    """
    with _planner(**_enforce(conv_residency_window_s=10, conv_residency_grace_s=4)):
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_000.0)
        residency_planner.note_completion(1, "m", "big", ok=True, latency_ms=1_000, now=1_001.0)
        # Grace runs to 1_005, so an arrival at 1_002 waits its remainder — nothing else.
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_002.0)
        assert h is not None and h.wait_ms == 3_000 and h.declined_by is None

        # At the boundary the claim is spent, and the row says which rule spent it. `grace-elapsed`
        # stays a different answer from `window-elapsed`, because an operator reading a machine that
        # never holds wants to know whether its conversations are too quiet or too long-running.
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_005.0)
        assert h is not None and h.wait_ms is None and h.declined_by == HOLD_DECLINED_GRACE


def test_the_ownership_window_is_absolute_across_turns():
    """One conversation owning a machine is bounded from when it *took* the machine, not per turn.

    A busy agent renews its grace on every arrival, which under a per-turn clock means it never yields
    and every other conversation on that pair waits forever in instalments. `owner_since` is what makes
    the residency window a guarantee rather than a resetting suggestion.
    """
    with _planner(**_enforce(conv_residency_window_s=10, conv_residency_grace_s=8)):
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_000.0)
        residency_planner.note_completion(1, "m", "big", ok=True, latency_ms=1_000, now=1_001.0)
        # The resident comes back and takes the pair again: a new turn, the same run of ownership.
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_005.0)
        residency_planner.note_completion(1, "m", "big", ok=True, latency_ms=1_000, now=1_006.0)

        # Inside the run, grace governs — clamped to the ownership boundary, which is the earlier of
        # the two here: grace would run to 1_014, the run of ownership ends at 1_010.
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_007.0)
        assert h is not None and h.wait_ms == 3_000

        # One more turn, because #480 says a run is not taken away before its floor of three replies.
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_007.0)
        residency_planner.note_completion(1, "m", "big", ok=True, latency_ms=1_000, now=1_008.0)

        # Past the window the run is over whatever the grace says — and the grace has four seconds of
        # claim left at 1_010.5, so it is the ceiling that answers here. A clock that reset per turn
        # would have treated this as a conversation that had just finished and held the caller again.
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_010.5)
        assert h is not None and h.wait_ms is None and h.declined_by == HOLD_DECLINED_WINDOW


def test_an_owner_past_its_window_is_not_defended_while_it_generates():
    """#446: the window has to bind the owner, and bind it while its turn is still running.

    `test_the_ownership_window_is_absolute_across_turns` proves the clock does not reset. It does not
    prove the ceiling *releases*, and on the live fleet it did not: every release branch sits between
    the owner's turns, and an agent loop dispatches its next turn at the instant its last one completes
    (88 of 88 gaps under 2 s, median about zero), so an arrival never saw one. The in-flight branch
    answered with the 300 s cap once the run was past its boundary, which made a late waiter pay more
    than an early one — the fleet's waits split into eight at 60–80 s and thirteen at 84–294 s, three
    of them at the ceiling, while one conversation held the pair for 148 s of a 60 s setting.
    """
    with _planner(**_enforce(conv_residency_window_s=10, conv_residency_grace_s=8)):
        # Three replies inside the window first: #480 says a run is not taken away before its floor, so
        # a test of "the boundary binds mid-turn" has to start from a run that has earned the boundary.
        _run_turns(3, "busy", start=1_000.0, turn_s=1.0, gap_s=0.2)
        # The owner takes a fourth turn and is still generating when the arrival appears.
        residency_planner.note_dispatch(1, "m", _conv("busy", 40_000), now=1_005.0)
        # Inside the run: held, for the remainder of the boundary and nothing more.
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_005.0)
        assert h is not None and h.wait_ms == 5_000 and h.declined_by is None

        # At the boundary, with the owner's turn still in flight and no completion recorded: the pair
        # is no longer defended *for* it. Declining is not preemption — the turn runs to its end — it
        # moves the arrival to the scheduler's queue, where it sits ahead of the owner's next turn.
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_010.0)
        assert h is not None and h.wait_ms is None and h.declined_by == HOLD_DECLINED_WINDOW

        # And renewing does not re-arm it. The owner takes another turn; `owner_since` survives, so the
        # next arrival is told the same thing. A ceiling an active conversation could renew past was
        # what let 148 s happen on a 60 s machine.
        residency_planner.note_dispatch(1, "m", _conv("busy", 42_000), now=1_011.0)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_012.0)
        assert h is not None and h.wait_ms is None and h.declined_by == HOLD_DECLINED_WINDOW


def test_a_turn_estimate_survives_the_resident_s_next_turn():
    """#441's root cause, held in place: `note_dispatch` must not wipe what the last turn measured.

    Replacing the resident every turn reset its turn EMA to nothing, so the acting path priced the
    resident's turn as a full re-prefill of its chain — 146 s for a 584 KB one at the shipped rate —
    and that figure inflated every hold to the ceiling. The EMA no longer feeds the acting path at
    all, but #165's shadow and #344's eviction price still read it, and a shadow that quietly loses
    its samples reports a verdict nobody measured.
    """
    with _planner(**_enforce()):
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_000.0)
        residency_planner.note_completion(1, "m", "big", ok=True, latency_ms=4_000, now=1_004.0)
        residency_planner.note_dispatch(1, "m", _conv("big", 42_000), now=1_010.0)
        resident = residency_planner._pairs[(1, "m")].resident
        assert resident.turn_ms == 4_000  # the sample survived the turn boundary
        assert resident.owner_since == 1_000.0  # and so did the run of ownership
        assert resident.chain_chars == 42_000  # while the chain itself keeps being refreshed


def test_a_completion_that_never_arrives_leaves_the_pair_claimable():
    """A request that dies mid-flight must not leave a machine unclaimable behind it.

    `finished_at` is only written by the completion path, so a client abort or an engine error leaves
    the resident looking permanently in flight. The acting path never lets anyone wait past the cap
    anyway, so a flag older than the cap is treated as spent rather than trusted.
    """
    with _planner(**_enforce(conv_residency_window_s=60)):
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_000.0)
        # One second in: the flag is fresh, so the arrival waits behind the turn in flight.
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_001.0)
        assert h is not None and h.wait_ms is not None and h.declined_by is None
        # Past the cap with no completion recorded: nobody can be held for it, and nobody is. Named
        # apart from `grace-elapsed` because the two mean different things to the operator reading the
        # machine — one is a conversation that finished and left, the other is a turn that never
        # reported anything, which is worth knowing about.
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_301.0)
        assert h is not None and h.wait_ms is None
        assert h.declined_by == HOLD_DECLINED_CAP_SPENT


# ------------------------------------------------------------------- the yield rule (#480, #664)

def test_a_fast_run_keeps_its_window_and_no_turn_count_cuts_it_short():
    """No upper bound on turns (#664): *20 replies in 60 seconds* is a run, not a monopolist.

    #480 read a fast conversation as the shape a clock cannot bound — 24 h of `scripts/queue_guard.py`
    found one holding a 1-slot machine for 112 consecutive replies — and ended it at a reply count. The
    maintainer's answer on #664 is that the ceiling on what one run may claim is engine **time**, and the
    turn count inside it is not the router's business: *"if you can get 20 replies in 60 seconds, good for
    you. You still got the 60 seconds."* So twelve replies in 24 s of a 60 s window hold the pair exactly
    as one reply would, and the run ends at the window with `window-elapsed` — the only ending a turn
    count can now produce is the clock's, and `turns-elapsed` is never written again.
    """
    with _planner(**_enforce(conv_residency_window_s=60, conv_residency_grace_s=8,
                             conv_residency_min_replies=3)):
        _run_turns(12, start=1_000.0)  # 12 replies, 24 s of the 60 s window used
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_025.0)
        assert h is not None and h.declined_by is None, \
            "12 replies is not a reason to release a pair inside its window"
        # The last reply completed at 1_023 and the grace is 8 s, so the wait is the think-gap — the
        # claim is live, and bounded by what is actually in front of the caller.
        assert h.wait_ms == 6_000 and h.bound_by == HOLD_BOUND_GRACE

        # Keep going, and it is the clock that ends it — at 65 s of ownership, not at a turn count.
        _run_turns(20, start=1_025.0)  # 32 replies in total, 65 s of ownership
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_066.0)
        assert h is not None and h.wait_ms is None
        assert h.declined_by == HOLD_DECLINED_WINDOW


def test_the_maintainer_s_example_holds_a_run_its_clock_ran_out_on_until_it_has_its_turns():
    """The example #664 was written from, at the shipped numbers: 3 turns, 180 s, no early yield.

    *"if it took 180 seconds to have 3 turns, it still got its 3 turns in before yielding."* This is the
    AND read the other way from `test_floor_zero_lets_either_half_end_a_run_at_once`: the clock is the
    half that fires first on a slow machine, and the floor is what refuses to let it end the run. On the
    live fleet that is the common case rather than the corner — one pair measured a median reply of
    75.6 s, so 95 % of its runs pass 60 s on their first turn (#480's own numbers).
    """
    with _planner(**_enforce(conv_residency_window_s=60, conv_residency_grace_s=10,
                             conv_residency_min_replies=3)):
        _run_turns(1, start=1_000.0, turn_s=60, gap_s=0.5)  # 1 reply, 60.5 s owned
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_061.0)
        assert h is not None and h.declined_by is None, \
            "one exchange is not a run, whatever the clock says"
        assert h.bound_by == HOLD_BOUND_GRACE

        _run_turns(1, start=1_061.0, turn_s=60, gap_s=0.5)  # 2 replies, 121.5 s owned
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_122.0)
        assert h is not None and h.declined_by is None, "two exchanges is still under the floor"

        # The third reply lands at 181.5 s: both halves are met, and the run yields on the clock.
        _run_turns(1, start=1_122.0, turn_s=60, gap_s=0.5)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_183.0)
        assert h is not None and h.wait_ms is None
        assert h.declined_by == HOLD_DECLINED_WINDOW


def test_the_reply_floor_keeps_a_short_run_open_and_bounds_the_waiter_by_the_grace():
    """A clock that fires under the floor is not a release.

    The window here is 1 s and the floor is 3, so the run has its boundary and is not allowed to end:
    *never before 3 replies* is the ruling's minimum, and the live read is what it is for — 291 runs in
    the 24 h read of `scripts/queue_guard.py` (to 2026-11-26 07:31 UTC) passed 60 s without reaching 3
    replies. The claim stays, and the waiting conversation is bounded by what is actually in front of it
    (the owner's remaining grace), not by a window number that has already expired and not by the fleet's
    ceiling. Once the floor is met the same clock is a release: a minimum is not a new ceiling.
    """
    with _planner(**_enforce(conv_residency_window_s=1, conv_residency_grace_s=8,
                             conv_residency_min_replies=3)):
        _run_turns(1, start=1_000.0)  # one reply at 1_001: clock fired, floor not reached
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_002.0)
        assert h is not None and h.declined_by is None
        assert h.wait_ms == 7_000, "the floor's waiter should be bounded by the grace, not the cap"
        # Once the run has its floor, the same boundary is a release: a floor is a minimum, not a new
        # ceiling, and a fourth conversation must not queue behind a run the rule has already ended.
        _run_turns(2, start=1_002.0)  # replies at 1_003 and 1_005: the floor is met
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_006.0)
        assert h is not None and h.wait_ms is None
        assert h.declined_by == HOLD_DECLINED_WINDOW, "the clock is the only boundary this rule has"


def test_a_floor_held_run_bounds_its_waiter_by_a_measured_turn_or_names_its_ceiling():
    """The same ruling read mid-message, where there is no grace to count down.

    The honest bound here is the resident's own turn — **as measured**. What must never happen is the
    floor answering with `conv_residency_hold_cap_s` as though it were a turn, and since #446 it also
    must not answer with a re-prefill of the resident's chain dressed up as one: #441 found exactly
    that substitution pinning 22 holds in 24 h to the 300 s ceiling on the live fleet, a 584 KB chain
    pricing its own turn at 146 s. Where the router has no turn measurement for this conversation, the
    row now says `hold-cap` — "nothing I measured bounds this, only the caller's ceiling does" — which
    is the same wait figure the old estimate collapsed to, but readable instead of mistaken for a
    quantity.
    """
    with _planner(**_enforce(conv_residency_window_s=1, conv_residency_grace_s=8,
                             conv_residency_min_replies=3)):
        # Measured: one 1,000 ms turn gives the planner an EMA, and the owner's next turn is in flight.
        # The window is 1 s so the clock has fired and the floor is the only thing holding the claim:
        # that floor branch is the one that has to answer with a measured turn.
        _run_turns(1, start=1_000.0)
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_002.0)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_003.0)
        assert h is not None and h.declined_by is None and h.wait_ms == 1_000
        assert h.bound_by == HOLD_BOUND_TURN
        assert h.pair_waiters == 0

    with _planner(**_enforce(conv_residency_window_s=1, conv_residency_grace_s=8,
                             conv_residency_min_replies=3)):
        # Unmeasured: no reply has completed, so the router knows nothing about this conversation's turn
        # length. 40,000 characters at the shipped 250 ms/kchar would have called that 10,000 ms — an
        # estimate of a *prefill* handed back as a *turn*, which is the substitution #446 removes. The
        # wait is the caller's ceiling, and `hold-cap` is what tells a reader it was never a measurement.
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_000.0)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_002.0)
        assert h is not None and h.declined_by is None
        assert h.wait_ms == 300_000, "no measurement in front of it: the caller's own ceiling"
        assert h.bound_by == HOLD_BOUND_CAP


# ------------------------------------------------- waiters are counted, and they hold nothing (#446)
def test_a_waiting_conversation_does_not_end_the_run_it_stands_behind():
    """#664 reverses #446: a queue is recorded, and it does not move the boundary.

    Window 60 s, floor 3, and the run has had its 3 replies in 6 s — floor met, window intact. Before
    #664 this was the shape where one waiter changed the answer: the claim ended at the floor the instant
    the queue appeared and the arrival was told `pair-contended`. Now both asks get the same hold,
    bounded by the owner's remaining grace, and the only thing that differs between them is the count on
    the row — which is still worth having, because it is how a reader tells a 6 s hold that stood between
    the machine and a queue from one that stood between it and nobody.
    """
    with _planner(**_enforce(conv_residency_window_s=60, conv_residency_grace_s=8,
                             conv_residency_min_replies=3)):
        _run_turns(3, start=1_000.0)  # 3 replies at 1 s each with 1 s gaps: floor met, window intact
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_007.0)
        # The last reply completed at 1_005 and the grace is 8 s, so 6 s of the owner's think-gap is
        # what stands between this caller and the pair.
        assert h is not None and h.wait_ms == 6_000
        assert h.bound_by == HOLD_BOUND_GRACE
        assert h.pair_waiters == 0, "asked with an empty line: the row says so, not NULL"

        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW,
            pair_waiters=1, now=1_007.0)
        assert h is not None and h.wait_ms == 6_000 and h.declined_by is None, \
            "#664: a waiter does not end a run that has not reached its window"
        assert h.pair_waiters == 1, "the count is echoed on the answer even though it bound nothing"


def test_contention_does_not_shorten_a_run_the_floor_says_keeps_the_pair():
    """The floor is unchanged by the queue: nobody yields below it, waiters or not.

    One reply against a floor of 3 is a run the ruling says must not be cut off, and five other
    conversations wanting the machine does not change that. What the count does is appear on the answer,
    so a reader of a 7-second wait can see it was paid for a claim that had not yet earned its floor,
    rather than guessing at a queue the row never recorded.
    """
    with _planner(**_enforce(conv_residency_window_s=60, conv_residency_grace_s=8,
                             conv_residency_min_replies=3)):
        _run_turns(1, start=1_000.0)  # one reply: floor not reached
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW,
            pair_waiters=5, now=1_002.0)
        assert h is not None and h.declined_by is None, "under the floor, the claim stands"
        assert h.wait_ms == 7_000 and h.bound_by == HOLD_BOUND_GRACE
        assert h.pair_waiters == 5


def test_a_run_past_its_window_yields_with_or_without_a_queue_and_is_named_by_the_clock():
    """The one ending this rule writes, in both populations.

    Past the window with its floor met, the run yields whether or not anybody is standing for the pair —
    #664 removed the case where the queue was the earlier news. What stays distinguishable is on the row
    rather than in the ending: `residency_pair_waiters` says whether there was a line, and the builds
    between #480 and #664 could write `turns-elapsed` or `pair-contended` here instead, which is history
    a reader of an old ledger should still be able to read (`DECLINED_BY_LEGACY`).
    """
    with _planner(**_enforce(conv_residency_window_s=2, conv_residency_grace_s=8,
                             conv_residency_min_replies=3)):
        _run_turns(3, start=1_000.0)  # 6 s of ownership against a 2 s window, 3 replies
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_007.0)
        assert h is not None and h.wait_ms is None
        assert h.declined_by == HOLD_DECLINED_WINDOW
        assert h.pair_waiters == 0

        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW,
            pair_waiters=3, now=1_007.0)
        assert h is not None and h.wait_ms is None
        assert h.declined_by == HOLD_DECLINED_WINDOW, "the clock is the ending whichever line is behind it"
        assert h.pair_waiters == 3


def test_a_finished_run_does_not_re_take_a_pair_somebody_is_waiting_for():
    """#624 step 2 (Option A): the boundary ends the claim, not only the stranger's hold.

    #624's read of a residency box was 99 replies over 847 s answered 98 times "nothing owed": the
    boundary verdict landed on the stranger that happened to arrive, and the owner's own next turn was
    waved through by the continuation branch before any rule about its run was read. So this is the
    ruling's event: the caller *is* the resident, its run has spent `conv_residency_window_s` **and**
    `conv_residency_min_replies` exactly as #664 rules them, and another conversation is standing for
    the pair. The answer is `claim-expired`, the claim is deregistered, and the conversation re-enters
    as a fresh claim — `owner_since` and `run_replies` are its own from the next dispatch, which is the
    "does it inherit what it had?" half of #624's sub-question answered as "no".
    """
    with _planner(**_enforce(conv_residency_window_s=2, conv_residency_grace_s=8,
                             conv_residency_min_replies=3)):
        _run_turns(3, start=1_000.0)  # 7 s of ownership against a 2 s window, 3 replies
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("big", 40_000), context_length=_CTX_WINDOW, pair_waiters=1, now=1_007.0)
        assert h is not None and h.wait_ms is None
        assert h.declined_by == HOLD_DECLINED_CLAIM_EXPIRED, (
            "a run at its boundary is still answered 'nothing owed': this is the branch #624 measured "
            "as 98 continuations in a row, and Option A rules it a claim expiry")
        assert h.pair_waiters == 1, "the answer has to say it fired because somebody was waiting"

        # The pair has no resident now. Both the owner and a stranger are answered as an empty pair —
        # `holder_same_account` NULL is the "nobody is holding this" answer (#66), which is what tells a
        # row apart from the continuation answer the same call gave a second ago.
        for conv_id in ("big", "other"):
            again = residency_planner.hold_before_dispatch(
                1, "m", _conv(conv_id, 40_000), context_length=_CTX_WINDOW, pair_waiters=1,
                now=1_007.5)
            assert again is not None and again.declined_by is None
            assert again.holder_same_account is None, (
                f"{conv_id} is still treated as this pair's resident after the expiry: 'freed' has to "
                "mean the claim is gone, which is the sub-question Option A answered")

        # And it comes back as a new run, not as the old one's remainder: the first stranger ask after
        # the next dispatch owes a hold again, bounded by the fresh window.
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_008.0)
        fresh = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_008.5)
        assert fresh is not None and fresh.wait_ms is not None, (
            "the re-entered run defends nothing, so an expiry costs a conversation its claim twice")
        assert fresh.bound_by == HOLD_BOUND_WINDOW, (
            f"the fresh run's hold is bounded by {fresh.bound_by!r}: an inherited `owner_since` would "
            "report the old run's remaining window here")


def test_a_claim_expires_only_when_somebody_is_actually_waiting():
    """¶3 of the ruling: *"the expiry only fires when someone is genuinely waiting"*.

    An uncontested expiry would erase a warm claim to hand the pair to nobody, which is the cost #441
    was built to stop and no ruling asked for. So the same finished run, asked with the line empty, is
    answered exactly as it was before #624: the continuation goes through, and the claim still stands —
    proven by the stranger that asks next being answered by the clock (`window-elapsed`), which is the
    answer an empty pair could not give. That is also why `window-elapsed` keeps its meaning: this new
    event happens on the owner's rows, never on the stranger's.
    """
    with _planner(**_enforce(conv_residency_window_s=2, conv_residency_grace_s=8,
                             conv_residency_min_replies=3)):
        _run_turns(3, start=1_000.0)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("big", 40_000), context_length=_CTX_WINDOW, pair_waiters=0, now=1_007.0)
        assert h is not None and h.declined_by is None and h.wait_ms is None, (
            "with nobody waiting the owner's next turn is an ordinary continuation, as #624's own "
            "measurement said it was")
        stranger = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_007.1)
        assert stranger is not None and stranger.declined_by == HOLD_DECLINED_WINDOW, (
            "the resident's claim survived its own uncontested ask, but the clock's name for it moved: "
            "`window-elapsed` is #446's instrument and #624 does not take it away")


def test_a_claim_expires_only_when_the_run_is_over():
    """Neither half of #664's pair is optional, so a waiting line cannot end a run early.

    This is the difference between #624 and `pair-contended`, the value #664 retired for ending a run
    *because* somebody knocked. Two shapes, one with the clock fired and the reply floor unmet and one
    with the floor earned inside the window: in both, the owner continues, and in both a stranger is
    still held for the pair rather than told the pair is free.
    """
    with _planner(**_enforce(conv_residency_window_s=2, conv_residency_grace_s=8,
                             conv_residency_min_replies=3)):
        _run_turns(2, start=1_000.0)  # clock fired at 2 s, only 2 of 3 replies
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("big", 40_000), context_length=_CTX_WINDOW, pair_waiters=4, now=1_004.0)
        assert h is not None and h.declined_by is None, (
            "a run below its reply floor gave the pair up to a queue — #664 rules the floor in, not "
            "as a courtesy")
        held = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_004.1)
        assert held is not None and held.wait_ms is not None, (
            "the pair a run has not finished defending was left undefended")

    with _planner(**_enforce(conv_residency_window_s=60, conv_residency_grace_s=8,
                             conv_residency_min_replies=3)):
        _run_turns(3, start=1_000.0)  # 3 replies, 6 s of a 60 s window
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("big", 40_000), context_length=_CTX_WINDOW, pair_waiters=4, now=1_006.0)
        assert h is not None and h.declined_by is None, (
            "a run inside its window gave the pair up to a queue: the window is the boundary #664 "
            "ruled, and a waiter does not move it")
        held = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_006.1)
        assert held is not None and held.wait_ms is not None and held.declined_by is None, (
            f"a stranger was answered {held.declined_by!r} against a run inside its window")


def test_the_count_on_an_answer_is_the_count_it_was_given_and_nothing_before_it():
    """The echo has to distinguish "asked, nobody waiting" from "never got as far as asking" (#66).

    `pair_waiters` is the fact #446's whole reading rests on, so a wrong NULL would hide a queue and a
    wrong 0 would invent an empty one. The answers that stop before the contention question — nothing
    resident, the resident's own continuation, a resident too small to defend, a prefix that cannot fit
    the reported window — carry NULL, because the count was never taken. `0` is reserved for an answer
    that did take it and found the line empty, which is the answer that justifies a full-slice hold.
    """
    with _planner(**_enforce(conv_residency_window_s=60, conv_residency_grace_s=8)):
        # Nothing resident: the question was never reached.
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, pair_waiters=4, now=1_000.0)
        assert h is not None and h.wait_ms is None and h.declined_by is None
        assert h.pair_waiters is None

        # A resident below the floor: refused before the count mattered, however long the line is.
        _run_turns(1, "big", chars=10, start=1_000.0)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, pair_waiters=4, now=1_003.0)
        assert h is not None and h.declined_by == HOLD_DECLINED_RESIDENT_BELOW_FLOOR
        assert h.pair_waiters is None

        # The resident's own next turn: a continuation is not contention with itself.
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("big", 40_000), context_length=_CTX_WINDOW, pair_waiters=4, now=1_004.0)
        assert h is not None and h.wait_ms is None and h.declined_by is None
        assert h.pair_waiters is None


def test_the_planner_can_say_who_holds_a_pair():
    """`resident_conv` is the one fact the acting path needs to ask the queue its #446 question.

    The acting path must not count the pair's own owner as a waiter being starved by that same owner —
    an agent loop's next turn is the traffic residency exists to serve — and the queue has no idea who
    holds anything. So the planner exposes exactly this, and no more: the id, or None when there is no
    resident worth waiting behind, including for a pair whose cache `#165`'s idle expiry says is gone.
    """
    with _planner(**_enforce(conv_ttl_s=1_800)):
        assert residency_planner.resident_conv(1, "m", now=1_000.0) is None, \
            "nothing resident, nothing to exclude"
        _run_turns(1, "big", start=1_000.0)  # last completion at 1_001
        assert residency_planner.resident_conv(1, "m", now=1_002.0) == "big"
        # The other half, one idle-expiry later: a pair whose cache is gone is not a resident for either
        # question. Excluding a conversation the planner has already forgotten would be excluding nobody,
        # and the count would read "the owner is waiting on itself" for a machine anybody may take.
        assert residency_planner.resident_conv(1, "m", now=1_002.0 + 1_801.0) is None
        assert residency_planner.resident_conv(1, "m", now=1_002.0 + 1_802.0) is None


async def test_the_contention_count_is_this_machines_line_less_the_owner_and_the_asker():
    """#446's count is a queue fact, and two of the people standing there must not be in it.

    The ruling says contention ends a claim, so the number has to be able to answer **0**: a long hold
    with nobody behind it is the mechanism working, and a count that could not say so would read every
    cap-length hold as the fault. Two exclusions make that true, and each is a different mistake if
    left in:

    * the pair's **own owner**, waiting for its next turn, is not contention with itself. An agent loop
      queues behind its own generation constantly, so counting it would have the rule fire against
      exactly the traffic residency exists to serve;
    * the **caller asking** is not contention either — it is the same request the question is about, and
      including it makes every held row read at least 1.

    The waiters are parked for real (`acquire_slot`, a queue entry, a future) rather than hand-built,
    because this is the population the acting path will read under load. A waiter with no conversation
    identity is counted as somebody else: it is a live request for this model on this machine, and not
    counting it would hide contention from the traffic that most needs the yield.
    """
    uid = uuid.uuid4().hex[:8]
    admin = await admin_id()
    server = await bare_server(admin, f"spech1-{uid}", max_concurrent=1)
    sched = scheduler_registry.get(server)
    assert sched.try_acquire("m"), "the slot must be busy so every arrival queues"
    try:
        owner_next = await park_waiter(server, user_id=admin, rank=5, tag="owner-next", model="m",
                                       conv_id="owner")
        stranger = await park_waiter(server, user_id=2, rank=6, tag="stranger", model="m",
                                     conv_id="stranger")
        keyless = await park_waiter(server, user_id=None, rank=9, tag="keyless", model="m")
        asker = await park_waiter(server, user_id=2, rank=7, tag="asker", model="m", conv_id="asker")
        await wait_scheduler(server.id, lambda s: s.queued == 4, message="four waiters parked")

        # The population first: everyone standing for this machine and model, nobody excluded.
        assert sched.pair_waiters("m", exclude=frozenset()) == 4
        # The acting path's question — the caller's own id, plus the conversation the planner says holds
        # the pair. Both leave, and the two that remain are real contention.
        assert sched.pair_waiters("m", exclude=frozenset({"owner", "asker"})) == 2, (
            "#446: counting the owner's next turn or the caller itself leaves no held row able to read "
            "0, which is the whole point of the column — telling a cap-length hold with a queue behind "
            "it from one with nobody behind it")
        # A conversation with no identity is still somebody: excluded only when named.
        assert sched.pair_waiters("m", exclude=frozenset({"owner", "stranger", "asker"})) == 1
        # And a pair nothing is standing for has no contention, whichever ids are excluded.
        assert sched.pair_waiters("other-model", exclude=frozenset()) == 0
        await drop_waiters(owner_next, stranger, keyless, asker)
    finally:
        scheduler_registry.drop(server.id)


def test_the_slice_counts_turns_that_reached_the_engine_not_only_answers():
    """A run that answered nobody is not a run worth defending.

    Attempts are what the slice counts, which is the ledger's own unit and the residency clock's
    (#441): a turn that errored still used the engine and re-warmed the prefix the hold defends.
    Counting only served turns would let a conversation whose every call fails sit inside the reply
    floor forever — holding a machine that is producing nothing, which is the exact shape #438's first
    enforcement run was written against.
    """
    with _planner(**_enforce(conv_residency_window_s=2, conv_residency_grace_s=8,
                             conv_residency_min_replies=3)):
        _run_turns(3, start=1_000.0, ok=False)  # three failed attempts, no EMA sample
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_006.0)
        assert h is not None and h.wait_ms is None
        assert h.declined_by == HOLD_DECLINED_WINDOW


def test_floor_zero_leaves_the_clock_alone_to_end_a_run():
    """The floor is a setting, not a code path: at 0 the yield is the clock on its own.

    Worth pinning because #441's guarantee — an owner that leaves no gap between its turns still yields
    at its window — is the whole rule at floor 0, and an operator who finds the minimum too generous for
    their traffic should get that shape back without a code change. #664's AND needs a floor to talk
    about, so this is the one setting that turns half of it off.
    """
    with _planner(**_enforce(conv_residency_window_s=1, conv_residency_min_replies=0)):
        _run_turns(1, start=1_000.0)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_003.0)
        assert h is not None and h.wait_ms is None
        assert h.declined_by == HOLD_DECLINED_WINDOW


def test_a_new_owner_starts_its_own_slice_rather_than_inheriting_the_last_one_s():
    """The bound is on one conversation's run, not on the pair's history.

    A's run ends at the window; B then takes the pair and is immediately inside its own window again, so
    B's first exchange is protected even though this machine has already served a full run. Counting on
    the pair instead of the conversation would have the window eat a newcomer's turns the moment the
    fleet got busy — the opposite of the rotation #472 asked for.
    """
    with _planner(**_enforce(conv_residency_window_s=2, conv_residency_grace_s=8,
                             conv_residency_min_replies=3)):
        _run_turns(3, "a", start=1_000.0)  # 6 s of ownership against a 2 s window, floor met
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("b", 40_000), context_length=_CTX_WINDOW, now=1_006.0)
        assert h is not None and h.wait_ms is None
        assert h.declined_by == HOLD_DECLINED_WINDOW
        # B takes the pair, one reply in: its own clock, its own floor. 1 s of its 2 s window is left,
        # and that remainder — not A's exhausted window, and not the 8 s of grace — is what bounds the
        # wait, which is the proof that the clock restarted with the newcomer.
        _run_turns(1, "b", start=1_006.0)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_007.0)
        assert h is not None and h.declined_by is None
        assert h.wait_ms == 1_000 and h.bound_by == HOLD_BOUND_WINDOW, \
            "B is 1 s into its own window, not into A's"


# --------------------------------------------------------------------------- the hold's clock

def test_a_hold_abandons_when_the_caller_leaves():
    from buncha_ai.proxy.router import _await_residency_hold

    async def _already_gone() -> bool:
        return True

    async def _go():
        return await _await_residency_hold(
            lambda: ResidencyHold(5_000, None, None, None),
            cap_ms=300_000, disconnect_check=_already_gone)

    # The caller was gone before the first slice: the hold costs nothing, and the ledger records the
    # 0 it actually spent rather than the 5,000 ms someone asked for. Leaving is not a decline of
    # anything, so no reason rides the row (#473 item 2: only the ceiling writes one).
    held = asyncio.run(_go())
    assert held.waited_ms == 0
    assert held.ended_by is None


def test_a_hold_measures_what_it_actually_waited():
    """#441's release path: what the caller spent is on the row, not what the first answer proposed.

    The first version asked once and slept the figure it was given, so a caller whose resident's grace
    ran out two seconds in, or whose turn completed, still paid the whole planned wait. The loop now
    re-asks in slices, so an early release is early — and the number written down is the time the
    caller really waited.
    """
    from buncha_ai.proxy.router import _await_residency_hold

    asks = {"n": 0}

    def _ask() -> ResidencyHold | None:
        asks["n"] += 1
        if asks["n"] < 3:
            return ResidencyHold(5_000, None, None, None)  # still claimed
        return ResidencyHold(None, None, None, HOLD_DECLINED_GRACE)  # the pair freed

    async def _go():
        start = time.monotonic()
        held = await _await_residency_hold(_ask, cap_ms=300_000, disconnect_check=None)
        return held, asks["n"], time.monotonic() - start

    held, asked, elapsed = asyncio.run(_go())
    assert asked >= 3, "the hold did not re-ask, so an early release cannot happen"
    assert held.waited_ms < 1_000, (
        f"the caller slept the planned wait, not the one it spent: {held.waited_ms} ms")
    assert 0.4 <= elapsed < 1.2
    # The pair freed, which is not a decline: the reason column stays empty for a release.
    assert held.ended_by is None


def test_a_hold_that_runs_out_its_ceiling_says_so():
    """#473 item 2: the cap ending is a recorded verdict, not a figure a reader infers.

    Measured on the live fleet: 22 holds waited the full 300 s in 24 h and `cap-spent` — the only
    ceiling reason the vocabulary had — was recorded **0 times**, because that reason describes the
    *resident's* stale in-flight claim, not this caller's wait. So SPEC-H1's check had to call a row
    "at the cap" whenever `residency_wait_ms` was within 2 % of the setting, which is a threshold on
    a measured clock standing in for a decision that was never written down. Here the loop says which
    way it ended, and the guard can read it.
    """
    from buncha_ai.proxy.router import _await_residency_hold

    async def _go():
        return await _await_residency_hold(
            lambda: ResidencyHold(5_000, None, None, None),  # never releases
            cap_ms=400, disconnect_check=None)

    held = asyncio.run(_go())
    assert held.ended_by == HOLD_DECLINED_HOLD_CAP, (
        f"a hold that spent its ceiling recorded no ending: {held}")
    assert 400 <= held.waited_ms < 700, f"the ceiling was not a ceiling: {held.waited_ms} ms"


# --------------------------------------------------------------------------- the acting path

@pytest.mark.slow
def test_a_held_caller_pays_nothing_toward_the_queue():
    """The placement the design rests on: the wait happens before `acquire_slot`, not inside it.

    One server, `max_concurrent` 1, an engine that holds the request for ~900 ms. Conversation A
    occupies the machine; conversation B arrives while it is in flight and is held for the residency
    horizon (4 s), which is longer than A's remaining engine time.

    Held **before** the slot — what ships — B's wait is the hold, the slot is free when the hold
    ends, and `queue_wait_ms` is ~0. Held **inside** a slot — the refactor that would silently
    defeat the point — B would first queue behind A, and `queue_wait_ms` would carry A's remaining
    ~900 ms on top of the hold. Asserting the queue window is near-zero is therefore a real check on
    the code's placement, not a restatement of the row.
    """
    port = _free_port()

    async def _go() -> list[RequestLog]:
        engine_port, router_port = _free_port(), _free_port()
        engine = await _start(engine_app, engine_port)
        router = await _start(router_app, router_port)
        try:
            admin_id = await _admin_id()
            key = await _create_key(admin_id)
            await _create_direct_server(
                admin_id, engine_port, name=f"enf-a-{port}", residency_enabled=True)
            model = f"slow-{engine_port}"
            with _settings(**_enforce(conv_residency_window_s=4)):
                residency_planner.clear()
                first = asyncio.create_task(_send(router_port, key, model, "A" * 4_000))
                await asyncio.sleep(0.15)  # A is in flight and owns the pair
                second = asyncio.create_task(_send(router_port, key, model, "B" * 4_000))
                r1, r2 = await asyncio.gather(first, second)
                assert r1.status_code == 200 and r2.status_code == 200
            return await _rows(model)
        finally:
            await _shutdown(engine, router)

    rows = asyncio.run(_go())
    assert len(rows) == 2
    first, second = rows
    # A: residency was consulted, nothing was resident, so it went through — recorded as 0, not NULL.
    assert first.residency_wait_ms == 0
    assert first.residency_declined_by is None
    # B: held, and the hold is the residency horizon (4 s) plus A's turn estimate, capped at 300 s.
    assert second.residency_declined_by is None
    assert second.residency_saved_ms and second.residency_saved_ms > 0
    assert second.residency_wait_ms and second.residency_wait_ms >= 2_000
    # The placement assertion: B's wait is *not* queue time. Under hold-inside-the-slot this carries
    # most of A's remaining ~900 ms and the check fails.
    assert second.queue_wait_ms is not None and second.queue_wait_ms < 300
    assert all(r.status == 200 for r in rows)


@pytest.mark.slow
def test_a_chained_owner_cannot_starve_a_waiting_conversation():
    """#446 end to end: an owner that leaves no gap between its turns must still yield.

    The unit test says a release exists. That was never the live failure — on the fleet, a release
    only ever happens *between* the owner's turns, and an agent loop dispatches its next turn at the
    instant its last one answers (88 of 88 gaps under 2 s, median about zero), so a caller polling
    every 250 ms never saw one. Conversation A runs six back-to-back turns on a one-slot machine and
    B arrives 3.6 s in — past a 1 s ownership window, past the 3-reply floor #480 gives a run to earn
    its boundary, and while A is mid-turn.

    Under the rule this test replaces, B stood aside until its own cap while the machine was busy and
    then until it was not. Here B is told to go at once (`residency_wait_ms` 0, named
    `window-elapsed`) and its wait becomes `queue_wait_ms`: behind A's turn in flight, ahead of A's
    next turn, which is the yield.
    """
    port = _free_port()

    async def _go() -> list[RequestLog]:
        engine_port, router_port = _free_port(), _free_port()
        engine = await _start(engine_app, engine_port)
        router = await _start(router_app, router_port)
        try:
            admin_id = await _admin_id()
            key = await _create_key(admin_id)
            await _create_direct_server(admin_id, engine_port, name=f"enforce-y-{port}",
                                        residency_enabled=True)
            model = f"slow-{engine_port}"
            with _settings(**_enforce(conv_residency_window_s=1)):
                residency_planner.clear()

                async def _chain_a() -> list[int]:
                    codes = []
                    for _ in range(6):
                        r = await _send(router_port, key, model, "A" * 4_000)
                        codes.append(r.status_code)
                    return codes

                a_task = asyncio.create_task(_chain_a())
                # A owns the pair, is mid-turn, and is past both its window and #480's 3-reply floor.
                await asyncio.sleep(3.6)
                second = await _send(router_port, key, model, "B" * 4_000)
                a_codes = await a_task
                assert second.status_code == 200, f"the waiting conversation was refused: {second.status_code}"
                assert all(c == 200 for c in a_codes)
            return await _rows(model)
        finally:
            await _shutdown(engine, router)

    rows = asyncio.run(_go())
    assert len(rows) == 7
    released = [r for r in rows if r.residency_declined_by == HOLD_DECLINED_WINDOW]
    assert len(released) == 1, "B was not released by the ownership ceiling"
    assert released[0].residency_wait_ms == 0, (
        f"B was held rather than released: {released[0].residency_wait_ms} ms")
    assert released[0].queue_wait_ms and released[0].queue_wait_ms < 3_000, (
        "B's wait did not land in the queue, so it did not get in line ahead of its owner")


def test_the_per_server_flag_off_is_byte_identical_to_enforcement_off():
    # The global switch on, this machine not flagged: the acting path is never consulted and the
    # columns stay NULL. This is the A/B's control leg, so "off" has to mean nothing was asked.
    port = _free_port()

    async def _go() -> list[RequestLog]:
        engine_port, router_port = _free_port(), _free_port()
        engine = await _start(engine_app, engine_port)
        router = await _start(router_app, router_port)
        try:
            admin_id = await _admin_id()
            key = await _create_key(admin_id)
            model = f"chat-{engine_port}"
            await _create_direct_server(admin_id, engine_port, name=f"enf-b-{port}",
                                        residency_enabled=False)
            with _settings(**_enforce()):
                residency_planner.clear()
                for marker in ("A", "B"):
                    r = await _send(router_port, key, model, marker * 4_000)
                    assert r.status_code == 200
            return await _rows(model)
        finally:
            await _shutdown(engine, router)

    rows = asyncio.run(_go())
    assert len(rows) == 2
    assert all(r.residency_wait_ms is None for r in rows)
    assert all(r.residency_declined_by is None for r in rows)


def test_enforcement_off_leaves_the_columns_null():
    port = _free_port()

    async def _go() -> list[RequestLog]:
        engine_port, router_port = _free_port(), _free_port()
        engine = await _start(engine_app, engine_port)
        router = await _start(router_app, router_port)
        try:
            admin_id = await _admin_id()
            key = await _create_key(admin_id)
            model = f"chat-{engine_port}"
            # Machine flagged, global switch off: nothing asks, nothing is recorded (#66).
            await _create_direct_server(admin_id, engine_port, name=f"enf-c-{port}",
                                        residency_enabled=True)
            with _settings(**{**_enforce(), "conv_residency_enabled": False}):
                residency_planner.clear()
                for marker in ("A", "B"):
                    r = await _send(router_port, key, model, marker * 4_000)
                    assert r.status_code == 200
            return await _rows(model)
        finally:
            await _shutdown(engine, router)

    rows = asyncio.run(_go())
    assert len(rows) == 2
    assert all(r.residency_wait_ms is None for r in rows)


# ---------------------------------------------------- #632: #570's ruled cap on a borrower's claim

# The three accounts the borrower-cap matrix is built from, named for the relation each one shows.
_BOX_OWNER = 7       # owns the machine the question is asked about
_HOLDER = 3          # the conversation that holds the pair
_THIRD = 11          # an account that is neither


def _borrower(**overrides) -> dict:
    """The enforcement knobs with #632's bound switched on and short enough to bite a unit test."""
    return _enforce(**{**overrides, "conv_residency_borrower_cap_s": overrides.get(
        "conv_residency_borrower_cap_s", 2)})


def _borrower_hold(**overrides):
    """A pair owned by `_HOLDER`, in flight and inside every other bound, for the matrix to ask about.

    Every case in the matrix asks the same question of the same in-flight resident and differs only in
    **which accounts are named**, which is the whole content of the ruling: #570 caps one pair of
    relations, so anything that varies the machine's load instead of its people proves nothing.
    """
    residency_planner.note_dispatch(1, "m", _conv("holder", 40_000),
                                    account_id=_HOLDER, now=1_000.0)


def test_the_box_owner_behind_a_borrower_is_bounded_by_the_ruled_total():
    """#632, the population: caller owns the box, the holder is another account, and the bound bites.

    `conv_residency_borrower_cap_s` is 2 s here and the other bounds are long (a 60 s window, a run
    inside its floor), so without this rule the answer would be the remainder of the window. That it is
    2,000 ms with `borrower-cap` named is the mechanism; that the bound is a **figure and not a guess**
    is what #446's column exists to make visible.
    """
    with _planner(**_borrower(conv_residency_window_s=60)):
        _borrower_hold()
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("caller", 40_000), context_length=_CTX_WINDOW, now=1_001.0,
            caller_account_id=_BOX_OWNER, asked_owner_id=_BOX_OWNER)
        assert h is not None and h.declined_by is None
        assert h.wait_ms == 2_000, (
            f"the owner's wait is {h.wait_ms} ms, not the ruled 2,000 — the bound is not being applied")
        assert h.bound_by == HOLD_BOUND_BORROWER
        # The three relations that identify the population ride the answer that was bounded by them, so a
        # reader of the row can see the cap fired on the right people and not merely on the right clock.
        assert h.holder_same_account is False and h.holder_owns_asked is False
        assert h.caller_owns_asked is True, (
            "the caller's own relation to the asked box is not on the answer, which is the relation "
            "#632's predicate tests first and the ledger could not read (#765)")
        assert h.borrower_left_ms == 2_000


def test_the_borrower_cap_is_the_caller_s_total_and_not_one_slice():
    """¶1 of the ruling: the clock is what this caller has already been kept out, summed.

    #531 lets one request be asked twice, so a bound applied to each slice separately would be a bound on
    nothing, and ¶1 says the total is what the 20 s was chosen against. #532 files the two slices in
    separate ledger columns, so the acting path passes the sum itself rather than reading one column.
    `held_ms` is how that path says "this much is already spent", and the answer has to shrink by exactly
    that.
    """
    with _planner(**_borrower(conv_residency_window_s=60)):
        _borrower_hold()
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("caller", 40_000), context_length=_CTX_WINDOW, now=1_001.0,
            caller_account_id=_BOX_OWNER, asked_owner_id=_BOX_OWNER, held_ms=1_500)
        assert h is not None and h.wait_ms == 500 and h.bound_by == HOLD_BOUND_BORROWER
        assert h.borrower_left_ms == 500

        # The allowance spent by an earlier ask: the arrival is admitted now rather than told to wait
        # longer, and the reason names which of the two clocks expired. `hold-cap-reached` is the other
        # one, and a reader who cannot tell them apart cannot tell a bounded wait from an unbounded one.
        spent = residency_planner.hold_before_dispatch(
            1, "m", _conv("caller", 40_000), context_length=_CTX_WINDOW, now=1_001.0,
            caller_account_id=_BOX_OWNER, asked_owner_id=_BOX_OWNER, held_ms=2_000)
        assert spent is not None and spent.wait_ms is None
        assert spent.declined_by == HOLD_DECLINED_BORROWER
        assert spent.borrower_left_ms is None, "a wait-free answer does not carry a bound"
        assert spent.holder_same_account is False and spent.holder_owns_asked is False
        assert spent.caller_owns_asked is True, (
            "the ending that says the cap fired must also say it fired on the population")


def test_every_other_pair_of_accounts_keeps_today_s_bounds():
    """¶3 of the ruling, read as the matrix it is: five non-populations, and none of them is capped.

    The ruling is explicit that *"borrower-vs-borrower keep today's rules unchanged"* and that what was
    ruled is one clause about one pair of relations. Each case below differs from the capped one by a
    single account, and each must answer exactly as the build before #632 did — which is the only way to
    know the bound was narrowed to the population rather than quietly turned into "the owner gets a
    shorter queue", the thing #570 refused.
    """
    # Each case is which account owns the box asked about, which account the caller is, and which account
    # the conversation holding the pair belongs to. The capped population needs all three to line up one
    # particular way; moving exactly one of them must undo the cap.
    cases = {
        # The caller is not the box's owner: a stranger waiting behind a borrower keeps the window.
        "a third account behind a borrower": (_THIRD, _BOX_OWNER, _HOLDER),
        # Borrower behind borrower: neither party owns the box, and the ruling says these keep today's
        # rules unchanged — this is the pair a wider reading of #570 would have caught.
        "a third account behind another stranger": (_THIRD, _BOX_OWNER, _BOX_OWNER + 100),
        # The holder belongs to the caller's own account: one account interrupting itself on a box it
        # does not own. `holder_same_account` is the relation that decides this, not the box's owner.
        "the caller's own account holds the pair": (_BOX_OWNER, _THIRD, _BOX_OWNER),
    }
    with _planner(**_borrower(conv_residency_window_s=60)):
        for why, (caller, owner, holder) in cases.items():
            residency_planner.clear()
            residency_planner.note_dispatch(1, "m", _conv("holder", 40_000),
                                            account_id=holder, now=1_000.0)
            h = residency_planner.hold_before_dispatch(
                1, "m", _conv("caller", 40_000), context_length=_CTX_WINDOW, now=1_001.0,
                caller_account_id=caller, asked_owner_id=owner)
            assert h is not None and h.declined_by is None, (
                f"{why}: the population predicate let the cap fire here")
            assert h.borrower_left_ms is None, f"{why}: a bound was derived for a population out of scope"
            # #765: the column that makes the population countable has to be right on the rows that are
            # *not* the population too — each case below differs from the capped one on exactly this
            # relation or on the holder side, and a wrong value here is what let #570's cap be described
            # as though `holder_owns_asked is False` were enough to select it.
            assert h.caller_owns_asked is (caller == owner), (
                f"{why}: the caller's relation to the asked box reads {h.caller_owns_asked!r}")
            assert h.bound_by == HOLD_BOUND_WINDOW, (
                f"{why}: the wait was bounded by {h.bound_by!r} instead of the window it always was")

    # The holder is the owner of the box it is holding — the ordinary case, a machine warmed by its own
    # account — with a stranger waiting behind it. Same three columns, no cap.
    with _planner(**_borrower(conv_residency_window_s=60)):
        residency_planner.note_dispatch(1, "m", _conv("holder", 40_000),
                                        account_id=_BOX_OWNER, now=1_000.0)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("caller", 40_000), context_length=_CTX_WINDOW, now=1_001.0,
            caller_account_id=_THIRD, asked_owner_id=_BOX_OWNER)
        assert h is not None and h.borrower_left_ms is None and h.bound_by == HOLD_BOUND_WINDOW
        assert h.holder_owns_asked is True, (
            "the holder-side ownership relation stopped being recorded, which is the column #570's cap "
            "is sized from")
        assert h.caller_owns_asked is False, (
            "a stranger waiting behind the box's own owner must not read as the capped population")

    # And the three unknowns. #66 rules that an unknown is never a no: a resident first recorded by a
    # router that did not note accounts, a caller with no account of its own under #208, and an ask that
    # cannot say who owns the box must all keep the pre-#632 answer rather than be capped by a rule the
    # ruling cannot speak about.
    for why, (caller, owner) in {
            "no caller account": (None, _BOX_OWNER),
            "no asked-box owner": (_BOX_OWNER, None),
    }.items():
        with _planner(**_borrower(conv_residency_window_s=60)):
            _borrower_hold()
            h = residency_planner.hold_before_dispatch(
                1, "m", _conv("caller", 40_000), context_length=_CTX_WINDOW, now=1_001.0,
                caller_account_id=caller, asked_owner_id=owner)
            assert h is not None and h.borrower_left_ms is None, (
                f"{why}: a bound was derived from an unknown, which #66 forbids")
            assert h.bound_by == HOLD_BOUND_WINDOW
            # The third relation is None exactly where its own inputs are missing, which on these two
            # cases is the same reason the holder relations are None: no caller account, or a machine
            # whose owner cannot be named. A reader must not be able to take one relation for a fact
            # when the other is the reason the cap could not speak at all.
            assert h.caller_owns_asked is None, (
                f"{why}: the caller relation invents an owner that was never given")



def test_the_caller_relation_survives_an_unattributable_holder():
    """#765: the one place the three relations deliberately disagree, and why that is not a defect.

    A resident first recorded by a router that did not note accounts leaves both holder relations unknown,
    and #66 keeps them unknown: `is False` is what stops "nobody could say" reading as "a stranger", which
    is the difference between a share and a fabrication. The caller's relation does **not** go blank with
    them, because it is a fact about the caller and the box rather than about the holder — the router knows
    whose request this is and which machine it queued at, whatever it failed to record about the pair.

    So a window can still ask "how many held arrivals were the box's own owner?" on rows #569 left
    unclassifiable, and cannot ask the three-relation question. That asymmetry is the design: the narrower
    population excludes these rows rather than inventing its way into them, and the wider one keeps a
    measurement it is entitled to. The cap itself stays out — `borrower_left_ms` is None, so an unknown
    holder cannot end anybody's wait.
    """
    with _planner(**_borrower(conv_residency_window_s=60)):
        residency_planner.note_dispatch(1, "m", _conv("holder", 40_000), now=1_000.0)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("caller", 40_000), context_length=_CTX_WINDOW, now=1_001.0,
            caller_account_id=_BOX_OWNER, asked_owner_id=_BOX_OWNER)
        assert h is not None and h.holder_same_account is None and h.holder_owns_asked is None, (
            "an unattributable holder must stay unknown, #66")
        assert h.borrower_left_ms is None and h.bound_by == HOLD_BOUND_WINDOW, (
            "an unknown holder must not end a wait it cannot be classified against")
        assert h.caller_owns_asked is True, (
            "the caller's relation was blanked along with the holder's, which throws away a fact the "
            "evaluation did have — and it is the column a pre-#569 window still needs to be countable")


def test_the_borrower_cap_switched_off_restores_every_answer():
    """0 means *off*, not *zero seconds*: the shipped default caps one population, and switching it off
    must put every population back the way it was, not end every hold against a stranger at once."""
    with _planner(**_borrower(conv_residency_window_s=60, conv_residency_borrower_cap_s=0)):
        _borrower_hold()
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("caller", 40_000), context_length=_CTX_WINDOW, now=1_001.0,
            caller_account_id=_BOX_OWNER, asked_owner_id=_BOX_OWNER)
        assert h is not None and h.borrower_left_ms is None
        assert h.bound_by == HOLD_BOUND_WINDOW and h.wait_ms == 59_000


def test_the_borrower_cap_reaches_the_window_bound_of_an_uncontested_run():
    """The bound is folded into every answer that puts time in front of the caller, not one of them.

    A floor-held run and an in-flight run with room in its window are different branches with different
    figures, and #570's seconds are about the caller rather than the branch, so a cap that applied on one
    path and not the other would be a cap on however many arrivals happened to ask at the right moment.
    """
    with _planner(**_borrower(conv_residency_window_s=1, conv_residency_min_replies=3)):
        # One reply served and a second in flight: the clock has fired but the floor has not, so the
        # bound would be a measured turn of the holder's, or the caller's ceiling.
        residency_planner.note_dispatch(1, "m", _conv("holder", 40_000),
                                        account_id=_HOLDER, now=1_000.0)
        residency_planner.note_completion(1, "m", "holder", ok=True, latency_ms=9_000, now=1_009.0)
        residency_planner.note_dispatch(1, "m", _conv("holder", 40_000),
                                        account_id=_HOLDER, now=1_010.0)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("caller", 40_000), context_length=_CTX_WINDOW, now=1_011.0,
            caller_account_id=_BOX_OWNER, asked_owner_id=_BOX_OWNER)
        assert h is not None and h.declined_by is None
        assert h.wait_ms == 2_000 and h.bound_by == HOLD_BOUND_BORROWER, (
            f"a floor-held run answered {h.wait_ms} ms / {h.bound_by!r}: the bound is applied on the "
            "plain path only, which is three quarters of the mechanism")


def test_the_borrower_vocabulary_is_writable_and_named():
    """Both new ids are in the writable vocabulary sets, and `hold-cap` stays the last word."""
    assert HOLD_DECLINED_BORROWER in DECLINED_BY
    assert HOLD_BOUND_BORROWER in HOLD_WAIT_BOUNDS
    # `hold-cap` remains the ceiling's own entry. #632 adds a bound *inside* it, and an operator who set
    # the borrower cap past `conv_residency_hold_cap_s` would find the ceiling still answers.
    assert HOLD_WAIT_BOUNDS[-1] == HOLD_BOUND_CAP


def test_a_hold_cut_by_the_borrower_deadline_says_so():
    """The acting path ends the wait at the ruled total even when every re-ask still offers more.

    The planner prices the allowance from what the caller had spent when the hold began; only the wall
    clock here can see the seconds the hold itself is spending. Without this check a caller the ruling
    gave 20 s would pay 300, because the slices it was told to sleep happen to be short.
    """
    from buncha_ai.proxy.router import _await_residency_hold

    async def _go():
        return await _await_residency_hold(
            lambda: ResidencyHold(5_000, None, None, None),  # never releases
            cap_ms=300_000, disconnect_check=None, borrower_ms=300)

    held = asyncio.run(_go())
    assert held.ended_by == HOLD_DECLINED_BORROWER
    assert held.waited_ms < 1_000, (
        f"the hold ran {held.waited_ms} ms past a 300 ms allowance")


# --------------------------------------------------------------------------- owner's grace (#714)

def _owner_gap(**overrides) -> dict:
    """The enforcement knobs with the two think-gaps set far apart, so a case says which one fired.

    The guest's grace is 4 s and the owner's 30 s, not the shipped 10 s and 30 s: a unit case can then
    stand at 20 s past a finished turn and answer from the setting it was handed instead of from whichever
    clock it happened to be near. The window is 60 s so the run's own clock never fires inside these
    cases — every wait below is the grace and nothing else, which is what makes a wrong gap visible as a
    wrong number rather than as a number that happens to fit.
    """
    return _enforce(**{"conv_residency_window_s": 60, "conv_residency_grace_s": 4,
                       "conv_residency_owner_grace_s": 30, **overrides})


def _finished_owner_claim(*, holder: int | None = _BOX_OWNER) -> None:
    """A conversation that answered at 1_001.0 and is thinking, on a box owned by `_BOX_OWNER`.

    One reply rather than the floor's three, because the grace is the one residency boundary that cuts
    under `conv_residency_min_replies` by design (#664): a conversation that answered and stayed away
    abandoned the pair itself, so the run ends there whether or not it had its minimum. One turn also
    leaves `owner_since` at the dispatch, so the 60 s window above is demonstrably unused in every case.
    """
    residency_planner.note_dispatch(1, "m", _conv("resident", 40_000), account_id=holder,
                                    now=1_000.0)
    residency_planner.note_completion(1, "m", "resident", ok=True, latency_ms=1_000, now=1_001.0)


def test_the_machines_owner_keeps_a_finished_claim_past_the_guest_grace():
    """#714: on their own box the owner's think-gap is the longer one, and a stranger waits inside it.

    The maintainer's words, from the 2026-12-11 feedback dump: *"owner gets a longer period for the grace
    period so they don't yield so quickly and lose their prefill."* Ruled 2026-12-14 (comment 24587,
    option B) with the number left to the build, and scoped by #570's ruling ¶3 to the account boundary.

    The arithmetic is the whole claim: the guest's gap closed at 1_005, so before #714 an arrival at
    1_021 went through and this box's owner lost the warm prefix of their own conversation to a stranger
    who knocked twenty seconds late. The answer is now a hold of the remaining 10 s, bounded by `grace` —
    the same bound name as before, because the row already carries the two holder relations that say whose
    gap this was, and a third name in that column would be a fact derivable from the row wearing a new
    enum.

    The relations are asserted rather than trusted: `holder_owns_asked is True` with
    `holder_same_account is False` is the population predicate, and it is the same pair of columns #632's
    cap is sized from.
    """
    with _planner(**_owner_gap()):
        _finished_owner_claim()
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("arriving", 40_000), context_length=_CTX_WINDOW, now=1_021.0,
            caller_account_id=_THIRD, asked_owner_id=_BOX_OWNER)
        assert h is not None and h.declined_by is None, (
            f"the box owner's finished claim was spent at {h.declined_by!r} twenty seconds after it "
            "answered, which is the guest's grace (#714 did not reach this path)")
        assert h.wait_ms == 10_000 and h.bound_by == HOLD_BOUND_GRACE, (
            f"the stranger's wait is {h.wait_ms} ms bounded by {h.bound_by!r}, not the 10 s of owner's "
            "grace left at 1_021")
        assert h.holder_owns_asked is True and h.holder_same_account is False

        # The extension is a grace, not a second window: past the owner's own gap the claim is spent, and
        # the row names the same reason it always did.
        spent = residency_planner.hold_before_dispatch(
            1, "m", _conv("arriving", 40_000), context_length=_CTX_WINDOW, now=1_031.0,
            caller_account_id=_THIRD, asked_owner_id=_BOX_OWNER)
        assert spent is not None and spent.declined_by == HOLD_DECLINED_GRACE, (
            "the owner's claim outlasted `conv_residency_owner_grace_s`, which turns a donor's courtesy "
            "into a monopoly on the box they share")


def test_the_owner_s_grace_does_not_reach_the_owner_s_own_other_conversation():
    """#570's ruling ¶3 is the scope, and this is the case it excludes: same-owner contention is ordinary.

    *"the more generous grace should obviously only apply when yielding to another persons conversation,
    not to the same owners other conversations."* The owner's prefill is being defended against a
    stranger's arrival, not against the owner's own next conversation — two conversations of one account
    on one box have always contended under `conv_residency_grace_s`, and a longer owner gap would make the
    owner's own second conversation wait behind a gap that the ruling did not lengthen for it.

    So at 1_006, two seconds past the guest's grace, the arrival is waved through. The relations on the
    answer are what keep this test honest: `holder_same_account is True` is the fact that switched the
    extension off, and if the predicate ever loosens to read only the box's owner, this row says so.
    """
    with _planner(**_owner_gap()):
        _finished_owner_claim()
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("same-account-arriving", 40_000), context_length=_CTX_WINDOW, now=1_006.0,
            caller_account_id=_BOX_OWNER, asked_owner_id=_BOX_OWNER)
        assert h is not None and h.declined_by == HOLD_DECLINED_GRACE, (
            "an arrival from the owner's own account was held by the extended gap; #570 ¶3 rules that "
            "same-owner contention keeps the normal grace")
        assert h.holder_owns_asked is True and h.holder_same_account is True, (
            "the two relations that decide the extension are not being computed as stated, so this case "
            "is no longer the case the ruling excluded")


def test_a_guest_s_finished_claim_is_not_lengthened_for_its_machines_owner():
    """The extension is one-directional: it lengthens the **donor's** claim, and nobody else's.

    The population is the box owner's claim against a stranger's arrival. Here the two are swapped — a
    stranger's conversation holds the pair and the machine's owner arrives — and what the owner is owed is
    #632's cap on how long that stranger may keep them out, not a longer gap for the stranger's own claim.
    A general grace increase would look exactly like this case passing, which is why it is written as the
    inverse of the first one rather than left to the absence of a branch.
    """
    with _planner(**_owner_gap()):
        _finished_owner_claim(holder=_THIRD)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("owner-arriving", 40_000), context_length=_CTX_WINDOW, now=1_006.0,
            caller_account_id=_BOX_OWNER, asked_owner_id=_BOX_OWNER)
        assert h is not None and h.declined_by == HOLD_DECLINED_GRACE, (
            "a borrower's claim was defended past the guest's grace by a rule that exists to lengthen "
            "the owner's")
        assert h.holder_owns_asked is False and h.caller_owns_asked is True, (
            f"the relations read holder {h.holder_owns_asked!r} / caller {h.caller_owns_asked!r}, which "
            "is not the swapped pair this case is about")


def test_the_owner_s_gap_still_pays_at_the_hold_cap():
    """The longer gap is a grace, and the arrival's ceiling above it is unchanged (#714's cost).

    The ruling accepts a caller-visible cost — a stranger now waits longer than it used to — and what
    bounds that is the starvation floor, not this setting: the owner's gap here is 60 s and the cap 30 s,
    and the answer is 30 s named `hold-cap`. Without this the setting would be a knob on how long one
    account may stand another out of a pair, which is the thing `conv_residency_hold_cap_s` exists to stop
    (#165's starvation floor), and #446's finding was that a reader has to be able to see when the cap is
    what a wait reached.
    """
    with _planner(**_owner_gap(conv_residency_owner_grace_s=60, conv_residency_hold_cap_s=30)):
        _finished_owner_claim()
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("arriving", 40_000), context_length=_CTX_WINDOW, now=1_002.0,
            caller_account_id=_THIRD, asked_owner_id=_BOX_OWNER)
        assert h is not None and h.wait_ms == 30_000 and h.bound_by == HOLD_BOUND_CAP, (
            f"a 58 s remaining gap produced {h.wait_ms} ms bounded by {h.bound_by!r}; the ceiling on a "
            "wait is `conv_residency_hold_cap_s`, not how long one account's claim lasts")


def test_an_owner_gap_of_zero_or_less_leaves_one_gap_for_everybody():
    """0 means off, as it does everywhere else on this card — and so does anything under the guest's.

    #714 rules one direction (*"owner gets a longer period"*), so the owner's effective gap is the longer
    of the two settings: writing 0 asks for the owner to be released with no gap at all, which is the
    punishment the ruling removes, and writing a value under the guest's asks for the same thing in
    smaller letters. What an operator means by either is the pre-rule behaviour, and that is what they get:
    the guest's 4 s on both sides of the comparison.

    The two values are tested together because they are the same code path — a `max` — and what this
    witness actually pins is that neither one shortens an owner's gap below the guest's.
    """
    for owner_gap in (0, 2):
        with _planner(**_owner_gap(conv_residency_owner_grace_s=owner_gap)):
            _finished_owner_claim()
            held = residency_planner.hold_before_dispatch(
                1, "m", _conv("arriving", 40_000), context_length=_CTX_WINDOW, now=1_002.0,
                caller_account_id=_THIRD, asked_owner_id=_BOX_OWNER)
            assert held is not None and held.declined_by is None, (
                f"an owner gap of {owner_gap} released the pair during the guest's own grace: the "
                "extension was read as a shorter gap instead of an off switch")
            assert held.wait_ms == 3_000 and held.bound_by == HOLD_BOUND_GRACE, (
                f"an owner gap of {owner_gap} waited {held.wait_ms} ms, not the guest's remaining 3 s")
            spent = residency_planner.hold_before_dispatch(
                1, "m", _conv("arriving", 40_000), context_length=_CTX_WINDOW, now=1_005.0,
                caller_account_id=_THIRD, asked_owner_id=_BOX_OWNER)
            assert spent is not None and spent.declined_by == HOLD_DECLINED_GRACE, (
                f"an owner gap of {owner_gap} held the pair past the guest's grace: 0 is off, not a "
                "longer gap")


def test_a_claim_the_router_cannot_attribute_keeps_the_guest_grace():
    """#66 again: an unknown is not a yes. Two unknowns reach this predicate, and neither extends.

    A resident first recorded by a router that did not note accounts (`account_id` None), and a caller with
    no account of its own — a keyless request under #208, whose `user_id` is None by design — both leave one
    side of the population unreadable. The borrower cap declines on the same grounds (`_borrower_left_ms`),
    and the reason carries over unchanged: a rule that lengthens a stranger's wait on a fact the router
    cannot state is a rule applied to traffic the ruling was never about, and here it is a stranger's
    prefill being defended at the owner's rate.
    """
    for why, (holder, caller) in {
            "no holder account": (None, _THIRD),
            "no caller account": (_BOX_OWNER, None),
    }.items():
        with _planner(**_owner_gap()):
            _finished_owner_claim(holder=holder)
            h = residency_planner.hold_before_dispatch(
                1, "m", _conv("arriving", 40_000), context_length=_CTX_WINDOW, now=1_006.0,
                caller_account_id=caller, asked_owner_id=_BOX_OWNER)
            assert h is not None and h.declined_by == HOLD_DECLINED_GRACE, (
                f"{why}: the owner's gap was granted on a pair whose accounts the router cannot name")
            assert h.holder_same_account is None or h.holder_owns_asked is None, (
                f"{why}: the relations claim to know both accounts, which is the premise this case "
                "exists to deny")


# --------------------------------------------------------------------------- price on every class (#466)

# #466's ruling (maintainer, comment 22866, 2026-12-13, ¶4): *"Every hold class passes the same engine-work
# price test — the in-flight branch gets the price test the grace branch already has."* The tests below are
# the in-flight half of that, at the planner, in both of its branches: a hold asked while its owner's turn is
# still running is now weighed, and refused by name when the cache does not pay for the waiting.
#
# The arithmetic is the shipped one at 250 ms per 1,000 characters: a 40,000-character chain is 10,000 ms of
# re-prefill, a 4,000-character one is 1,000 ms.


def _in_flight_holder(chars: int = 40_000, *, at: float = 1_000.0) -> None:
    """Put one conversation's turn in flight on the pair, with `chars` of warm chain behind it."""
    residency_planner.note_dispatch(1, "m", _conv("holder", chars), now=at)


def test_an_in_flight_hold_is_refused_when_the_cache_does_not_pay_for_the_wait() -> None:
    """The plain in-flight answer — the one #466 measured at 8.5× — is now a verdict, not a grant.

    The rig is the ticket's own shape: a resident generating, an arrival standing behind it, and a wait the
    planner can only bound by the caller's ceiling (10 s) because nothing has measured this turn. The cache
    being defended is worth 10,000 ms; at ratio 2.0 that demands 20,000 ms of re-prefill, and the hold is
    refused. Before #466 this branch returned the wait whatever it cost, which is why #438 could read a day
    of 0 `price` declines and learn nothing: the expensive half was never asked.
    """
    with _planner(**_enforce(conv_residency_enforce_ratio=2.0, conv_residency_window_s=30,
                             conv_residency_hold_cap_s=10)):
        _in_flight_holder()
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_001.0)
        assert h is not None
        assert h.saved_ms == 10_000, (
            f"the answer credits {h.saved_ms!r} ms of re-prefill; a priced refusal without the figure it "
            "turned down cannot be re-priced or checked")
        assert h.wait_ms is None and h.declined_by == HOLD_DECLINED_PRICE_IN_FLIGHT, (
            f"the in-flight answer reads {h.wait_ms!r} / {h.declined_by!r}; 10,000 ms of cache against a "
            "10,000 ms wait at ratio 2.0 is the trade #466's ruling says this gate must be able to refuse")
        assert h.bound_by is None, (
            f"the refusal names {h.bound_by!r} as the bound of a wait it did not impose; a row that did not "
            "wait keeps a NULL bound so 'nothing bounded it' stays a different fact from 'the bound was short'")
        assert h.interrupt_id == "holder", (
            "a priced-out caller still has to say whose cache it would have protected, or the row cannot be "
            "read against the machine that held it")


def test_the_same_in_flight_hold_is_taken_at_the_shipped_ratio_of_zero() -> None:
    """The control: ratio 0, and the in-flight answer is exactly what it was before #466.

    Same pair, same wait, same ceiling. Nothing is priced, so nothing can be refused for price, and the row
    carries the 10 s the caller is told to wait with the ceiling as its bound. This is the leg that makes the
    change safe to ship: no deployment that has not set `conv_residency_enforce_ratio` — which is every
    deployment, since #438 found 2.0 unreachable — moves by one millisecond.
    """
    with _planner(**_enforce(conv_residency_window_s=30, conv_residency_hold_cap_s=10)):
        _in_flight_holder()
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_001.0)
        assert h is not None and h.declined_by is None, (
            f"the default ratio produced {h.declined_by!r}; at 0 the price rule answers 'no' to itself and "
            "must never be the reason a hold stops")
        assert h.wait_ms == 10_000 and h.bound_by == HOLD_BOUND_CAP
        assert h.saved_ms == 10_000, "the credit is still recorded when it is not weighed"


def test_an_in_flight_hold_that_pays_for_itself_is_still_taken() -> None:
    """The gate refuses bad trades, not in-flight holds: a 25,000 ms cache clears the same 2.0 ratio.

    The other side of the same rule, and the reason the ruling is a price test rather than a ban. The bound
    is the same 10 s ceiling, so the only thing that changes is what is being defended.
    """
    with _planner(**_enforce(conv_residency_enforce_ratio=2.0, conv_residency_window_s=30,
                             conv_residency_hold_cap_s=10)):
        _in_flight_holder(100_000)
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_001.0)
        assert h is not None and h.declined_by is None, (
            f"a 25,000 ms cache against a 10,000 ms wait reads {h.declined_by!r}; the gate prices holds, it "
            "does not stop taking them")
        assert h.saved_ms == 25_000 and h.wait_ms == 10_000


def test_a_floor_held_in_flight_run_is_priced_against_its_measured_turn() -> None:
    """The second in-flight answer — the floor branch — passes the same test, against a *measured* turn.

    #480's floor with #664's AND: one reply served (9 s), the clock spent at 2 s, so the run keeps the pair
    and the caller is bounded by that measured turn. The cache being defended is 4,000 characters — 1,000 ms
    — so at ratio 2.0 the ruling refuses a 9 s wait bought for 1 s of re-prefill. This is the case the ticket
    names in its own figures (71.6 s of wait for 8.4 s of credit), and it is a different call site: a change
    that priced only the plain path would leave the branch that fires on every slow-turn machine unpriced.
    """
    with _planner(**_enforce(conv_residency_enforce_ratio=2.0, conv_residency_window_s=2,
                             conv_residency_min_replies=3)):
        residency_planner.note_dispatch(1, "m", _conv("holder", 4_000), now=1_000.0)
        residency_planner.note_completion(1, "m", "holder", ok=True, latency_ms=9_000, now=1_009.0)
        residency_planner.note_dispatch(1, "m", _conv("holder", 4_000), now=1_010.0)  # 2nd turn, in flight
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_011.0)
        assert h is not None and h.declined_by == HOLD_DECLINED_PRICE_IN_FLIGHT, (
            f"the floor branch answers {h.declined_by!r} with {h.wait_ms!r} ms of wait; a measured 9 s turn "
            "against a 1,000 ms cache at ratio 2.0 is the trade #466 exists to refuse")
        assert h.wait_ms is None and h.saved_ms == 1_000

        # And the refusal is about this caller's waiting, not about the run: the holder still holds the pair,
        # and its own next turn is still a continuation. Nothing in #466's ruling pre-empts a turn in flight,
        # and this is the assertion that keeps a later edit from "helpfully" releasing the pair here.
        assert residency_planner.resident_conv(1, "m", now=1_011.0) == "holder", (
            "a priced-out arrival ended the resident's claim: the turn in flight runs to its end")
        again = residency_planner.hold_before_dispatch(
            1, "m", _conv("holder", 4_000), context_length=_CTX_WINDOW, now=1_011.5)
        assert again is not None and again.declined_by is None and again.wait_ms is None, (
            "the holder's own continuation is now charged for its own residency — the refusal belongs to the "
            "arrival it refused")


def test_both_price_names_are_writable_and_both_are_documented() -> None:
    """One rule, two names, and every enumeration of the vocabulary carries both.

    `price-in-flight` is a value the ledger can hold, so it belongs in `DECLINED_BY` (nothing writes values
    from `DECLINED_BY_LEGACY`), and in the two documents that enumerate the column's answers. A reader of the
    Analytics page or the admin API is exactly who has to be able to tell the two trades apart: #438 read 0
    `price` declines across a busy day and could not distinguish a gate that never refused from a gate that
    never saw the expensive half.
    """
    repo = Path(__file__).resolve().parent.parent
    assert HOLD_DECLINED_PRICE in DECLINED_BY
    assert HOLD_DECLINED_PRICE_IN_FLIGHT in DECLINED_BY
    assert HOLD_DECLINED_PRICE_IN_FLIGHT not in DECLINED_BY_LEGACY, (
        "the new name is written by this build, so a reader must never be told it is history")
    for name in ("docs/routing.md", "docs/admin-api.md"):
        text = (repo / name).read_text(encoding="utf-8")
        assert "`price-in-flight`" in text, (
            f"{name} enumerates `residency_declined_by` and does not name {HOLD_DECLINED_PRICE_IN_FLIGHT!r}: "
            "a column value with no entry where the column is documented is how a fleet reads a refusal it "
            "cannot explain")
    models = (repo / "packages" / "router" / "src" / "buncha_ai" / "models.py").read_text(encoding="utf-8")
    assert "`price-in-flight`" in models, (
        "the column's own comment in models.py enumerates the reasons and has not been told about "
        f"{HOLD_DECLINED_PRICE_IN_FLIGHT!r}")


def test_the_claim_expiry_name_is_writable_everywhere_a_reader_meets_it() -> None:
    """#624's `claim-expired` has to be readable in the four places a residency row is interpreted.

    The value is written by this build, so it belongs in `DECLINED_BY` and never in `DECLINED_BY_LEGACY` —
    a value that is only ever read is history, and this one is a live verdict a fleet starts writing the day
    it deploys. Beyond the vocabulary, #624's own finding is the reason for the rest: the mechanism failed
    for a year because the event had no name, so a row reading `claim-expired` is the measurement the ticket
    was opened to make. It therefore has to be written down wherever a reader learns what the column can
    say — the ledger column's comment, the two documents that enumerate the answers, and the guard that
    counts them — and `queue_guard.py` is included because a value the guard does not name is a value its
    SPEC-H1 read silently drops.
    """
    repo = Path(__file__).resolve().parent.parent
    assert HOLD_DECLINED_CLAIM_EXPIRED in DECLINED_BY
    assert HOLD_DECLINED_CLAIM_EXPIRED not in DECLINED_BY_LEGACY, (
        "this build writes the name, so a reader must never be told it is history")
    for name in ("docs/routing.md", "docs/admin-api.md", "docs/routing-spec.md",
                 "scripts/queue_guard.py",
                 "packages/router/src/buncha_ai/models.py"):
        text = (repo / name).read_text(encoding="utf-8")
        assert "`claim-expired`" in text, (
            f"{name} speaks for the `residency_declined_by` column and does not name "
            f"{HOLD_DECLINED_CLAIM_EXPIRED!r}: a column value with no entry where the column is documented "
            "is how a fleet reads a verdict it cannot explain")



# ------------------------------------------------------- the machine's slots (#896)
# #896 (maintainer, 2026-12-17, Option B) re-scopes what a residency claim **covers**: a claim reserves
# the execution slot its conversation is warm on, not the machine's whole capacity, because — the
# ruling's premise — *"Most engines do support 1 prefix per slot, so that's a normal condition"*. The
# planner is therefore handed one more fact, `spare_slot`, and answers `spare-slot` when the machine has
# somewhere to put the arrival. What is proved here is the planner's half: the decline, its place in the
# order of questions, and what it refuses to touch. The queue's half — that the fact is the machine's own
# `headroom`, that it is re-read on every slice, and that a box with N slots therefore serves N
# conversations — is `tests/test_design_residency_slots.py`, and #896 explicitly leaves the hold's bounds
# (#441, #632, #714, #664, #624) alone, which is why two of the tests below are controls for exactly that.

def _finished_resident(chars: int = 40_000, *, conv: str = "big") -> None:
    """One completed turn on pair (1, "m"): a resident in its think-gap, so a hold is worth making."""
    residency_planner.note_dispatch(1, "m", _conv(conv, chars), now=1_000.0)
    residency_planner.note_completion(1, "m", conv, ok=True, latency_ms=1_000, now=1_001.0)


def test_a_spare_slot_serves_the_arrival_instead_of_defending_the_pair() -> None:
    """A box with room is not a box to wait for (#896).

    One resident, one stranger, asked twice at the same instant and differing only in whether the
    machine had a slot for the arrival: the saturated box holds, as it always did, and the box with a
    spare slot serves and records why. Asked in one test because the pair of answers is the finding —
    either half on its own reads as a rule that simply switched holding off.
    """
    with _planner(**_enforce()):
        _finished_resident()
        full = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_002.0,
            spare_slot=False)
        assert full is not None and full.wait_ms is not None and full.declined_by is None, (
            "a machine with no slot for the arrival stopped holding the pair: #896 narrows what a stand "
            "covers, it does not abolish the stand")

        spare = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_002.0,
            spare_slot=True)
        assert spare is not None and spare.wait_ms is None, (
            "an arrival with a slot of its own was still made to wait for another conversation's prefix")
        assert spare.declined_by == HOLD_DECLINED_SPARE_SLOT, (
            f"the row would read {spare.declined_by!r}, which is not the rule that let this caller "
            "through: a residency box's concurrency is now its slot count, and the reason has to say so")
        assert spare.pair_waiters is None, (
            "the waiter count is a condition of #624's ruling and no part of this one, and "
            "`residency_pair_waiters` is NULL wherever the caller never waited")


def test_a_machine_the_queue_cannot_answer_for_still_holds() -> None:
    """`None` means *could not ask*, and an unknown is never a no (#66).

    Every planner test in this file predates #896 and passes no `spare_slot`, so this is the witness that
    the default is the old answer and not a silent new decline: an arrival asked of a machine with no
    scheduler in the registry keeps the wait it would have been given before the rule existed. The
    acting path is the only producer of `None` — it asks `scheduler_registry.peek()` and gets nothing for
    a machine the queue does not know — and a change that read "no scheduler" as "plenty of room" would
    turn a bookkeeping gap into free rein over every defended pair.
    """
    with _planner(**_enforce()):
        _finished_resident()
        omitted = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_002.0)
        unknown = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_002.0,
            spare_slot=None)
        assert omitted is not None and omitted.wait_ms is not None
        assert omitted.declined_by is None
        assert unknown is not None and unknown.wait_ms == omitted.wait_ms, (
            "an unmeasurable machine answers differently from an omitted one, so the two are no longer "
            "the same fact and `None` has become a verdict")


def test_the_spare_slot_is_read_before_the_floor_the_capacity_gate_and_the_price() -> None:
    """#896 answers before anything that prices a hold, because this caller has no wait to price.

    Three neighbours, each switched off by the same fact: a resident too small to defend, a prefix that
    cannot fit the engine's window, and a hold the ratio refuses. Each of those three names its own rule
    when the machine is full, and each must yield `spare-slot` when it is not — otherwise a row says the
    pair was given up for a reason that had nothing to do with why this caller went through.
    """
    with _planner(**_enforce()):
        _finished_resident(chars=_FLOOR - 1, conv="small")
        full = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_002.0,
            spare_slot=False)
        spare = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_002.0,
            spare_slot=True)
        assert full.declined_by == HOLD_DECLINED_RESIDENT_BELOW_FLOOR
        assert spare.declined_by == HOLD_DECLINED_SPARE_SLOT

    with _planner(**_enforce()):
        _finished_resident()
        full = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_SMALL_WINDOW, now=1_002.0,
            spare_slot=False)
        spare = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_SMALL_WINDOW, now=1_002.0,
            spare_slot=True)
        assert full.declined_by == HOLD_DECLINED_CAPACITY
        assert spare.declined_by == HOLD_DECLINED_SPARE_SLOT

    # #466's gate at the numbers `test_the_price_gate_refuses_only_when_it_is_asked_to` uses: ratio 2.0
    # demands 20,000 ms of avoided work against a 10,000 ms wait, so the full box refuses the hold by
    # price and the box with room never reaches the arithmetic.
    with _planner(**_enforce(conv_residency_enforce_ratio=2.0, conv_residency_window_s=10)):
        _finished_resident()
        full = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_002.0,
            spare_slot=False)
        spare = residency_planner.hold_before_dispatch(
            1, "m", _conv("other", 40_000), context_length=_CTX_WINDOW, now=1_002.0,
            spare_slot=True)
        assert full.declined_by == HOLD_DECLINED_PRICE
        assert spare.declined_by == HOLD_DECLINED_SPARE_SLOT


def test_a_spare_slot_does_not_relieve_a_run_that_has_ended() -> None:
    """#896 is about which slots a stand covers; #624 decides whose claim it is (#624 untouched).

    The ruling's own scope note: *"the hold's bounds stand as ruled"*. So the owner whose run has spent
    `conv_residency_window_s` **and** `conv_residency_min_replies` with somebody standing for the pair is
    still answered `claim-expired` and still has its claim deregistered even when the machine has a slot
    free — the expiry is a statement about the run, and a free slot says nothing about it. Had the order
    been reversed, a spare slot would have re-armed finished runs on a busy box, which is the failure
    #624 was opened to measure.
    """
    with _planner(**_enforce(conv_residency_window_s=2, conv_residency_grace_s=8,
                             conv_residency_min_replies=3)):
        _run_turns(3, start=1_000.0)  # 7 s of ownership against a 2 s window, 3 replies
        h = residency_planner.hold_before_dispatch(
            1, "m", _conv("big", 40_000), context_length=_CTX_WINDOW, pair_waiters=1,
            now=1_007.0, spare_slot=True)
        assert h is not None and h.declined_by == HOLD_DECLINED_CLAIM_EXPIRED, (
            f"a spent run was handed the pair as a continuation ({h.declined_by!r}) because a slot was "
            "free: #896 does not re-arm a run #664 has ended")
        assert residency_planner.resident_conv(1, "m") is None, (
            "the claim survived its own expiry, so the free slot the ruling mentions is not the one "
            "the waiting conversation gets")


def test_the_spare_slot_name_is_writable_everywhere_a_reader_meets_it() -> None:
    """A value this build writes has to be named where a `residency_declined_by` row is read.

    #896's decline is the one residency answer that will show up on **most** rows of a busy
    residency-enabled box — every arrival a slot absorbed rather than queued behind a warm prefix — so a
    reader who has never seen the word would read a healthy box as one that stopped enforcing. Same list
    of readers #624's name is checked against, `scripts/queue_guard.py` included: a value the guard does
    not name is a value its SPEC-H1 read silently drops.
    """
    repo = Path(__file__).resolve().parent.parent
    assert HOLD_DECLINED_SPARE_SLOT in DECLINED_BY
    assert HOLD_DECLINED_SPARE_SLOT not in DECLINED_BY_LEGACY, (
        "this build writes the name, so a reader must never be told it is history")
    for name in ("docs/routing.md", "docs/admin-api.md", "docs/routing-spec.md",
                 "scripts/queue_guard.py",
                 "packages/router/src/buncha_ai/models.py"):
        text = (repo / name).read_text(encoding="utf-8")
        assert "`spare-slot`" in text, (
            f"{name} speaks for the `residency_declined_by` column and does not name "
            f"{HOLD_DECLINED_SPARE_SLOT!r}: a column value with no entry where the column is documented "
            "is how a fleet reads a verdict it cannot explain")


# --------------------------------------------------------------------------- ownership (#141)

def test_a_foreign_admin_may_switch_residency_off_but_not_on():
    # `reduction_refusal` is the single gate all three write surfaces share. The direction here is the
    # opposite of the other four knobs: enforcement does not ask the machine for more work, it makes
    # that owner's other callers wait, so off is the reduction and on is not an admin's call.
    server = Server(owner_id=1, name="foreign-1", connect_mode=ConnectMode.direct,
                    engine_url="http://127.0.0.1:9", share_scope=ShareScope.owner,
                    residency_enabled=False)
    assert reduction_refusal(server, 2, residency_enabled=True) is not None
    server_on = Server(owner_id=1, name="foreign-2", connect_mode=ConnectMode.direct,
                       engine_url="http://127.0.0.1:9", share_scope=ShareScope.owner,
                       residency_enabled=True)
    assert reduction_refusal(server_on, 2, residency_enabled=False) is None
    assert reduction_refusal(server, 2, residency_enabled=False) is None
    # The owner is answering for their own machine: no refusal either way.
    assert reduction_refusal(server_on, 1, residency_enabled=True) is None
