"""#763: how many of **my** requests are in flight, including on machines I cannot see.

The Dashboard's live tiles are server-scoped: they sum the `active` figure of every server the viewer
can see, and #206 withholds that figure for a server merely shared with them. So for a non-admin the
in-flight tile answers "what is running on the engines I own", and says nothing about the requests
their own keys are making on somebody else's engine. #700 asked for the other number, and #763 is that
ticket: a second figure scoped to the *account* instead of to the machine.

What is pinned here, in the order the risk sits:

* **The count follows the account the slot was granted to**, not the machine serving it, and a request
  with no account (a keyless caller, #208; a prewarm probe) belongs to nobody's tile.
* **Waiting is not in flight.** A parked waiter holds no slot, so it is not counted; the figure moves
  when the dispatcher hands the slot over, and back when it is released.
* **A release returns the count to the machine that granted the slot** (#497) — the same scheduler
  `active` returns to. If the two disagreed, a machine would keep reporting a request the fleet had
  already finished.
* **The figure never describes somebody else.** The read takes the viewer's own id, so a foreign
  request in flight on a shared engine cannot leak through it, and an idle account reads a zero rather
  than the `None` #206 uses for a withheld figure.

Scheduler-level tests borrow `sim_fleet`'s bare servers and parked waiters; the page tests drive the
same app the poll endpoint does.
"""
from __future__ import annotations

import asyncio
import os
import re
import uuid

from fastapi.testclient import TestClient

from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import Server, User
from buncha_ai.monitor import analytics
from buncha_ai.routing.scheduler import ServerScheduler, Slot, acquire_slot, scheduler_registry
from buncha_ai.security import hash_password
from sim_fleet import admin_id, bare_server, drop_waiters, park_waiter

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
MEDIUM_RANK = 500
PASSWORD = "pw-inflight-123"


# --------------------------------------------------------------------------- helpers
def _make_user(prefix: str) -> tuple[int, str]:
    """A fresh account and its username, returned together so a test can log in as it."""

    async def _go() -> tuple[int, str]:
        factory = get_session_factory()
        username = f"{prefix}-{uuid.uuid4().hex[:8]}"
        async with factory() as session:
            user = User(username=username, password_hash=hash_password(PASSWORD))
            session.add(user)
            await session.commit()
            await session.refresh(user)
            return user.id, username

    return asyncio.run(_go())


def _login_as(client: TestClient, username: str, password: str = PASSWORD) -> None:
    client.get("/login")
    r = client.post("/login", data={"username": username, "password": password,
                                    "csrf_token": client.cookies.get("lr_csrf")},
                    follow_redirects=False)
    assert r.status_code == 303


def _tile_value(body: str, stem: str, count: int) -> str:
    """The number inside the stat tile whose label is `stem`, pluralised as `count` implies.

    #917 gave the dashboard's count labels their plurals, so the same tile reads *Request in flight
    from your keys* at one and *Requests in flight…* at two. Building the label from the figure is the
    point: a page that pluralises wrongly is then a tile this guard cannot find, so the check covers
    the sentence as well as the number it stands under.
    """
    label = f"Request{'s' if count != 1 else ''} {stem}"
    m = re.search(
        r'<span class="stat-value"[^>]*>([^<]+)</span>\s*<span class="stat-label">'
        + re.escape(label) + "</span>",
        body,
    )
    assert m, f"stat tile {label!r} not rendered"
    return m.group(1)


# --------------------------------------------------------------------------- the counter
def test_a_held_slot_counts_for_the_account_it_was_granted_to():
    """Per-account in flight on one machine, with three kinds of holder side by side."""
    async def _scenario() -> tuple[int, int, int, int]:
        owner = await admin_id()
        caller = await _mk_user("holder-a")
        stranger = await _mk_user("holder-b")
        server = await bare_server(owner, f"inflight-{uuid.uuid4().hex[:8]}", max_concurrent=3)
        held: list = []
        try:
            held.append(await _hold(caller, server.id))
            held.append(await _hold(stranger, server.id))
            held.append(await _hold(None, server.id))  # a keyless caller (#208) has no account
            sched = scheduler_registry.peek(server.id)
            return (sched.active, analytics.your_in_flight(caller),
                    analytics.your_in_flight(stranger), analytics.your_in_flight(owner))
        finally:
            for slot in held:
                slot.release()
            scheduler_registry.drop(server.id)

    active, mine, theirs, owner_held = asyncio.run(_scenario())
    assert active == 3, "three slots held on one machine"
    assert mine == 1 and theirs == 1, "each account is credited for its own slot only"
    assert owner_held == 0, "the machine's owner is not credited for a request they never made"
    assert analytics.your_in_flight(999_999) == 0, "an unknown account reads 0, not None"


