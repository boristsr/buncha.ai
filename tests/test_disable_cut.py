"""#406: a machine that has been switched off is not to be used — the disable **cuts**.

#124 ruled the opposite for two years: the switch was an admission gate, so a request already queued on
a saturated server kept its place and was handed the next slot that freed, on a machine the operator had
just taken out of rotation. The maintainer reversed that on 2026-12-13, after watching requests go
through a server he had disabled:

> "Only the request in flight. Queued requests do NOT continue going through to the server. The server is
> not to be used. We just don't want to cause an error on the currently processing request."

Three statements, three stores, and this file pins each of them:

* **the queue** — a parked waiter is no longer dispatched onto the switched-off machine. What happens to
  it is #497's rule, not a new one: a waiter whose allowed set names another live machine stays in the
  fleet's line and is awarded there, and the waiter whose last allowed machine is this one is ended at
  the instant of the switch with `503 server_offline` instead of paying `queue_wait_timeout_s` for it.
  A machine that is out of service is also not "somewhere else" for anybody else's waiter.
* **residency** — the conversation-residency claims on that machine end with it (#570's owner-donor
  principle read the other way: a machine taking part in nothing donates nothing). Another machine's
  claims are untouched.
* **the request in flight** — the only thing the switch protects, and narrowly: it keeps its slot, its
  stream is not cancelled, and it finishes without an error. Nothing about it is extended, and the slot
  it frees on completion goes to nobody.

What the change deliberately does not touch is #245: a tunnel agent stays connected while its row is
disabled, and `revoke` remains the connection cut. Nor does it drop pins, route verdicts, or `warmth`'s
engine facts — a reversible switch is not a reason to forget what is loaded in a machine, and none of
those can hold a caller on a machine that is not a candidate.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import uuid

import pytest
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from buncha_ai.admin.engine_policy import (
    enforce_engine_addresses,
    reconcile_engine_urls,
)
from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, Server
from buncha_ai.proxy.errors import OpenAIAPIError
from buncha_ai.routing.conversation import ConvIdentity
from buncha_ai.routing.cut import return_to_service, take_out_of_service
from buncha_ai.routing.pins import pin_table
from buncha_ai.routing.residency import residency_planner
from buncha_ai.routing.scheduler import (
    QueueEntry,
    ServerScheduler,
    acquire_slot,
    scheduler_registry,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"
DEAD_ENGINE = "http://127.0.0.1:59999"
MODEL = "m-a"


# --------------------------------------------------------------------------- the queue's half
def _machine(server_id: int, *, slots: int = 1) -> ServerScheduler:
    """A live scheduler on the real registry, with `slots` capacity.

    The registry's own queue is what these cases are about: two scratch registries cannot grant each
    other's waiters, which is the property #497 gave the fleet and the one a cut has to respect.
    """
    sched = ServerScheduler(server_id, owner_id=1, max_concurrent=slots,
                            wait_queue=scheduler_registry.wait_queue)
    scheduler_registry._by_server[server_id] = sched
    return sched


def _park(server_id: int, *, allowed: frozenset[int], model: str = MODEL) -> QueueEntry:
    """One waiter admitted against `server_id`, exactly as `ServerScheduler.enqueue` would park it."""
    entry = QueueEntry(rank=5, enqueue_time=asyncio.get_running_loop().time(), seq=0,
                       future=asyncio.get_running_loop().create_future(), model=model,
                       allowed=allowed, server_id=server_id)
    scheduler_registry.wait_queue.put(entry)
    sched = scheduler_registry._by_server.get(server_id)
    if sched is not None:
        sched.queued += 1
    return entry


def _row(server_id: int, *, slots: int = 1) -> Server:
    """A detached `Server` for `acquire_slot`, which reads the row rather than the database."""
    return Server(id=server_id, owner_id=1, name=f"cut-{server_id}",
                   connect_mode=ConnectMode.direct, engine_url=DEAD_ENGINE,
                   max_concurrent=slots)


@contextlib.asynccontextmanager
async def _inflight(server_id: int, *, slots: int = 1):
    """Hold the only slot on a machine, the way a running request does, and give it back at the end."""
    row = _row(server_id, slots=slots)
    scheduler_registry.get(row)
    slot = await acquire_slot(row, user_id=1, rank=4, model=MODEL)
    try:
        yield slot
    finally:
        slot.release()


async def _release_all() -> None:
    """Drop any waiter left in the fleet queue, so a case cannot leak into the next one."""
    for entry in scheduler_registry.wait_queue.all_entries():
        entry.cancelled = True
        if not entry.future.done():
            entry.future.cancel()
    scheduler_registry.wait_queue.clear()


def test_a_disabled_machine_does_not_hand_its_freed_slot_to_a_waiter():
    """#124's drain, reversed: a switched-off machine dispatches nothing, not even its own freed slot."""
    async def _go() -> None:
        scheduler_registry.clear()
        sched = _machine(901)
        other = _machine(902)
        other._occupy(MODEL, "", 1)  # live, but nothing to give this waiter
        other.active = 1
        sched._occupy(MODEL, "", 1)  # the only slot on 901, held by a request in flight
        held = _park(901, allowed=frozenset({901, 902}))

        cut = take_out_of_service(901, reason="test switch")
        assert sched.out_of_service is True and sched.not_serving is True
        assert (cut.released, cut.kept) == (0, 1), (
            "902 is still a live machine, so this waiter is one of #497's kept: it stays in the line"
        )

        sched.active = 0  # the in-flight request finishes and frees its slot
        sched._dispatch_next()
        assert held.future.done() is False, (
            "a freed slot on a machine that is out of service must not be handed out — that dispatch "
            "is exactly the drain #124 pinned and the maintainer reversed"
        )
        assert sched.active == 0
        await _release_all()
        scheduler_registry.clear()

    asyncio.run(_go())


