"""Pin displacement shadow (#352): a verdict about a client's slot that never acts.

A connection pin is a preference (§6.4), and #122/#314 already drop or demote it when the pinned
server cannot usefully take the request. What nothing measured was *why* the client lost its turn —
whether the waiters on that machine actually outrank this request (§6.1) or the machine is merely
full — and what leaving it costs. The planner answers that at the dispatch boundary and the answer
rides the ledger row; nothing here may move, delay or reorder a request, so the acceptance bar is
that routing is identical with the shadow on and with it off (§5 discardability).

Both dispatch rigs send one conversation turn by turn (`_Conversation`), because since #868 the pin
they watch is keyed on the conversation and a fresh message per request would be a fresh pin per request.

Covered: the verdict vocabulary and the reason each one names, the prefix priced with #165's own
prefill rate, the flip window's bound on repeat displacement (and the rule that a refusal to move
does not extend it), `outranking_waiters` mirroring `_pop_next`'s owner-then-shared pass, the three
ledger columns' shape and their path end to end through the proxy including staying NULL when the
switch is off, and the aggregate report with #206 masking over both the foreign key and the foreign
pinned machine.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import time
import uuid
from datetime import timedelta

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select

from buncha_ai import settings_catalog
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    ServerModel,
    ShareScope,
    User,
    utcnow,
)
from buncha_ai.monitor import analytics
from buncha_ai.monitor.analytics import OTHER_KEY, OTHER_SERVER, flip_report
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.routing import displacement
from buncha_ai.routing.log_writer import flush_logs
from buncha_ai.routing.pins import pin_table
from buncha_ai.routing.scheduler import QueueEntry, ServerScheduler, scheduler_registry
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import RUNTIME_SETTINGS

# Long set (#354): 5.2 s measured — each test pays real argon2 hashes and waits on real router timers.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59995"
PREFILL_MS_PER_KCHAR = 250.0
_ENGINE_REPLY = "ok"  # what the mock engine answers every turn with, and what a transcript appends

KNOBS = {
    "conv_prefill_ms_per_kchar": PREFILL_MS_PER_KCHAR,
    "conv_telemetry_enabled": True,
    "pin_flip_shadow_enabled": True,
    "pin_flip_cooldown_s": 90.0,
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
def _clock(**overrides):
    """Flip windows isolated to one test, with the #352 knobs pinned to given values."""
    displacement.reset()
    with _settings(**{**KNOBS, **overrides}):
        yield
    displacement.reset()


def _decide(*, pinned_id: int | None = 5, pinned_startable: bool = False,
            outranking: int = 1, alt_count: int = 1, chars: int | None = None,
            now: float = 100.0, key_id: int | None = 1, model: str = "m"):
    return displacement.decide(
        key_id=key_id, model=model, pinned_id=pinned_id, pinned_startable=pinned_startable,
        outranking=outranking, alt_count=alt_count, chain_chars=chars, now=now)


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def _start(app_obj: FastAPI, port: int):
    config = uvicorn.Config(app_obj, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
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


async def _create_client_user(name: str) -> int:
    """A normal account that owns no machine here — #352's displaced client is a key's caller."""
    factory = get_session_factory()
    async with factory() as session:
        user = User(username=name, password_hash=hash_password("flippass123"),
                    is_admin=False, is_active=True)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        assert user.id is not None
        return user.id


async def _create_key(user_id: int, name: str) -> tuple[str, int]:
    raw = generate_client_key()
    factory = get_session_factory()
    async with factory() as session:
        key = ClientKey(user_id=user_id, name=name, key_hash=hash_token(raw),
                        key_prefix="sk-lr-flip", priority=KeyPriority.medium, privacy_mode=False)
        session.add(key)
        await session.commit()
        await session.refresh(key)
        assert key.id is not None
        return raw, key.id


async def _create_server(owner_id: int, engine_port: int, *, name: str) -> int:
    """A shared machine with one slot: one in-flight request saturates it — the shape #352 names.

    Shared with everyone because the displaced caller must not own it: SPEC-P1's owner rung (#494)
    decides which waiters a request outranks, and an owner caller would be measured against the wrong
    rung.
    """
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=f"{name}-{engine_port}", connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", max_concurrent=1,
            share_scope=ShareScope.all,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    await discover_server(server_id)
    return server_id


async def _wait_models(server_id: int, timeout_s: float = 10.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    factory = get_session_factory()
    while loop.time() < deadline:
        async with factory() as session:
            rows = (await session.exec(
                select(ServerModel).where(ServerModel.server_id == server_id)
            )).all()
        if rows:
            return True
        await asyncio.sleep(0.05)
    return False


def _make_engine(model: str, served_by: str) -> FastAPI:
    """A mock OpenAI engine whose reply latency the request itself chooses.

    `delay` rides the forwarded body, so one test can hold a chosen server's only slot for as long as
    it needs to — the shape #352 measures is a pinned machine mid-request, and that has to be real
    admission state, not a slowed engine that also slows every other candidate.
    """
    app_obj = FastAPI(openapi_url=None)

    @app_obj.get("/v1/models")
    async def _models():
        return {"object": "list", "data": [{"id": model, "object": "model", "owned_by": "mock"}]}

    @app_obj.post("/v1/chat/completions")
    async def _chat(request: Request):
        body = await request.json()
        await asyncio.sleep(float(body.get("delay") or 0))
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:8]}", "object": "chat.completion",
            "created": int(time.time()), "model": model, "served_by": served_by,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": _ENGINE_REPLY},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    return app_obj


