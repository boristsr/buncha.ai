"""#394: the pin table can be read and dropped, so a contaminated routing A/B is visible.

The ticket measured a measurement, not a bug. A two-arm A/B over one client key is one arm, because
every successful dispatch pinned `(key_id, requested-model)` to the server it landed on and that pin
splices the same server to the front of the other arm's candidate list for `pin_ttl_s`. Arm B chose
what arm A chose — six requests each, arms 32 s apart — and the ledger said it was the pin rather
than the ranking the arms were meant to be testing. Nothing could see the pin from outside the
process, so the run looked like a result.

**#868 re-keyed the pin onto the conversation**, which removes that specific mechanism — two arms
under one key are two conversations, and two conversations hold two pins — while leaving the route's
reason for existing intact: it is still the only way to see a pin from outside the process. The
`key_id` below is what a test hands `displacement.note` to arm the flip window, which #352 still
counts per credential; the pin itself is keyed on the `conv_id`.

The two routes exist for that. What is guarded here is the contract each half has to have for the
run to be honest:

* the read reports a pin **as routing holds it** — memory, including a row the background writer has
  not flushed yet (#396's deferral) — and not the rows alone;
* an expired pin is absent, not reported with a negative countdown;
* the drop clears all three stores — memory, the queue, and the rows — because a memory-only drop
  would have `load` hand the pins straight back at the next start, which is the same contamination
  arriving later and looking like a different run;
* both are admin-only: a pin is one caller's affinity, and dropping everybody's is an operator's act.

The dispatch-side half of the mechanism is guarded elsewhere (`test_api_surface.py` asserts
`pin_table.get(conversation_id, model)` after a real completion). These tests hold the surface that exposes
it, driven through the same `set`/`flush_pending` calls the completion path makes.
"""
from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.auth.tokens import generate_client_key, hash_token
from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app as router_app
from buncha_ai.models import ClientKey, ConnectionPin, ConnectMode, KeyPriority, Server, User
from buncha_ai.routing import displacement
from buncha_ai.routing.pins import PIN_PREVIEW_LIMIT, pin_table

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


@pytest.fixture(autouse=True)
def _empty_pin_table():
    """Every test starts and ends with no pins anywhere.

    Memory alone is not enough: the table is process-global and the database is shared across the
    module, so rows a previous test persisted would be re-adopted by `load` at the next startup and
    drift the counts this file asserts. Purging through the route's own store-clearing half is what
    makes the drop test's numbers mean what they say.
    """
    pin_table.clear()
    asyncio.run(pin_table.clear_persisted())
    yield
    pin_table.clear()
    asyncio.run(pin_table.clear_persisted())


# --------------------------------------------------------------------------- harness
async def _seed_pair(tag: str) -> tuple[str, int, int]:
    """A conversation id, a real server, and a real key.

    The conversation id is the pin's key (#868) and needs no row anywhere — it is a content hash the
    registry computes, and `connection_pin` holds no foreign key to it. The server does (its FK survives).
    The key is here because #352's flip window is still counted per credential, and the test that holds a
    write needs one to arm the clock with.
    """
    async with get_session_factory()() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        key = ClientKey(
            user_id=admin.id, name=f"adm-pin-{tag}", key_hash=hash_token(generate_client_key()),
            key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False,
        )
        server = Server(
            owner_id=admin.id, name=f"adm-server-{tag}", connect_mode=ConnectMode.direct,
            engine_url="http://127.0.0.1:1",
        )
        session.add(key)
        session.add(server)
        await session.commit()
        await session.refresh(key)
        await session.refresh(server)
        return f"adm-conv-{tag}", server.id, key.id


async def _pin_row_count(conversation_id: str) -> int:
    async with get_session_factory()() as session:
        rows = (await session.exec(
            select(ConnectionPin).where(ConnectionPin.conversation_id == conversation_id)
        )).all()
    return len(rows)


def _admin_headers(client: TestClient) -> dict[str, str]:
    """Sign in as the bootstrap admin and mint the bearer token these routes need."""
    client.get("/login")
    csrf = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    created = client.post("/admin/api/v1/tokens", json={"name": f"pin-{uuid.uuid4().hex[:6]}"})
    assert created.status_code == 201, created.text
    return {"authorization": f"Bearer {created.json()['token']}"}


def _mine(body: dict, conv_id: str, model: str) -> list[dict]:
    return [p for p in body["pins"]
            if p["conversation_id"] == conv_id and p["model"] == model]


