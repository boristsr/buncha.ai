"""#314's reader: the backlog per model, not the queue depth per machine.

The maintainer's scheduling model (#315, whose decision is recorded on #309's history) asks *"we are
getting a backlog of requests for such and such model"* — one number per model, with the longest wait
inside it. `GET /admin/api/v1/analytics/queue` is that reader, and #312's replication rule plus #315's
dispatch trigger are meant to read it, so its shape is locked here: aggregated per model, split per
machine, longest-wait first, and silent about a machine whose load the viewer may not see (#206).
What the reader feeds today is `docs/routing.md` §6 and §7; #309 carries why the shape is per model.

Waiters are placed into the scheduler's heaps directly rather than driven through a live engine:
what is under test is how the reader reports a waiting population, and a real engine would make the
counts depend on request timing. The queue path itself is covered by `tests/test_start_now_admission.py`.
"""
from __future__ import annotations

import asyncio
import os
import time
import uuid

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router import models
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import ConnectMode, Server, ServerUser, ShareScope, User
from llm_router.routing.scheduler import QueueEntry, scheduler_registry
from llm_router.security import hash_password

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]

# A waiter's slot grant is an `asyncio.Future`, and it holds the loop that made it. One loop is kept
# open for this module because the entries below are never awaited: closing the loop would strand
# every future still queued, and `backlog_by_model` reads `future.done()` on each of them.
_LOOP = asyncio.new_event_loop()


def _pending_future():
    return _LOOP.create_future()


def _done_future():
    f = _LOOP.create_future()
    f.set_result(True)
    return f


