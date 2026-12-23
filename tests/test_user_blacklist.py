"""#691: the routing blacklist — a caller's own opt-out from routing through servers and accounts.

The ruling (ticket #691, comment 23293) shaped the ask in two halves, and these tests hold both:
a per-server exclusion ("that one machine, independent of who owns it") and a per-owner exclusion
("that account's whole fleet, present and future servers alike"). The evaluation is an eligibility
filter inside the share-scope envelope — private key first, then blacklist — so the composition
tests are as much a part of the contract as the exclusion itself.
"""
from __future__ import annotations

import asyncio
import os
import uuid

from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.auth.keys import KeyPrincipal
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ConnectMode,
    KeyPriority,
    Server,
    ServerModel,
    ServerUser,
    ShareScope,
    UserBlacklist,
)
from buncha_ai.proxy.admission import BLACKLISTED, NOT_SHARED, AdmissionTrace
from buncha_ai.proxy.eligibility import authorized_servers

USER_PASS = "passw0rd123"
DEAD_ENGINE = "http://127.0.0.1:59999"


# --------------------------------------------------------------------------- harness
def _login(client: TestClient, username: str, password: str = USER_PASS) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": username, "password": password,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303, f"sign-in failed for {username}: {r.status_code}"


def _login_admin(client: TestClient) -> None:
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"],
              "password": os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"],
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text


def _csrf(client: TestClient) -> str:
    client.get("/profile")
    return client.cookies.get("lr_csrf") or ""


def _create_user(username: str) -> int:
    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.post(
            "/admin/api/v1/users",
            json={"username": username, "password": USER_PASS},
        )
        assert r.status_code == 201, r.text
        return r.json()["id"]


def _seed_server(owner_id: int, *, share: ShareScope = ShareScope.all) -> int:
    """A direct, enabled server owned by `owner_id` — live for eligibility, engine irrelevant."""

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            srv = Server(
                owner_id=owner_id,
                name=f"bl-{uuid.uuid4().hex[:8]}",
                connect_mode=ConnectMode.direct,
                engine_url=DEAD_ENGINE,
                enabled=True,
                share_scope=share,
            )
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            assert srv.id is not None
            session.add(ServerModel(server_id=srv.id, model_id="bl-model"))
            await session.commit()
            return srv.id

    return asyncio.run(_go())


def _server_name(server_id: int) -> str:
    async def _go() -> str:
        factory = get_session_factory()
        async with factory() as session:
            srv = await session.get(Server, server_id)
            assert srv is not None
            return srv.name

    return asyncio.run(_go())


def _blacklist(user_id: int, *, server_id: int | None = None, owner_id: int | None = None) -> None:
    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            session.add(UserBlacklist(user_id=user_id, server_id=server_id, owner_id=owner_id))
            await session.commit()

    asyncio.run(_go())


def _principal(user_id: int, *, privacy: bool = False) -> KeyPrincipal:
    return KeyPrincipal(
        key_id=1, user_id=user_id, priority=KeyPriority.medium,
        privacy_mode=privacy, is_admin=False,
    )


def _authorized(user_id: int, *, privacy: bool = False,
                trace: AdmissionTrace | None = None) -> list[int]:
    async def _go() -> list[int]:
        factory = get_session_factory()
        async with factory() as session:
            servers = await authorized_servers(
                session, _principal(user_id, privacy=privacy), trace=trace
            )
            return [s.id for s in servers]

    return asyncio.run(_go())


def _anonymous_authorized(trace: AdmissionTrace | None = None) -> list[int]:
    principal = KeyPrincipal(
        key_id=None, user_id=None, priority=KeyPriority.medium,
        privacy_mode=False, is_admin=False, is_anonymous=True,
    )

    async def _go() -> list[int]:
        factory = get_session_factory()
        async with factory() as session:
            servers = await authorized_servers(session, principal, trace=trace)
            return [s.id for s in servers]

    return asyncio.run(_go())


def _grant(server_id: int, user_id: int) -> None:
    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            session.add(ServerUser(server_id=server_id, user_id=user_id))
            await session.commit()

    asyncio.run(_go())


# --------------------------------------------------------------------------- eligibility
def test_server_blacklist_takes_that_server_out_of_the_callers_list():
    alice = _create_user("alice-bl")
    bob = _create_user("bob-bl")
    srv_a = _seed_server(bob)
    srv_b = _seed_server(bob)
    _blacklist(alice, server_id=srv_a)

    assert sorted(_authorized(alice)) == [srv_b]


def test_owner_blacklist_covers_present_and_future_servers():
    alice = _create_user("alice-bl2")
    bob = _create_user("bob-bl2")
    srv_now = _seed_server(bob)
    _blacklist(alice, owner_id=bob)

    assert _authorized(alice) == []
    # The ruling's own shape: a server minted *after* the blacklist is covered by it, because the
    # row names the owner and not a list of machines.
    srv_later = _seed_server(bob)
    assert srv_later != srv_now
    assert _authorized(alice) == []


