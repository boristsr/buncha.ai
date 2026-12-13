"""#342: how much of the router's line **one credential** may hold waiting.

The approval (2026-11-18, comment 13457) is narrow and stays narrow: a bound on how many requests one
key may have **waiting at once**. It is not a rate limit — it never counts how often a caller asks, so
a key inside the bound is never refused for being fast, and general rate limiting (#324's rejection) is
untouched. The reason it exists is #382's wait policy: a wait can legitimately run to ten minutes
(#409), so the router can be made to hold a large number of open connections on one client's behalf.
#338 is the demonstration — 140,275 refusals in an hour from a single throwaway key against a machine
that could serve none of them.

Three bounds now answer admission, and this file is only about the middle one:

* **Fleet total** — `queue_global_depth` (`256`): the router holding thousands of connections.
* **Per key** — `queue_per_key_depth` (`8`, chosen to match `realtime_max_sessions_per_key`), plus the
  exception a single key's row names in `ClientKey.waiting_bound` (`NULL` inherits, `0` un-bounds).
* ~~Per machine~~ — `queue_per_server_factor × max_concurrent`, retired by SPEC-R1 (#393 comment
  14939) the same week this bound shipped: once one queue feeds the machines, a waiter is nobody's
  machine's waiter, so a depth counted per box was an artifact of which box the caller walked up to
  (#386 ruling 6). SPEC-R1 is that retirement, and the bound that answers the exposure it was meant
  to answer is this one.

What is pinned here, in the order the risk sits:

* **The bound is on the waiting path only.** Two served requests and one parked one, with the bound at
  `1`: the two served ones are never refused, because nothing about being served occupies the line.
  That is the difference between this and the throttling the maintainer declined.
* **The count is one credential's whole line, not one machine's share.** After #497 a waiter is not
  "this machine's waiter", so a per-machine reading would have rebuilt the per-machine cap under
  another name. Two saturated machines, waiters split across them, one key: the bound answers.
* **A place frees when the waiting stops.** A granted waiter's future is already resolved and a
  departed caller (#169) is cancelled; neither occupies the line, so both free a place. Counting them
  would make the bound a lifetime quota per credential.
* **`0` means off, in both directions.** Router-wide `0` turns the feature off for everybody; a key's
  own `0` is the named lift — unbounded whatever the router says. One column carries a tighter and a
  looser exception because every other queue knob follows the same `0` convention (#407).
* **A keyless caller (#208) is not bounded.** The ticket left that case out rather than deciding it,
  and bounding it by address would guess about a shared NAT. The code answers "not counted"; this
  asserts the answer is the one on purpose, not an accident of `key_id` being absent.
* **The refusal is the queue-full refusal it already had** — no new class, per #393 comment 13464 — but
  since **#642** it carries **no `Retry-After`**, because a caller refused by its own share of the line is
  not behind a drain and the fleet's estimate points the #338 discipline at the wrong clock. Which bound
  spoke is written on the row (`RequestLog.queue_bound`), and the fleet bound keeps its hint.
* **The exception is the router's to hand out.** Minting and `PATCH` are admin-only: a bound an account
  can lift for its own keys protects nobody. `PATCH` also flushes the auth cache, because the bound is
  read from the cached principal and a lift that waited out the 60 s TTL would look like it did not land.
* **The column is nullable with no default**, so a key minted before #342 inherits the number it
  already queued under instead of being silently re-bound.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import uuid

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy import Column, Integer, MetaData, String, Table, inspect
from sqlalchemy.schema import CreateTable
from sqlmodel import select

from buncha_ai.auth.keys import authenticate_client_key
from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import QUEUE_BOUND_FLEET, QUEUE_BOUND_PER_KEY, ClientKey, User
from buncha_ai.proxy.errors import QueueDepthRefusal
from buncha_ai.routing.scheduler import (
    acquire_slot,
    key_waiting_bound,
    scheduler_registry,
)
from sim_fleet import (
    admin_id,
    bare_server,
    drop_waiters,
    park_waiter,
    patched_settings,
    wait_scheduler,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"

VERSIONS_DIR = os.path.abspath(
    os.path.join(__file__, "..", "..", "packages", "router", "alembic", "versions")
)
BOUND_REVISION_FILE = "b7d3f0a6c2e4_key_waiting_bound.py"


def _uid() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture(autouse=True)
def _drop_test_machines():
    """Every machine this file built is retired, so a later test's server id starts clean."""
    built: list[int] = []
    yield built
    for server_id in built:
        scheduler_registry.drop(server_id)


