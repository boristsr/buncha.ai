"""Manual server enable/disable toggle (#33).

An operator can turn a server off (or back on) independently of its health. A disabled server
is never a routing candidate — even a direct server that would otherwise be usable, or a tunnel
server whose agent is connected. The switch is exposed on the REST API (explicit enable/disable
endpoints plus the PATCH field), the SSR page (a toggle button and a "disabled" badge), and the
eligibility layer that gates routing.

#124 pinned what the switch meant — an admission gate that drains — and #406 reversed it on
2026-12-13: a disable **cuts**. No new work is admitted, callers parked in this machine's queue are
released (awarded another server where one can serve them, `503 server_offline` where none can), and its
conversation residency ends; the one request already running keeps its slot and finishes untouched.
`tests/test_disable_cut.py` pins that semantics end to end; this file pins the switch itself.

#142 extended the switch to the account lifecycle, and #292 re-shaped how: deactivating an account
no longer writes `enabled = False` to every live server they own. "No user, no server" is kept as a
gate on the owner's live account state (`proxy.eligibility.inactive_owner_ids`), so the fleet drops
out of routing at once, a reactivation restores exactly the servers its owner had enabled, and no
enable path — REST endpoint, PATCH field, or SSR form — may flip a parked owner's server back on.
The tests at the end pin that policy, and `tests/test_account_disable_gate.py` pins the rest of the
suspension.

#194 narrows *who* may flip that switch. Turning a server on spends the machine's owner
resources, so enabling belongs to the owner alone: an admin may take a foreign server **off**
the cluster (`disable`, un-share, revoke, delete) but every enable surface answers 403 for a
non-owner, and the card renders a switch to a non-owner only while the server is still enabled —
the disable lever. The account guard above is now defence in depth behind it, so it is pinned
against the owner's own inactive account rather than an admin.

#245 answered what the switch means for a **tunnel** server: disabling is a routing switch, not a
connection cut. The handshake consults only `deleted_at`, so a disabled server's agent still
connects, still reads `online`, and discovery still refreshes its model rows — deliberately, so a
server turned off for an hour comes back with an accurate model list instead of a stale row set
needing a forced re-probe. The last test pins that decision from both ends: the connection half
stays alive, the routing half goes quiet, and the operator's own edits to the row survive the
cycles that keep running.
"""
from __future__ import annotations

import asyncio
import inspect
import os
import socket
import uuid

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.admin.servers import _set_enabled
from buncha_ai.auth.keys import KeyPrincipal
from buncha_ai.auth.tokens import (
    generate_admin_token,
    generate_client_key,
    generate_tunnel_token,
    hash_token,
)
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    AdminApiToken,
    ClientKey,
    ConnectMode,
    KeyPriority,
    Server,
    ServerModel,
    ServerStatus,
    ServerUser,
    ShareScope,
    User,
)
from buncha_ai.proxy.eligibility import authorized_servers
from buncha_ai.routing.cut import take_out_of_service
from buncha_ai.routing.scheduler import acquire_slot, scheduler_registry
from buncha_ai.tunnel.registry import registry
from buncha_ai_tunnel.client import connect_and_run

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"
DEAD_ENGINE = "http://127.0.0.1:59999"


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _login_as(client: TestClient, username: str, password: str = USER_PASS) -> None:
    """Log a non-admin account into the cookie session (its own cards, its own rights)."""
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303, f"login failed for {username}"


def _csrf(client: TestClient) -> str:
    client.get("/servers")
    return client.cookies.get("lr_csrf")