class _Conversation:
    """A client that keeps its transcript, so every request is the next turn of ONE conversation.

    #868 keys the connection pin on the conversation, and `routing/conversation.py` only resumes an
    identity when the body reproduces that conversation's deepest chain hash. So a rig that sends one
    fresh message per request is really a rig about several conversations, and the pin a test is watching
    belongs to the first of them — every pin assertion would then be about a conversation the next request
    never reads. These two tests therefore send transcripts.

    The assistant turn is written here rather than lifted from the reply because the mock engine's answer
    is the constant `_ENGINE_REPLY`, so the next turn's bytes are known before the request returns. That
    is what lets a request be issued while the one before it is still in flight — which is the whole
    rig — and it makes the order of the calls load-bearing: a turn resumes the conversation only if the
    previous turn has already been *looked up*, and each caller sleeps before issuing its successor.
    """

    def __init__(self) -> None:
        self._messages: list[dict] = []

    def turn(self, marker: str) -> list[dict]:
        """The body for the next turn, with the transcript advanced past it."""
        body = [*self._messages, {"role": "user", "content": marker}]
        self._messages = [*body, {"role": "assistant", "content": _ENGINE_REPLY}]
        return body


def _pin_for(model: str) -> int | None:
    """The machine this model is pinned to, or None (#868: pins are per conversation).

    These rigs run one conversation, so "the model's pin" and "the conversation's pin" name the same
    thing, and the model is the only handle a test has mid-flight: the ledger row carrying the
    conversation id has not been written yet. `preview(limit=…)` reads past the admin route's head so a
    pin cannot hide in a list the test asked to be shorter, and it sweeps nothing.
    """
    pins = [p.server_id for p in pin_table.preview(limit=100_000).pins if p.model == model]
    assert len(pins) <= 1, f"this rig means to have one conversation, and it has {len(pins)} pins"
    return pins[0] if pins else None


async def _chat(client: httpx.AsyncClient, key: str, model: str, marker: str,
                *, delay: float = 0.0, messages: list[dict] | None = None) -> httpx.Response:
    """Send one turn. `messages` is the whole transcript (#868's conversations); bare `marker` is a
    single-shot body, which is its own conversation and is what the tests that do not care about the pin
    send."""
    return await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "messages": messages or [{"role": "user", "content": marker}],
              "delay": delay},
    )


async def _hold_slot(server_id: int, rank: int, model: str, loop: asyncio.AbstractEventLoop,
                     *, outranking_user_id: int) -> QueueEntry:
    """Queue a strictly better-ranked waiter on a server that is already busy.

    Written straight onto the scheduler because the outranking traffic is not this client's: #352's
    question is about *other* requests on the pinned machine, and a `high` key's request arriving at
    the wrong instant would make the test flaky rather than wrong.
    """
    sched = scheduler_registry.peek(server_id)
    assert sched is not None, f"no scheduler for server {server_id} — it was never dispatched"
    waiter = QueueEntry(rank=rank, enqueue_time=time.monotonic(), seq=0,
                        future=loop.create_future(), user_id=outranking_user_id, model=model)
    sched.enqueue(waiter)
    return waiter


async def _rows(model: str) -> list[RequestLog]:
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        return list((await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model).order_by(RequestLog.id)
        )).all())


# --------------------------------------------------------------------------- control plane
def test_the_two_knobs_are_runtime_tunable_and_claimed_by_a_card():
    assert {"pin_flip_shadow_enabled", "pin_flip_cooldown_s"} <= set(RUNTIME_SETTINGS)
    # #251's tier: both belong to a card, so neither can fall through to the "Other" fail-safe,
    # and both are internals rather than first-week knobs (#352's switch costs nothing to leave on).
    assert {"pin_flip_shadow_enabled", "pin_flip_cooldown_s"} <= set(settings_catalog.ADVANCED_KEYS)
    carded = {key for _cid, _title, _blurb, keys in settings_catalog.ROUTING_GROUPS for key in keys}
    assert {"pin_flip_shadow_enabled", "pin_flip_cooldown_s"} <= carded


# --------------------------------------------------------------------------- the planner
def test_off_no_pin_or_a_pinned_server_that_can_start_asks_nothing():
    with _clock(pin_flip_shadow_enabled=False):
        # Off costs no verdict: the columns stay NULL, which reads "not evaluated" (#66), and the
        # clock stays empty rather than holding a window nobody armed.
        assert _decide(outranking=3, alt_count=2) is None
        assert displacement.cooldown_remaining_s(1, "m") == 0.0
    with _clock():
        assert _decide(pinned_id=None) is None  # no pin at dispatch: nothing to weigh
        assert _decide(pinned_startable=True, outranking=3, alt_count=2) is None  # the pin is working
        assert _decide(key_id=None, outranking=3, alt_count=2) is not None  # #208's caller still judged


def test_the_verdict_names_the_reason_the_pin_is_being_dropped():
    with _clock():
        # Outranked with nowhere to go: staying is the honest answer, so it is not a flip.
        assert _decide(alt_count=0, outranking=2).verdict == displacement.VERDICT_NO_ALT
        # #672: and the same verdict with nobody outranking it. `decide` returns `no_alt` on
        # `alt_count <= 0` before it looks at `outranking`, so this verdict is a statement about
        # capacity and never about priority — which is why its wording, and the operator's reading of
        # a fleet where it is 99.5 % of verdicts, had to be corrected rather than re-derived.
        assert _decide(alt_count=0, outranking=0).verdict == displacement.VERDICT_NO_ALT
        # A peer could start it, but nobody ahead of it beats this request's rank: the cache is
        # spent for capacity, not for priority, which the maintainer's rule does not endorse.
        assert _decide(alt_count=1, outranking=0).verdict == displacement.VERDICT_LOAD
        # Strictly better rank is what turns it into displacement — `outranking_waiters` excludes
        # same-rank waiters, because those are fair competition for the next slot.
        assert _decide(alt_count=1, outranking=1).verdict == displacement.VERDICT_DISPLACED
        assert displacement.VERDICTS == (
            "displaced", "cooldown", "load", "no_alt", "chain")


def test_the_abandoned_prefix_is_priced_with_the_residency_shadows_own_rate():
    with _clock():
        # Same rate #165 uses, so the two shadows quote one fleet number rather than each inventing
        # one: 4 000 canonical chars at 250 ms/kchar is one second of prefill.
        assert _decide(chars=4_000).cost_ms == 1_000
        # No instrumented chain means nothing to price — an unknown, never a zero cost (#66).
        assert _decide(chars=None).cost_ms is None
        assert _decide(alt_count=0, chars=None).cost_ms is None