def test_blacklist_is_independent_of_who_owns_the_machine():
    alice = _create_user("alice-bl3")
    own = _seed_server(alice)
    _blacklist(alice, server_id=own)

    # "Independent of who owns them" (comment 23293): an account's own machine is no exception.
    assert _authorized(alice) == []


def test_blacklist_filters_inside_the_share_envelope():
    alice = _create_user("alice-bl4")
    bob = _create_user("bob-bl4")
    own = _seed_server(alice)
    granted = _seed_server(bob, share=ShareScope.specific)
    _grant(granted, alice)
    unshared = _seed_server(bob, share=ShareScope.owner)  # neither hers nor granted to her
    _blacklist(alice, server_id=granted)
    _blacklist(alice, server_id=unshared)
    _blacklist(alice, server_id=own)

    trace = AdmissionTrace()
    assert _authorized(alice, trace=trace) == []
    reasons = dict(trace.entries)
    # The envelope's answer comes first: a server inside the envelope (granted, or her own) reads
    # `blacklisted` — the opt-out is what took it out. A server the envelope already refused reads
    # `not_shared`, because share scope and privacy mode decide who may serve at all before the
    # blacklist decides who this caller will send traffic to (comment 23293).
    assert reasons[granted] == BLACKLISTED
    assert reasons[own] == BLACKLISTED
    assert reasons[unshared] == NOT_SHARED


def test_privacy_mode_and_blacklist_compose():
    alice = _create_user("alice-bl4b")
    bob = _create_user("bob-bl4b")
    own = _seed_server(alice)
    theirs = _seed_server(bob)
    _blacklist(alice, server_id=own)

    trace = AdmissionTrace()
    # A private key's confinement is the envelope: it never leaves its owner's servers, so bob's
    # machine is `not_shared` whatever the blacklist says. The blacklist then takes the owner's own
    # server out from inside the confinement — the two compose rather than compete.
    assert _authorized(alice, privacy=True, trace=trace) == []
    reasons = dict(trace.entries)
    assert reasons[own] == BLACKLISTED
    assert reasons[theirs] == NOT_SHARED


def test_one_callers_blacklist_does_not_leak_to_another():
    alice = _create_user("alice-bl5")
    bob = _create_user("bob-bl5")
    srv = _seed_server(bob)
    _blacklist(bob, server_id=srv)

    # The list is private state: bob's opt-out says nothing about alice's routing.
    assert srv in _authorized(alice)


def test_anonymous_callers_have_no_list_and_are_unaffected():
    alice = _create_user("alice-bl6")
    srv = _seed_server(alice)
    _blacklist(alice, server_id=srv)

    # #208's rule stated the other way: no account, no list, nothing guessed at.
    assert _anonymous_authorized() == [srv]


# --------------------------------------------------------------------------- REST surface
def test_rest_lifecycle_create_list_remove():
    _create_user("alice-bl7")
    bob = _create_user("bob-bl7")
    srv = _seed_server(bob, share=ShareScope.all)

    with TestClient(app) as client:
        _login(client, "alice-bl7")
        r = client.post("/admin/api/v1/blacklist", json={"server_id": srv})
        assert r.status_code == 201, r.text
        entry = r.json()
        assert entry["kind"] == "server"
        assert entry["server_id"] == srv
        assert entry["server_name"] == _server_name(srv)

        r = client.get("/admin/api/v1/blacklist")
        assert r.status_code == 200
        assert [e["id"] for e in r.json()] == [entry["id"]]

        r = client.delete(f"/admin/api/v1/blacklist/{entry['id']}")
        assert r.status_code == 204
        assert client.get("/admin/api/v1/blacklist").json() == []


def test_rest_owner_entry_resolves_the_owner_name():
    _create_user("alice-bl8")
    bob = _create_user("bob-bl8")

    with TestClient(app) as client:
        _login(client, "alice-bl8")
        r = client.post("/admin/api/v1/blacklist", json={"owner_id": bob})
        assert r.status_code == 201, r.text
        entry = r.json()
        assert entry["kind"] == "owner"
        assert entry["owner_name"] == "bob-bl8"


def test_rest_duplicate_entry_is_409():
    _create_user("alice-bl9")
    bob = _create_user("bob-bl9")
    srv = _seed_server(bob, share=ShareScope.all)

    with TestClient(app) as client:
        _login(client, "alice-bl9")
        assert client.post("/admin/api/v1/blacklist", json={"server_id": srv}).status_code == 201
        r = client.post("/admin/api/v1/blacklist", json={"server_id": srv})
        assert r.status_code == 409, r.text


