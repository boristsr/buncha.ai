"""#616 option A: one ceiling over a request's whole life, and a refusal that names its own clock.

The maintainer's ruling of 2026-12-13 (comment 23139) is the spec this file checks. Its four sentences:

* **one** ceiling (`request_timeout_s`, default 3600 s) over a request's queue wait **and** every engine
  attempt it is given. Before it the two halves knew nothing of each other and the ticket's arithmetic
  was legal: `queue_wait_timeout_s` (600 s since #409) + `tunnel_head_timeout_s` (300 s since #432) +
  #104's failover pause + a second head wait ≈ twenty minutes held on one caller's behalf, with nothing
  in the build bounding the sum. `test_the_sum_of_a_wait_and_an_attempt_is_bounded` measures that shape
  at seconds scale, because the rule is about the sum rather than the size of the windows.
* it is #382's ruling (comment 13367) made honest: **the client owns its own timeout**, and this is the
  backstop for a wait that will never end — the order of an hour, not 2-3 minutes. So the shipped
  default must leave a default fleet alone: 3600 s sits above the queue's 600 s, and
  `test_a_longer_patience_than_the_queue_leaves_the_queue_in_charge` shows the queue still answering for
  its own expiry, hint included.
* the ceiling cuts the **sum**, never the failover. While any of it remains the walk still tries every
  machine it may use, and it stops only when the sum is spent — one test each side of that line.
* the refusal must not be `upstream_timeout`, because that names an engine's window and blames a machine
  that was still working. It is `504 request_timeout`, and where the decision was the router's between
  candidates the row is the router's too (`server_id IS NULL`, #133). No `Retry-After`: a retry joins
  the line at the back and pays it fresh, which is #642's rule for a hint that is not the clock holding
  you, and #805's reasoning applied to a caller whose line has already been left.
* it bounds **waiting**, never an answer. Once an engine's head exists the request is being served, and
  cutting a stream mid-answer is #432's structural half — explicitly out of this ruling, and its usage
  accounting is why the boundary is drawn there.

Two levels, because the ruling has two halves. The `a_*` tests drive `routing/scheduler.py::acquire_slot`
directly: which of the two clocks ends a queued wait is a decision made inside the park, and putting a
client and a socket in front of it would blur exactly what is being asserted. The `b_*` tests boot a
router with stub engines, because "the sum of a wait and an attempt" only exists once a request travels
both.

The waits are real — same reason #805's file gives: a rig that fakes a timer tests the fake. They are
kept in tenths of a second, which is enough to tell 0.4 s from 10 s, so the file is in the long set but
stays quick inside it.
"""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import os
import time
import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlmodel import select

import live_uvicorn
import test_refusal_log as rl
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_session_factory
from buncha_ai.main import app as router_app
from buncha_ai.models import (
    ClientKey,
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    ServerModel,
    ShareScope,
    User,
)
from buncha_ai.proxy.discovery import discover_server
from buncha_ai.proxy.errors import OpenAIAPIError
from buncha_ai.routing.log_writer import flush_logs
from buncha_ai.routing.metrics import metrics_registry
from buncha_ai.routing.patience import RequestPatience
from buncha_ai.routing.scheduler import QueueEntry, acquire_slot, scheduler_registry

pytestmark = pytest.mark.slow

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
_SEQ = itertools.count(616_000_000)


# --------------------------------------------------------------------------- A: the queue's clock
@contextlib.contextmanager
def _full_server(server_id: int, *, mean_ms: float | None = None, slots: int = 1):
    """A scratch machine with every slot taken — the shape that makes an arrival queue.

    The idiom is #805's: high private ids and both registries dropped afterwards, because
    `global_queued()` counts every scheduler in the process and a leftover hands its counters to
    another module's server id.
    """
    server = Server(
        id=server_id, owner_id=1, name=f"pat{server_id}", connect_mode=ConnectMode.direct,
        engine_url="http://127.0.0.1:9", max_concurrent=slots,
    )
    sched = scheduler_registry.get(server)
    sched.active = slots
    if mean_ms is not None:
        metrics_registry.get(server_id).ewma_latency_ms = mean_ms
    try:
        yield server, sched
    finally:
        scheduler_registry.drop(server.id)  # type: ignore[arg-type]
        metrics_registry.drop(server_id)