def test_the_window_bounds_repeat_displacement_and_a_refusal_does_not_extend_it():
    with _clock(pin_flip_cooldown_s=90.0):
        assert _decide(now=100.0).verdict == displacement.VERDICT_DISPLACED
        assert displacement.note(displacement.VERDICT_DISPLACED, 1, "m", now=100.0) == 90.0
        assert displacement.cooldown_remaining_s(1, "m", now=101.0) == 89.0
        # The same client, same model, inside the window: the flip-flop the limit exists to stop.
        assert _decide(now=110.0).verdict == displacement.VERDICT_COOLDOWN
        # Every refusal to move leaves the window to run out on its own. Re-arming here would extend
        # the hold each time the client is refused, so a client stuck behind higher-priority traffic
        # would never be allowed to move again — the opposite of the rule (#352 item 3).
        for stamp in (120.0, 140.0, 170.0):
            assert displacement.note(displacement.VERDICT_COOLDOWN, 1, "m", now=stamp) == 0.0
        assert displacement.cooldown_remaining_s(1, "m", now=189.5) == 0.5
        assert _decide(now=190.5).verdict == displacement.VERDICT_DISPLACED
        # The window is per (key, model) — the credential's pair, which a pin no longer shares (#868) —
        # so one client's churn cannot hold another key's requests in place.
        assert _decide(now=191.0, key_id=2).verdict == displacement.VERDICT_DISPLACED
        assert _decide(now=191.0, model="other-model").verdict == displacement.VERDICT_DISPLACED
        # A keyless caller has nothing to arm: no key row to identify, so no window to count.
        assert displacement.note(displacement.VERDICT_DISPLACED, None, "m", now=191.0) == 0.0
        assert displacement.cooldown_remaining_s(None, "m", now=191.0) == 0.0


def test_only_a_verdict_that_would_move_the_client_arms_the_window():
    with _clock():
        for verdict in (displacement.VERDICT_LOAD, displacement.VERDICT_NO_ALT,
                        displacement.VERDICT_CHAIN):
            assert displacement.note(verdict, 1, "m", now=100.0) == 0.0, verdict
        assert displacement.cooldown_remaining_s(1, "m", now=100.5) == 0.0
        assert _decide(now=100.5).verdict == displacement.VERDICT_DISPLACED


def test_a_zero_window_turns_the_limit_off_without_turning_the_shadow_off():
    with _clock(pin_flip_cooldown_s=0.0):
        assert displacement.note(displacement.VERDICT_DISPLACED, 1, "m", now=100.0) == 0.0
        # Every displacement stays eligible, so Analytics shows the churn with nothing holding it.
        for stamp in (100.0, 101.0, 102.0):
            assert _decide(now=stamp).verdict == displacement.VERDICT_DISPLACED


# --------------------------------------------------------------------------- the queue's own order
def test_outranking_counts_waiters_on_a_higher_rung_of_the_ladder():
    async def _go() -> None:
        loop = asyncio.get_running_loop()
        sched = ServerScheduler(1, owner_id=7, max_concurrent=1)
        sched.active = 1  # busy: an enqueue cannot dispatch, so the waiters stay queued

        def entry(rank: int, user_id: int | None, *, cancelled: bool = False) -> QueueEntry:
            return QueueEntry(rank=rank, enqueue_time=1.0, seq=0,
                              future=loop.create_future(), user_id=user_id,
                              cancelled=cancelled, model="m")

        sched.enqueue(entry(1, 7))                       # the owner's own high-priority waiter
        sched.enqueue(entry(4, 8))                       # another account at medium rank
        stale = entry(2, 8)                              # better-ranked, but the caller hung up
        sched.enqueue(stale)
        sched.cancel_waiter(stale)                       # #169: dropped from the line and the count
        assert sched.queued == 2
        # SPEC-P1's ladder (#494): the owner's rank-4 request is on the rung above the stranger's rank-4
        # waiter, so only the owner's own rank-1 waiter is ahead of it.
        assert sched.outranking_waiters(4, 7) == 1
        # A stranger rank-4 request waits behind the owner's rank-1 waiter, but not behind the
        # same-rank waiter: inside one rung the ladder orders on arrival, which is fair competition,
        # not displacement.
        assert sched.outranking_waiters(4, 8) == 1
        # What the ladder changes against both superseded orders: a stranger asking rank 1 *is* behind
        # the owner's rank-1 waiter — same rank, and the owner flag orders inside a rung. The owner pass
        # never counted it (wrong pass), and #393's rank-first order never counted it (rank tie).
        assert sched.outranking_waiters(1, 8) == 1
        # #208's keyless caller is in the bottom band with no account to carry the owner flag, so both
        # credentialed waiters are on rungs above it.
        assert sched.outranking_waiters(10, None) == 2

    asyncio.run(_go())