def _id_by_name(name: str) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            row = (await session.exec(select(Server).where(Server.name == name))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _user_id_by_name(username: str) -> int:
    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            row = (await session.exec(select(User).where(User.username == username))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _enabled_flag(server_id: int) -> bool:
    async def _go() -> bool:
        factory = get_session_factory()
        async with factory() as session:
            return (await session.get(Server, server_id)).enabled

    return asyncio.run(_go())


def _account_is_active(user_id: int) -> bool:
    """The account's own `is_active`, read directly — for asserting nobody but an administrator can
    clear a suspension (#292), whatever surface they tried."""

    async def _go() -> bool:
        factory = get_session_factory()
        async with factory() as session:
            return (await session.get(User, user_id)).is_active

    return asyncio.run(_go())


def _field(server_id: int, attr: str) -> object:
    """One column of a server row, read directly — for asserting a refused edit wrote nothing."""

    async def _go() -> object:
        factory = get_session_factory()
        async with factory() as session:
            return getattr(await session.get(Server, server_id), attr)

    return asyncio.run(_go())


def _create_user_named(client: TestClient, username: str) -> int:
    """Create a normal (non-admin) account with a name the test can log back in as — the owner
    acting on their own server, or a grantee reading a shared card (#194)."""
    r = client.post(
        "/admin/api/v1/users",
        json={"username": username, "password": USER_PASS},
    )
    assert r.status_code == 201
    return r.json()["id"]


def _seed_direct_server(owner_id: int) -> int:
    """Attach an enabled direct server owned by the given user (bypasses the create path,
    which always assigns the acting user as owner)."""
    name = f"casc-{uuid.uuid4().hex[:8]}"

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            srv = Server(owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                         engine_url=DEAD_ENGINE)
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            return srv.id

    return asyncio.run(_go())


def _share_to(user_id: int, server_id: int) -> None:
    """Grant one account access to a server the way an owner's sharing edit does (#141's shape:
    `specific` scope plus one grant row), so the test can read the card as a grantee."""

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            srv = await session.get(Server, server_id)
            assert srv is not None
            srv.share_scope = ShareScope.specific
            session.add(srv)
            session.add(ServerUser(server_id=server_id, user_id=user_id))
            await session.commit()

    asyncio.run(_go())


def _card(html: str, server_id: int) -> str:
    """One server card's markup, so a switch assertion cannot be satisfied by another server's
    card on the same page (the per-server stats table above the cards prints the same `#id`)."""
    i = html.index(f'</strong> <span class="muted">#{server_id}</span>')
    start = html.rindex('class="card server-card server-row"', 0, i)
    end = html.find('class="card server-card server-row"', i)
    return html[start:end if end != -1 else len(html)]


async def _eligible_ids(user_id: int) -> list[int]:
    """Server ids the given user's key may route to right now (live + authorized).

    A coroutine, because the async tunnel test below cannot call `asyncio.run` from inside its own
    running loop; the sync tests wrap it the way they always have.
    """
    principal = KeyPrincipal(
        key_id=1, user_id=user_id, priority=KeyPriority.medium, privacy_mode=False, is_admin=False
    )
    factory = get_session_factory()
    async with factory() as session:
        return [s.id for s in await authorized_servers(session, principal)]


def _eligible_server_ids(user_id: int) -> list[int]:
    return asyncio.run(_eligible_ids(user_id))


# --------------------------------------------------------------------------- eligibility gate
def test_disabled_server_is_not_a_routing_candidate():
    """Toggling `enabled` off removes a server from candidacy regardless of health."""
    with TestClient(app) as c:
        _login(c)
        c.post("/servers", data={"name": "toggle-srv", "engine_url": DEAD_ENGINE,
                                 "connect_mode": "direct", "csrf_token": _csrf(c)})
    sid = _id_by_name("toggle-srv")
    owner = _user_id_by_name(ADMIN_USER)

    # Enabled by default: the owner's direct server is a candidate (offline direct is usable).
    assert sid in _eligible_server_ids(owner)

    # Disable it out-of-band (mirrors the toggle) — it drops out of candidacy.
    async def _disable() -> None:
        factory = get_session_factory()
        async with factory() as session:
            srv = await session.get(Server, sid)
            srv.enabled = False
            session.add(srv)
            await session.commit()

    asyncio.run(_disable())
    assert sid not in _eligible_server_ids(owner)

    # Re-enable: candidate again.
    async def _enable() -> None:
        factory = get_session_factory()
        async with factory() as session:
            srv = await session.get(Server, sid)
            srv.enabled = True
            session.add(srv)
            await session.commit()

    asyncio.run(_enable())
    assert sid in _eligible_server_ids(owner)


# --------------------------------------------------------------------- cut semantics (#406)
def test_disable_stops_dispatching_the_slot_an_in_flight_request_frees():
    """The switch does not abort admitted work, and it hands what that work frees to nobody.

    This is #124's drain test inverted, and the two halves of its body are the ruling's two halves: the
    request already running is protected (`held.release()` is a normal finish, not an error), and the
    waiter queued behind it is not the drain's to serve any more. `scheduler.py` never reads `enabled` —
    eligibility gates new admissions — so what makes this a cut is the flag the disable write sets on the
    live scheduler (`ServerScheduler.out_of_service`, wired in `admin/servers.py`), which is why the case
    drives the real enable/disable path rather than mutating the row as this test used to. The full
    semantics, including where a released waiter goes, are pinned in `tests/test_disable_cut.py`.
    """

    async def _go() -> None:
        scheduler_registry.clear()
        srv = Server(id=901, owner_id=1, name="cut-semantics", connect_mode=ConnectMode.direct,
                     engine_url="http://engine.invalid/901", max_concurrent=1)
        sched = scheduler_registry.get(srv)
        other = scheduler_registry.get(Server(id=902, owner_id=1, name="cut-semantics-elsewhere",
                                              connect_mode=ConnectMode.direct,
                                              engine_url="http://engine.invalid/902", max_concurrent=1))
        other.active = 1  # live, but nothing to offer: so the kept waiter is not granted by accident

        held = await acquire_slot(srv, user_id=1, rank=4)  # the only slot: "in flight"
        waiter = asyncio.create_task(acquire_slot(srv, user_id=1, rank=4,
                                                  allowed=frozenset({901, 902})))
        await asyncio.sleep(0.05)
        assert sched.queued == 1  # parked in the queue at disable time

        take_out_of_service(srv.id, reason="operator switch")  # what a disable does to the queue
        held.release()  # the in-flight holder finishes on its own; nothing cancelled it
        sched._dispatch_next()  # the freed slot, offered — and refused

        assert waiter.done() is False, (
            "a switched-off machine must not hand out the slot its in-flight request freed (#406)"
        )
        assert sched.active == 0
        waiter.cancel()
        scheduler_registry.clear()

    asyncio.run(_go())


# --------------------------------------------------------------------------- REST surface
def test_rest_enable_disable_endpoints_and_patch():
    with TestClient(app) as c:
        _login(c)
        created = c.post(
            "/admin/api/v1/servers",
            json={"name": "rest-toggle", "engine_url": DEAD_ENGINE, "connect_mode": "direct"},
        )
        assert created.status_code == 201
        sid = created.json()["id"]
        assert created.json()["enabled"] is True  # new servers start enabled

        off = c.post(f"/admin/api/v1/servers/{sid}/disable")
        assert off.status_code == 200
        assert off.json()["enabled"] is False
        assert _enabled_flag(sid) is False

        # The flag persists across a plain GET.
        assert c.get(f"/admin/api/v1/servers/{sid}").json()["enabled"] is False

        on = c.post(f"/admin/api/v1/servers/{sid}/enable")
        assert on.status_code == 200
        assert on.json()["enabled"] is True

        # The PATCH field toggles it too.
        patched = c.patch(f"/admin/api/v1/servers/{sid}", json={"enabled": False})
        assert patched.status_code == 200
        assert patched.json()["enabled"] is False


# --------------------------------------------------------------------------- SSR surface
def test_ssr_toggle_flips_flag_and_shows_disabled_badge():
    with TestClient(app) as c:
        _login(c)
        c.post("/servers", data={"name": "ssr-toggle", "engine_url": DEAD_ENGINE,
                                 "connect_mode": "direct", "csrf_token": _csrf(c)})
        sid = _id_by_name("ssr-toggle")

        # The card offers a Disable action and no disabled badge while enabled.
        page = c.get("/servers")
        assert f"/servers/{sid}/enabled" in page.text
        assert "Disable" in page.text

        # Disable via the web form.
        r = c.post(f"/servers/{sid}/enabled", data={"enabled": "false", "csrf_token": _csrf(c)},
                   follow_redirects=False)
        assert r.status_code == 303
        assert _enabled_flag(sid) is False

        page = c.get("/servers")
        assert "disabled" in page.text  # the badge now shows
        assert "Enable" in page.text  # the action flips to Enable
        assert _enabled_flag(sid) is False

        # Re-enable.
        c.post(f"/servers/{sid}/enabled", data={"enabled": "true", "csrf_token": _csrf(c)},
               follow_redirects=False)
        assert _enabled_flag(sid) is True


# --------------------------------------------------------------------------- owner suspension (#142, as #292 reshaped it)
def test_rest_disable_parks_the_fleet_and_reactivation_restores_it():
    """#292 replaced #142's cascade: deactivating an account writes nothing to its servers.

    Routing consults the owner's live state instead, so the fleet leaves candidacy at once and comes
    back by itself on reactivation — nothing to auto-restore, and nothing that can be conflated with
    a switch its owner or an admin had pulled. The enable guard stays (#142: whoever suspended the
    account may not put its fleet back in rotation), the enable itself stays the owner's (#194), and
    `owner_active` on the response is what tells a caller why `routable` is false on a row that reads
    enabled and online."""
    owner = f"casc-rest-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user_named(c, owner)
        sid = _seed_direct_server(uid)
        sid2 = _seed_direct_server(uid)
        sid3 = _seed_direct_server(uid)
        other = _seed_direct_server(_user_id_by_name(ADMIN_USER))  # another owner's fleet

        assert sid in _eligible_server_ids(uid)  # pre-state: live candidate for its owner

        r = c.patch(f"/admin/api/v1/users/{uid}", json={"is_active": False})
        assert r.status_code == 200

    # Nothing was written to the fleet — the whole point of removing the cascade.
    assert _enabled_flag(sid) is True and _enabled_flag(sid2) is True and _enabled_flag(sid3) is True
    assert sid not in _eligible_server_ids(uid)  # parked by the gate, not by the switch
    assert sid2 not in _eligible_server_ids(uid)
    assert sid3 not in _eligible_server_ids(uid)

    with TestClient(app) as c:
        _login(c)
        row = c.get(f"/admin/api/v1/servers/{sid}").json()
        assert row["enabled"] is True and row["owner_active"] is False
        assert row["routable"] is False  # `owner_active` is why, and it is readable
        listing = {s["id"]: s for s in c.get("/admin/api/v1/servers").json()}
        assert listing[sid]["owner_active"] is False and listing[other]["owner_active"] is True

        # #194: an admin is refused on the enable endpoint whatever the account's state, so the
        # parked-owner guard can never be undone by whoever triggered the suspension.
        assert c.post(f"/admin/api/v1/servers/{sid}/enable").status_code == 403

        # Echoing the flag back on an already-enabled row is not an enable (#292 makes "enabled and
        # parked" an ordinary state), so the field stays usable for an operational edit — and the
        # no-op routes nothing.
        echo = c.patch(f"/admin/api/v1/servers/{sid}",
                       json={"enabled": True, "display_name": "parked but intact"})
        assert echo.status_code == 200, echo.text
        assert echo.json()["enabled"] is True and echo.json()["display_name"] == "parked but intact"
        assert echo.json()["owner_active"] is False and echo.json()["routable"] is False
        assert sid not in _eligible_server_ids(uid)

        # A real 0→1 through the same field refuses whoever asks: #194 first, because an enable is
        # the owner's call, and #142's guard behind it for the owner themselves.
        assert c.patch(f"/admin/api/v1/servers/{sid2}", json={"enabled": False}).status_code == 200
        assert c.patch(f"/admin/api/v1/servers/{sid2}", json={"enabled": True}).status_code == 403
        assert _enabled_flag(sid2) is False

        # The off direction stays an admin lever (#194), and it is a real write this time.
        assert c.patch(f"/admin/api/v1/servers/{sid}", json={"enabled": False}).status_code == 200
        assert _enabled_flag(sid) is False
        assert _enabled_flag(other) is True  # other owners' servers are untouched

    # The owner, still suspended, cannot put their own parked fleet back either: the account guard is
    # defence in depth behind #194, and it is what keeps a parked fleet down when the owner is the one
    # asking (#142's rule, kept after #292 removed the cascade write).
    with TestClient(app) as o:
        _login_as(o, owner)
        enable = o.post(f"/admin/api/v1/servers/{sid3}/enable")
        assert enable.status_code == 409 and "account is disabled" in enable.json()["detail"]
        assert o.patch(f"/admin/api/v1/servers/{sid2}",
                       json={"enabled": True}).status_code == 409
        assert _enabled_flag(sid2) is False and _enabled_flag(sid3) is True

        # They cannot lift the suspension themselves — only an active administrator clears the flag.
        assert o.patch(f"/admin/api/v1/users/{uid}", json={"is_active": True}).status_code == 403
        assert _account_is_active(uid) is False

    with TestClient(app) as c:
        _login(c)
        assert c.patch(f"/admin/api/v1/users/{uid}", json={"is_active": True}).status_code == 200

    assert _enabled_flag(sid3) is True
    assert _enabled_flag(sid) is False and _enabled_flag(sid2) is False
    assert sid3 in _eligible_server_ids(uid)  # no enable was needed
    assert sid not in _eligible_server_ids(uid) and sid2 not in _eligible_server_ids(uid)

    with TestClient(app) as o:
        _login_as(o, owner)  # the owner, in their own fleet
        on = o.post(f"/admin/api/v1/servers/{sid}/enable")
        assert on.status_code == 200 and on.json()["enabled"] is True
        assert o.post(f"/admin/api/v1/servers/{sid2}/enable").status_code == 200

    assert sid in _eligible_server_ids(uid)  # candidate again after explicit enable
    assert sid2 in _eligible_server_ids(uid)


def test_the_inactive_owner_account_still_blocks_enable_from_inside():
    """#142's account guard is defence in depth behind #194: a non-owner is refused first, and the
    owner cannot put their own parked server back in rotation either. Since #292 a suspended account
    authenticates and reaches the enable surfaces — that is the recourse the ticket exists to keep —
    so this guard, not the door, is what holds the fleet down; an enable would also be a create of
    load on a machine whose owner is locked out of routing."""
    owner_name = f"casc-guard-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user_named(c, owner_name)
        sid = _seed_direct_server(uid)
        assert c.patch(f"/admin/api/v1/users/{uid}", json={"is_active": False}).status_code == 200

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            owner = await session.get(User, uid)
            assert owner is not None
            with pytest.raises(Exception) as exc:
                await _set_enabled(sid, owner, session, True)
            assert exc.value.status_code == 409  # type: ignore[attr-defined]

    asyncio.run(_go())
    assert _enabled_flag(sid) is True  # refused, so the row still says what its owner set


# --------------------------------------------------------------------------- authority (#194)
def test_an_admin_may_disable_a_foreign_server_but_never_enable_it():
    """#194: an admin runs the router, not someone else's machine. The off-direction is theirs
    (it protects the cluster); the on-direction is the owner's, because switching a server on
    spends resources its owner never agreed to. Both REST surfaces and the web form refuse, and
    the card shows a non-owner only the lever they may actually pull."""
    owner = f"own-{uuid.uuid4().hex[:8]}"
    grantee = f"grn-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user_named(c, owner)
        gid = _create_user_named(c, grantee)
        sid = _seed_direct_server(uid)
        _share_to(gid, sid)

        # Off is allowed: the explicit endpoint, and the PATCH field.
        off = c.post(f"/admin/api/v1/servers/{sid}/disable")
        assert off.status_code == 200 and off.json()["enabled"] is False
        assert _enabled_flag(sid) is False

        # On is not: both REST enable surfaces refuse a non-owner, and say who may.
        on = c.post(f"/admin/api/v1/servers/{sid}/enable")
        assert on.status_code == 403 and "owner" in on.json()["detail"].lower()
        patch = c.patch(f"/admin/api/v1/servers/{sid}", json={"enabled": True})
        assert patch.status_code == 403 and "owner" in patch.json()["detail"].lower()
        assert _enabled_flag(sid) is False

        # The owner's own enable still works.
    with TestClient(app) as o:
        _login_as(o, owner)
        assert o.post(f"/admin/api/v1/servers/{sid}/enable").status_code == 200

    with TestClient(app) as c:
        _login(c)
        # A read-modify-write round trip that echoes `enabled: true` for a server already enabled
        # is not a switch-on: the admin's other field still lands (#141's narrowing edits, and
        # agents that POST back what a GET returned, keep working). #243 C3 keeps the *down*
        # direction of node type an admin lever, so that is what lands here.
        echo = c.patch(f"/admin/api/v1/servers/{sid}", json={"enabled": True, "node_type": "slow"})
        assert echo.status_code == 200
        assert echo.json()["node_type"] == "slow" and echo.json()["enabled"] is True

        # #243 C3: the same round trip may not ask *more* of someone else's machine. The server's
        # admission cap is 1 (#145's default), so raising it is refused outright — and the refusal
        # says why, rather than quietly clamping the number.
        up = c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 3})
        assert up.status_code == 403 and "reduce" in up.json()["detail"].lower()
        assert _field(sid, "max_concurrent") == 1

        # Echoing the current cap is not a change and lands fine.
        same = c.patch(f"/admin/api/v1/servers/{sid}", json={"max_concurrent": 1})
        assert same.status_code == 200 and same.json()["max_concurrent"] == 1

        # #243 D: the label edit above is recorded, so the owner can see who changed their server.
        edits = c.get(f"/admin/api/v1/servers/{sid}/edits").json()
        assert edits and edits[0]["actor_name"] == ADMIN_USER
        assert any("node type auto to slow" in " ".join(row["changes"]) for row in edits)
        assert any(
            "took it out of rotation" in " ".join(row["changes"]) for row in edits
        )  # the disable above is recorded too (#194's admin lever)

        # The card hands a non-owner the disable lever while the server is up…
        card = _card(c.get("/servers").text, sid)
        assert f"/servers/{sid}/enabled" in card and 'aria-checked="true"' in card

        # …and no switch at all once it is down, with the badge saying who can bring it back.
        r = c.post(f"/servers/{sid}/enabled", data={"enabled": "false", "csrf_token": _csrf(c)},
                   follow_redirects=False)
        assert r.status_code == 303
        assert _enabled_flag(sid) is False
        card = _card(c.get("/servers").text, sid)
        assert f"/servers/{sid}/enabled" not in card
        assert "Only its owner can put it back in rotation" in card

        # The web form refuses an enable even though no card offers it.
        r = c.post(f"/servers/{sid}/enabled", data={"enabled": "true", "csrf_token": _csrf(c)},
                   follow_redirects=True)
        assert _enabled_flag(sid) is False
        assert "Only the owner can enable this server" in r.text

        # A grantee gets no switch in either direction.
    with TestClient(app) as g:
        _login_as(g, grantee)
        assert f"/servers/{sid}/enabled" not in _card(g.get("/servers").text, sid)