def _standing(sched, *, rank: int = 10, waited_s: float = 1.0) -> QueueEntry:
    """A waiter already in the line, back-dated — the depth a refusal is measured against."""
    entry = QueueEntry(
        rank=rank, enqueue_time=time.monotonic() - waited_s, seq=next(_SEQ),
        future=asyncio.get_running_loop().create_future(), user_id=3, model="m", family="",
        allowed=frozenset(),
    )
    entry.server_id = sched.server_id
    sched.wait_queue.put(entry)
    sched.queued += 1
    return entry


async def _refused_at_the_park(server: Server, *, patience_s: float, rank: int = 50,
                               **kw) -> OpenAIAPIError:
    """One arrival through `acquire_slot`, and the refusal it raised.

    `patience_s` is how much of its ceiling this caller had when it reached the door; `rank` is its
    place on the ladder, where **lower dispatches first** (so 1 outranks 8).
    """
    with pytest.raises(OpenAIAPIError) as exc:
        await acquire_slot(server, user_id=2, rank=rank, model="m",
                           patience=RequestPatience.started_now(patience_s), **kw)
    return exc.value


async def test_a_shorter_patience_than_the_queue_ends_the_wait_and_says_which() -> None:
    """The ruling's central sentence: two clocks, and the refusal names the one that stopped it.

    The queue would have held this caller 10 s; its own patience expires at 0.4 s. So the answer is
    `request_timeout` — not `queue_timeout`, which would claim the place in the line ran out while the
    line still had time, and not a `Retry-After`, which would tell a caller that has just been told to
    stop waiting to come back in a second. #338's storm is what happens when clients obey numbers like
    that, and this refusal's caller has waited longer than any of those six retries did.
    """
    with _full_server(916_001) as (server, sched), rl._settings(
        queue_wait_timeout_s=10.0, request_timeout_s=0.4,
    ):
        started = time.monotonic()
        err = await _refused_at_the_park(server, patience_s=0.4)
        waited = time.monotonic() - started
    assert err.status == 504 and err.code == "request_timeout", (err.status, err.code)
    assert waited < 3.0, f"waited out the queue's window, not the caller's ({waited:.2f}s)"
    assert err.headers in (None, {}), f"a number that is not the clock holding you: {err.headers}"
    assert "request_timeout_s" in err.message, "the remedy is the ceiling, so name it"
    assert sched.queued == 0, "the refused caller is out of the fleet line"


async def test_a_longer_patience_than_the_queue_leaves_the_queue_in_charge() -> None:
    """The clamp is `min(...)` — never a lengthening, and never a theft of the queue's own answer.

    A patience looser than `queue_wait_timeout_s` changes nothing about the wait, and the caller that
    waits the queue out is still owed `queue_timeout` **with #805's drain estimate**: it is behind a
    line a retry would rejoin, which is exactly the case a patience refusal is not. Get this wrong and
    one ceiling quietly swallows the other refusal along with the hint it carries.
    """
    with _full_server(916_002, mean_ms=1500.0) as (server, sched), rl._settings(
        queue_wait_timeout_s=0.4, request_timeout_s=600.0,
    ):
        _standing(sched)
        err = await _refused_at_the_park(server, patience_s=600.0)
    assert err.status == 504 and err.code == "queue_timeout", (err.status, err.code)
    assert err.headers and "retry-after" in err.headers, "#805's hint stays with the queue's refusal"
    # Only the waiter that was here when the caller arrived is left in the line: the timed-out caller
    # left it, which is what makes the depth in the header the one a retry would rejoin behind.
    assert sched.queued == 1, "the timed-out caller is still counted in the fleet line"