# --------------------------------------------------------------------------- the dispatch path
def test_the_ledger_records_why_a_pinned_client_left_its_server_and_routing_is_unchanged():
    """The whole trade on the ledger, with routing identical to the same fleet with the shadow off.

    Two servers behind one shared model, one key pinned to the first of them, that machine busy on
    another request, and a strictly better-ranked waiter queued behind it. That is #352's shape
    exactly, and #122 and #314 already send the pinned client to the idle peer without the shadow;
    what the shadow adds is the record of *why*, on the row that made the move. The second run
    repeats the same sequence with the switch off, so "shadow on changes nothing about routing" is
    demonstrated rather than asserted.
    """
    async def _go() -> dict:
        model = f"flip-{uuid.uuid4().hex[:8]}"
        port_a, port_b, router_port = _free_port(), _free_port(), _free_port()
        engine_a = await _start(_make_engine(model, "A"), port_a)
        engine_b = await _start(_make_engine(model, "B"), port_b)
        router = await _start(app, router_port)
        client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=30)
        loop = asyncio.get_running_loop()
        waiters: list[tuple[ServerScheduler, QueueEntry]] = []
        try:
            admin_id = await _admin_id()
            # A caller who does *not* own either machine, on a server shared with everyone: SPEC-P1's
            # owner rung (#494) is what decides whether a waiter outranks it, so a test whose key owned
            # the server would be measuring the wrong rung.
            stranger_id = await _create_client_user(f"flip-client-{model[:8]}")
            key, key_id = await _create_key(stranger_id, "flip-key")
            conv = _Conversation()  # #868: every request below is one conversation, so one pin
            server_a = await _create_server(admin_id, port_a, name="flipa")
            server_b = await _create_server(admin_id, port_b, name="flipb")
            assert server_a < server_b  # everything else tied: A ranks first, so the pin lands on A
            assert await _wait_models(server_a) and await _wait_models(server_b)

            async def _displace() -> tuple[httpx.Response, httpx.Response]:
                """Hold A's only slot, queue a better-ranked request behind it, send a pinned one.

                Returns (the moved request's reply, the request that held A's slot). `held` finishes
                last, so it re-pins the conversation to A — both runs below start from the same pin.

                Each turn is issued only after the one before it has been looked up (the 0.3 s below),
                which is what keeps them turns of one conversation rather than three forks of it.
                """
                held_task = asyncio.create_task(
                    _chat(client, key, model, "held", delay=1.5, messages=conv.turn("held")))
                await asyncio.sleep(0.3)  # A is now mid-engine on its only slot
                sched_a = scheduler_registry.peek(server_a)
                assert sched_a is not None, "A was never dispatched, so it has no scheduler"
                waiter = await _hold_slot(server_a, 1, model, loop, outranking_user_id=stranger_id)
                waiters.append((sched_a, waiter))
                moved = await _chat(client, key, model, "x" * 4_000,
                                    messages=conv.turn("x" * 4_000))
                sched_a.cancel_waiter(waiter)  # before A drains, so A is free again afterwards
                held = await held_task
                assert moved.status_code == 200 and moved.json()["served_by"] == "B", moved.text
                assert held.status_code == 200 and held.json()["served_by"] == "A", held.text
                return moved, held

            displacement.reset()
            with _settings(**KNOBS):
                warm = await _chat(client, key, model, "warm", messages=conv.turn("warm"))
                assert warm.status_code == 200 and warm.json()["served_by"] == "A", warm.text
                await _displace()
                # Read before the switch-off run below: its `displacement.reset()` clears the clock,
                # and this is the evidence that the verdict armed the window.
                armed = displacement.cooldown_remaining_s(key_id, model)
            await flush_logs()
            on_rows = await _rows(model)
            on_last = max(r.id or 0 for r in on_rows)

            # The same sequence with the switch off. The decision to leave the pin is #122 and #314's
            # and still happens; the three columns stay NULL rather than claiming nothing was
            # displaced (#66).
            displacement.reset()
            with _settings(**{**KNOBS, "pin_flip_shadow_enabled": False}):
                await _displace()
            await flush_logs()
            all_rows = await _rows(model)
            return {
                "server_a": server_a, "server_b": server_b, "key_id": key_id, "model": model,
                "on_rows": on_rows, "off_rows": [r for r in all_rows if r.id and r.id > on_last],
                "armed": armed,
            }
        finally:
            for sched, waiter in waiters:
                sched.cancel_waiter(waiter)
            await client.aclose()
            await _shutdown(engine_a, engine_b, router)
            displacement.reset()

    out = asyncio.run(_go())
    rows: list[RequestLog] = out["on_rows"]
    assert [(r.server_id, r.pin_state) for r in rows[:3]] == [
        (out["server_a"], "created"),   # warm-up created the pin on A
        (out["server_b"], "renewed"),   # outranked pinned client served elsewhere (#352's shape)
        (out["server_a"], "hit"),       # the in-flight request that held A's slot
    ], [(r.server_id, r.pin_state, r.status) for r in rows]

    moved = rows[1]
    assert moved.flip_verdict == displacement.VERDICT_DISPLACED
    # The starved side of the trade: the machine the pin named, which is not the machine that
    # answered. Without this column the under-used host is invisible on the row that left it.
    assert moved.flip_pinned_server_id == out["server_a"]
    assert moved.server_id == out["server_b"]
    assert moved.flip_cost_ms == int((moved.conv_chain_chars or 0) / 1000.0 * PREFILL_MS_PER_KCHAR)
    assert moved.flip_cost_ms is not None and moved.flip_cost_ms > 0
    # #673: and the number the verdict was weighed against, which is the part the verdict could not
    # carry. This rig holds exactly one outranking waiter on A, so the row has to say one — the figure
    # #352's rule turns on, readable off the ledger instead of off a log line the operator is not
    # reading, and the same number the `pin_flip_shadow` line for this request logged.
    assert moved.flip_outranking == 1
    # The wait a flip would have removed is this row's own queue wait: 0, because #314 sent it to
    # the startable peer. The shadow records the trade, it does not perform one.
    assert moved.queue_wait_ms == 0
    # The window is armed by the verdict, so a second displacement of this pair would be refused.
    assert out["armed"] > 0.0
    # A first request with no pin yet, and a request whose pinned machine could take it, are not
    # verdicts (#66): the shadow only answers when there was a trade to weigh. The count stays absent
    # with them rather than reading 0, because "nobody outranks them" is an answer this shadow never
    # gave on those rows — the distinction #673 exists to keep.
    assert [(r.flip_verdict, r.flip_pinned_server_id, r.flip_cost_ms, r.flip_outranking)
            for r in (rows[0], rows[2])] == [(None, None, None, None), (None, None, None, None)]

    off = [r for r in out["off_rows"] if r.pin_state == "renewed"]
    assert off, "the shadow-off run did not reproduce the dropped pin it is meant to compare with"
    # Off asks nothing, so a row that really did lose its pin reads "not evaluated" rather than a
    # fabricated verdict — and the same decision to leave the pin still happened, on the same pair.
    assert [(r.flip_verdict, r.flip_pinned_server_id, r.flip_cost_ms, r.flip_outranking)
            for r in off] == [(None, None, None, None) for _ in off]
    assert off[0].server_id == out["server_b"]
    assert off[0].queue_wait_ms == 0