def test_the_in_flight_request_keeps_its_slot_and_finishes_without_error():
    """The protected half of the ruling: the request already running is untouched, and releases cleanly."""
    async def _go() -> None:
        scheduler_registry.clear()
        row = _row(901)
        sched = scheduler_registry.get(row)
        slot = await acquire_slot(row, user_id=1, rank=4, model=MODEL)

        take_out_of_service(901, reason="test switch")

        assert sched.active == 1, "a cut takes no slot away from the request that is running"
        assert sched.out_of_service is True
        slot.release()          # the stream ends on its own: nothing cancelled it
        assert sched.active == 0
        assert scheduler_registry.global_active() == 0
        scheduler_registry.clear()

    asyncio.run(_go())


def test_a_waiter_whose_only_machine_is_the_disabled_one_is_released_at_the_switch():
    """No 600 s of patience for a machine the router has decided not to use: the answer is `server_offline`."""
    async def _go() -> None:
        scheduler_registry.clear()
        row = _row(901)
        sched = scheduler_registry.get(row)
        async with _inflight(901):
            waiter = asyncio.create_task(acquire_slot(row, user_id=1, rank=4, model=MODEL,
                                                      allowed=frozenset({901})))
            await asyncio.sleep(0.05)
            assert sched.queued == 1

            cut = take_out_of_service(901, reason="operator switch")
            assert (cut.released, cut.kept) == (1, 0)

            with pytest.raises(OpenAIAPIError) as caught:
                await asyncio.wait_for(waiter, timeout=2)
            assert caught.value.status == 503
            assert caught.value.code == "server_offline"
            assert sched.queued == 0, (
                "the depth the released waiter occupied goes with it, or the machine keeps turning "
                "callers away from a line nothing is waiting in (#406)"
            )
        scheduler_registry.clear()

    asyncio.run(_go())