async def test_a_spent_patience_does_not_take_a_place_in_the_line() -> None:
    """#513's ordering, which the ceiling has to respect: refuse **before** displacing anyone.

    One standing waiter fills the fleet bound, and the arrival outranks it — rank 1 against rank 8,
    where lower dispatches first — so at this bound the arrival would take that waiter's place and be
    refused a moment later for having no patience. The waiter it displaced paid a push to nothing and
    the line is one place shorter for nobody, so the patience check runs ahead of the bound. The proof
    is the victim's own counter: #513 counts every push, and it has to read zero here.

    #342's per-key bound stays ahead of *this* check, and for the opposite reason: a caller over its own
    share of the line is told that, because it is the answer with a remedy somebody can apply.
    """
    from sim_fleet import bare_server, drop_waiters, park_waiter

    server = await bare_server(1, f"pat616{uuid.uuid4().hex[:6]}")
    try:
        sched = scheduler_registry.get(server)
        sched.active = 1  # every slot taken, so an arrival has to join the line
        with rl._settings(queue_wait_timeout_s=10.0, queue_global_depth=1,
                          queue_displacement_enabled=True):
            standing = await park_waiter(server, user_id=3, rank=8, model="m", tag="standing")
            err = await _refused_at_the_park(server, patience_s=0.0, rank=1)
            assert err.status == 504 and err.code == "request_timeout", (err.status, err.code)
            assert sched.queued == 1, "the arrival joined, took a place, and left again"
            assert not standing.outcome_settled(), "the standing waiter was granted while the box is full"
            victims = [e for e in sched.wait_queue.waiting() if e.displaced_times]
            assert victims == [], (
                f"#513 pushed a waiter for an arrival that was refused anyway: "
                f"{[(v.rank, v.displaced_times) for v in victims]}"
            )
            await drop_waiters(standing)
    finally:
        scheduler_registry.drop(int(server.id))  # type: ignore[arg-type]


async def test_a_residency_hold_counts_towards_the_ceiling_but_is_never_cut_by_it() -> None:
    """#473 item 1 and #616 in one case: the hold is paid *from* the ceiling, not *out of* it.

    A caller under a residency hold is waiting, so the hold spends its patience like any other wait —
    that is what one ceiling over the whole life means. What does not move is #473's own arithmetic:
    the queue's window still starts when the hold ends, and the hold is not truncated mid-park. So the
    wait ends at `request_timeout` **after** the hold completed rather than during it, and the queue's
    10 s window was never consulted.
    """
    async def _hold() -> None:
        await asyncio.sleep(0.8)

    with _full_server(916_004) as (server, _sched), rl._settings(
        queue_wait_timeout_s=10.0, request_timeout_s=0.3,
    ):
        started = time.monotonic()
        err = await _refused_at_the_park(server, patience_s=0.3, hold_wait=_hold)
        waited = time.monotonic() - started
    assert err.status == 504 and err.code == "request_timeout", (err.status, err.code)
    assert waited >= 0.8, f"the hold was cut short ({waited:.2f}s) instead of counted"


# --------------------------------------------------------------------------- B: the whole life
# Aliased to the helper that reads the port back from the socket uvicorn bound (#939): the servers a test
# needs are still started by the test, it just stops picking numbers that nothing held afterwards.
_start = live_uvicorn.start
_shutdown = live_uvicorn.stop