# --------------------------------------------------------------------------- #643: the write honours the clock
def test_the_pin_write_honours_the_flip_window_and_a_zero_window_does_not():
    """#643 on the wire: a displaced client's pin is left where it was, and the same shape with the
    limit off moves it.

    This is the gap #643 was filed for, and it is only visible end to end. #352's shadow arms the
    window at the dispatch boundary, and #122's gate has already sent the request to the idle peer —
    so the question is what the *completion* does with the pin afterwards. Before this ticket it
    followed the response, which is why `pin_flip_cooldown_s` could not be tuned to reduce the churn
    its own copy names: the window bounded the verdict, not the movement.

    The pin is read while the request holding A's slot is still in flight, because that request
    finishes on A and refreshes the pin there — reading afterwards would show server A whether or not
    the displaced request's completion had moved it to B, which is the whole thing under test.

    The control is `pin_flip_cooldown_s = 0`, not a cleared clock: a displaced dispatch arms the
    window it is then held by, so the only way to see the pre-#643 behaviour is to turn the limit off
    (`0` arms nothing, which is what the setting's copy says it does).
    """
    async def _go() -> dict:
        model = f"hold-{uuid.uuid4().hex[:8]}"
        port_a, port_b, router_port = _free_port(), _free_port(), _free_port()
        engine_a = await _start(_make_engine(model, "A"), port_a)
        engine_b = await _start(_make_engine(model, "B"), port_b)
        router = await _start(app, router_port)
        client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=30)
        loop = asyncio.get_running_loop()
        waiters: list[tuple[ServerScheduler, QueueEntry]] = []
        try:
            admin_id = await _admin_id()
            stranger_id = await _create_client_user(f"hold-client-{model[:8]}")
            key, _ = await _create_key(stranger_id, "hold-key")
            conv = _Conversation()  # #868: one conversation, so one pin to watch
            server_a = await _create_server(admin_id, port_a, name="holda")
            server_b = await _create_server(admin_id, port_b, name="holdb")
            assert server_a < server_b
            assert await _wait_models(server_a) and await _wait_models(server_b)

            async def _displace() -> tuple[int | None, int]:
                """Send the pinned client to B and report the pin its completion left, plus the holds.

                Returns before the request holding A's slot finishes, for the reason above.
                """
                held_task = asyncio.create_task(
                    _chat(client, key, model, "held", delay=1.2, messages=conv.turn("held")))
                await asyncio.sleep(0.3)  # A is mid-engine on its only slot
                waiter = await _hold_slot(server_a, 1, model, loop, outranking_user_id=stranger_id)
                waiters.append((scheduler_registry.peek(server_a), waiter))
                moved = await _chat(client, key, model, "x" * 4_000,
                                    messages=conv.turn("x" * 4_000))
                pinned, held = _pin_for(model), displacement.pin_writes_held()
                scheduler_registry.peek(server_a).cancel_waiter(waiter)
                held_reply = await held_task
                assert moved.status_code == 200 and moved.json()["served_by"] == "B", moved.text
                assert held_reply.status_code == 200, held_reply.text
                return pinned, held

            displacement.reset()
            with _settings(**KNOBS):
                warm = await _chat(client, key, model, "warm", messages=conv.turn("warm"))
                assert warm.status_code == 200 and warm.json()["served_by"] == "A", warm.text
                assert _pin_for(model) == server_a  # the warm-up created it
                cooled_pin, cooled_held = await _displace()

            # The limit off, and the window the first run armed cleared: `0` stops new windows being
            # armed, and `reset()` is the only way to drop one that is already running (it is what
            # #352's tests and an operator treat as starting the limit's evidence over). Without it
            # this run would be refused for the same reason the first one was, and the comparison
            # would prove nothing. It also zeroes the held-write counter, so what the second run
            # reports is its own.
            displacement.reset()
            with _settings(**{**KNOBS, "pin_flip_cooldown_s": 0.0}):
                assert _pin_for(model) == server_a, (
                    "the pinned machine changed between runs, so the two runs are not comparable")
                cleared_pin, cleared_held = await _displace()
            return {
                "server_a": server_a, "server_b": server_b,
                "cooled_pin": cooled_pin, "cooled_held": cooled_held,
                "cleared_pin": cleared_pin, "cleared_held": cleared_held,
            }
        finally:
            for sched, waiter in waiters:
                sched.cancel_waiter(waiter)
            await client.aclose()
            await _shutdown(engine_a, engine_b, router)
            displacement.reset()

    out = asyncio.run(_go())
    assert out["cooled_pin"] == out["server_a"], (
        "#643: the completion path followed the response and moved a cooling pair's pin")
    assert out["cooled_held"] >= 1, (
        "the pin stayed only because nothing tried to move it: the write never saw the window")
    assert out["cleared_pin"] == out["server_b"], (
        "with the limit off the pin should follow the traffic, which is the behaviour the hold replaces")
    assert out["cleared_held"] == 0, (
        "a refusal was counted on a run whose window was off — the counter is not what it says it is")


# --------------------------------------------------------------------------- schema
def test_the_flip_columns_mean_absent_rather_than_a_saving_nobody_earned():
    """Nullable with no default, and the pinned machine is a bare id rather than a foreign key.

    The same #66 rule as #211's timing columns: an old row, or a request the switch never weighed,
    must come back as absent and never as a 0 ms saving the shadow did not measure. The pinned-server
    id carries no foreign key on purpose — the evidence outlives the machine it names, and a cascade
    would delete the record of why a client was displaced from a server that no longer exists.

    `flip_outranking` (#673) is the column where that rule carries the most weight, because unlike a
    cost a 0 here is a *finding*: it means the router asked whether anyone outranked this request and
    found nobody. So the default has to stay absent — a server default of 0 would silently rewrite
    every pre-#673 row as "asked, nobody outranked them", which is the very conflation the column was
    added to undo, and #352's rule would read as never having triggered.
    """
    for name in ("flip_verdict", "flip_pinned_server_id", "flip_cost_ms", "flip_outranking"):
        column = RequestLog.__table__.columns[name]
        assert column.nullable is True, name
        assert column.default is None and column.server_default is None, name
    assert not RequestLog.__table__.columns["flip_pinned_server_id"].foreign_keys
    assert RequestLog.__table__.columns["flip_outranking"].type.__class__.__name__ == "Integer"