# --------------------------------------------------------------------------- the bound, at the queue
async def test_only_the_waiting_line_is_bounded_and_served_traffic_is_not():
    """Two served requests and one parked one, with the bound at `1`.

    The bound is asked on the path that has to wait, so the two requests that walked up to a free slot
    are never refused for being fast — which is the whole distinction between this and the throttling
    #324 declined. Only the third arrival has to wait, and it is the one the bound is about: the
    **fourth**, which would join a line that already holds one of this caller's places.
    """
    uid = _uid()
    admin = await admin_id()
    server = await bare_server(admin, f"bound-{uid}", max_concurrent=2)
    sched = scheduler_registry.get(server)

    held = []
    parked = []
    try:
        with patched_settings(queue_per_key_depth=1):
            # Two requests that need no place in the line: slots, not waiting.
            for _ in range(2):
                held.append(await acquire_slot(server, admin, rank=5, model="m", key_id=17))
            assert scheduler_registry.key_waiting(17) == 0, (
                "served traffic is being counted against the waiting bound, which would make the bound "
                "a per-credential quota on concurrency rather than on the line")

            # The third arrival has to wait, and the line is empty, so it joins it.
            parked.append(await park_waiter(server, user_id=admin, rank=5, model="m",
                                            key_id=17, tag="first-in-line"))
            await wait_scheduler(server.id, lambda s: s.queued == 1, message="waiter parked")
            assert scheduler_registry.key_waiting(17) == 1

            # The fourth would stand behind one of its own places: refused at the door.
            refused = await park_waiter(server, user_id=admin, rank=5, model="m",
                                        key_id=17, tag="one-too-many")
            assert await refused.result() == (503, "queue_full"), (
                "SPEC-#342: a key already holding its bound's one waiting place was allowed another")
            assert sched.queued == 1, "the refusal must not occupy queue capacity"
    finally:
        await drop_waiters(*parked)
        for slot in held:
            slot.release()


async def test_the_bound_is_one_credentials_whole_line_not_one_machines_share():
    """Waiters split across two saturated machines still add up to one credential's line.

    #497 made a freed slot on any machine awardable to any waiter whose rule covers it, so "how much
    is this key holding" cannot mean "on the machine it happened to walk up to" — that would be the
    per-machine cap #386 ruling 6 called an artifact, wearing another name.
    """
    uid = _uid()
    admin = await admin_id()
    a = await bare_server(admin, f"bound-a-{uid}", max_concurrent=1)
    b = await bare_server(admin, f"bound-b-{uid}", max_concurrent=1)
    scheduler_registry.get(a)
    scheduler_registry.get(b)
    held = []
    parked = []
    try:
        with patched_settings(queue_per_key_depth=2):
            held.append(await acquire_slot(a, admin, rank=5, model="m", key_id=23))
            held.append(await acquire_slot(b, admin, rank=5, model="m", key_id=23))
            parked.append(await park_waiter(a, user_id=admin, rank=5, model="m",
                                            key_id=23, tag="a-1"))
            parked.append(await park_waiter(b, user_id=admin, rank=5, model="m",
                                            key_id=23, tag="b-1"))
            await wait_scheduler(b.id, lambda s: s.queued == 1, message="both machines have a waiter")

            assert scheduler_registry.key_waiting(23) == 2, (
                "the fleet count is not fleet-wide: it read one machine's share")

            # Neither machine is anywhere near its own share (10 x 1) or the fleet's 256, so the only
            # thing left that can answer this caller is the per-key bound.
            refused = await park_waiter(a, user_id=admin, rank=5, model="m",
                                        key_id=23, tag="one-too-many")
            assert await refused.result() == (503, "queue_full")
            assert scheduler_registry.global_queued() == 2, "the refusal was queued after all"
    finally:
        await drop_waiters(*parked)
        for slot in held:
            slot.release()


async def test_a_granted_or_departed_waiter_frees_its_place_in_the_bound():
    """The count is of waiters, not of requests: a place frees when the waiting stops.

    A granted waiter has already left the line (its future is resolved) and a departed caller is
    cancelled out of it (#169). Counting either would make the bound a lifetime allowance per
    credential rather than a bound on how much line one client occupies at an instant.
    """
    uid = _uid()
    admin = await admin_id()
    server = await bare_server(admin, f"bound-free-{uid}", max_concurrent=1)
    held = []
    parked = []
    try:
        with patched_settings(queue_per_key_depth=1):
            held.append(await acquire_slot(server, admin, rank=5, model="m", key_id=31))
            first = await park_waiter(server, user_id=admin, rank=5, model="m",
                                      key_id=31, tag="first")
            parked.append(first)
            await wait_scheduler(server.id, lambda s: s.queued == 1, message="waiter parked")

            blocked = await park_waiter(server, user_id=admin, rank=5, model="m",
                                        key_id=31, tag="blocked")
            assert await blocked.result() == (503, "queue_full")

            # The machine's slot frees and the standing waiter takes it: its place in the line goes
            # with it, so the next arrival from the same key may queue again.
            held.pop().release()
            assert await first.result(timeout=2.0) == "granted", (
                "the standing waiter was not awarded the slot, so the line never freed")
            assert scheduler_registry.key_waiting(31) == 0, (
                "a granted waiter is still counted against the bound")

            again = await park_waiter(server, user_id=admin, rank=5, model="m",
                                      key_id=31, tag="after-the-grant")
            parked.append(again)
            await wait_scheduler(server.id, lambda s: s.queued == 1, message="the freed place was taken")

            # Same for a caller that goes away while queued: #169's cancellation is not a place.
            await drop_waiters(again)
            await wait_until_no_key_waiting(31)
    finally:
        await drop_waiters(*parked)
        for slot in held:
            slot.release()