def _stub_engine(model: str, hits: list[float], *, first_byte_s: float = 0.0,
                 chunks: int = 0, chunk_gap_s: float = 0.0, fail: bool = False,
                 fail_after: int | None = None, first_hit: asyncio.Event | None = None) -> FastAPI:
    """A box that is slow in exactly one of the two ways that matter here.

    `first_byte_s` is the wait before the status line and headers exist: the wait #616 bounds, because
    while it runs nobody is being served. `chunks`/`chunk_gap_s` then spread the body **after** that
    head, which is the state the ceiling may not enter. `fail` is the fast engine 500 that makes the
    walk take a second candidate; `fail_after=N` answers the first N asks normally, which is how a test
    gets a machine **warm** before tightening a ceiling on it — #103's warm gate is otherwise the one
    unknown in an attempt's timing, and it is the difference between the walk stopping between
    candidates and stopping just after the gate. `first_hit` is set when the first ask lands, so a test
    can wait for "the box holds this caller" as a fact instead of racing it (#1234).
    """
    app = FastAPI(openapi_url=None)

    @app.get("/v1/models")
    async def _models():
        return {"object": "list", "data": [{"id": model, "object": "model", "owned_by": "stub"}]}

    @app.post("/v1/chat/completions")
    async def _chat(request: Request):
        hits.append(time.monotonic())
        if first_hit is not None:
            first_hit.set()
        body = await request.json()
        if fail and (fail_after is None or len(hits) > fail_after):
            return JSONResponse(
                {"error": {"message": "stub-500", "type": "server_error", "code": "engine_500"}},
                status_code=500,
            )
        if first_byte_s:
            await asyncio.sleep(first_byte_s)
        if body.get("stream") and chunks:
            async def _gen():
                for index in range(chunks):
                    yield b'data: {"choices":[{"delta":{"content":"tok"}}]}\n\n'
                    if index + 1 < chunks:
                        await asyncio.sleep(chunk_gap_s)
                yield b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                yield b"data: [DONE]\n\n"
            return StreamingResponse(_gen(), media_type="text/event-stream")
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:8]}", "object": "chat.completion",
            "created": int(time.time()), "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    return app


class _Fleet:
    """One router, N stub engines each hosting the same model id, and a client with a real key."""

    def __init__(self, boxes: list[tuple[str, dict]], *, max_concurrent: int = 2):
        self.boxes = boxes
        self.max_concurrent = max_concurrent
        self.model = f"pat-{uuid.uuid4().hex[:8]}"
        self.hits: dict[str, list[float]] = {name: [] for name, _spec in boxes}
        # Same loop as the engines (live_uvicorn.start serves them as tasks), so an Event set by a stub
        # on its first ask is a safe "the box holds this caller" signal for a test to await (#1234).
        self.first_hits: dict[str, asyncio.Event] = {name: asyncio.Event() for name, _spec in boxes}
        self.server_ids: dict[str, int] = {}
        self._pairs: list = []

    async def boot(self) -> None:
        port_counts: dict[str, int] = {}
        for name, spec in self.boxes:
            live = await _start(_stub_engine(self.model, self.hits[name],
                                             first_hit=self.first_hits[name], **spec))
            self._pairs.append(live)
            port_counts[name] = live.port
        self.router = await _start(router_app)
        admin = await _admin_id()
        self.key = await _create_key(admin)
        for name, _spec in self.boxes:
            server_id = await _create_server(admin, port_counts[name], name=name,
                                             max_concurrent=self.max_concurrent)
            assert await _wait_models(server_id), f"{name}: no models discovered"
            self.server_ids[name] = server_id
        self.client = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{self.router.port}", timeout=30.0)

    async def teardown(self) -> None:
        await self.client.aclose()
        await _shutdown(*self._pairs, self.router)

    async def chat(self, *, stream: bool = False) -> tuple[int, str, float]:
        """One turn, timed from the client, with the body fully read.

        The elapsed figure is the whole request as the caller experiences it — queue wait, candidate
        walk, and the answer — which is the quantity the ruling bounds. `stream=True` reads an SSE body
        to the end, so a truncated stream shows up as a short body rather than a raised transport error.
        """
        status, body, waited, _headers = await self.chat_raw(stream=stream)
        return status, body, waited

    async def chat_raw(self, *, stream: bool = False) -> tuple[int, str, float, dict[str, str]]:
        """`chat` with the response headers kept.

        One test's claim is that a patience refusal carries **no `Retry-After`** at the HTTP door, and a
        refusal's prose says "no Retry-After is sent" in the very sentence the assertion would otherwise
        grep and trip over. The header is the fact; the body is commentary on it.
        """
        started = time.monotonic()
        payload: dict = {"model": self.model, "messages": [{"role": "user", "content": "hello"}]}
        if stream:
            payload["stream"] = True
        async with self.client.stream(
            "POST", "/v1/chat/completions",
            headers={"Authorization": f"Bearer {self.key}"}, json=payload,
        ) as resp:
            status = resp.status_code
            body = (await resp.aread()).decode("utf-8", "replace")
            headers = dict(resp.headers)
        return status, body, time.monotonic() - started, headers