def test_the_outranking_count_is_what_makes_no_alt_readable():
    """#673's whole claim, on the listing: the verdict that conflated two situations splits on the count.

    `no_alt` is returned by `decide` at `alt_count <= 0`, before the outranking count is consulted, so
    before this column a `no_alt` row could not say whether the client was merely late or was outranked
    with nowhere to move — and the live fleet the ticket measured wrote 396 of them in an hour against
    2 `load` rows. Read beside the count the same two rows are two findings. The verdicts that *were*
    weighed against the count carry it too, and the `chain` verdict, which the response-state door
    returns before any rank question, keeps the count absent rather than 0.
    """
    seed = asyncio.run(_seed_report())

    async def _listing() -> list[dict]:
        async with get_session_factory()() as s:
            return await analytics.recent_requests(
                s, since=utcnow() - timedelta(hours=24), user_id=seed["owner_id"], limit=200)

    rows = {r["flip_verdict"]: r for r in asyncio.run(_listing())
            if r["model"] == seed["model"] and not r["masked"]}
    assert rows["no_alt"]["flip_outranking"] == 0, "0 is an answer, and it must not read as absent"
    assert rows["load"]["flip_outranking"] == 0, (
        "`load` is the verdict `decide` reaches only at outranking <= 0, so any other number on one "
        "of these rows means the writer mixed the two readings")
    assert rows["no_alt"]["flip_outranking"] != rows["chain"]["flip_outranking"], (
        "a verdict that never read the count is indistinguishable from one that read nobody")
    assert rows["displaced"]["flip_outranking"] > 0, (
        "`displaced` cannot be reached without an outranking waiter, so a 0 here is not a row the "
        "router can write")


# --------------------------------------------------------------------------- the aggregate
async def _seed_report() -> dict:
    """One owner whose own traffic and another account's traffic both carry flip verdicts.

    Each call writes a fresh pair of accounts and two fresh servers, so *that owner's* window is
    exactly the rows this helper just wrote — which is what lets the assertions below state exact
    figures instead of counting everything every test in this module has inserted into one shared
    database. Rows are inserted with `RequestLog.id` as the chronological key, and the waits are
    chosen so the means are hand-computable: a row with no queue wait must not be averaged as zero.
    """
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    tag = uuid.uuid4().hex[:8]
    factory = get_session_factory()
    async with factory() as s:
        owner = User(username=f"flip-owner-{tag}", password_hash=hash_password("flippass123"),
                     is_admin=False, is_active=True)
        stranger = User(username=f"flip-other-{tag}", password_hash=hash_password("flippass123"),
                        is_admin=False, is_active=True)
        s.add_all([owner, stranger])
        await s.commit()
        await s.refresh(owner)
        await s.refresh(stranger)

        owned_name = f"flip-owned-{tag}"
        theirs_name = f"flip-theirs-{tag}"
        owned = Server(owner_id=owner.id, name=owned_name, connect_mode=ConnectMode.direct,
                       engine_url=DEAD_ENGINE)
        theirs = Server(owner_id=stranger.id, name=theirs_name,
                        connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE)
        s.add_all([owned, theirs])
        await s.commit()
        await s.refresh(owned)
        await s.refresh(theirs)

        k_own = ClientKey(user_id=owner.id, name=f"own-{tag}", key_hash=hash_token(f"k-own-{tag}"),
                          key_prefix="sk-lr-flip")
        k_other = ClientKey(user_id=stranger.id, name=f"other-{tag}",
                            key_hash=hash_token(f"k-oth-{tag}"), key_prefix="sk-lr-flip")
        s.add_all([k_own, k_other])
        await s.commit()
        await s.refresh(k_own)
        await s.refresh(k_other)

        def row(user_id: int, key_id: int, server_id: int | None, model: str, verdict: str,
                pinned: int, cost: int | None, wait: int | None,
                outranking: int | None = None) -> RequestLog:
            return RequestLog(
                user_id=user_id, key_id=key_id, server_id=server_id, model_requested=model,
                status=200, queue_wait_ms=wait, flip_verdict=verdict,
                flip_pinned_server_id=pinned, flip_cost_ms=cost, flip_outranking=outranking,
            )

        # The owner's own traffic on their machine: two displacements (waits 1 000 / 2 000), one
        # held by the window, one moved for capacity with nobody outranking it, one outranked with
        # nowhere to go, and one chain turn with no priced prefix. A second model, displaced once
        # with no wait, keeps the per-(key, model) bucketing honest.
        #
        # #673's counts follow the verdicts by construction rather than being filled in freely, because
        # that is what makes this fixture able to catch a writer that mixes them up: `decide` returns
        # `load` only when `outranking <= 0` and reaches `displaced` or `cooldown` only above it, so a
        # `load` row here carrying a number would be a row the router cannot write. `no_alt` is the
        # verdict the count was written for — it answers before reading outranking, which is exactly
        # where 0 ("late, not outranked") and a number ("outranked and nowhere to move") used to read
        # the same — and `chain` is returned at the response-state door, so its count stays absent.
        big, quiet = f"big-{tag}", f"quiet-{tag}"
        s.add_all([
            row(owner.id, k_own.id, owned.id, big, "displaced", owned.id, 1_000, 1_000, 2),
            row(owner.id, k_own.id, owned.id, big, "displaced", owned.id, 3_000, 2_000, 1),
            row(owner.id, k_own.id, owned.id, big, "cooldown", owned.id, 1_500, None, 4),
            row(owner.id, k_own.id, owned.id, big, "load", owned.id, 500, None, 0),
            row(owner.id, k_own.id, owned.id, big, "chain", owned.id, None, None),
            row(owner.id, k_own.id, owned.id, big, "no_alt", owned.id, 2_000, 4_000, 0),
            row(owner.id, k_own.id, owned.id, quiet, "displaced", owned.id, 1_000, None, 1),
        ])
        # Another account's traffic, on the owner's machine, pinned to a machine the owner has no
        # claim on: figures the owner keeps, both identities withheld (#206).
        s.add_all([
            row(stranger.id, k_other.id, owned.id, big, "displaced", theirs.id, 6_000, 5_000, 3),
            row(stranger.id, k_other.id, owned.id, big, "cooldown", theirs.id, 2_000, None, 2),
        ])
        await s.commit()
        return {
            "owner_id": owner.id, "owner_name": owner.username, "owner_pass": "flippass123",
            "owned_id": owned.id, "owned_name": owned_name,
            "theirs_id": theirs.id, "theirs_name": theirs_name,
            "model": big, "quiet_model": quiet,
            "own_key_name": k_own.name, "other_key_name": k_other.name,
        }