async def test_zero_is_off_in_both_directions_and_the_exception_can_tighten_too():
    """Router-wide `0` binds nobody; a key's own `0` un-binds that key; a number tightens.

    One column carries both kinds of exception (`NULL` inherit, `0` off, `n` the bound) because that
    is the convention every other queue knob follows, and `0` being off is what lets an operator name
    the lift without switching the protection off for the other keys.
    """
    uid = _uid()
    admin = await admin_id()
    server = await bare_server(admin, f"bound-zero-{uid}", max_concurrent=1)
    held = []
    parked = []
    try:
        held.append(await acquire_slot(server, admin, rank=5, model="m", key_id=41))

        with patched_settings(queue_per_key_depth=1):
            parked.append(await park_waiter(server, user_id=admin, rank=5, model="m",
                                            key_id=41, tag="bounded-1"))
            lifted = await park_waiter(server, user_id=admin, rank=5, model="m", key_id=41,
                                       waiting_bound=0, tag="lifted")
            assert lifted.outcome_settled() is False, (
                "the key's own 0 did not lift the bound: an operator's named exception is overridden "
                "by the router-wide number, which is the way a bound gets worked around")
            parked.append(lifted)

            tightened = await park_waiter(server, user_id=admin, rank=5, model="m", key_id=41,
                                          waiting_bound=1, tag="tightened")
            assert await tightened.result() == (503, "queue_full"), (
                "a key's own exception cannot tighten either — it would not be an exception then")

        with patched_settings(queue_per_key_depth=0):
            # Off for everybody: the same key, whose exception is now nothing, queues freely.
            for i in range(4):
                parked.append(await park_waiter(server, user_id=admin, rank=5, model="m",
                                                key_id=41, tag=f"off-{i}"))
            assert scheduler_registry.key_waiting(41) >= 4, (
                "`queue_per_key_depth=0` is meant to bind nobody")
    finally:
        await drop_waiters(*parked)
        for slot in held:
            slot.release()


async def test_a_keyless_caller_is_not_bounded():
    """#208's keyless request has no credential to bound, and #342 left it out by choice.

    `key_id=None` answers "not counted" rather than counting every keyless caller under one shared
    identity: bounding them by address would be a guess about a shared NAT, and the ticket declined
    that rather than deciding it. This pins the decline so a later refactor cannot quietly turn
    `None` into a bucket everyone anonymous falls into.
    """
    uid = _uid()
    admin = await admin_id()
    server = await bare_server(admin, f"bound-keyless-{uid}", max_concurrent=1)
    held = []
    parked = []
    try:
        with patched_settings(queue_per_key_depth=1, queue_wait_timeout_s=5.0):
            # The slot has to be busy or the first keyless arrival takes it instead of queueing, and
            # this test is about the four that have to wait.
            held.append(await acquire_slot(server, None, rank=9, model="m", key_id=None))
            for i in range(4):
                parked.append(await park_waiter(server, user_id=None, rank=9, model="m",
                                                key_id=None, tag=f"anon-{i}"))
            assert scheduler_registry.key_waiting(None) == 0, (
                "a keyless caller is being counted as one shared credential")
            assert scheduler_registry.global_queued() == 4, (
                "SPEC-#342: a keyless caller was refused by a bound it is not under")
    finally:
        await drop_waiters(*parked)
        for slot in held:
            slot.release()