def test_ssr_toggle_parks_the_fleet_and_says_so_on_the_card():
    """#292 on the web surface: the Users-page toggle suspends routing without touching the
    switches, the Servers card badges the parked rows instead of hiding them, the Enable form still
    refuses a non-owner (#194), and reactivation brings back exactly what the owner had enabled."""
    owner = f"casc-web-{uuid.uuid4().hex[:8]}"
    with TestClient(app) as c:
        _login(c)
        uid = _create_user_named(c, owner)
        sid = _seed_direct_server(uid)

        r = c.post(f"/users/{uid}/toggle-active", data={"csrf_token": _csrf(c)},
                   follow_redirects=True)
        assert r.status_code == 200
        assert "Account deactivated — 1 of their server(s) are out of routing" in r.text
        assert "Nothing was written to their servers" in r.text
        assert _enabled_flag(sid) is True  # no cascade: the gate excludes it, the row is untouched
        assert sid not in _eligible_server_ids(uid)

        # The parked row stays visible, dimmed, and badged with whose account stopped it — visible to
        # an admin here, username included.
        card = _card(c.get("/servers").text, sid)
        assert "data-owner-parked" in card and "owner deactivated" in card
        assert owner in card

        # #194: the Enable form refuses a non-owner before the account check even matters.
        r = c.post(f"/servers/{sid}/enabled", data={"enabled": "true", "csrf_token": _csrf(c)},
                   follow_redirects=True)
        assert _enabled_flag(sid) is True
        assert "Only the owner can enable this server" in r.text

        # Reactivating restores routing by itself — nothing was flipped, so nothing is restored.
        r = c.post(f"/users/{uid}/toggle-active", data={"csrf_token": _csrf(c)},
                   follow_redirects=True)
        assert "route again" in r.text and "stay off" in r.text
        assert _enabled_flag(sid) is True

    assert sid in _eligible_server_ids(uid)

    with TestClient(app) as c:
        _login(c)
        card = _card(c.get("/servers").text, sid)
        assert "owner deactivated" not in card and "data-owner-parked" not in card

    with TestClient(app) as o:
        _login_as(o, owner)  # #292: a suspended account signs in — and so does a reactivated one
        card = _card(o.get("/servers").text, sid)
        assert f"/servers/{sid}/enabled" in card and 'aria-checked="true"' in card  # their switch