def _report(user_id: int | None) -> dict:
    """The flip report as one viewer sees it, over the 24 h window that contains the seeded rows."""
    async def _go() -> dict:
        async with get_session_factory()() as s:
            return await flip_report(s, since=utcnow() - timedelta(hours=24), user_id=user_id)

    return asyncio.run(_go())


def test_the_report_prices_a_flip_against_the_wait_it_removes():
    seed = asyncio.run(_seed_report())
    # The owner's own window is exactly this seed's rows (their traffic plus traffic on the machine
    # they own), so every figure below is one they can be asserted against — an admin window would
    # read every seed this module has written into the shared database.
    report = _report(seed["owner_id"])
    assert report["evaluated"] == 9  # the never-judged row is absent, not a verdict (#66)
    assert report["verdicts"] == {
        "displaced": 4, "cooldown": 2, "load": 1, "no_alt": 1, "chain": 1}
    assert report["displaced"] == 4 and report["cooldown"] == 2
    # Two of the six displacement-shaped verdicts were held back by the window.
    assert report["suppressed_rate"] == 0.333
    assert report["cost_ms"] == 17_000
    # The cost mean is over the rows that carry a price — the `chain` row has none to average (#66).
    assert report["avg_cost_ms"] == 17_000 // 8
    # Waits: four rows paid one (1 000, 2 000, 4 000, 5 000); the other five paid none and are not
    # counted as a saving of zero.
    assert report["wait_rows"] == 4 and report["wait_ms"] == 12_000
    assert report["avg_wait_ms"] == 3_000.0
    # The displaced rows alone: 1 000, 2 000 and 5 000 — the quiet-model displacement paid nothing
    # and is skipped rather than pulling the mean down.
    assert report["avg_displaced_wait_ms"] == 2_666.7

    buckets = report["buckets"]
    own = next(b for b in buckets if b["model"] == seed["model"] and not b["masked"])
    assert own["key_name"] == seed["own_key_name"]
    assert own["masked"] is False and own["anonymous"] is False
    assert own["evaluated"] == 6 and own["displaced"] == 2 and own["cooldown"] == 1
    assert own["chain"] == 1 and own["load"] == 1 and own["no_alt"] == 1
    assert own["cost_ms"] == 8_000
    # The wait mean here is over the three rows that waited (1 000 / 2 000 / 4 000), not over six.
    assert own["avg_wait_ms"] == 2_333.3
    assert own["server_id"] == seed["owned_id"] and own["server_masked"] is False
    assert own["server_name"] == seed["owned_name"]
    # A second model of the same key is its own bucket: the flip window is armed per (key, model).
    quiet = next(b for b in buckets if b["model"] == seed["quiet_model"])
    assert quiet["evaluated"] == 1 and quiet["displaced"] == 1 and quiet["cost_ms"] == 1_000
    assert quiet["avg_wait_ms"] is None
    other = next(b for b in buckets if b["key_id"] is None and b["masked"])
    assert other["key_name"] == OTHER_KEY and other["evaluated"] == 2
    assert other["server_id"] is None and other["server_masked"] is True
    assert other["server_name"] == OTHER_SERVER
    # The figures survive the masking: this is cost on the owner's machine.
    assert other["cost_ms"] == 8_000 and other["avg_wait_ms"] == 5_000.0
    assert other["key_count"] == 1


def test_an_admin_window_names_both_machines_and_every_key():
    """The same report read by an admin: nothing is masked, because nobody is a stranger to them."""
    seed = asyncio.run(_seed_report())
    buckets = [b for b in _report(None)["buckets"] if b["model"] == seed["model"]]
    assert {b["key_name"] for b in buckets} == {seed["own_key_name"], seed["other_key_name"]}
    assert {b["server_name"] for b in buckets} == {seed["owned_name"], seed["theirs_name"]}
    assert all(not b["masked"] and not b["server_masked"] for b in buckets)
    # The stranger's row names the machine their pin pointed at — the one left under-used — which
    # is the topology a server owner must not be given (#206), and the reason both are labels below.
    theirs = next(b for b in buckets if b["key_name"] == seed["other_key_name"])
    assert theirs["server_id"] == seed["theirs_id"] and theirs["displaced"] == 1


def test_a_viewers_scope_hides_both_identities_and_keeps_the_figures():
    seed = asyncio.run(_seed_report())
    scoped = _report(seed["owner_id"])
    # The owner's window is their own traffic plus traffic on servers they own (#133's scope), so
    # both accounts' rows appear — and the stranger's are labelled, not named.
    assert scoped["evaluated"] == 9
    named = [b for b in scoped["buckets"] if not b["masked"]]
    assert {b["key_name"] for b in named} == {seed["own_key_name"]}
    assert {b["server_name"] for b in named} == {seed["owned_name"]}
    masked = [b for b in scoped["buckets"] if b["masked"]]
    assert {b["server_name"] for b in masked} == {OTHER_SERVER}
    assert all(b["key_id"] is None and b["server_id"] is None for b in masked)
    # Neither of the stranger's names appears anywhere in the report — not as a label, not leaked
    # through a figure or a second column (#206).
    assert seed["other_key_name"] not in str(scoped)
    assert seed["theirs_name"] not in str(scoped)


