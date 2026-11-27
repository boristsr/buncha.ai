"""Per-server single-model mode (#98).

A `single_model_mode` server runs concurrent requests for ONE model at a time (engines
that keep one model resident — llama.cpp / LM Studio / oMLX — churn when models
interleave). While model X is served: X requests pile up concurrently and *skip* queued
other-model requests; a different-model request defers — even when slots are free —
until X's in-flight requests fully drain; the next admission is then the best-ranked
waiter across every model (the router's request-order priority, unchanged). #154 adds a
bounded exception at the drain point: a single-model server that just served a model
FAMILY (chat vs embedding …) prefers same-family waiters — a JIT engine reloads per
family switch — reverting to plain global order once the best-ranked cross-family
waiter has waited `family_affinity_max_wait_s`.

Coverage: scheduler unit semantics, the acquire_slot deferral flow end-to-end, the
registry flag refresh, admin REST create/PATCH, the web settings checkbox, and the
bulk-config export/apply round-trip. The live end-to-end (engine never sees two models
at once) lives in tests/test_routing_integration.py.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import time
import uuid

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router.config import get_settings
from llm_router.db import get_session_factory
from llm_router.main import app
from llm_router.models import ConnectMode, Server
from llm_router.routing.scheduler import (
    QueueEntry,
    ServerScheduler,
    acquire_slot,
    scheduler_registry,
)
from llm_router.routing.startability import START_QUIET

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
DEAD_ENGINE = "http://127.0.0.1:59999"


def _uniq(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _sched(max_concurrent: int = 1, *, single: bool = True, owner_id: int = 100) -> ServerScheduler:
    return ServerScheduler(
        server_id=1, owner_id=owner_id, max_concurrent=max_concurrent, single_model_mode=single,
    )


def _entry(
    rank: int, model: str, user_id: int = 200, *, family: str = "",
    enqueue_time: float | None = None,
) -> QueueEntry:
    return QueueEntry(
        rank=rank, enqueue_time=float(rank) if enqueue_time is None else enqueue_time,
        seq=rank, future=asyncio.get_running_loop().create_future(),
        user_id=user_id, model=model, family=family,
    )


def _registry_server(sid: int, *, max_concurrent: int, single: bool = True) -> Server:
    """Detached Server row for scheduler-level tests (no DB row needed)."""
    return Server(
        id=sid, owner_id=100, name=_uniq("smm"), connect_mode=ConnectMode.tunnel,
        engine_url=DEAD_ENGINE, max_concurrent=max_concurrent, single_model_mode=single,
    )


# --------------------------------------------------------------------------- scheduler semantics
async def test_other_model_defers_even_with_free_slots():
    sched = _sched(max_concurrent=3)
    assert sched.try_acquire("X")
    assert sched.try_acquire("X")
    # Free slots exist, but the server is busy on X: a Y grab is refused (#98 gate).
    assert not sched.try_acquire("Y")
    assert sched.active == 2
    assert sched.headroom("Y") == 0 and sched.headroom("X") == 1


async def test_same_model_arrivals_skip_queued_other_model():
    sched = _sched(max_concurrent=2)
    assert sched.try_acquire("X")
    y = _entry(1, "Y")            # queued while X serves…
    sched.enqueue(y)
    assert not y.future.done()    # …held until X drains
    # A fresh X arrival runs concurrently with X1 (batch affinity) without releasing
    # X1's slot — the queued Y stays behind it.
    assert sched.try_acquire("X")
    assert not y.future.done()


async def test_release_prefers_same_model_waiters_over_better_rank():
    sched = _sched(max_concurrent=2)
    assert sched.try_acquire("X")
    assert sched.try_acquire("X")  # full
    y = _entry(1, "Y")             # better rank…
    x2 = _entry(9, "X")            # …but X2 targets the served model
    sched.enqueue(y)
    sched.enqueue(x2)
    assert not y.future.done() and not x2.future.done()

    sched.release("X")             # one slot frees; the server is still on X
    assert x2.future.done() and x2.future.result() is True   # the batch continues…
    assert not y.future.done()                                 # …and Y still defers

    sched.release("X")             # draining X's remaining requests…
    assert not y.future.done()
    sched.release("X")             # …now fully idle: Y finally admitted
    assert y.future.done() and y.future.result() is True


async def test_drain_admits_best_rank_across_models():
    """When the served model drains, the next admission is the best-ranked waiter
    regardless of model — deferral never reorders the priority queue (ticket rule)."""
    sched = _sched(max_concurrent=1)
    assert sched.try_acquire("X")
    late_a = _entry(5, "A")
    late_b = _entry(1, "B")
    sched.enqueue(late_a)
    sched.enqueue(late_b)
    sched.release("X")  # full drain → global best-rank waiter (B) wins
    assert late_b.future.done() and not late_a.future.done()


async def test_drain_prefers_same_family_waiter_over_better_rank():
    """#154: a drained single-model server prefers a waiter of the family it just served
    — family switches are engine reloads, so the queued chat waiter is admitted before
    the better-ranked embedding waiter; the embedding still runs once chat demand dries."""
    sched = _sched(max_concurrent=1)
    assert sched.try_acquire("X", "chat")  # server serves chat → last_family = chat
    e = _entry(1, "E", family="embed", enqueue_time=time.monotonic())  # best rank…
    c = _entry(9, "C", family="chat", enqueue_time=time.monotonic())   # …but C is same-family
    sched.enqueue(e)
    sched.enqueue(c)
    assert not e.future.done() and not c.future.done()

    sched.release("X")  # full drain: chat affinity → C wins despite E's better rank
    assert c.future.done() and not e.future.done()

    sched.release("C")  # no chat waiters left → affinity finds none → global order admits E
    assert e.future.done() and e.future.result() is True
    assert sched.current_model == "E"


async def test_family_affinity_bound_releases_starved_waiter():
    """Starvation bound: once the best-ranked cross-family waiter has waited past
    `family_affinity_max_wait_s`, plain global order wins again — a family may be
    preferred, never monopolised. (Cap set to 0 here: preference is instantly off.)"""
    settings = get_settings()
    old = settings.family_affinity_max_wait_s
    settings.family_affinity_max_wait_s = 0.0
    try:
        sched = _sched(max_concurrent=1)
        assert sched.try_acquire("X", "chat")
        e = _entry(1, "E", family="embed", enqueue_time=time.monotonic())
        c = _entry(9, "C", family="chat", enqueue_time=time.monotonic())
        sched.enqueue(e)
        sched.enqueue(c)
        sched.release("X")  # bounded → global best-rank: E admitted first
        assert e.future.done() and not c.future.done()
    finally:
        settings.family_affinity_max_wait_s = old


async def test_multi_model_servers_never_apply_family_affinity():
    """Affinity is a single-model-engine concern only: a multi-model server keeps plain
    global drain order even when every waiter declares a family."""
    sched = _sched(max_concurrent=1, single=False)
    assert sched.try_acquire("X", "chat")
    e = _entry(1, "E", family="embed", enqueue_time=time.monotonic())
    c = _entry(9, "C", family="chat", enqueue_time=time.monotonic())
    sched.enqueue(e)
    sched.enqueue(c)
    sched.release("X")
    assert e.future.done() and not c.future.done()


async def test_drain_admits_same_model_backlog_concurrently():
    """Y's deferred backlog fills every free slot at once — same-model requests must
    run concurrently, not one per release (the engine-throughput rationale of #98)."""
    sched = _sched(max_concurrent=3)
    assert sched.try_acquire("X")
    waiters = [_entry(3, "Y"), _entry(1, "Y"), _entry(2, "Y")]
    for w in waiters:
        sched.enqueue(w)
        assert not w.future.done()  # held while X serves
    sched.release("X")  # X drains → all three Y waiters admitted together
    assert all(w.future.done() for w in waiters)
    assert sched.active == 3 and sched.current_model == "Y"


async def test_cancelled_waiter_never_granted_by_affinity():
    sched = _sched(max_concurrent=2)
    assert sched.try_acquire("X")
    assert sched.try_acquire("X")
    y = _entry(1, "Y")
    x2 = _entry(2, "X")
    sched.enqueue(y)
    sched.enqueue(x2)
    sched.cancel_waiter(y)
    sched.release("X")  # grants x2 (X still serving)
    assert x2.future.done() and not y.future.done()
    sched.release("X")
    sched.release("X")  # drain: the cancelled Y must not be granted
    assert not y.future.done()
    assert sched.queued == 0


async def test_multi_model_servers_admit_mixed_models():
    """flag False → the gate is inert; interleaving behaviour is unchanged."""
    sched = _sched(max_concurrent=2, single=False)
    assert sched.try_acquire("X")
    assert sched.try_acquire("Y")   # different model, admitted immediately
    assert sched.active == 2
    assert sched.headroom("Z") == 0  # full is full — for every model


# --------------------------------------------------------------------------- the quiet period (#400)
@contextlib.contextmanager
def _quiet_hold(server_id: int, model: str, left_s: float):
    """A live #400 quiet claim on this pair, written straight to #397's projection.

    The scheduler's whole contract is "read the projection and decline", so that is what the fixture
    supplies. The rule that *produces* a quiet claim belongs to `routing/warmth` — serving a model
    within `model_lease_idle_release_s` — and has its own tests there.
    """
    scheduler_registry.load_states.note(
        server_id, model, START_QUIET, until=time.monotonic() + left_s)
    try:
        yield
    finally:
        scheduler_registry.load_states.invalidate(server_id)


async def test_a_quiet_model_is_declined_even_though_slots_are_free():
    """#400 at the slot grab: the machine may not *begin* this model yet, and free slots are not the
    question. Same shape as #103's probe window — the request is not refused, it is not admitted."""
    sched = ServerScheduler(server_id=98010, owner_id=100, max_concurrent=3, single_model_mode=True)
    with _quiet_hold(98010, "Y", 10.0):
        assert not sched.try_acquire("Y")
        assert sched.active == 0, "declining must not spend a slot"
        # The hold is on one pair, not on the machine: an untouched model still runs.
        assert sched.try_acquire("X")


async def test_a_quiet_waiter_is_granted_by_the_deadline_without_anything_else_happening():
    """The difference between a wait and a refusal, in the scheduler.

    A machine held at its own drain point has no next event coming: nothing in flight to release, no new
    arrival to enqueue, and a single-slot engine will not drain itself. So the quiet deadline has to wake
    the dispatcher. If it does not, the waiter sleeps to `queue_wait_timeout_s` (60 s) for a hold that
    ended seconds ago — which is exactly #165's "a guard must never become the refusal".
    """
    sid = 98014
    server = _registry_server(sid, max_concurrent=1)
    try:
        with _quiet_hold(sid, "Y", 0.3):
            slot = await asyncio.wait_for(
                acquire_slot(server, user_id=100, rank=3, model="Y"), timeout=5.0)
            assert slot is not None
            slot.release()
    finally:
        scheduler_registry.drop(sid)


async def test_the_family_preference_does_not_swallow_a_quiet_waiter():
    """#154's affinity pop picks by family and #400's hold is on a model, so the two rules can point at
    the same waiter. The hold has to be applied **inside** the selection: a waiter lifted out of the
    queue for a model this machine will not start, then granted nothing, is a waiter nothing can answer
    afterwards — `fail_all` at a drain cannot fail an entry that is no longer in the queue.

    Fixture is the shape #154 exists for: the machine just served an embedding, the head of the line is
    a chat request, so the same-family preference is on and would take the embedding waiter — and that
    is the one model the quiet period is holding.
    """
    sched = ServerScheduler(server_id=98016, owner_id=100, max_concurrent=1, single_model_mode=True)
    sched.last_family = "embed"
    assert sched.try_acquire("embed-model", "embed"), "the machine is busy on the family it just served"
    chat = _entry(3, "chat-model", family="chat", enqueue_time=time.monotonic())
    embed = _entry(5, "embed-model", family="embed", enqueue_time=time.monotonic())
    sched.enqueue(chat)
    sched.enqueue(embed)
    with _quiet_hold(98016, "embed-model", 10.0):
        # The drain point, with the slot about to come free: head of the line is the chat request and it
        # is of the other family, so #154's preference is on and would take the embedding waiter — and
        # that is the one model the quiet period holds.
        assert sched._pop_affine({"embed-model"}) is chat, "the preference declines, the drain runs"
        assert sched._pop_affine({"embed-model"}) is None, "and the held model is not picked twice either"
        assert {e.model for e in sched.wait_queue.waiting(98016)} == {"embed-model"}, \
            "the held waiter is still queued, which is what keeps it answerable"
        assert not embed.future.done()


# --------------------------------------------------------------------------- acquire_slot + registry
async def test_acquire_slot_defers_then_admits_after_drain():
    sid = 98011
    server = _registry_server(sid, max_concurrent=2)
    try:
        x1 = await acquire_slot(server, user_id=100, rank=3, model="X")
        y_task = asyncio.create_task(acquire_slot(server, user_id=100, rank=7, model="Y"))
        await asyncio.sleep(0.05)
        assert not y_task.done(), "Y must defer while the server is busy on X"

        # A fresh X request skips the queued Y (batch affinity) and grabs a slot at once.
        x2 = await acquire_slot(server, user_id=100, rank=7, model="X")
        assert not y_task.done()

        x1.release()
        assert not y_task.done(), "Y must still wait: an X request is still in flight"
        x2.release()  # X fully drained → the queued Y is handed the slot
        y_slot = await asyncio.wait_for(y_task, timeout=2)
        y_slot.release()
    finally:
        scheduler_registry.drop(sid)


async def test_deferred_waiters_count_toward_the_queue_bound_with_503():
    """Deferral reuses the normal queue machinery: the backlog counts against the queue's depth
    bound (§6.2). SPEC-R1 (#393 comment 14939) retired the per-machine cap this test used to drive
    it, so the bound it exceeds here is the fleet's `queue_global_depth`."""
    from llm_router.proxy.errors import OpenAIAPIError
    from sim_fleet import patched_settings

    sid = 98012
    depth = 3  # the fleet bound, patched below; the machine itself has one slot
    server = _registry_server(sid, max_concurrent=1)
    with patched_settings(queue_global_depth=depth):
        try:
            x1 = await acquire_slot(server, user_id=100, rank=3, model="X")

            async def _hold(rank: int) -> bool:
                slot = await acquire_slot(server, user_id=200, rank=rank, model="Y")
                slot.release()  # release immediately → the drain cascade admits the rest
                return True

            held = [asyncio.create_task(_hold(r)) for r in range(depth)]
            await asyncio.sleep(0.05 * len(held))
            # One more Y waiter exceeds the fleet bound → 503 queue_full.
            try:
                await asyncio.wait_for(
                    acquire_slot(server, user_id=200, rank=99, model="Y"), timeout=2)
                raise AssertionError("expected 503 queue_full")
            except OpenAIAPIError as exc:
                assert exc.status == 503 and exc.code == "queue_full"

            x1.release()  # drain → the whole Y backlog runs off the queue
            done = await asyncio.wait_for(asyncio.gather(*held), timeout=10)
            assert all(done)
        finally:
            scheduler_registry.drop(sid)


async def test_registry_refreshes_flag_on_live_edits():
    """PATCHing `single_model_mode` takes effect on the next admission without a restart
    (registry re-reads the server row, like `max_concurrent`)."""
    sid = 98013
    srv = _registry_server(sid, max_concurrent=3, single=False)
    try:
        sched = scheduler_registry.get(srv)
        assert sched.single_model_mode is False
        assert sched.try_acquire("X") and sched.try_acquire("Y")  # mixed while off

        srv.single_model_mode = True
        fresh = scheduler_registry.get(srv)
        assert fresh is sched and fresh.single_model_mode is True
        # Mid-batch: in-flight models stay tracked, so the gate closes at once —
        # active models keep admitting, idle models are refused (free slots exist: 2 of 3).
        assert fresh.try_acquire("X")
        assert not fresh.try_acquire("Z")
    finally:
        scheduler_registry.drop(sid)


# --------------------------------------------------------------------------- web + REST plumbing
def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _csrf(client: TestClient, path: str = "/servers") -> str:
    client.get(path)
    return client.cookies.get("lr_csrf")


def _read_flag(server_id: int) -> bool:
    async def _go() -> bool:
        async with get_session_factory()() as s:
            srv = await s.get(Server, server_id)
            return bool(srv and srv.single_model_mode)

    return asyncio.run(_go())


def _web_seed(name: str) -> int:
    with TestClient(app) as c:
        _login(c)
        r = c.post("/servers", data={"name": name, "engine_url": DEAD_ENGINE,
                                     "connect_mode": "tunnel", "csrf_token": _csrf(c)},
                   follow_redirects=False)
        assert r.status_code in (200, 303)
    return _web_find_id(name)


def _web_find_id(name: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            srv = (await s.exec(select(Server).where(Server.name == name))).first()
            assert srv is not None and srv.id is not None
            return srv.id

    return asyncio.run(_go())


def test_web_checkbox_sets_and_clears_flag():
    name = _uniq("smm-web")
    sid = _web_seed(name)
    base = {
        "name": name, "engine_url": DEAD_ENGINE, "max_concurrent": "4",
        "node_type": "auto", "share_scope": "owner", "model_access_mode": "blocklist",
    }
    with TestClient(app) as c:
        _login(c)
        r = c.post(f"/servers/{sid}", data={**base, "single_model_mode": "true",
                                            "csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code in (200, 303)
        assert _read_flag(sid) is True

        html = c.get("/servers").text
        assert ">single-model</span>" in html  # head-row badge without expanding the card
        assert 'name="single_model_mode" value="true"' in html.replace("\n", " ")

        # Replace semantics like every other settings field: unchecked (absent) clears it.
        r = c.post(f"/servers/{sid}", data={**base, "csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code in (200, 303)
        assert _read_flag(sid) is False
        assert ">single-model</span>" not in c.get("/servers").text


def test_rest_create_patch_round_trip():
    name = _uniq("smm-rest")
    with TestClient(app) as c:
        _login(c)
        r = c.post("/admin/api/v1/servers", json={
            "name": name, "connect_mode": "tunnel", "engine_url": DEAD_ENGINE,
            "max_concurrent": 2,
        })
        assert r.status_code == 201
        out = r.json()
        assert out["single_model_mode"] is False, "default off (historical interleaving)"
        sid = out["id"]

        r = c.patch(f"/admin/api/v1/servers/{sid}", json={"single_model_mode": True})
        assert r.status_code == 200 and r.json()["single_model_mode"] is True

        # Omitted key leaves the flag untouched (partial PATCH contract).
        r = c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 3})
        assert r.status_code == 200 and r.json()["single_model_mode"] is True

        r = c.patch(f"/admin/api/v1/servers/{sid}", json={"single_model_mode": False})
        assert r.status_code == 200 and r.json()["single_model_mode"] is False

        # Created-with-True lands in the response too.
        r = c.post("/admin/api/v1/servers", json={
            "name": _uniq("smm-rest2"), "connect_mode": "tunnel",
            "engine_url": DEAD_ENGINE, "single_model_mode": True,
        })
        assert r.status_code == 201 and r.json()["single_model_mode"] is True


def test_config_export_apply_round_trip():
    name = _uniq("smm-cfg")
    with TestClient(app) as c:
        _login(c)
        r = c.post("/admin/api/v1/servers", json={
            "name": name, "connect_mode": "tunnel", "engine_url": DEAD_ENGINE,
            "max_concurrent": 2, "single_model_mode": True,
        })
        assert r.status_code == 201
        sid = r.json()["id"]

        cfg = c.get("/admin/api/v1/config").json()
        entry = next(s for s in cfg["servers"] if s["name"] == name)
        assert entry["single_model_mode"] is True, "export carries the flag"

        # Declarative import: a present key is applied…
        r = c.post("/admin/api/v1/config", json={"servers": [{
            "name": name, "connect_mode": "tunnel", "engine_url": DEAD_ENGINE,
            "single_model_mode": False,
        }]})
        assert r.status_code == 200
        assert c.get(f"/admin/api/v1/servers/{sid}").json()["single_model_mode"] is False

        # …an absent key leaves the stored flag untouched.
        r = c.post("/admin/api/v1/config", json={"servers": [{
            "name": name, "connect_mode": "tunnel", "engine_url": DEAD_ENGINE,
            "max_concurrent": 5,
        }]})
        assert r.status_code == 200
        out = c.get(f"/admin/api/v1/servers/{sid}").json()
        assert out["max_concurrent"] == 5 and out["single_model_mode"] is False