# --------------------------------------------------------------------------- #245: disable is a routing switch, not a connection cut
def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def _start(app_to_run: FastAPI, port: int):
    """Same harness as `tests/test_tunnel.py`: real uvicorn servers for engine and router."""
    config = uvicorn.Config(app_to_run, host="127.0.0.1", port=port, log_level="warning",
                            lifespan="on")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            return server, task
        await asyncio.sleep(0.05)
    raise RuntimeError(f"server on port {port} failed to start")


async def _wait(predicate, message: str, timeout_s: float = 10.0) -> None:
    """Poll until `predicate()` — sync or async — is true, or fail with the honest message.

    These waits read database rows and the tunnel registry, so they must run **inside** the loop
    this test is already in: `asyncio.run` from a running loop raises, which is why the helpers
    here are coroutines while the module's sync tests use their own `asyncio.run` wrappers.
    """
    for _ in range(int(timeout_s / 0.05)):
        verdict = predicate()
        if inspect.isawaitable(verdict):
            verdict = await verdict
        if verdict:
            return
        await asyncio.sleep(0.05)
    raise RuntimeError(message)


async def _model_row(server_id: int, model_id: str) -> ServerModel | None:
    """The discovered row for a model, as the routing layer sees it (tombstones excluded)."""
    factory = get_session_factory()
    async with factory() as session:
        return (
            await session.exec(
                select(ServerModel).where(
                    ServerModel.server_id == server_id,
                    ServerModel.model_id == model_id,
                    ServerModel.deleted_at.is_(None),
                )
            )
        ).first()