def test_a_window_the_shadow_never_evaluated_says_so_rather_than_zero_displacements():
    tag = uuid.uuid4().hex[:8]

    async def _go() -> dict:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        async with get_session_factory()() as s:
            owner = User(username=f"flip-quiet-{tag}", password_hash=hash_password("flippass123"),
                         is_admin=False, is_active=True)
            s.add(owner)
            await s.commit()
            await s.refresh(owner)
            srv = Server(owner_id=owner.id, name=f"flip-quiet-srv-{tag}",
                         connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE)
            s.add(srv)
            await s.commit()
            # One served request that waited 5 s, and no shadow verdict anywhere: exactly the
            # deployment that reports "not measured".
            s.add(RequestLog(user_id=owner.id, server_id=srv.id, model_requested=f"q-{tag}",
                             status=200, queue_wait_ms=5_000))
            await s.commit()
        async with get_session_factory()() as s:
            return await flip_report(s, since=utcnow() - timedelta(hours=24), user_id=owner.id)

    report = asyncio.run(_go())
    # A quiet deployment must not read as "no client was displaced": the waits it logged are not
    # evidence about a counterfactual nobody weighed.
    assert report["evaluated"] == 0 and report["buckets"] == []
    assert report["displaced"] == 0 and report["suppressed_rate"] is None
    assert report["cost_ms"] == 0 and report["avg_cost_ms"] is None
    assert report["wait_rows"] == 0 and report["avg_wait_ms"] is None


# --------------------------------------------------------------------------- the surfaces
def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post(
        "/login", data={"username": username, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303


def test_the_flips_route_answers_for_the_window_it_is_asked_about():
    seed = asyncio.run(_seed_report())
    with TestClient(app) as c:
        _login(c, seed["owner_name"], seed["owner_pass"])
        r = c.get("/admin/api/v1/analytics/flips?window=24h")
        assert r.status_code == 200, r.text
        body = r.json()
        assert {"evaluated", "verdicts", "displaced", "cooldown", "suppressed_rate", "cost_ms",
                "avg_cost_ms", "wait_ms", "wait_rows", "avg_wait_ms", "avg_displaced_wait_ms",
                "buckets"} <= set(body)
        # The caller's own scope, so the same figures the report test derives (#133).
        assert body["evaluated"] == 9
        assert body["verdicts"]["displaced"] == 4 and body["suppressed_rate"] == 0.333
        assert body["avg_cost_ms"] == 2_125
        # An API response carries the labels, not the stranger's names (#206).
        masked = [b for b in body["buckets"] if b["masked"]]
        assert masked and all(b["server_name"] == OTHER_SERVER for b in masked)
        assert seed["other_key_name"] not in r.text and seed["theirs_name"] not in r.text
        # #351's absolute period answers on this route too, and a bound that cannot be parsed is a
        # 422 rather than a silent fallback to the rolling window.
        fixed = c.get(f"/admin/api/v1/analytics/flips?from={seed['owner_name']}")
        assert fixed.status_code == 422


def test_the_requests_listing_carries_the_verdict_and_masks_a_foreign_pinned_machine():
    seed = asyncio.run(_seed_report())

    async def _listing(user_id: int | None) -> list[dict]:
        async with get_session_factory()() as s:
            return await analytics.recent_requests(
                s, since=utcnow() - timedelta(hours=24), user_id=user_id, limit=200)

    rows = asyncio.run(_listing(seed["owner_id"]))
    flipped = [r for r in rows if r["flip_verdict"] == displacement.VERDICT_DISPLACED
               and r["model"] == seed["model"]]
    assert len(flipped) == 3, "the listing lost the shadow columns"
    mine = [r for r in flipped if not r["masked"]]
    assert len(mine) == 2
    for row in mine:
        assert row["flip_pinned_server_id"] == seed["owned_id"]
        assert row["flip_pinned_server_name"] == seed["owned_name"]
        assert row["flip_cost_ms"] is not None
        assert row["flip_outranking"] in (1, 2), "the listing lost #673's count"
    stranger = [r for r in flipped if r["masked"]]
    assert len(stranger) == 1
    assert stranger[0]["flip_pinned_server_id"] is None
    assert stranger[0]["flip_pinned_server_name"] == OTHER_SERVER
    # The verdict and its price describe the router's own decision, so they stay on a masked row:
    # the owner keeps the cost of a stranger's displacement on their machine (#206).
    assert stranger[0]["flip_cost_ms"] == 6_000
    assert stranger[0]["queue_wait_ms"] == 5_000
    # #673's count stays with them, which is the privacy line the ruling drew rather than crossed: it
    # is a queue shape on the viewer's own machine, and the identity question #471 answered with a
    # relation instead of an `owner_id` is not the same question as how many waiters a box has. The
    # precedent is `backlog_alt_count`, a count on this same listing since #315.
    assert stranger[0]["flip_outranking"] == 3, "a count the machine's owner is entitled to was masked"
    assert seed["theirs_name"] not in str(rows)


def test_the_analytics_page_shows_the_displacement_trade_and_hides_a_strangers_map():
    seed = asyncio.run(_seed_report())
    with TestClient(app) as c:
        _login(c, seed["owner_name"], seed["owner_pass"])
        page = c.get("/analytics?window=24")
        assert page.status_code == 200
        assert "Pin displacement" in page.text
        assert "Flip window used" in page.text
        assert seed["own_key_name"] in page.text and seed["owned_name"] in page.text
        # #206 on the machine the pin pointed at, and the explanatory line for non-admins.
        assert "another server" in page.text
        assert seed["other_key_name"] not in page.text and seed["theirs_name"] not in page.text

    with TestClient(app) as c:
        # The same page for an admin: nothing is masked, because a fleet operator owns the fleet.
        _login(c, ADMIN_USER, ADMIN_PASS)
        page = c.get("/analytics?window=24")
        assert page.status_code == 200
        assert seed["other_key_name"] in page.text and seed["theirs_name"] in page.text


def test_the_requests_page_renders_the_pin_flip_column():
    seed = asyncio.run(_seed_report())
    with TestClient(app) as c:
        _login(c, seed["owner_name"], seed["owner_pass"])
        page = c.get("/requests")
        assert page.status_code == 200
        assert "Pin flip" in page.text
        assert seed["owned_name"] in page.text  # the pinned machine is named on the owner's own rows
        assert "another server" in page.text
        assert seed["theirs_name"] not in page.text