def test_a_waiter_with_another_live_machine_keeps_its_place_and_is_awarded_there():
    """The switch does not refuse work it could still serve: #497's award takes it to the other box."""
    async def _go() -> None:
        scheduler_registry.clear()
        # 902 exists before the switch and is saturated: it is a live machine in the waiter's allowed
        # set, which is what makes the waiter a "kept" rather than a refusal, and there is nothing for
        # it to be awarded until the slot below is freed.
        sched_902 = _machine(902)
        sched_902._occupy(MODEL, "", 1)
        sched_902.active = 1
        async with _inflight(901):
            row = _row(901)
            waiter = asyncio.create_task(acquire_slot(row, user_id=1, rank=4, model=MODEL,
                                                     allowed=frozenset({901, 902})))
            await asyncio.sleep(0.05)
            parked = scheduler_registry.wait_queue.waiting(901)
            assert len(parked) == 1

            cut = take_out_of_service(901, reason="operator switch")
            assert (cut.released, cut.kept) == (0, 1), "a waiter with somewhere else is not refused"
            assert parked[0].future.done() is False

            # Machine 902 frees a slot: the waiter parked on the cut machine is awarded there (#497).
            sched_902.active = 0
            sched_902._dispatch_next()
            granted = await asyncio.wait_for(waiter, timeout=2)
            assert granted.server_id == 902
            granted.release()
        scheduler_registry.clear()

    asyncio.run(_go())


def test_a_second_machine_out_of_service_is_not_somewhere_else():
    """Two disabled machines are not each other's alternative — the wait ends, on both switches."""
    async def _go() -> None:
        scheduler_registry.clear()
        _machine(901)
        _machine(902)
        first = _park(901, allowed=frozenset({901, 902}))

        take_out_of_service(901, reason="operator switch")
        assert first.future.done() is False, "902 is still a live machine at the first switch"

        take_out_of_service(902, reason="administrator (#194)")
        assert first.cancelled is True and first.future.exception() is not None, (
            "an out-of-service machine cannot be the promise that keeps somebody waiting"
        )
        await _release_all()
        scheduler_registry.clear()

    asyncio.run(_go())


def test_a_disabled_machine_grabs_nothing_and_takes_no_new_waiter():
    """Defence in depth: eligibility already keeps a disabled row out of the candidate list, and the
    scheduler refuses anyway, because "the server is not to be used" is the rule rather than the gate."""
    async def _go() -> None:
        scheduler_registry.clear()
        sched = _machine(901)
        take_out_of_service(901, reason="operator switch")
        assert sched.try_acquire(MODEL) is False
        entry = QueueEntry(rank=5, enqueue_time=asyncio.get_running_loop().time(), seq=0,
                           future=asyncio.get_running_loop().create_future(), model=MODEL,
                           allowed=frozenset({901}))
        sched.enqueue(entry)
        assert entry.future.done() is False, "the waiter is not granted by a machine that serves nothing"
        await _release_all()
        scheduler_registry.clear()

    asyncio.run(_go())


def test_an_enable_puts_the_machine_back_in_rotation():
    """The cut is reversible, which is why it is not `closed`: an enable lets the machine serve again."""
    async def _go() -> None:
        scheduler_registry.clear()
        row = _row(901)
        sched = scheduler_registry.get(row)
        take_out_of_service(901, reason="operator switch")
        assert sched.try_acquire(MODEL) is False

        return_to_service(901)
        assert sched.out_of_service is False and sched.closed is False
        assert sched.try_acquire(MODEL) is True
        sched.active = 0
        scheduler_registry.clear()

    asyncio.run(_go())


def test_a_repeated_cut_releases_nothing_new():
    """Two switches off are one event: the second finds the machine already empty."""
    async def _go() -> None:
        scheduler_registry.clear()
        _machine(901)
        _park(901, allowed=frozenset({901}))
        first = take_out_of_service(901, reason="operator switch")
        assert first.released == 1
        second = take_out_of_service(901, reason="operator switch")
        assert (second.released, second.kept, second.residency_ends) == (0, 0, 0)
        scheduler_registry.clear()

    asyncio.run(_go())


def test_the_door_reports_what_it_ended_and_why():
    """The log line is the live read: reason, the three counts, and the rule it was acting on."""
    async def _go() -> None:
        scheduler_registry.clear()
        _machine(901)
        _park(901, allowed=frozenset({901}))
        with capture_logs() as logs:
            take_out_of_service(901, reason="engine address check (#289)")
        line = next(e for e in logs if e["event"] == "server_out_of_service")
        assert line["server_id"] == 901
        assert line["reason"] == "engine address check (#289)"
        assert line["released"] == 1 and line["kept"] == 0
        assert "#406" in line["rule"]
        scheduler_registry.clear()

    asyncio.run(_go())