async def test_the_two_bounds_refuse_with_one_code_and_only_the_fleet_bound_hints():
    """#642 on the two depth bounds: one refusal class, and a hint only where a drain exists.

    The class stays shared — #393 comment 13464 ruled that a third refusal code would make the ledger's
    refusal histogram lie about what happened — so what #642 changes is the *hint* and the *row*. A
    caller refused by its own `queue_per_key_depth` share is not behind the fleet's work: that work
    empties whether or not this arrival waits, so #362's estimate on this path was a number about a
    clock that is not blocking the caller, and #338's discipline is that clients sleep the hint they were
    given. The absence is the honest answer, and the remedy is that key's `waiting_bound`, not a wait.

    The fleet bound is the control: there the waiters ahead really do drain at a measured rate, so the
    hint stays. The two refusals are told apart on the row by `queue_bound`, which is what
    `routing_digest`'s `queue_bounds` and `scripts/queue_guard.py` read; this test pins the exception that
    feeds it, so a later change to either raise site reddens here rather than in a report.
    """
    uid = _uid()
    admin = await admin_id()
    server = await bare_server(admin, f"bound-shape-{uid}", max_concurrent=1)
    held = []
    parked = []
    try:
        with patched_settings(queue_per_key_depth=1, queue_wait_timeout_s=5.0):
            held.append(await acquire_slot(server, admin, rank=5, model="m", key_id=53))
            # The key's own place in the line, parked while the bound has room for exactly one.
            parked.append(await park_waiter(server, user_id=admin, rank=5, model="m",
                                            key_id=53, tag="first-in-line"))
            await wait_scheduler(server.id, lambda s: s.queued == 1, message="waiter parked")

            with pytest.raises(QueueDepthRefusal) as caught:
                await acquire_slot(server, admin, rank=5, model="m", key_id=53)
            exc = caught.value
            assert exc.status == 503, (exc.status, exc.message)
            assert exc.code == "queue_full", (
                f"the per-key refusal invented its own class: {exc.code!r}")
            assert exc.bound == QUEUE_BOUND_PER_KEY, (
                "the raise site is the only place that knows which bound spoke, and the ledger column "
                "is written from this value")
            assert not exc.headers, (
                "#642: no `Retry-After` on a refusal of this caller's own share — waiting does not free "
                f"a share it is not entitled to, so a number here is a lie. Read {exc.headers!r}")
            assert "this key" in exc.message, (
                "the refusal should say whose line is full, since the code does not: " + exc.message)

            # The machine's own share (10 x 1) and the fleet's 256 both still had room here, so this
            # refusal came from the key's line and nothing else — which is the one thing a caller can
            # only tell from the message, and why #393 comment 13475 wants the cause in the row.
            sched = scheduler_registry.peek(server.id)
            assert sched is not None
            assert sched.queued == 1 and scheduler_registry.global_queued() == 1

        # The fleet bound on the same box, with the per-key bound off and #513's displacement off so the
        # flat refusal is what answers: the hint is still there, because this caller *is* behind work that
        # drains.
        with patched_settings(queue_per_key_depth=0, queue_global_depth=0,
                              queue_displacement_enabled=False, queue_wait_timeout_s=5.0):
            with pytest.raises(QueueDepthRefusal) as caught:
                await acquire_slot(server, admin, rank=5, model="m", key_id=77)
            fleet = caught.value
            assert fleet.code == "queue_full" and fleet.bound == QUEUE_BOUND_FLEET, fleet.message
            assert fleet.headers and int(fleet.headers["retry-after"]) >= 1, (
                "#362's hint belongs on the fleet bound: the waiters ahead of this caller drain at a "
                f"rate the router has measured. Read {fleet.headers!r}")
    finally:
        await drop_waiters(*parked)
        for slot in held:
            slot.release()