# --------------------------------------------------------------------------- the read
def test_the_read_reports_a_pin_as_routing_holds_it_and_says_whether_the_row_has_landed():
    """A pin a completion wrote is visible before its row is written, and the counts say why.

    `pending` is the half #396 created and #394 depends on: a pin whose row the background writer
    has not flushed is still a preference routing will honour, so a run that read only the rows to
    prove itself clean would have read zero and been pinned anyway.
    """
    conv_id, server_id, _ = asyncio.run(_seed_pair("read"))
    model = f"pin-read-{uuid.uuid4().hex[:8]}"
    with TestClient(router_app) as client:
        headers = _admin_headers(client)

        pin_table.set(conv_id, model, server_id, get_settings().pin_ttl_s)  # the completion path's call
        got = client.get("/admin/api/v1/pins", headers=headers)
        assert got.status_code == 200, got.text
        body = got.json()
        assert body["ttl_s"] == get_settings().pin_ttl_s
        assert body["truncated"] is False
        mine = _mine(body, conv_id, model)
        assert len(mine) == 1, f"the pin a completion left is not visible to the read: {body}"
        assert mine[0]["server_id"] == server_id
        assert 0 < mine[0]["expires_in_s"] <= body["ttl_s"]
        assert asyncio.run(_pin_row_count(conv_id)) == 0, "the row landed before this test flushed it"
        assert body["pending"] >= 1, "a pin whose row has not been written is still a live preference"

        assert asyncio.run(pin_table.flush_pending()) >= 1
        after = client.get("/admin/api/v1/pins", headers=headers).json()
        assert after["pending"] == 0, "the queue emptied and the read did not notice"
        assert _mine(after, conv_id, model), "the pin was live before the flush and gone after it"


def test_the_read_counts_the_writes_the_flip_window_refused():
    """#643: the acting half of `pin_flip_cooldown_s` is countable nowhere else.

    A held pin write leaves no ledger row — the request was served, and the only event is a pin that
    did not move — so before this an operator raising the window could read the shadow's verdicts and
    nothing about whether the limit changed any behaviour. The route is the natural home: it is already
    the live read of this table, and the figure is a process one, exactly like `pending`.
    """
    conv_id, server_id, key_id = asyncio.run(_seed_pair("held"))
    model = f"pin-held-{uuid.uuid4().hex[:8]}"
    with TestClient(router_app) as client:
        headers = _admin_headers(client)
        before = client.get("/admin/api/v1/pins", headers=headers).json()["writes_held"]
        try:
            ttl = get_settings().pin_ttl_s
            pin_table.set(conv_id, model, server_id, ttl, key_id=key_id)
            displacement.note(displacement.VERDICT_DISPLACED, key_id, model)
            assert pin_table.set(conv_id, model, server_id + 1, ttl, key_id=key_id) is False

            body = client.get("/admin/api/v1/pins", headers=headers).json()
            assert body["writes_held"] == before + 1, (
                f"a refused pin write was not counted: {before} -> {body['writes_held']}")
            assert _mine(body, conv_id, model)[0]["server_id"] == server_id, (
                "the count moved but the pin did not stay")

            # And a write that was allowed is not counted: otherwise this number would be "pin writes",
            # which the ledger already reports, rather than the refusals it exists to count.
            assert pin_table.set(conv_id, model, server_id, ttl, key_id=key_id) is True
            assert (client.get("/admin/api/v1/pins", headers=headers).json()["writes_held"]
                    == before + 1)
        finally:
            displacement.reset()


def test_an_expired_pin_is_not_reported_as_live():
    """A preference past its deadline is gone; the read must not show it with a negative countdown."""
    conv_id, server_id, _ = asyncio.run(_seed_pair("expired"))
    model = f"pin-expired-{uuid.uuid4().hex[:8]}"
    with TestClient(router_app) as client:
        headers = _admin_headers(client)

        pin_table.set(conv_id, model, server_id, -1)  # the deadline is already behind us
        assert pin_table.get(conv_id, model) is None  # routing agrees: nothing to honour

        body = client.get("/admin/api/v1/pins", headers=headers).json()
        assert _mine(body, conv_id, model) == []
        assert [p for p in body["pins"] if p["expires_in_s"] <= 0] == [], "a listed pin is already dead"


def test_the_read_lists_a_head_and_says_so_when_the_table_is_bigger():
    """`truncated` is a promise about the list, not about the counts: the numbers stay whole."""
    conv_id, server_id, _ = asyncio.run(_seed_pair("many"))
    with TestClient(router_app) as client:
        headers = _admin_headers(client)

        # Set after startup: the app's own boot calls `load`, which clears memory and the queue, so
        # pins written before it would be gone before the read could count them.
        for i in range(PIN_PREVIEW_LIMIT + 7):
            pin_table.set(conv_id, f"pin-many-{i}", server_id, 600)
        body = client.get("/admin/api/v1/pins", headers=headers).json()
        assert body["live"] == PIN_PREVIEW_LIMIT + 7
        assert body["truncated"] is True
        assert len(body["pins"]) == PIN_PREVIEW_LIMIT


# --------------------------------------------------------------------------- the drop
def test_the_drop_clears_memory_the_queue_and_the_rows_together():
    """The point of the route: after it, all three stores are empty at once.

    The rows are the assertion the ticket was written about. `PinTable.clear()` had always emptied
    memory, and a route that only called it would have let `load` hand the pins back at the next
    start — the same contamination, arriving later and looking like a different run.

    `cleared_pending` and `deleted_rows` are checked as a sum rather than two exact numbers because
    the background writer owns the timing between them: a pin can move from the queue into a row
    while the request is in flight, and that is the writer working, not the route lying.
    """
    conv_id, server_id, _ = asyncio.run(_seed_pair("drop"))
    persisted = f"pin-persisted-{uuid.uuid4().hex[:8]}"
    queued = f"pin-queued-{uuid.uuid4().hex[:8]}"

    with TestClient(router_app) as client:
        headers = _admin_headers(client)

        # After startup, which calls `load` and wipes both stores: the two halves have to be set in
        # the state the route is asked about — one pin already in the table, one still owed to it.
        pin_table.set(conv_id, persisted, server_id, 600)
        assert asyncio.run(pin_table.flush_pending()) == 1
        pin_table.set(conv_id, queued, server_id, 600)  # live in memory, still owed to the table

        assert pin_table.get(conv_id, persisted) == server_id
        assert pin_table.get(conv_id, queued) == server_id
        assert asyncio.run(_pin_row_count(conv_id)) == 1

        cleared = client.post("/admin/api/v1/pins/clear", headers=headers)
        assert cleared.status_code == 200, cleared.text
        body = cleared.json()
        assert body["cleared_live"] == 2, body
        assert body["cleared_pending"] + body["deleted_rows"] == 2, body

    assert pin_table.get(conv_id, persisted) is None
    assert pin_table.get(conv_id, queued) is None
    preview = pin_table.preview()
    assert preview.live == 0 and preview.pending == 0, "a store survived the drop"
    assert asyncio.run(_pin_row_count(conv_id)) == 0, "a row survived the drop"


def test_the_drop_survives_the_restart_it_was_made_for():
    """`load` — what a start does — must find nothing after a drop.

    This is the failure the route exists to prevent, stated as the test: clear pins, restart, and
    the arm-1 pins come back. Deleting the rows is what separates a drop from a memory wipe.
    """
    conv_id, server_id, _ = asyncio.run(_seed_pair("restart"))
    model = f"pin-restart-{uuid.uuid4().hex[:8]}"
    pin_table.set(conv_id, model, server_id, 600)
    asyncio.run(pin_table.flush_pending())
    assert asyncio.run(_pin_row_count(conv_id)) == 1

    with TestClient(router_app) as client:
        headers = _admin_headers(client)
        assert client.post("/admin/api/v1/pins/clear", headers=headers).status_code == 200

    pin_table.clear()  # the process going away: memory dies, and only the rows are left to load
    asyncio.run(pin_table.load())
    assert pin_table.get(conv_id, model) is None, "the drop did not reach the rows: load revived them"


# --------------------------------------------------------------------------- who may call them
def test_both_pin_routes_are_admin_only():
    """A pin is one caller's affinity; dropping every caller's is an operator's act (#394)."""
    username = f"pinuser-{uuid.uuid4().hex[:8]}"
    with TestClient(router_app) as client:
        admin = _admin_headers(client)
        created = client.post("/admin/api/v1/users",
                              json={"username": username, "password": "passw0rd123"}, headers=admin)
        assert created.status_code == 201, created.text
        assert created.json()["is_admin"] is False
        # #822: the admin hand-out is gone — the account signs in and mints its own bearer,
        # which is the operator pattern the mint refusal exists to enforce.
        client.get("/login")
        r = client.post("/login",
                        data={"username": username, "password": "passw0rd123",
                              "csrf_token": client.cookies.get("lr_csrf")},
                        follow_redirects=False)
        assert r.status_code == 303, r.text
        minted = client.post("/admin/api/v1/tokens", json={"name": "operator"})
        assert minted.status_code == 201, minted.text
        user = {"authorization": f"Bearer {minted.json()['token']}"}

        assert client.get("/admin/api/v1/pins", headers=user).status_code == 403
        assert client.post("/admin/api/v1/pins/clear", headers=user).status_code == 403
        # The admin half of the same pair still works, so the refusal is the account and not the
        # route. Bearer beats the session cookie on every request, so the user's sign-in above
        # does not shadow the admin's header here.
        assert client.get("/admin/api/v1/pins", headers=admin).status_code == 200