def test_a_queued_request_is_not_in_flight_until_the_slot_is_granted():
    """Waiting is not running: the figure moves at the grant and returns at the release."""
    async def _scenario() -> list[tuple[int, int]]:
        owner = await admin_id()
        first = await _mk_user("queue-first")
        second = await _mk_user("queue-second")
        server = await bare_server(owner, f"inflight-q-{uuid.uuid4().hex[:8]}", max_concurrent=1)
        waiters = []
        try:
            running = await park_waiter(server, user_id=first, rank=MEDIUM_RANK, model="m",
                                        tag="running")
            await running.hold_slot()
            waiters.append(running)
            parked = await park_waiter(server, user_id=second, rank=MEDIUM_RANK, model="m",
                                       tag="parked")
            waiters.append(parked)
            observed = [(analytics.your_in_flight(first), analytics.your_in_flight(second))]
            await running.release()
            await parked.hold_slot()
            observed.append((analytics.your_in_flight(first), analytics.your_in_flight(second)))
            await parked.release()
            observed.append((analytics.your_in_flight(first), analytics.your_in_flight(second)))
            return observed
        finally:
            await drop_waiters(*waiters)
            scheduler_registry.drop(server.id)

    while_queued, after_grant, after_release = asyncio.run(_scenario())
    assert while_queued == (1, 0), "a parked caller holds no slot, so nothing of theirs is in flight"
    assert after_grant == (0, 1), "the grant is the instant the second account's traffic exists"
    assert after_release == (0, 0), "and the release is the instant it stops"


def test_a_slot_granted_by_another_machine_gives_the_count_back_to_that_machine():
    """#497's award: the release returns to the granting scheduler, and so does its per-account count.

    A waiter parked on one machine can be handed a slot by another. The per-account figure is written
    by whoever occupies the slot (`_occupy`, on the granting machine) and unwritten by `Slot.release()`,
    which targets the same scheduler `active` returns to. If the two disagreed, one machine would keep
    reporting a request the fleet had already finished.
    """
    granting = ServerScheduler(server_id=1, owner_id=1, max_concurrent=2)
    admitting = ServerScheduler(server_id=2, owner_id=2, max_concurrent=2)
    granting._occupy("m", None, 7)  # what the dispatcher does as it hands the slot out
    assert granting.active_by_user.get(7) == 1

    slot = Slot(admitting, "m", granted=granting, user_id=7)
    slot.release()
    assert granting.active_by_user == {}, "the count returns to the machine that granted the slot"
    assert granting.active == 0
    assert admitting.active_by_user == {}, "the admitting machine never counted it, so it loses nothing"
    slot.release()  # idempotent: a double release cannot drive the count negative
    assert granting.active_by_user == {}


# --------------------------------------------------------------------------- the page and the poll
def test_the_dashboard_counts_your_requests_on_someone_elses_server():
    """The two live answers, side by side, from an account that owns neither figure's server.

    The admin owns the engine; the caller's key is what is running on it. #206 means the caller sees no
    live figure for that machine, so before #763 their own dashboard read 0 while their request was in
    flight on it.
    """
    caller, username = _make_user("mine")

    async def _own_server() -> int:
        server = await bare_server(await admin_id(), f"inflight-page-{uuid.uuid4().hex[:8]}",
                                   max_concurrent=2)
        return server.id

    sid = asyncio.run(_own_server())
    slot = asyncio.run(_hold(caller, sid))
    try:
        with TestClient(app) as c:
            _login_as(c, username)
            payload = c.get("/admin/api/v1/analytics/dashboard").json()
            # The caller reaches the shared machine but cannot see its load (#206): the server-scoped
            # figure is withheld, so the server-scoped tile sums to nothing.
            assert [s["id"] for s in payload["servers"]] == [sid]
            assert payload["servers"][0]["active"] is None
            assert payload["totals"]["active"] == 0
            assert payload["totals"]["yours"] == 1, "their own request in flight, on a foreign engine"
            assert _tile_value(c.get("/").text, "in flight from your keys", 1) == "1"

        with TestClient(app) as c:
            _login_as(c, ADMIN_USER, ADMIN_PASS)
            admin = c.get("/admin/api/v1/analytics/dashboard").json()
            assert admin["totals"]["active"] == 1, "the owner sees the load on their own machine"
            assert admin["totals"]["yours"] == 0, "...and not one request of their own"
            assert _tile_value(c.get("/").text, "in flight from your keys", 0) == "0"
    finally:
        slot.release()
        scheduler_registry.drop(sid)


def test_an_idle_account_reads_a_zero_not_a_missing_figure():
    """`None` is #206's withheld figure; an idle account is a number, on both surfaces."""
    _, username = _make_user("quiet")
    with TestClient(app) as c:
        _login_as(c, username)
        assert c.get("/admin/api/v1/analytics/dashboard").json()["totals"]["yours"] == 0
        assert _tile_value(c.get("/").text, "in flight from your keys", 0) == "0"


def test_the_poll_script_refreshes_the_new_tile():
    """The SSR number is a snapshot: `dashboard.js` is what keeps it live, so the refresh is the
    feature (#120) and a missing line would freeze the tile at first paint."""
    _, username = _make_user("poller")
    with TestClient(app) as c:
        _login_as(c, username)
        js = c.get("/static/dashboard.js").text
    assert 'getElementById("live-mine-total")' in js
    assert "data.totals.yours" in js


# --------------------------------------------------------------------------- async-side helpers
async def _mk_user(name: str) -> int:
    factory = get_session_factory()
    async with factory() as session:
        user = User(username=f"{name}-{uuid.uuid4().hex[:8]}", password_hash=hash_password(PASSWORD))
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user.id


async def _hold(user_id: int | None, server_id: int):
    """Take a slot on `server_id` for `user_id` and hand the held `Slot` back to the test."""
    async with get_session_factory()() as session:
        row = await session.get(Server, server_id)
    return await acquire_slot(row, user_id, MEDIUM_RANK, model="m")