@contextlib.asynccontextmanager
async def _fleet(boxes: list[tuple[str, dict]], *, settings: dict,
                 max_concurrent: int = 2) -> AsyncIterator[_Fleet]:
    """A fleet with `settings` held for the whole block, so a ceiling cannot be edited mid-request."""
    with rl._settings(**settings):
        fleet = _Fleet(boxes, max_concurrent=max_concurrent)
        await fleet.boot()
        try:
            yield fleet
        finally:
            await fleet.teardown()


async def _admin_id() -> int:
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        return int(admin.id)


async def _create_key(user_id: int) -> str:
    raw = generate_client_key()
    factory = get_session_factory()
    async with factory() as session:
        session.add(ClientKey(
            user_id=user_id, name=f"pat-{uuid.uuid4().hex[:6]}", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False,
        ))
        await session.commit()
    return raw


async def _create_server(owner_id: int, engine_port: int, *, name: str, max_concurrent: int) -> int:
    factory = get_session_factory()
    async with factory() as session:
        server = Server(
            owner_id=owner_id, name=f"pat{name}{engine_port}", connect_mode=ConnectMode.direct,
            engine_url=f"http://127.0.0.1:{engine_port}", share_scope=ShareScope.all,
            max_concurrent=max_concurrent,
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        server_id = int(server.id)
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


async def _rows_for(model: str) -> list[RequestLog]:
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model)
        )).all()
    return sorted(rows, key=lambda r: int(r.id or 0))


async def test_the_sum_of_a_wait_and_an_attempt_is_bounded() -> None:
    """The ticket's arithmetic at seconds scale: queue wait **plus** attempt under one bound.

    One slot, one box that holds its head for 0.6 s. Two callers arrive together: one takes the slot,
    the other queues behind it, so roughly 0.6 s of a 1.0 s ceiling has gone before its own attempt
    starts and the box would need 0.6 s more. That sum used to be free — two windows, two allowances —
    and here it is ended at the ceiling with the code that says the router stopped the wait, not the
    box. The first caller is served normally: the ceiling is a per-request sum, not a fleet-wide one,
    and nothing here is allowed to make a busy caller poison the one behind it.

    The refused caller's row **names the box**, unlike a between-candidates refusal: this caller really
    held a slot and really spent the machine's time, which is #321's reason a null-server row cannot
    answer "which one was held" — and `count_error=False`, so a slow answer still charges no fault
    column, which is #432's rule and untouched by this one.
    """
    boxes = [("slow", {"first_byte_s": 0.6})]
    async with _fleet(boxes, settings={"request_timeout_s": 1.0, "queue_wait_timeout_s": 5.0},
                      max_concurrent=1) as fleet:
        first, second = await asyncio.gather(fleet.chat(), fleet.chat())
    served, refused = sorted([first, second], key=lambda r: r[2])
    assert served[0] == 200, served
    assert 0.5 <= served[2] < 1.0, f"the served caller's own wait is the measurement's baseline: {served}"
    status, body, waited = refused
    assert status == 504 and "request_timeout" in body, refused
    assert 0.9 <= waited < 1.6, f"the sum was neither waited out nor cut early: {waited:.2f}s"
    assert len(fleet.hits["slow"]) == 2, "the ceiling refused before asking, which is not its half"
    rows = await _rows_for(fleet.model)
    patience_rows = [r for r in rows if r.error_class == "request_timeout"]
    assert len(patience_rows) == 1, [(r.status, r.error_class, r.server_id) for r in rows]
    row = patience_rows[0]
    assert row.server_id == fleet.server_ids["slow"], "an engine was asked and spent: the box owns the row"
    # `status = 0` is this ledger's spelling of "no answer arrived", the same figure #432's
    # `upstream_timeout` row carries for the identical situation. The caller was answered 504 — that
    # is the body above — and the row is the machine's side of the attempt, where nothing answered.
    assert row.status == 0, row.status
    assert len([r for r in rows if r.status == 200]) == 1