def _login_as(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _login(client: TestClient) -> None:
    _login_as(client, ADMIN_USER, ADMIN_PASS)


def _ensure_admin() -> int:
    async def _go() -> int:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        async with get_session_factory()() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(
                    username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True
                )
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            assert admin.id is not None
            return admin.id

    return asyncio.run(_go())


def _ensure_user(username: str, password: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            user = User(username=username, password_hash=hash_password(password))
            session.add(user)
            await session.commit()
            await session.refresh(user)
            assert user.id is not None
            return user.id

    return asyncio.run(_go())


def _seed_server(owner_id: int, name: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            server = Server(
                owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                engine_url="http://127.0.0.1:1", max_concurrent=1,
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            assert server.id is not None
            return server.id

    return asyncio.run(_go())


def _share_with(server_id: int, user_id: int, scope: ShareScope) -> None:
    async def _go() -> None:
        async with get_session_factory()() as session:
            server = await session.get(Server, server_id)
            assert server is not None
            server.share_scope = scope
            session.add(server)
            if scope == ShareScope.specific:
                session.add(ServerUser(server_id=server_id, user_id=user_id))
            await session.commit()

    asyncio.run(_go())


def _server_row(server_id: int) -> Server:
    async def _go() -> Server:
        async with get_session_factory()() as session:
            server = await session.get(Server, server_id)
            assert server is not None
            return server

    return asyncio.run(_go())


def _enqueue(server_id: int, model: str, waited_s: float, *, owner: bool = False,
             cancelled: bool = False, granted: bool = False) -> None:
    """One waiter as the dispatcher sees it: queued `waited_s` ago, taking the owner's pass or the
    shared one (`owner` selects whose waiter it is), parked on this machine.

    `queued` is bumped to match, exactly as `ServerScheduler.enqueue` does, so the per-server counter
    the dashboard tiles read stays consistent with what this reader reports.
    """
    sched = scheduler_registry.get(_server_row(server_id))
    entry = QueueEntry(
        rank=4, enqueue_time=time.monotonic() - waited_s, seq=0,
        future=_done_future() if granted else _pending_future(),
        cancelled=cancelled, model=model,
        user_id=sched.owner_id if owner else None,
    )
    entry.server_id = sched.server_id
    sched.wait_queue.put(entry)
    sched.queued += 1


def _queue_payload(client: TestClient) -> dict:
    r = client.get("/admin/api/v1/analytics/queue")
    assert r.status_code == 200, r.text
    return r.json()


def test_a_model_backlog_is_reported_as_one_row_with_its_longest_wait():
    uid = uuid.uuid4().hex[:8]
    admin = _ensure_admin()
    a = _seed_server(admin, f"q-a-{uid}")
    b = _seed_server(admin, f"q-b-{uid}")
    mx, my, mz = f"x-{uid}", f"y-{uid}", f"z-{uid}"
    try:
        _enqueue(a, mx, 4.0)
        _enqueue(a, mx, 1.0, owner=True)        # the owner's pass is still the same backlog
        _enqueue(b, mx, 2.0)
        _enqueue(b, my, 3.0)
        _enqueue(a, mx, 9.0, cancelled=True)    # #169: a vanished client is not a backlog
        _enqueue(a, mz, 5.0, granted=True)      # already granted a slot: no longer waiting
        with TestClient(app) as c:
            _login(c)
            payload = _queue_payload(c)
            rows = [m for m in payload["models"] if m["model"] in (mx, my, mz)]
            assert [m["model"] for m in rows] == [mx, my], rows  # longest-waiting model first
            assert rows[0]["waiting"] == 3
            assert payload["total_waiting"] >= 4
            assert rows[0]["oldest_wait_s"] >= 3.5
            assert [(s["id"], s["waiting"]) for s in rows[0]["servers"]] == [(a, 2), (b, 1)]
            assert rows[0]["servers"][0]["name"] == f"q-a-{uid}"
            assert rows[1]["waiting"] == 1
            assert mz not in [m["model"] for m in rows], rows
    finally:
        scheduler_registry.drop(a)
        scheduler_registry.drop(b)


def test_the_queue_reader_requires_the_same_auth_as_every_admin_surface():
    uid = uuid.uuid4().hex[:8]
    admin = _ensure_admin()
    sid = _seed_server(admin, f"q-auth-{uid}")
    try:
        _enqueue(sid, "m-x", 1.0)
        with TestClient(app) as c:
            assert c.get("/admin/api/v1/analytics/queue").status_code == 401
            _login(c)
            assert _queue_payload(c)["total_waiting"] >= 1
    finally:
        scheduler_registry.drop(sid)


def test_a_machine_whose_load_the_viewer_may_not_see_contributes_no_waiters():
    """#206's rule applied to a queue figure: a count assembled from a machine the viewer cannot
    inspect is still a statement about it, so the honest answer is silence — not zero, and not a
    masked row."""
    uid = uuid.uuid4().hex[:8]
    _ensure_admin()  # so the admin half of the assertion below can sign in
    other = _ensure_user(f"q-owner-{uid}", "pw-q-owner")
    viewer = _ensure_user(f"q-viewer-{uid}", "pw-q-viewer")
    theirs = _seed_server(other, f"q-foreign-{uid}")
    _share_with(theirs, viewer, ShareScope.specific)
    try:
        _enqueue(theirs, "m-x", 2.0)

        with TestClient(app) as admin_client:
            _login(admin_client)
            assert _queue_payload(admin_client)["total_waiting"] >= 1

        with TestClient(app) as viewer_client:
            _login_as(viewer_client, f"q-viewer-{uid}", "pw-q-viewer")
            mine = _queue_payload(viewer_client)
            assert mine["total_waiting"] == 0, mine
            assert mine["models"] == [], mine
    finally:
        scheduler_registry.drop(theirs)


def test_the_dashboard_poll_carries_the_same_backlog_as_the_reader():
    """#314 put the backlog beside the queued total because the two answer different questions:
    `queued` says how many machines are busy, the backlog says which model is short of capacity."""
    uid = uuid.uuid4().hex[:8]
    admin = _ensure_admin()
    sid = _seed_server(admin, f"q-dash-{uid}")
    try:
        _enqueue(sid, f"m-dash-{uid}", 2.0)
        with TestClient(app) as c:
            _login(c)
            payload = c.get("/admin/api/v1/analytics/dashboard?minutes=10").json()
            reader = _queue_payload(c)

            def shape(rows: list[dict]) -> list[tuple]:
                # `oldest_wait_s` is measured at read time, so two polls differ by milliseconds;
                # what must match is which models are backloged, how many wait, and on which machines.
                return [
                    (
                        m["model"], m["waiting"],
                        [(s["id"], s["waiting"]) for s in m["servers"]],
                    )
                    for m in rows
                ]

            assert shape(payload["backlog"]) == shape(reader["models"])
            assert any(m["model"] == f"m-dash-{uid}" for m in payload["backlog"]), payload["backlog"]
            assert payload["totals"]["queued"] >= 1
    finally:
        scheduler_registry.drop(sid)