async def _set_context_length(server_id: int, model_id: str, value: int) -> None:
    """An operator's edit to a discovered row (#84's context length), written out of band."""
    factory = get_session_factory()
    async with factory() as session:
        row = (
            await session.exec(
                select(ServerModel).where(
                    ServerModel.server_id == server_id, ServerModel.model_id == model_id
                )
            )
        ).first()
        assert row is not None
        row.context_length = value
        session.add(row)
        await session.commit()


async def _server_status(server_id: int) -> ServerStatus:
    factory = get_session_factory()
    async with factory() as session:
        return (await session.get(Server, server_id)).status


async def _client_key(user_id: int) -> str:
    """A client key for the owner, minted out of band: `/v1` needs a client credential, and an
    admin API token is a different credential that the proxy door refuses."""
    raw = generate_client_key()
    factory = get_session_factory()
    async with factory() as session:
        session.add(ClientKey(
            user_id=user_id, name=f"gate-{uuid.uuid4().hex[:8]}", key_hash=hash_token(raw),
            key_prefix="sk-lr-test", priority=KeyPriority.medium, privacy_mode=False,
        ))
        await session.commit()
    return raw


async def _listed_models(router_port: int, key: str) -> list[str]:
    """What the proxy door presents to a client key — namespaced ids, `server/model` (#163)."""
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
        resp = await client.get("/v1/models", headers={"authorization": f"Bearer {key}"})
        assert resp.status_code == 200, resp.text
        return [entry["id"] for entry in resp.json()["data"]]