# --------------------------------------------------------------------------- residency's half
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


def _conv(conv_id: str, chain_chars: int = 4096) -> ConvIdentity:
    return ConvIdentity(conversation_id=conv_id, turn_no=1, prefix_blocks=0,
                        chain_chars=chain_chars)


def test_residency_claims_on_the_machine_end_with_the_switch():
    """#570's donor principle read the other way: a machine out of service donates no cache.

    Two machines hold a pair each. The cut ends only the switched-off one's claim, and the question
    another caller asks about it afterwards gets the same answer it would get from a machine that was
    never warm: nothing resident, no hold owed.
    """
    residency_planner.clear()
    with _settings(conv_residency_enabled=True, conv_shadow_enabled=True,
                   conv_residency_floor_chars=64):
        residency_planner.note_dispatch(901, MODEL, _conv("conv-owner"))
        residency_planner.note_dispatch(902, MODEL, _conv("conv-other"))
        assert residency_planner.resident_conv(901, MODEL) == "conv-owner"
        owed = residency_planner.hold_before_dispatch(901, MODEL, _conv("conv-rival"))
        assert owed is not None and owed.wait_ms is not None, (
            "the fixture has to be a real hold, or the case below proves nothing"
        )

        with capture_logs() as logs:
            cut = take_out_of_service(901, reason="operator switch")
        assert cut.residency_ends == 1
        assert residency_planner.resident_conv(901, MODEL) is None, (
            "the machine is not to be used, so its claim on the pair must not be worth anybody's wait"
        )
        after = residency_planner.hold_before_dispatch(901, MODEL, _conv("conv-rival"))
        assert after is None or after.wait_ms is None, (
            "a caller asking about the switched-off machine must not be told to wait for it"
        )
        assert residency_planner.resident_conv(902, MODEL) == "conv-other", (
            "a cut is about one machine"
        )
        assert any(e["event"] == "server_out_of_service" for e in logs)
    residency_planner.clear()


def test_a_machine_with_no_scheduler_still_ends_its_residency():
    """#366's blind spot in reverse: residency is learnable from the health cycle alone, so a machine
    nobody ever routed to still holds claims, and a cut has to end those too."""
    residency_planner.clear()
    with _settings(conv_residency_enabled=True, conv_shadow_enabled=True,
                   conv_residency_floor_chars=64):
        residency_planner.note_dispatch(912, MODEL, _conv("conv-health"))
        assert scheduler_registry.peek(912) is None
        cut = take_out_of_service(912, reason="operator switch")
        assert (cut.released, cut.kept, cut.residency_ends) == (0, 0, 1)
        assert residency_planner.resident_conv(912, MODEL) is None
    residency_planner.clear()


# --------------------------------------------------------------------------- the four surfaces
def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                    "csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303


def _create_server(client: TestClient, name: str, engine_url: str = DEAD_ENGINE) -> int:
    r = client.post("/admin/api/v1/servers",
                    json={"name": name, "engine_url": engine_url, "connect_mode": "direct"})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _csrf(client: TestClient) -> str:
    client.get("/servers")
    return client.cookies.get("lr_csrf")


def _serving(server_id: int) -> bool:
    """Whether the machine is still handing out slots. Absent means nothing was ever cut."""
    sched = scheduler_registry.peek(server_id)
    return True if sched is None else not sched.out_of_service


def _seed_server(owner_id: int, engine_url: str = DEAD_ENGINE) -> int:
    """Insert an enabled direct row owned by a given account. The create path always assigns the
    caller as owner, and #194's admin lever needs a row the caller does not own."""
    name = f"seed-{uuid.uuid4().hex[:8]}"

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            srv = Server(owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                         engine_url=engine_url)
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            return srv.id

    return asyncio.run(_go())


def _park_one(server_id: int) -> QueueEntry:
    """Park a waiter on the live scheduler the REST path has already created for this server."""
    async def _go() -> QueueEntry:
        return _park(server_id, allowed=frozenset({server_id}))

    return asyncio.run(_go())