def test_rest_exactly_one_target_is_required():
    _create_user("alice-bl10")
    bob = _create_user("bob-bl10")
    srv = _seed_server(bob, share=ShareScope.all)

    with TestClient(app) as client:
        _login(client, "alice-bl10")
        assert client.post("/admin/api/v1/blacklist", json={}).status_code == 422
        assert client.post(
            "/admin/api/v1/blacklist", json={"server_id": srv, "owner_id": bob}
        ).status_code == 422


def test_rest_self_owner_is_refused():
    alice = _create_user("alice-bl11")

    with TestClient(app) as client:
        _login(client, "alice-bl11")
        r = client.post("/admin/api/v1/blacklist", json={"owner_id": alice})
        assert r.status_code == 422, r.text


def test_rest_unknown_targets_are_404():
    _create_user("alice-bl12")

    with TestClient(app) as client:
        _login(client, "alice-bl12")
        assert client.post("/admin/api/v1/blacklist", json={"server_id": 999999}).status_code == 404
        assert client.post("/admin/api/v1/blacklist", json={"owner_id": 999999}).status_code == 404


def test_rest_entries_are_private_state():
    _create_user("alice-bl13")
    bob = _create_user("bob-bl13")
    srv = _seed_server(bob, share=ShareScope.all)

    with TestClient(app) as alice_client:
        _login(alice_client, "alice-bl13")
        entry_id = alice_client.post(
            "/admin/api/v1/blacklist", json={"server_id": srv}
        ).json()["id"]

    with TestClient(app) as bob_client:
        _login(bob_client, "bob-bl13")
        # Bob cannot even see that alice has an entry naming his server…
        assert bob_client.get("/admin/api/v1/blacklist").json() == []
        # …and cannot remove it: an entry that is not his answers 404, as an unknown id does.
        assert bob_client.delete(f"/admin/api/v1/blacklist/{entry_id}").status_code == 404
        assert bob_client.delete("/admin/api/v1/blacklist/999999").status_code == 404


# --------------------------------------------------------------------------- profile page
def test_profile_page_adds_and_removes_by_name():
    alice = _create_user("alice-bl14")
    bob = _create_user("bob-bl14")
    srv = _seed_server(bob, share=ShareScope.all)
    name = _server_name(srv)

    with TestClient(app) as client:
        _login(client, "alice-bl14")
        page = client.get("/profile")
        assert page.status_code == 200
        assert "Routing blacklist" in page.text

        r = client.post(
            "/profile/blacklist",
            data={"server": name, "csrf_token": _csrf(client)},
            follow_redirects=False,
        )
        assert r.status_code == 303, r.text
        assert r.headers["location"] == "/profile#blacklist"

        page = client.get("/profile")
        assert name in page.text
        assert "That one machine, whoever owns it." in page.text

        # The entry is on the page, and the eligibility filter reads the same row.
        assert srv not in _authorized(alice)

        entry_id = _entry_id(alice, server_id=srv)
        r = client.post(
            "/profile/blacklist/remove",
            data={"entry_id": str(entry_id), "csrf_token": _csrf(client)},
            follow_redirects=False,
        )
        assert r.status_code == 303, r.text
        page = client.get("/profile")
        assert "Nothing is blacklisted" in page.text
        assert srv in _authorized(alice)


def _entry_id(user_id: int, *, server_id: int | None = None, owner_id: int | None = None) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            row = (await session.exec(
                select(UserBlacklist).where(
                    UserBlacklist.user_id == user_id,
                    UserBlacklist.server_id == server_id,
                    UserBlacklist.owner_id == owner_id,
                )
            )).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def test_profile_page_refuses_an_unknown_server_name():
    _create_user("alice-bl15")

    with TestClient(app) as client:
        _login(client, "alice-bl15")
        r = client.post(
            "/profile/blacklist",
            data={"server": "no-such-server-here", "csrf_token": _csrf(client)},
        )
        assert r.status_code == 422, r.text
        assert "No server you can see is named" in r.text


def test_profile_page_refuses_self_as_owner():
    _create_user("alice-bl16")

    with TestClient(app) as client:
        _login(client, "alice-bl16")
        r = client.post(
            "/profile/blacklist",
            data={"owner": "alice-bl16", "csrf_token": _csrf(client)},
        )
        assert r.status_code == 422, r.text
        assert "cannot blacklist your own account" in r.text


def test_profile_page_refuses_a_duplicate():
    _create_user("alice-bl17")
    bob = _create_user("bob-bl17")
    srv = _seed_server(bob, share=ShareScope.all)
    name = _server_name(srv)

    with TestClient(app) as client:
        _login(client, "alice-bl17")
        client.post(
            "/profile/blacklist",
            data={"server": name, "csrf_token": _csrf(client)},
            follow_redirects=False,
        )
        r = client.post(
            "/profile/blacklist",
            data={"server": name, "csrf_token": _csrf(client)},
        )
        assert r.status_code == 422, r.text
        assert "already blacklisted" in r.text