async def test_a_disabled_tunnel_server_keeps_its_agent_and_its_model_rows_but_routes_nothing():
    """#245's adopted answer, pinned from both ends.

    Disabling changes routing eligibility and nothing else: the handshake goes through, the socket
    stays open, the row reads online, discovery keeps refreshing the model list — and the server is
    neither a candidate nor listed. A plain restart of the switch then makes it routable again with
    no agent restart and no forced re-probe, and the operator's own edit to the row is not churned
    by the discovery cycles that keep running while it is off.
    """
    model = f"off-{uuid.uuid4().hex[:8]}"
    engine_app = FastAPI()

    @engine_app.get("/v1/models")
    async def _models():  # a stand-in engine advertising one model
        return {"object": "list", "data": [{"id": model, "object": "model", "owned_by": "test"}]}

    engine_port = _free_port()
    router_port = _free_port()
    engine_server, engine_task = await _start(engine_app, engine_port)
    router_server, router_task = await _start(app, router_port)
    agent_task = None

    try:
        admin_raw = generate_admin_token()
        tunnel_raw = generate_tunnel_token()
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None and admin.id is not None
            session.add(AdminApiToken(
                user_id=admin.id, created_by=admin.id, name=f"enabled-{uuid.uuid4().hex[:6]}",
                token_hash=hash_token(admin_raw),
            ))
            server = Server(
                owner_id=admin.id,
                name=f"gate-{uuid.uuid4().hex[:8]}",
                connect_mode=ConnectMode.tunnel,
                engine_url=f"http://127.0.0.1:{engine_port}",
                tunnel_token_hash=hash_token(tunnel_raw),
                enabled=False,  # the switch is off before the agent ever dials
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            server_id, server_name = server.id, server.name

        bearer = {"authorization": f"Bearer {admin_raw}"}
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
            # The handshake is unaffected by the switch: agent connects, is registered, reads online.
            agent_task = asyncio.create_task(connect_and_run(
                f"ws://127.0.0.1:{router_port}/tunnel", tunnel_raw,
                f"http://127.0.0.1:{engine_port}",
            ))
            await _wait(lambda: registry.is_online(server_id), "disabled agent never connected")
            assert await _server_status(server_id) is ServerStatus.online

            # Discovery ran over that live tunnel and wrote the model row: information keeps flowing.
            await _wait(lambda: _model_row(server_id, model),
                        "a disabled server's discovery never wrote its model row")

            # Routing is the only thing that changed — eligibility and the presented list agree.
            key = await _client_key(admin.id)
            advertised = f"{server_name}/{model}"  # the only entry this engine can produce
            assert server_id not in await _eligible_ids(admin.id)
            assert advertised not in await _listed_models(router_port, key)

            # An operator's edit to the discovered row must survive the cycles that keep running
            # while the server is off (discovery enriches unseen models; it does not rewrite this).
            await _set_context_length(server_id, model, 6111)

            # Re-enabling is the whole recovery: routable again, no agent restart, no re-probe.
            r = await client.post(f"/admin/api/v1/servers/{server_id}/enable", headers=bearer)
            assert r.status_code == 200, r.text
            assert r.json()["enabled"] is True
            assert server_id in await _eligible_ids(admin.id)
            assert advertised in await _listed_models(router_port, key)
            assert registry.is_online(server_id)  # one continuous connection the whole time

            # Disabling a server whose agent is *already* connected does not drop the socket, and
            # the switch answers through the real REST route.
            r = await client.post(f"/admin/api/v1/servers/{server_id}/disable", headers=bearer)
            assert r.status_code == 200, r.text
            assert r.json()["enabled"] is False
            await _wait(lambda: registry.get(server_id) is not None,
                        "disabling dropped the live agent socket")
            assert registry.is_online(server_id)
            assert await _server_status(server_id) is ServerStatus.online
            assert advertised not in await _listed_models(router_port, key)
            row = await _model_row(server_id, model)
            assert row is not None and row.context_length == 6111
    finally:
        if agent_task is not None:
            agent_task.cancel()
        router_server.should_exit = True
        engine_server.should_exit = True
        for task in (agent_task, router_task, engine_task):
            if task is None:
                continue
            try:
                await asyncio.wait_for(task, timeout=5)
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass
