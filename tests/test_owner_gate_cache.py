"""#395: the parked-owner gate is cached, so the guard is on the flush — and on both directions.

`inactive_owner_ids` was the routing path's per-request read of the account table. #395's profile put
it at 1.6 % of the router's CPU and `authorized_servers` — which asks it, and used to ask
`ServerUser` once per specific-scoped candidate — at 5.2 %. It now answers from a ≤60 s cache, which
is the window `auth/keys.py` already runs the principal cache on and §13 already accepts for a second
worker. What that trade buys, it takes back somewhere: a cache that is *expired* but never *flushed*
turns an administrator's act into up to a minute of routing doing the opposite of what it was told.

The asymmetry is the reason these tests exist rather than one of them. `clear_key_cache` can skip a
reactivation, because a refused key is never stored and the next lookup is already honest. This cache
stores the parked ids, so it goes stale in **both** directions: a missed flush after a suspension
keeps a locked-out owner's fleet serving, and a missed flush after a reactivation keeps a fleet that
has just been allowed back out of routing. The first is the security hole; the second is the one a
careful implementation still gets wrong by copying the key cache's rule.

`ServerUser` gets a guard here for the other half of #395's step: the specific-scope grant check used
to ask per candidate and now asks once, keyed on the caller, so the test that matters is that one
read still answers per server — a grant to two of three hosts admits exactly those two.
"""
from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router.auth.keys import KeyPrincipal
from llm_router.db import get_session_factory
from llm_router.main import app
from llm_router.models import (
    ConnectMode,
    KeyPriority,
    Server,
    ServerModel,
    ServerUser,
    ShareScope,
    User,
)
from llm_router.proxy.eligibility import (
    authorized_servers,
    clear_owner_gate_cache,
    inactive_owner_ids,
)

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"
DEAD_ENGINE = "http://127.0.0.1:59999"
MODEL = "gate-cache-model"


@pytest.fixture(autouse=True)
def _cold_gate():
    """Every test starts with an empty window, so a warm entry from the previous test can never
    stand in for the flush under test — the failure mode is a test that passes because the cache
    happened to be cold."""
    clear_owner_gate_cache()
    yield
    clear_owner_gate_cache()


# --------------------------------------------------------------------------- harness
def _login_admin(client: TestClient) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303, f"sign-in failed for {ADMIN_USER}: {r.status_code}"


def _create_user(username: str) -> int:
    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.post(
            "/admin/api/v1/users",
            json={"username": username, "password": USER_PASS, "is_admin": False},
        )
        assert r.status_code == 201, r.text
        return r.json()["id"]


def _set_active(user_id: int, *, active: bool) -> None:
    """The act under test, done the way an administrator does it — through the REST surface, which
    is the write path that flushes. A hand-write would only exercise the TTL bound."""
    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.patch(f"/admin/api/v1/users/{user_id}", json={"is_active": active})
        assert r.status_code == 200, r.text


def _seed_server(owner_id: int, *, tag: str = "s") -> int:
    """A direct server with a model row, looking exactly like a routable one, so the only thing that
    can change its eligibility is the account behind it (#292's shape)."""

    async def _go() -> int:
        async with get_session_factory()() as session:
            srv = Server(
                owner_id=owner_id,
                name=f"gate-cache-{tag}-{uuid.uuid4().hex[:8]}",
                connect_mode=ConnectMode.direct,
                engine_url=DEAD_ENGINE,
                enabled=True,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            sid = srv.id
            assert sid is not None
            session.add(ServerModel(server_id=sid, model_id=MODEL))
            await session.commit()
            return sid

    return asyncio.run(_go())


def _share(server_ids: list[int], grantee_id: int) -> None:
    async def _go() -> None:
        async with get_session_factory()() as session:
            for sid in server_ids:
                srv = await session.get(Server, sid)
                assert srv is not None
                srv.share_scope = ShareScope.specific
                session.add(srv)
                session.add(ServerUser(server_id=sid, user_id=grantee_id))
            await session.commit()

    asyncio.run(_go())


def _principal(user_id: int) -> KeyPrincipal:
    return KeyPrincipal(
        key_id=1, user_id=user_id, priority=KeyPriority.medium, privacy_mode=False, is_admin=False
    )


def _eligible(user_id: int) -> list[int]:
    """What routing admits for this account right now — the same read `/v1` makes."""

    async def _go() -> list[int]:
        async with get_session_factory()() as session:
            return [s.id for s in await authorized_servers(session, _principal(user_id))]

    return asyncio.run(_go())


def _parked() -> set[int]:
    async def _go() -> set[int]:
        async with get_session_factory()() as session:
            return await inactive_owner_ids(session)

    return asyncio.run(_go())


# --------------------------------------------------------------------------- the flush, both ways
def test_a_suspension_parks_the_fleet_on_the_next_request_not_at_the_window():
    """The security half: an administrator's suspension must not wait out the cache.

    The gate is warmed *while the account is live*, so the cached entry is the one that would keep
    the fleet serving — the stale read here is the 1.2 % shape of #396 in a different place: the
    router doing something the operator had just told it to stop.
    """
    owner = _create_user(f"oc-susp-{uuid.uuid4().hex[:8]}")
    sid = _seed_server(owner, tag="susp")

    assert sid in _eligible(owner), "the server must start routable for the suspension to mean anything"
    assert owner not in _parked()

    _set_active(owner, active=False)

    assert owner in _parked(), "the parked set went stale across an administrator's act"
    assert _eligible(owner) == [], "a suspended owner's servers are still routing"


def test_a_reactivation_restores_the_fleet_on_the_next_request_not_at_the_window():
    """The half the key cache's rule would get wrong: this cache stores the negative fact, so a
    reactivation has to flush it too or the answer is stuck at `parked` for a minute."""
    owner = _create_user(f"oc-act-{uuid.uuid4().hex[:8]}")
    sid = _seed_server(owner, tag="act")

    _set_active(owner, active=False)
    assert sid in _parked() or owner in _parked()
    assert _eligible(owner) == []  # the gate is now warm with a stale-for-the-next-step entry

    _set_active(owner, active=True)

    assert owner not in _parked(), "the reactivation left the owner parked in the cache"
    assert sid in _eligible(owner), "a reactivated owner's fleet is still out of routing"


def test_an_out_of_band_deactivation_is_bounded_by_the_window_and_by_the_flush():
    """What the TTL is actually for: a row no write path touched.

    Production has exactly two paths that can park an account — `set_account_active` and the delete
    cascade — and both flush. A hand-edited row, or a second worker's view of either, is bounded by
    the window instead: it is not seen until the window passes or something flushes it. Saying so
    here is the point. A cache that never went stale would be a cache that never cached.
    """
    owner = _create_user(f"oc-hand-{uuid.uuid4().hex[:8]}")
    sid = _seed_server(owner, tag="hand")
    assert sid in _eligible(owner)
    assert owner not in _parked()  # this read is the warm entry the hand-write cannot reach

    async def _hand_edit() -> None:
        async with get_session_factory()() as session:
            row = await session.get(User, owner)
            assert row is not None
            row.is_active = False
            session.add(row)
            await session.commit()

    asyncio.run(_hand_edit())
    assert owner not in _parked(), "a warm entry was defeated without a flush or the window"
    assert sid in _eligible(owner)

    clear_owner_gate_cache()  # what the two write paths would have done
    assert owner in _parked()
    assert _eligible(owner) == []


def test_a_deleted_owner_parks_their_fleet_immediately_too():
    """The cascade is the second write path, and it is unconditional: the account's servers are
    parked while its account is not live whether or not the account also held keys.

    Driven through `DELETE /users/{id}` rather than `deactivate_user` directly, because the flush
    belongs to `delete_account` — the cascade does not commit, and flushing inside it would land
    while the tombstone was still invisible to the next reader. There is no path that commits the
    cascade some other way, so the route is the only honest way to ask this.
    """
    owner = _create_user(f"oc-del-{uuid.uuid4().hex[:8]}")
    sid = _seed_server(owner, tag="del")
    assert sid in _eligible(owner)
    assert owner not in _parked()  # warm the entry while the account is live

    with TestClient(app) as admin:
        _login_admin(admin)
        assert admin.delete(f"/admin/api/v1/users/{owner}").status_code == 204

    # The cascade tombstones the servers too, so eligibility is empty for a second reason here;
    # the parked set is the assertion that actually says the gate saw the deletion.
    assert owner in _parked(), "the delete cascade left its owner live to the routing gate"


# --------------------------------------------------------------------------- the batched grant read
def test_a_caller_granted_two_of_three_specific_hosts_is_admitted_to_exactly_those_two():
    """The read is now one statement keyed on the caller, not one per candidate — so the guard is
    that the batch still answers per server rather than per caller."""
    owner = _create_user(f"oc-own-{uuid.uuid4().hex[:8]}")
    grantee = _create_user(f"oc-grant-{uuid.uuid4().hex[:8]}")
    stranger = _create_user(f"oc-odd-{uuid.uuid4().hex[:8]}")
    granted = [_seed_server(owner, tag="g1"), _seed_server(owner, tag="g2")]
    kept_back = _seed_server(owner, tag="g3")

    _share([*granted, kept_back], grantee)
    # `kept_back` loses its grant: three specific hosts, two of them named to the caller.
    async def _revoke() -> None:
        async with get_session_factory()() as session:
            row = (await session.exec(
                select(ServerUser).where(
                    ServerUser.server_id == kept_back, ServerUser.user_id == grantee
                )
            )).first()
            assert row is not None
            await session.delete(row)
            await session.commit()

    asyncio.run(_revoke())

    assert set(_eligible(grantee)) == set(granted)
    assert _eligible(stranger) == [], "a grant to another account must not leak through one shared read"
    assert set(_eligible(owner)) == {*granted, kept_back}, "an owner never needed a grant to their own hosts"


def test_a_grant_recorded_after_a_read_is_visible_to_the_next_one():
    """The grant read is deliberately not cached: a share edit is a fact routing should see on the
    next request, and unlike the owner gate it is not bounded by anything here."""
    owner = _create_user(f"oc-late-own-{uuid.uuid4().hex[:8]}")
    grantee = _create_user(f"oc-late-{uuid.uuid4().hex[:8]}")
    sid = _seed_server(owner, tag="late")

    assert _eligible(grantee) == []
    _share([sid], grantee)
    assert sid in _eligible(grantee)