async def test_the_ceiling_is_handed_to_the_queue_as_well_as_to_the_attempt() -> None:
    """The wiring this feature could have silently missed: the door's clock has to reach the park.

    One slot, and a box that holds it for about 0.8 s *after* answering: its head is immediate and its
    body is what takes the time, so the caller it is serving stays inside the 0.3 s ceiling (the ceiling
    ends waiting, never an answer) while the caller queued behind it has spent its patience on a queue
    wait and nothing else. The queue would have held that second caller `queue_wait_timeout_s` (5 s); its
    own patience says 0.3 s, and the park sees `min(...)`. If the door took the ceiling and never handed
    it to `acquire_slot` — the easiest way to build half of this ticket, because every other check still
    passes on the attempt half — that caller waits out the box and is served, or is refused
    `queue_timeout` five seconds on: both wrong, in opposite directions. (This is why the box is slow in
    its body rather than its head: a head-slow box under a 0.3 s ceiling refuses **both** callers, and the
    test then proves nothing about the queue.)

    The row is the queue's own shape: `server_id` NULL (#133), because no machine was ever asked, with
    the wait it ended in `queue_wait_ms` and no `Retry-After`, since the caller has just been told to stop
    waiting and a retry rejoins the line at the back (#642).

    The two arrivals are serialized rather than raced (#1234): the claim is about a caller queuing
    **behind a holder**, and when both `gather` for the one slot the non-streaming caller can win the
    door race, be served in milliseconds and free the slot before the streaming caller's 0.3 s patience
    expires — then both are served, the refusal never happens, and the wiring proof does not fire. Waiting
    for the box's first hit makes "one holds, one queues" a fact instead of a coin flip.
    """
    boxes = [("slow", {"chunks": 9, "chunk_gap_s": 0.1})]
    async with _fleet(boxes, settings={"request_timeout_s": 0.3, "queue_wait_timeout_s": 5.0},
                      max_concurrent=1) as fleet:
        streamer = asyncio.create_task(fleet.chat_raw(stream=True))
        await asyncio.wait_for(fleet.first_hits["slow"].wait(), 10.0)
        queued = asyncio.create_task(fleet.chat_raw())
        served, refused = sorted(await asyncio.gather(streamer, queued), key=lambda r: r[0])
    assert served[0] == 200, served
    status, body, waited, headers = refused
    assert status == 504 and "request_timeout" in body, refused
    assert 0.15 <= waited < 0.9, f"the queue kept a caller its own ceiling had already ended: {waited:.2f}s"
    assert "retry-after" not in headers, f"a patience refusal sends no number, at either door: {headers}"
    assert len(fleet.hits["slow"]) == 1, "the refused caller reached an attempt, so this was not a queue refusal"
    rows = await _rows_for(fleet.model)
    patience_rows = [r for r in rows if r.error_class == "request_timeout"]
    assert len(patience_rows) == 1, [(r.status, r.error_class, r.server_id) for r in rows]
    row = patience_rows[0]
    assert row.server_id is None, "nothing was asked of any machine, so no machine owns this row"
    assert row.status == 504
    assert row.queue_wait_ms is not None and 100 <= row.queue_wait_ms < 1_200, (
        f"the row has lost the wait it exists to record: {row.queue_wait_ms}ms")