def test_the_rest_disable_cuts_and_the_enable_reverses():
    with TestClient(app) as c:
        _login(c)
        sid = _create_server(c, f"rest-cut-{uuid.uuid4().hex[:8]}")
        scheduler_registry.get(_row(sid))
        entry = _park_one(sid)

        assert c.post(f"/admin/api/v1/servers/{sid}/disable").status_code == 200
        assert _serving(sid) is False
        assert entry.cancelled is True and entry.future.exception() is not None
        assert scheduler_registry.wait_queue.waiting(sid) == []

        assert c.post(f"/admin/api/v1/servers/{sid}/enable").status_code == 200
        assert _serving(sid) is True
        scheduler_registry.clear()


def test_the_panel_switch_cuts_the_same_way():
    with TestClient(app) as c:
        _login(c)
        sid = _create_server(c, f"panel-cut-{uuid.uuid4().hex[:8]}")
        scheduler_registry.get(_row(sid))
        entry = _park_one(sid)

        r = c.post(f"/servers/{sid}/enabled",
                   data={"enabled": "false", "csrf_token": _csrf(c)}, follow_redirects=False)
        assert r.status_code == 303
        assert _serving(sid) is False
        assert entry.cancelled is True
        scheduler_registry.clear()


def test_the_patch_field_cuts_and_a_no_op_edit_does_not():
    """PATCH `enabled` is the third surface of the switch (#194's echo rule), so it cuts on a real flip
    and leaves the cut alone when the caller only echoes the state the row already had."""
    with TestClient(app) as c:
        _login(c)
        sid = _create_server(c, f"patch-cut-{uuid.uuid4().hex[:8]}")
        scheduler_registry.get(_row(sid))
        entry = _park_one(sid)

        assert c.patch(f"/admin/api/v1/servers/{sid}", json={"enabled": False}).status_code == 200
        assert _serving(sid) is False
        assert entry.cancelled is True

        # An unrelated edit on the already-disabled row must not quietly put the machine back.
        assert c.patch(f"/admin/api/v1/servers/{sid}",
                       json={"max_concurrent": 3}).status_code == 200
        assert _serving(sid) is False
        scheduler_registry.clear()


def test_an_admin_taking_a_foreign_server_out_cuts_it():
    """#194's disable lever is the same act, so it cuts too — and says who did it in the log."""
    with TestClient(app) as c:
        _login(c)
        uid = c.post("/admin/api/v1/users",
                     json={"username": f"own-{uuid.uuid4().hex[:8]}",
                           "password": USER_PASS}).json()["id"]
        sid = _seed_server(uid)
        scheduler_registry.get(_row(sid))
        entry = _park_one(sid)

        with capture_logs() as logs:
            assert c.post(f"/admin/api/v1/servers/{sid}/disable").status_code == 200
        line = next(e for e in logs if e["event"] == "server_out_of_service")
        assert line["reason"] == "administrator (#194)"
        assert line["released"] == 1
        assert entry.cancelled is True
        scheduler_registry.clear()


def test_the_private_engine_guard_cuts_what_it_stops():
    """#277's quarantine is ruled the same question as the switch: a guard that takes a row out of
    rotation ends its waiters and its residency as well (#406's third site)."""
    with TestClient(app) as c:
        _login(c)
        sid = _create_server(c, f"guard-cut-{uuid.uuid4().hex[:8]}",
                             engine_url="http://127.0.0.1:59999")
        scheduler_registry.get(_row(sid))
        entry = _park_one(sid)

        with _settings(allow_private_engine_urls=False):
            report = asyncio.run(reconcile_engine_urls(actor_name="test"))
        assert sid in [row.server_id for row in report.stopped]
        assert _serving(sid) is False
        assert entry.cancelled is True

        # The release half puts it back — a guard's cut is as reversible as the operator's.
        scheduler_registry.get(_row(sid))
        with _settings(allow_private_engine_urls=True):
            asyncio.run(reconcile_engine_urls(actor_name="test"))
        assert _serving(sid) is True
        scheduler_registry.clear()


