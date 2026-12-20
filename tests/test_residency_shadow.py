"""Shadow residency scheduling (#165 Phase 2b): a decision that never acts.

The planner answers the Phase-3 question at every dispatch — would a residency window have
protected a warm conversation on this (server, model) pair, and what would holding it have
cost and saved? — and the answer is recorded on the request-log row. Nothing here may delay
or reorder a request: the acceptance bar for this phase is that routing is unchanged while
the counterfactual accumulates (§8 Phase 2, §5 discardability).

Covered: the §3 gate arithmetic itself (floor, horizon = window + deficit turn costs,
hold cap as the starvation floor, idle residency expiring like the Phase-1 identity rule),
the turn-cost EMA fed only by served turns, the kill switch costing literally nothing, the
request-log shadow columns end to end through the proxy (and staying NULL when off), and the
shadow verdict the thrash report derives from those rows.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import uuid
from datetime import timedelta

import httpx
import uvicorn
from fastapi import FastAPI, Request
from sqlmodel import select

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
    utcnow,
)
from buncha_ai.monitor.thrash import thrash_report
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.routing.conversation import ConvIdentity
from buncha_ai.routing.log_writer import flush_logs
from buncha_ai.routing.residency import residency_planner
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import RUNTIME_SETTINGS

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
DEAD_ENGINE = "http://127.0.0.1:59997"

engine_app = FastAPI()


@engine_app.get("/v1/models")
async def _models(request: Request):
    port = request.url.port
    return {"object": "list", "data": [
        {"id": f"chat-{port}", "object": "model", "owned_by": "mock", "context_length": 4096},
    ]}


@engine_app.post("/v1/chat/completions")
async def _chat(request: Request):
    body = await request.json()
    return {
        "id": "c", "object": "chat.completion", "model": body.get("model"),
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
    """Planner state isolated to one test, with the shadow knobs pinned to given values."""
    residency_planner.clear()
    with _settings(**overrides):
        yield
    residency_planner.clear()


def _conv(conv_id: str, chain_chars: int) -> ConvIdentity:
    return ConvIdentity(conversation_id=conv_id, turn_no=1, prefix_blocks=0, chain_chars=chain_chars)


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
        session.add(ClientKey(user_id=user_id, name="shadow-key", key_hash=hash_token(raw),
                              key_prefix="sk-lr-test", priority=KeyPriority.medium))
        await session.commit()
    return raw


async def _create_direct_server(owner_id: int, engine_port: int) -> int:
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=f"shadow-{engine_port}", connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", share_scope=ShareScope.owner,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    await discover_server(server_id)
    return server_id


async def _send(router_port: int, key: str, model: str, marker: str) -> None:
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(
            f"http://127.0.0.1:{router_port}/v1/chat/completions",
            json={"model": model, "messages": [{"role": "user", "content": marker}]},
            headers={"authorization": f"Bearer {key}"},
        )
        assert r.status_code == 200, r.text


async def _rows(model: str) -> list[RequestLog]:
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        return list((await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model).order_by(RequestLog.id)
        )).all())


def test_shadow_knobs_are_runtime_tunable():
    # #165 control plane: the subsystem is adjustable and disable-able from the web UI.
    assert {
        "conv_shadow_enabled", "conv_residency_floor_chars", "conv_residency_window_s",
        "conv_residency_deficit_turns", "conv_residency_hold_cap_s", "conv_prefill_ms_per_kchar",
    } <= set(RUNTIME_SETTINGS)


def test_kill_switch_costs_nothing_and_leaves_no_state():
    # #344 gave this pair table a second reader — the eviction shadow — so "no bookkeeping at all"
    # is now both switches off. #165's own contract is untouched: `decide` answers from
    # `conv_shadow_enabled` alone, so with only that one off no hold is weighed and no column is
    # written, whatever the eviction shadow is recording.
    with _planner(conv_shadow_enabled=False, model_evict_shadow_enabled=False,
                  conv_residency_floor_chars=1_000):
        residency_planner.note_dispatch(1, "m", _conv("a", 40_000), now=100.0)
        residency_planner.note_completion(1, "m", "a", ok=True, latency_ms=1_000, now=101.0)
        assert residency_planner._pairs == {}  # off means no bookkeeping, not a different answer
        d = residency_planner.decide(1, "m", _conv("b", 1_000), now=102.0)
        assert not d.eligible and d.hold_ms is None and d.saved_ms is None and d.interrupt_id is None

    with _planner(conv_shadow_enabled=False, model_evict_shadow_enabled=True,
                  conv_residency_floor_chars=1_000):
        # #344 reading this table must not make #165's shadow answer: the residency hold is still
        # gated on its own switch alone (#165's kill switch is not widened by a second reader).
        residency_planner.note_dispatch(1, "m", _conv("a", 40_000), now=100.0)
        residency_planner.note_completion(1, "m", "a", ok=True, latency_ms=1_000, now=101.0)
        assert residency_planner._pairs, "the eviction shadow needs the resident's chain size"
        d = residency_planner.decide(1, "m", _conv("b", 1_000), now=102.0)
        assert not d.eligible and d.hold_ms is None and d.saved_ms is None and d.interrupt_id is None


def test_below_the_floor_interleaving_stays_fair():
    overrides = {"conv_shadow_enabled": True, "conv_residency_floor_chars": 10_000,
                 "conv_residency_window_s": 60, "conv_residency_deficit_turns": 0,
                 "conv_residency_hold_cap_s": 300, "conv_prefill_ms_per_kchar": 250.0}
    with _planner(**overrides):
        residency_planner.note_dispatch(1, "m", _conv("small", 5_000), now=100.0)
        assert not residency_planner.decide(1, "m", _conv("other", 1_000), now=100.1).eligible
        # Same pair, a conversation at the floor: now protection is worth considering (§3).
        residency_planner.note_dispatch(1, "m", _conv("big", 20_000), now=100.2)
        d = residency_planner.decide(1, "m", _conv("other", 1_000), now=100.3)
        assert d.eligible and d.interrupt_id == "big"
        # A continuation of the resident chain interrupts nothing.
        assert not residency_planner.decide(1, "m", _conv("big", 21_000), now=100.4).eligible
        # The engine cache belongs to a (server, model) pair, so other pairs are independent.
        assert not residency_planner.decide(2, "m", _conv("other", 1_000), now=100.5).eligible
        assert not residency_planner.decide(1, "other-model", _conv("other", 1_000), now=100.5).eligible


def test_horizon_is_window_plus_deficit_capped_by_the_hold_ceiling():
    overrides = {"conv_shadow_enabled": True, "conv_residency_floor_chars": 1_000,
                 "conv_residency_window_s": 60, "conv_residency_deficit_turns": 2,
                 "conv_residency_hold_cap_s": 300, "conv_prefill_ms_per_kchar": 250.0,
                 "conv_ttl_s": 1_800}
    with _planner(**overrides):
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_000.0)
        residency_planner.note_completion(1, "m", "big", ok=True, latency_ms=1_000, now=1_001.0)
        # Horizon = 60 s + 2 turn costs (1 s each) = 62 s from the completion at 1001. One
        # second before it ends, the interrupter would wait the remainder plus the resident's
        # in-flight turn: 1000 + 1000 ms. The saved re-prefill is priced on the protected
        # chain: 40k canonical chars at 250 ms/kchar.
        d = residency_planner.decide(1, "m", _conv("small", 1_000), now=1_062.0)
        assert d.eligible and d.hold_ms == 2_000 and d.saved_ms == 10_000
        assert d.interrupt_id == "big"
        # Past the horizon the window is spent and fair interleaving resumes (§3 boundary).
        assert not residency_planner.decide(1, "m", _conv("small", 1_000), now=1_063.5).eligible

    # The hold ceiling is the starvation floor: a longer horizon can never exceed it.
    with _planner(**{**overrides, "conv_residency_window_s": 600}):
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_000.0)
        residency_planner.note_completion(1, "m", "big", ok=True, latency_ms=1_000, now=1_001.0)
        d = residency_planner.decide(1, "m", _conv("small", 1_000), now=1_001.0)
        assert d.eligible and d.hold_ms == 300_000


def test_turn_cost_ema_uses_served_turns_only():
    overrides = {"conv_shadow_enabled": True, "conv_residency_floor_chars": 1_000,
                 "conv_residency_window_s": 10, "conv_residency_deficit_turns": 2,
                 "conv_residency_hold_cap_s": 300, "conv_prefill_ms_per_kchar": 250.0,
                 "conv_ttl_s": 1_800}
    with _planner(**overrides):
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_000.0)
        residency_planner.note_completion(1, "m", "big", ok=True, latency_ms=1_000, now=1_001.0)
        # EMA (alpha 0.4): 1000 -> 0.6*1000 + 0.4*2000 = 1400. A failed attempt occupies the
        # engine but produces no work worth defending, so it never enters the EMA.
        residency_planner.note_completion(1, "m", "big", ok=True, latency_ms=2_000, now=1_002.0)
        residency_planner.note_completion(1, "m", "big", ok=False, latency_ms=9_000, now=1_003.0)
        # Horizon = 10 s + 2 * 1.4 s = 12.8 s from 1003 -> 800 ms left at 1015, plus the
        # 1400 ms in-flight turn.
        d = residency_planner.decide(1, "m", _conv("small", 1_000), now=1_015.0)
        assert d.eligible and d.hold_ms == 2_200


def test_idle_residency_expires_like_the_identity_rule():
    overrides = {"conv_shadow_enabled": True, "conv_residency_floor_chars": 1_000,
                 "conv_residency_window_s": 60, "conv_residency_deficit_turns": 0,
                 "conv_residency_hold_cap_s": 300, "conv_prefill_ms_per_kchar": 250.0,
                 "conv_ttl_s": 10}
    with _planner(**overrides):
        residency_planner.note_dispatch(1, "m", _conv("big", 40_000), now=1_000.0)
        residency_planner.note_completion(1, "m", "big", ok=True, latency_ms=1_000, now=1_001.0)
        assert residency_planner.decide(1, "m", _conv("small", 1_000), now=1_005.0).eligible
        # Idle past the resumability window: its cache is gone in physical reality, so there is
        # no residency left to defend — and the shadow state is dropped, not kept warm.
        assert not residency_planner.decide(1, "m", _conv("small", 1_000), now=1_012.0).eligible
        assert (1, "m") not in residency_planner._pairs


# --------------------------------------------------------------------------- request path
def test_shadow_columns_record_the_counterfactual():
    async def _go() -> list[RequestLog]:
        engine_port, router_port = _free_port(), _free_port()
        engine = await _start(engine_app, engine_port)
        router = await _start(router_app, router_port)
        try:
            admin_id = await _admin_id()
            key = await _create_key(admin_id)
            model = f"chat-{engine_port}"
            await _create_direct_server(admin_id, engine_port)
            residency_planner.clear()
            with _settings(conv_shadow_enabled=True, conv_residency_floor_chars=64,
                           conv_residency_window_s=60, conv_residency_deficit_turns=1):
                # Conversation A dispatches first (nothing resident -> evaluated, no hold);
                # conversation B arrives while A is resident and above the floor.
                await _send(router_port, key, model, "A" * 200)
                await _send(router_port, key, model, "B" * 30)
                # Off again: two further conversations leave the columns empty and the planner
                # holding no state at all — which since #344 means both residency shadows, because
                # the eviction shadow reads the same pair table.
                residency_planner.clear()
                with _settings(conv_shadow_enabled=False, model_evict_shadow_enabled=False):
                    await _send(router_port, key, model, "C" * 200)
                    await _send(router_port, key, model, "D" * 200)
                assert residency_planner._pairs == {}
            return await _rows(model)
        finally:
            await _shutdown(engine, router)

    rows = asyncio.run(_go())
    assert len(rows) == 4
    first, second, third, fourth = rows
    # Evaluated but nothing to protect: recorded as False, not NULL. NULL stays reserved for
    # "not evaluated", which is exactly what the two shadow-off rows below read as (#66).
    assert first.shadow_conv_eligible is False
    assert first.shadow_hold_ms is None and first.shadow_saved_ms is None
    assert first.shadow_interrupt_id is None
    assert second.shadow_conv_eligible is True
    assert second.shadow_hold_ms is not None and second.shadow_hold_ms > 0
    assert second.shadow_saved_ms is not None and second.shadow_saved_ms > 0
    assert second.shadow_interrupt_id == first.conversation_id
    assert third.shadow_conv_eligible is None and third.shadow_hold_ms is None
    assert third.shadow_saved_ms is None and third.shadow_interrupt_id is None
    assert fourth.shadow_conv_eligible is None
    # The counterfactual never changes the served answer: all four are ordinary 200s on the
    # same server, and `queue_wait_ms` is still the real queue time, not a residency hold.
    assert all(r.status == 200 and r.server_id is not None for r in rows)
    assert all(r.queue_wait_ms is not None for r in rows)
    # #532's Q2 ruling: the figures above have to name the box they were computed from, or a dispatch the
    # fleet award later moves leaves `router.example`'s hold attributed to the machine that served. Here the walk
    # asked one machine and served on it, so the id matches `server_id` — which is the point: the column
    # is the ask's, and `server_id` is the answer's, and the ledger can now say they differed. A
    # shadow-off row keeps NULL, because nothing was computed to attribute (#66).
    assert first.shadow_residency_server_id == first.server_id, (
        "the first ask's counterfactual has no machine on its row, so its figures are unattributable")
    assert second.shadow_residency_server_id == second.server_id, (
        f"a row that paid nothing still names no machine for its hold (asked={second.shadow_residency_server_id})")
    assert third.shadow_residency_server_id is None, (
        "the shadow was never asked and its machine id reads as though it was")
    assert fourth.shadow_residency_server_id is None, (
        "the second shadow-off row answered with a machine id")


# --------------------------------------------------------------------------- report
async def _seed_report() -> dict:
    """Three servers with seeded shadow outcomes: agreeing, contradicting, un-evaluated."""
    suffix = uuid.uuid4().hex[:8]
    factory = get_session_factory()
    async with factory() as s:
        admin = User(username=f"sh-admin-{suffix}", password_hash=hash_password("shpass123"),
                     is_admin=True, is_active=True)
        s.add(admin)
        await s.commit()
        await s.refresh(admin)
        servers: dict[str, int] = {}
        for label in ("agree", "quiet", "off"):
            srv = Server(owner_id=admin.id, name=f"sh-{label}-{suffix}",
                         connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE,
                         share_scope=ShareScope.owner)
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            assert srv.id is not None
            servers[label] = srv.id

        def log(server_id: int, conv: str | None, *, chars: int | None, prompt: int, cached: int,
                ttft: int, latency: int, queue_wait: int = 0, turn: int = 1,
                eligible: bool | None = None, hold: int | None = None,
                saved: int | None = None, interrupt: str | None = None) -> RequestLog:
            return RequestLog(
                user_id=admin.id, server_id=server_id, model_requested="big", model_resolved="big",
                status=200, conversation_id=conv, conv_turn_no=turn, conv_chain_chars=chars,
                prompt_tokens=prompt, cached_tokens=cached, ttft_ms=ttft, latency_ms=latency,
                queue_wait_ms=queue_wait, streamed=True,
                shadow_conv_eligible=eligible, shadow_hold_ms=hold, shadow_saved_ms=saved,
                shadow_interrupt_id=interrupt,
            )

        # `agree`: interleaving measured expensive AND the shadow hold would have paid.
        s.add(log(servers["agree"], "big", chars=40_000, prompt=20_000, cached=0,
                  ttft=5_000, latency=6_000, eligible=False))
        s.add(log(servers["agree"], "big", chars=41_000, prompt=20_500, cached=19_000,
                  ttft=200, latency=1_200, turn=2, eligible=False))
        s.add(log(servers["agree"], "small", chars=500, prompt=300, cached=0, ttft=100,
                  latency=900, queue_wait=1_000, eligible=True, hold=1_500, saved=3_000,
                  interrupt="big"))
        s.add(log(servers["agree"], "big", chars=43_000, prompt=21_500, cached=0,
                  ttft=4_900, latency=5_500, turn=3, eligible=False))

        # `quiet`: the shadow hold would have paid, but the measured history says the resume
        # landed on its own cold baseline -> no re-prefill waste to defend.
        s.add(log(servers["quiet"], "big", chars=40_000, prompt=20_000, cached=0,
                  ttft=5_000, latency=6_000, eligible=False))
        s.add(log(servers["quiet"], "small", chars=1_000, prompt=500, cached=0, ttft=100,
                  latency=800, queue_wait=1_500, eligible=True, hold=2_000, saved=3_000,
                  interrupt="big"))
        s.add(log(servers["quiet"], "big", chars=41_000, prompt=20_500, cached=0,
                  ttft=4_800, latency=5_600, turn=2, eligible=False))

        # `off`: shadow never evaluated -> the counterfactual is simply unmeasured.
        s.add(log(servers["off"], "big", chars=40_000, prompt=20_000, cached=0,
                  ttft=5_000, latency=6_000))
        s.add(log(servers["off"], "other", chars=1_000, prompt=500, cached=0, ttft=100, latency=800))

        await s.commit()
        return {"admin_id": admin.id, **servers}


def _report(server_ids: list[int]) -> dict:
    async def _go() -> dict:
        async with get_session_factory()() as s:
            return await thrash_report(s, since=utcnow() - timedelta(hours=24), server_ids=server_ids)

    return asyncio.run(_go())


def _server(report: dict, server_id: int) -> dict:
    return next(e for e in report["servers"] if e["server_id"] == server_id)


def test_report_prices_shadow_holds_against_real_queue_waits():
    seed = asyncio.run(_seed_report())

    agree = _server(_report([seed["agree"]]), seed["agree"])
    sh = agree["shadow"]
    assert sh["evaluated_dispatches"] == 4 and sh["holds"] == 1
    assert sh["hold_ms"] == 1_500 and sh["saved_ms"] == 3_000
    # The request really queued 1000 ms, so enforcement would only have added 500 ms of wait.
    assert sh["added_delay_ms"] == 500 and sh["observed_queue_ms"] == 1_000
    assert sh["saved_over_added"] == 6.0 and sh["verdict"] == "worth-enforcing"
    assert [p["interrupt_id"] for p in sh["top_protected"]] == ["big"]
    # History and shadow agree: this server is ready for Phase 3 enforcement.
    assert agree["verdict"] == "enforce-candidate" and agree["recommendation"] == "enforce-ready"

    quiet = _server(_report([seed["quiet"]]), seed["quiet"])
    assert quiet["shadow"]["verdict"] == "worth-enforcing"
    assert quiet["shadow"]["added_delay_ms"] == 500 and quiet["shadow"]["saved_over_added"] == 6.0
    assert quiet["verdict"] == "do-not-enforce"
    assert quiet["recommendation"] == "shadow-candidate-history-quiet"

    off = _server(_report([seed["off"]]), seed["off"])
    assert off["shadow"]["verdict"] == "not-evaluated"
    assert off["shadow"]["evaluated_dispatches"] == 0 and off["shadow"]["holds"] == 0
    assert off["recommendation"] == "shadow-not-evaluated"

    whole = _report([seed["agree"], seed["quiet"], seed["off"]])
    assert whole["shadow"]["holds"] == 2 and whole["shadow"]["saved_ms"] == 6_000
    assert whole["shadow"]["added_delay_ms"] == 1_000 and whole["shadow"]["saved_over_added"] == 6.0
    assert "Enforce-ready" in whole["verdict"]


def test_report_says_the_counterfactual_is_unmeasured_when_off():
    seed = asyncio.run(_seed_report())
    report = _report([seed["off"]])
    assert report["shadow"]["verdict"] == "not-evaluated"
    assert "conv_shadow_enabled" in report["verdict"]