async def test_an_answer_that_has_begun_is_never_cut_by_the_ceiling() -> None:
    """The boundary on the far side of the head: the ceiling ends waiting, never serving.

    The box sends its head at 0.1 s and then takes 0.6 s more to finish. The ceiling is 0.3 s, so the
    wait for the head is inside it and the body is not. The caller still receives every token: cutting
    a stream mid-answer turns a served request into a short one, and usage accounting for a truncated
    answer is the half of #432 this ruling explicitly leaves out. That is why no clamp of this kind
    appears after the head, and this test is what keeps it that way — including against the tempting
    "consistency" fix of wrapping the body read too.
    """
    boxes = [("streamer", {"first_byte_s": 0.1, "chunks": 5, "chunk_gap_s": 0.15})]
    async with _fleet(boxes, settings={"request_timeout_s": 0.3}) as fleet:
        status, body, waited = await fleet.chat(stream=True)
    assert status == 200, body
    assert waited > 0.3, f"the rig finished inside its own ceiling and proved nothing ({waited:.2f}s)"
    assert body.count("tok") == 5, f"a served stream was truncated: {body!r}"
    assert body.count("[DONE]") == 1, body


async def test_the_walk_stops_at_the_ceiling_rather_than_serving_a_second_candidate() -> None:
    """No candidate is started past the ceiling, and the row for that is the router's.

    Box A is warmed by a first request and then answers a fast 500, which is a failover the walk is
    entitled to take. #104's pause between the two dispatches is then clamped to what the caller has
    left — a caller with half the pause left still gets its failover — and the loop-top check refuses
    the next candidate: box B is never asked, so no engine is made to generate for a caller the router
    has already decided to answer. A is warmed first because #103's warm gate is the one unknown in an
    attempt's timing, and this test is about the stop *between* candidates, not the one just after the
    gate.

    `server_id IS NULL` on the refusal row (#133), because the decision was the router's; an attempt
    row here would name a machine for a wait it was never asked to make.
    """
    boxes = [("a", {"fail": True, "fail_after": 1}), ("b", {})]
    async with _fleet(boxes, settings={"request_timeout_s": 30.0, "failover_backoff_s": 0.5}) as fleet:
        warm_status, warm_body, _ = await fleet.chat()
        assert warm_status == 200, warm_body
        with rl._settings(request_timeout_s=0.2):
            status, body, _waited = await fleet.chat()
    assert status == 504 and "request_timeout" in body, body
    assert len(fleet.hits["b"]) == 0, f"box B worked for a caller with no patience ({fleet.hits['b']})"
    assert len(fleet.hits["a"]) == 2
    rows = await _rows_for(fleet.model)
    patience_rows = [r for r in rows if r.error_class == "request_timeout"]
    assert len(patience_rows) == 1, [(r.status, r.error_class, r.server_id) for r in rows]
    assert patience_rows[0].server_id is None, "an admission refusal belongs to no machine"
    assert patience_rows[0].status == 504
    assert not [r for r in rows if r.server_id == fleet.server_ids["b"]], "B was never asked"


async def test_failover_is_not_shortened_while_the_ceiling_remains() -> None:
    """The control that keeps the ceiling honest: it may not decide *where* a request runs.

    Same shape as the test above with a generous ceiling, and the rescue must land — box B is slower
    than the pause and slower than A's refusal, and none of that is the ceiling's business. The ruling's
    own words are that the next machine may hold the model warm and answer in seconds, so a ceiling that
    cut a failover short would be a routing policy nobody asked for.
    """
    boxes = [("a", {"fail": True}), ("b", {"first_byte_s": 0.3})]
    async with _fleet(boxes, settings={"request_timeout_s": 5.0, "failover_backoff_s": 0.05}) as fleet:
        status, body, _waited = await fleet.chat()
    assert status == 200, body
    assert len(fleet.hits["a"]) == 1 and len(fleet.hits["b"]) == 1
    rows = await _rows_for(fleet.model)
    assert not [r for r in rows if r.error_class == "request_timeout"]