async def wait_until_no_key_waiting(key_id: int, timeout: float = 5.0) -> None:  # noqa: ASYNC109
    """The cancelled waiter's place is free, once the cancellation has actually run."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if scheduler_registry.key_waiting(key_id) == 0:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"key {key_id} still counted as waiting after its waiter was dropped")


# --------------------------------------------------------------------------- the resolution rules
def test_the_exception_and_the_router_number_resolve_in_that_order():
    """`key_waiting_bound`: row first, router-wide second, and `0` is `0` rather than absent.

    A `NULL` row inherits; a `0` row is the lift, which means the resolution cannot treat `0` as
    "nothing named" — that is the one bug in this function worth a test of its own.
    """
    with patched_settings(queue_per_key_depth=8):
        assert key_waiting_bound(None) == 8, "a key with no exception must inherit the router number"
        assert key_waiting_bound(0) == 0, "`0` on the row is the named lift, not an absent value"
        assert key_waiting_bound(3) == 3, "a number on the row is the bound for that key"

    with patched_settings(queue_per_key_depth=0):
        assert key_waiting_bound(None) == 0, "router-wide 0 has to reach the caller as off"


# --------------------------------------------------------------------------- the exception is the router's
def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": username, "password": password,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303, f"sign-in failed for {username}: {r.status_code}"


def _login_admin(client: TestClient) -> None:
    _login(client, ADMIN_USER, ADMIN_PASS)


def _create_user(username: str) -> int:
    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.post("/admin/api/v1/users",
                       json={"username": username, "password": USER_PASS, "is_admin": False})
        assert r.status_code == 201, r.text
        return r.json()["id"]


def _mint_key_as_admin(name: str, **body) -> dict:
    """Mint a key as the bootstrap admin: the create response is the only place the secret appears."""
    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.post("/admin/api/v1/keys", json={"name": name, **body})
        assert r.status_code == 201, r.text
        return r.json()


def _as_user(username: str) -> TestClient:
    client = TestClient(app)
    _login(client, username, USER_PASS)
    return client


def test_only_an_admin_may_name_the_exception_on_a_key():
    """A bound an account can lift for its own keys protects nobody, so minting it is admin-only.

    Refused rather than dropped: a client that tried to name its own exception should hear that it did
    not, and silence would read as "stored" to it.
    """
    uid = _uid()
    _create_user(f"bound-owner-{uid}")

    with _as_user(f"bound-owner-{uid}") as user:
        r = user.post("/admin/api/v1/keys", json={"name": f"own-bound-{uid}", "waiting_bound": 2})
        assert r.status_code == 403, (r.status_code, r.text)
        assert "queue_per_key_depth" in r.json()["detail"], (
            "the refusal should name the number the caller inherits instead")

        # Omitting the field is the ordinary case and still works: the gate is on the field, not on
        # the route, so a non-admin keeps minting keys.
        ok = user.post("/admin/api/v1/keys", json={"name": f"plain-{uid}"})
        assert ok.status_code == 201, ok.text
        assert ok.json()["waiting_bound"] is None, "a minted key with no exception must inherit"

        # `PATCH` is refused at the door, before the body is read, which is the honest answer: the
        # field is not the account's to ask for — even about its own key.
        patched = user.patch(f"/admin/api/v1/keys/{ok.json()['id']}", json={"waiting_bound": 0})
        assert patched.status_code == 403, (patched.status_code, patched.text)

    keys = _mint_key_as_admin(f"admin-side-{uid}", waiting_bound=4)
    assert keys["waiting_bound"] == 4, "an admin's minted exception did not land"
    assert keys["key"].startswith("sk-lr-"), "the secret is still shown once on create"

    # `0` is a legal exception and must not be read as "no exception".
    lifted = _mint_key_as_admin(f"admin-lift-{uid}", waiting_bound=0)
    assert lifted["waiting_bound"] == 0, "`waiting_bound: 0` was swallowed as an absent field"


def test_the_patch_sets_clears_and_leaves_the_row_otherwise_alone():
    """`PATCH /admin/api/v1/keys/{id}` writes exactly one field.

    Explicit null clears the exception back to inheriting; an omitted field changes nothing; a negative
    number is refused before the write. The credential's entitlements — tier, privacy confinement —
    have no update route and this one must not look like it writes them.
    """
    uid = _uid()
    minted = _mint_key_as_admin(f"patch-{uid}", waiting_bound=5)
    key_id = minted["id"]
    created_at = minted["created_at"]

    with TestClient(app) as admin:
        _login_admin(admin)

        no_op = admin.patch(f"/admin/api/v1/keys/{key_id}", json={})
        assert no_op.status_code == 200, no_op.text
        assert no_op.json()["waiting_bound"] == 5, "an omitted field changed the bound"

        tightened = admin.patch(f"/admin/api/v1/keys/{key_id}", json={"waiting_bound": 2})
        assert tightened.status_code == 200, tightened.text
        assert tightened.json()["waiting_bound"] == 2

        cleared = admin.patch(f"/admin/api/v1/keys/{key_id}", json={"waiting_bound": None})
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["waiting_bound"] is None, "an explicit null did not clear the exception"

        bad = admin.patch(f"/admin/api/v1/keys/{key_id}", json={"waiting_bound": -1})
        assert bad.status_code == 422, "a negative bound is refused by the schema, not by the route"

        again = admin.patch(f"/admin/api/v1/keys/{key_id}", json={"waiting_bound": -1})
        assert again.json()["detail"][0]["type"] == "greater_than_equal", again.text
        # Nothing was written by either refusal: the row is still where `cleared` left it.
        listed = admin.get("/admin/api/v1/keys").json()
        mine = next(k for k in listed if k["id"] == key_id)
        assert mine["waiting_bound"] is None, "a refused PATCH changed the bound"
        assert mine["created_at"] == created_at, "the row's minting-time fields moved"

        missing = admin.patch("/admin/api/v1/keys/999999", json={"waiting_bound": 1})
        assert missing.status_code == 404, missing.text


def test_a_lift_takes_effect_on_the_keys_next_call_not_after_the_cache_ages():
    """The bound is read from the cached principal, so `PATCH` has to flush that cache.

    `auth/keys.py` holds a principal for 60 s. A lift that only landed when the entry aged out would
    look like a save that did not work, and the operator's next act would be to raise
    `queue_per_key_depth` for everybody — which is exactly the workaround #342 exists to avoid.
    """
    uid = _uid()
    minted = _mint_key_as_admin(f"cache-{uid}", waiting_bound=3)
    raw = minted["key"]

    async def _bound_now() -> int | None:
        factory = get_session_factory()
        async with factory() as session:
            principal = await authenticate_client_key(raw, session)
            assert principal is not None, "the minted key does not authenticate"
            return principal.waiting_bound

    assert asyncio.run(_bound_now()) == 3, "the minted exception did not reach the principal"

    with TestClient(app) as admin:
        _login_admin(admin)
        assert admin.patch(f"/admin/api/v1/keys/{minted['id']}",
                           json={"waiting_bound": 0}).status_code == 200

    assert asyncio.run(_bound_now()) == 0, (
        "the PATCH did not flush the auth cache: a lifted key queues under the old bound for up to "
        "60 seconds after the save")


# --------------------------------------------------------------------------- the exception on the page (#710)
def _read_bound(key_id: int) -> int | None:
    """The column as it stands in the database, which is what a refused save must not have moved."""
    async def _go() -> int | None:
        factory = get_session_factory()
        async with factory() as session:
            row = await session.get(ClientKey, key_id)
            assert row is not None, "the key row vanished"
            return row.waiting_bound

    return asyncio.run(_go())


def _landed_page(client: TestClient, response) -> str:
    """The page a `303` bounced to — where the flash actually renders (#229's rule)."""
    assert response.status_code == 303, (response.status_code, response.text)
    return client.get(response.headers["location"]).text


def test_the_keys_page_prints_the_bound_and_only_an_admin_is_offered_the_box():
    """#710: the field existed on the page as nothing at all until this.

    Three spellings of one column, the same readings the REST door gives — `inherits`, `unbounded`, or
    the number — and the edit box appears only on an administrator's view. A plain account sees the
    value of its own key and no control: a bound an account lifts for itself protects nobody, so the
    page must not offer it, and offering it would only produce a refusal on submit.
    """
    uid = _uid()
    named = _mint_key_as_admin(f"page-show-{uid}", waiting_bound=7)
    _mint_key_as_admin(f"page-lift-{uid}", waiting_bound=0)

    with TestClient(app) as admin:
        _login_admin(admin)
        page = admin.get("/keys").text
        assert f'action="/keys/{named["id"]}/bound"' in page, (
            "the admin's view of a keyed row offers no way to change its exception")
        assert 'value="7"' in page, (
            "the exception an admin named at minting is not printed in the row")
        assert 'value="0"' in page, "`waiting_bound: 0` is not printed back into the box as itself"
        assert "unbounded" in page, "`waiting_bound: 0` is not spelled as the lift it means"
        assert 'placeholder="8"' in page, (
            "an empty box prints nothing about the number it means, so the operator has to guess it")

    owner = f"page-owner-{uid}"
    _create_user(owner)
    with _as_user(owner) as user:
        mine = user.post("/admin/api/v1/keys", json={"name": f"plain-{uid}"}).json()
        page = user.get("/keys").text
        assert f'action="/keys/{mine["id"]}/bound"' not in page, (
            "a plain account was offered the admin's box on its own key")
        assert "inherits" in page, "the row does not say that its key inherits the router-wide bound"


def test_the_page_set_clears_and_un_bounds_with_the_door_s_own_three_readings():
    """The page writes the same three values `PATCH` writes, and flushes the same cache entry.

    A number is the bound, `0` is the named lift, and a blank box is the exception removed — the last
    one is the reading a form has to invent, because an HTML form cannot send `null`. The cached
    principal is dropped for **this key** on every save: the bound is read from it, so a page save that
    waited out the 60 s lookup TTL would look like a save that did not work (#342, #449's scope rule).
    """
    uid = _uid()
    minted = _mint_key_as_admin(f"page-write-{uid}", waiting_bound=5)
    key_id, raw = minted["id"], minted["key"]

    async def _principal_bound() -> int | None:
        factory = get_session_factory()
        async with factory() as session:
            principal = await authenticate_client_key(raw, session)
            assert principal is not None, "the minted key does not authenticate"
            return principal.waiting_bound

    assert asyncio.run(_principal_bound()) == 5

    with TestClient(app) as admin:
        _login_admin(admin)
        admin.get("/keys")  # renders the page that issues the CSRF cookie
        csrf = admin.cookies.get("lr_csrf")

        def save(value: str) -> str:
            return _landed_page(admin, admin.post(f"/keys/{key_id}/bound",
                                                 data={"waiting_bound": value,
                                                       "csrf_token": csrf},
                                                 follow_redirects=False))

        saved = save("12")
        assert "flash-error" not in saved, "a legal bound was refused by the page"
        assert "may hold 12 requests waiting" in saved, (
            "the success flash does not say what the row now means")
        assert _read_bound(key_id) == 12
        assert asyncio.run(_principal_bound()) == 12, (
            "the page save left the cached principal on the old bound, so the key keeps queueing under "
            "the number it had before for up to a minute after the operator saved 12")

        assert "unbounded" in save("0")
        assert _read_bound(key_id) == 0, "`0` from the page was read as no exception"

        assert "inherits the router-wide waiting bound again" in save("")
        assert _read_bound(key_id) is None, (
            "an empty box did not put the key back under the router-wide number")


def test_the_page_refuses_a_bound_the_door_refuses_with_the_door_s_words():
    """#745's rule on the new form: one validation source, so the two doors cannot tell two stories.

    The flash is pydantic's sentence read off `KeyUpdate`, the same message the REST door answers 422
    with, and nothing is written by a refused post. `1e2` is included because a `<input type=number>`
    really does submit it, and it was the value that used to render a page of raw JSON.
    """
    uid = _uid()
    minted = _mint_key_as_admin(f"page-refuse-{uid}", waiting_bound=5)
    key_id = minted["id"]

    with TestClient(app) as admin:
        _login_admin(admin)
        admin.get("/keys")
        csrf = admin.cookies.get("lr_csrf")

        for raw_value, fragment in (("-1", "greater than or equal to 0"),
                                    ("1e2", "valid integer"),
                                    ("abc", "valid integer"),
                                    ("99999999999999999999", "less than or equal to 9223372036854775807")):
            page = _landed_page(admin, admin.post(f"/keys/{key_id}/bound",
                                                 data={"waiting_bound": raw_value,
                                                       "csrf_token": csrf},
                                                 follow_redirects=False))
            assert "flash-error" in page, f"{raw_value!r} was accepted by the page"
            assert fragment in page, f"{raw_value!r} was refused with words that do not name the bound"
            assert "waiting_bound:" in page, "the refusal does not name the box it is about"
            assert _read_bound(key_id) == 5, f"{raw_value!r} was refused after writing"

        # The same value on the REST door says the same thing.
        rest = admin.patch(f"/admin/api/v1/keys/{key_id}", json={"waiting_bound": -1})
        assert rest.status_code == 422
        assert "greater than or equal to 0" in rest.text, (
            "the page and the door refuse `-1` in different words")


def test_a_revoked_key_is_refused_because_it_has_no_line_to_bound():
    """Flashing "updated" over a row that can never use the value is the quiet success #660 refused."""
    uid = _uid()
    minted = _mint_key_as_admin(f"page-revoked-{uid}", waiting_bound=4)
    key_id = minted["id"]

    with TestClient(app) as admin:
        _login_admin(admin)
        admin.get("/keys")
        csrf = admin.cookies.get("lr_csrf")
        revoked = admin.post(f"/keys/{key_id}/revoke", data={"csrf_token": csrf},
                             follow_redirects=False)
        assert revoked.status_code == 303
        page = _landed_page(admin, admin.post(f"/keys/{key_id}/bound",
                                             data={"waiting_bound": "9", "csrf_token": csrf},
                                             follow_redirects=False))
        assert "flash-error" in page, "a bound was written to a revoked key with a success flash"
        assert "revoked" in page.lower()
        assert _read_bound(key_id) == 4, "the refused post moved the revoked row's bound"


def test_a_plain_account_cannot_lift_its_own_key_from_the_page():
    """The page does not widen what the door refuses: the role sentence, not a silent no-op."""
    uid = _uid()
    owner = f"page-deny-{uid}"
    _create_user(owner)
    with _as_user(owner) as user:
        mine = user.post("/admin/api/v1/keys", json={"name": f"own-{uid}"}).json()
        user.get("/keys")
        page = _landed_page(user, user.post(f"/keys/{mine['id']}/bound",
                                           data={"waiting_bound": "64",
                                                 "csrf_token": user.cookies.get("lr_csrf")},
                                           follow_redirects=False))
        assert "flash-error" in page
        assert "admin access" in page.lower(), (
            "the page refused its own account with something other than the role sentence")
        assert _read_bound(mine["id"]) is None, "a non-admin lifted the bound on its own key"


def test_the_mint_form_warns_while_the_key_is_being_minted_shared():
    """#710: the privacy box starts unticked, so the warning is markup the reader sees before submit.

    It is not a dialog and not something JavaScript conjures: a browser with no script must read it in
    the state the key is actually being minted in. The copy names what widens (an account the caller
    does not own may answer) and what does not (no key records prompt or completion text).

    #748's ruling (2026-12-13) moved the last sentence of this copy: the choice is no longer made once
    at minting, so the warning now says the confinement can be changed later from the key's row — and
    that changing it to shared widens the exposure without changing the key value. The old sentence
    ("a key minted shared stays shared, so changing it means revoking this key") is asserted gone below,
    because a warning that names a rule the code no longer follows is worse than no warning.
    """
    uid = _uid()
    owner = f"page-warn-{uid}"
    _create_user(owner)
    with _as_user(owner) as user:
        page = user.get("/keys").text
        lowered = page.lower()
        assert 'data-privacy-warning="key-privacy-warning"' in page, (
            "the checkbox does not name the warning it controls, so JavaScript cannot tie them")
        assert 'id="key-privacy-warning"' in page
        assert 'class="warn-box" id="key-privacy-warning"' in page, (
            "the warning is rendered hidden, which is the failure this warning exists to prevent")
        assert "another account" in lowered, (
            "the warning does not say whose machine may answer")
        assert "records no prompt or completion text" in page, (
            "the warning implies privacy is about what gets logged; it is not")
        assert "changed later" in lowered, (
            "#748 made the confinement editable; the warning still says the choice is made once")
        assert "that choice is made once" not in lowered and "revoking this key and minting" not in lowered, (
            "the warning still states the pre-#748 rule that changing the confinement means revoking "
            "the key")


def test_the_column_is_nullable_so_an_existing_key_keeps_inheriting():
    """No default and no backfill: a key minted before #342 has the answer it already had."""
    column = ClientKey.__table__.columns["waiting_bound"]
    assert column.nullable is True
    assert column.default is None and column.server_default is None


def test_a_database_written_before_the_column_upgrades_to_keys_that_inherit(tmp_path):
    """The revision's own `upgrade()` against a `clientkey` without the column.

    The two answers that matter are that an existing key reads as "no exception" rather than as `0` —
    which would silently un-bound every key in the deployment — and that a stored `0` is distinguishable
    from absent, because `0` is the named lift.
    """
    spec = importlib.util.spec_from_file_location(
        "key_waiting_bound_migration", os.path.join(VERSIONS_DIR, BOUND_REVISION_FILE)
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    legacy = Table(
        "clientkey", MetaData(),
        Column("id", Integer, primary_key=True),
        Column("user_id", Integer, nullable=False),
        Column("name", String, nullable=False),
        Column("key_hash", String, nullable=False),
        Column("key_prefix", String, nullable=False),
        Column("priority", String, nullable=False),
        Column("privacy_mode", Integer, nullable=False),
        Column("created_at", String, nullable=False),
    )
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'keys.db'}")
    with engine.begin() as conn:
        conn.execute(CreateTable(legacy))
        conn.execute(legacy.insert().values(
            id=1, user_id=1, name="pre-342", key_hash="hash-1", key_prefix="sk-lr-old",
            priority="medium", privacy_mode=0, created_at="2026-11-27T00:00:00"))

    with engine.connect() as conn:
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.commit()

        cols = [c for c in inspect(conn).get_columns("clientkey") if c["name"] == "waiting_bound"]
        assert cols and cols[0]["nullable"] is True, "the column is missing or NOT NULL"
        assert conn.execute(sa.text(
            "SELECT waiting_bound FROM clientkey WHERE id = 1"
        )).scalar() is None, "a pre-#342 key read back as a number instead of inheriting"

        conn.execute(sa.text(
            "INSERT INTO clientkey (id, user_id, name, key_hash, key_prefix, priority,"
            " privacy_mode, created_at, waiting_bound)"
            " VALUES (2, 1, 'lifted', 'hash-2', 'sk-lr-new', 'medium', 0,"
            " '2026-11-27T00:00:00', 0)"
        ))
        conn.commit()
        assert conn.execute(sa.text(
            "SELECT waiting_bound FROM clientkey WHERE id = 2"
        )).scalar() == 0, "a stored 0 is not distinguishable from absent, so the lift cannot be named"

    with engine.connect() as conn:
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        conn.commit()
        assert [c for c in inspect(conn).get_columns("clientkey")
                if c["name"] == "waiting_bound"] == [], "downgrade did not drop the column"


def test_the_principal_cache_carries_the_column_so_the_hot_path_needs_no_second_lookup():
    """The bound is known beside `priority`, on the path that already loaded the row."""
    uid = _uid()
    raw = generate_client_key()

    async def _go() -> tuple[int | None, int | None]:
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(
                select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None
            session.add(ClientKey(
                user_id=admin.id, name=f"principal-{uid}", key_hash=hash_token(raw),
                key_prefix="sk-lr-t", waiting_bound=6,
            ))
            await session.commit()
        async with factory() as session:
            principal = await authenticate_client_key(raw, session)
            assert principal is not None
            return principal.key_id, principal.waiting_bound

    key_id, bound = asyncio.run(_go())
    assert key_id is not None
    assert bound == 6, (
        "authenticate_client_key does not carry `waiting_bound` onto the principal, so the queue "
        "bound would read the default for every key")