def test_the_engine_address_guard_cuts_what_it_stops():
    """#289's health-cycle stop is the fourth site: a row taken out for its address is not used."""
    with TestClient(app) as c:
        _login(c)
        # Seeded rather than created: the save path refuses a metadata address (#289), and the guard
        # this case is about exists precisely for rows whose answer moved after they were saved.
        sid = _seed_server(1, engine_url="http://169.254.169.254:8080")
        scheduler_registry.get(_row(sid))
        entry = _park_one(sid)

        report = asyncio.run(enforce_engine_addresses())
        assert sid in [row.server_id for row in report.stopped]
        assert _serving(sid) is False
        assert entry.cancelled is True
        scheduler_registry.clear()


# ------------------------------------------------------------------- the boundary of the cut
def test_cutting_a_machine_nothing_has_ever_used_is_not_an_error():
    """A disable of a freshly registered row, or of a row this process never routed to, is a no-op.

    The switch must not depend on the queue having met the machine: the row is the source of truth, and
    an admin panel that 500s on a machine with no scheduler would make an ordinary switch look like a
    fault. `return_to_service` is guarded for the same reason — the enable of a row that was never cut.
    """
    async def _go() -> None:
        scheduler_registry.clear()
        assert scheduler_registry.peek(977) is None
        cut = take_out_of_service(977, reason="operator switch")
        assert (cut.released, cut.kept, cut.residency_ends) == (0, 0, 0)
        return_to_service(977)  # and again, for a machine that was never cut
        scheduler_registry.clear()

    asyncio.run(_go())


def test_a_machine_that_gone_away_still_fails_every_waiter_it_held():
    """The cut did not soften the disappearance path: `fail_server` remains terminal for all its waiters.

    Worth pinning beside the cut because the two now share the release loop. A machine whose tunnel
    socket closed is gone — including the waiters that had another live machine in their allowed set,
    which the cut would have kept: #124's vocabulary survives as "gone means fail, switched off means
    release", and only the second one is #406's rule.
    """
    async def _go() -> None:
        scheduler_registry.clear()
        _machine(901)
        _machine(902)
        doomed = _park(901, allowed=frozenset({901, 902}))
        scheduler_registry.fail_server(901, ConnectionError("agent disconnected"))
        assert doomed.cancelled is True and doomed.future.exception() is not None
        scheduler_registry.clear()

    asyncio.run(_go())


def test_a_cut_forgets_the_queue_and_the_residency_and_nothing_else():
    """What a reversible switch may not drop: pins, the engine facts, and the machine's own counters.

    The cut ends the two things that can hold a caller — a parked place in the line, and a residency
    claim that makes others wait — and deliberately leaves the facts about the machine. Dropping
    `warmth` or the load-state mirror would make an enable re-learn what nothing forgot (and #328 only
    re-probes a real 0→1 on a direct row), and a pin is a decision about a conversation, not a place in
    a queue.
    """
    async def _go() -> None:
        scheduler_registry.clear()
        sched = _machine(901)
        sched.active = 2  # the two requests this cut must not disturb
        mirror = scheduler_registry.load_states
        mirror.note(901, MODEL, "resident")
        mirror.note_load_ms(901, MODEL, 1000)
        assert mirror.claim(901, MODEL) is not None

        take_out_of_service(901, reason="operator switch")

        assert mirror.claim(901, MODEL) is not None, (
            "what is loaded in the engine is warmth's fact; a switch that forgets it makes an enable lie"
        )
        assert mirror.est_load_ms(901, MODEL) is not None, "and the cost history goes with it"
        assert sched.active == 2, "a cut takes no slot away and cancels no stream"
        # A pin is a conversation's claim on a machine, not a place in a queue: the cut leaves the
        # table alone, and eligibility is what keeps a pinned caller off a disabled row (#245's shape).
        pin_table.set(key_id=1, model=MODEL, server_id=901, ttl_s=600)
        take_out_of_service(901, reason="operator switch")
        assert pin_table.get(1, MODEL) == 901

        scheduler_registry.clear()

    asyncio.run(_go())
