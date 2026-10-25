"""Manual server enable/disable toggle (#33).

An operator can turn a server off (or back on) independently of its health. A disabled server
is never a routing candidate — even a direct server that would otherwise be usable, or a tunnel
server whose agent is connected. The switch is exposed on the REST API (explicit enable/disable
endpoints plus the PATCH field), the SSR page (a toggle button and a "disabled" badge), and the
eligibility layer that gates routing.

#124 pinned what the switch means: disable is an admission gate, not a cut. Requests already in
flight finish, and requests already queued keep their place and drain as slots free up; only a
server actually going away (tunnel close, revoke, delete) fails queued waiters with 503.

#142 (revisited) extended the switch to the account lifecycle: deactivating a user cascades
`enabled = False` to every live server they own ("no user, no server"), and no enable path —
REST endpoint, PATCH field, or SSR form — may flip a server back on while its owner's account
is disabled. Reactivating the owner unblocks a deliberate per-server enable; servers are never
auto-restored. The tests at the end pin this policy.
"""
from __future__ import annotations

import asyncio
import os
import uuid

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router.auth.keys import KeyPrincipal
from llm_router.db import get_session_factory
from llm_router.main import app
from llm_router.models import ConnectMode, KeyPriority, Server, User
from llm_router.proxy.eligibility import authorized_servers
from llm_router.routing.scheduler import acquire_slot, scheduler_registry

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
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


def _create_user(client: TestClient) -> int:
    """Create a normal (non-admin) account through the REST surface; return its id."""
    r = client.post(
        "/admin/api/v1/users",
        json={"username": f"casc-{uuid.uuid4().hex[:8]}", "password": "passw0rd123"},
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


def _eligible_server_ids(user_id: int) -> list[int]:
    """Server ids the given user's key may route to right now (live + authorized)."""
    principal = KeyPrincipal(
        key_id=1, user_id=user_id, priority=KeyPriority.medium, privacy_mode=False, is_admin=False
    )

    async def _go() -> list[int]:
        factory = get_session_factory()
        async with factory() as session:
            return [s.id for s in await authorized_servers(session, principal)]

    return asyncio.run(_go())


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


# --------------------------------------------------------------------------- drain semantics (#124)
def test_disable_drains_in_flight_and_queued_work():
    """The switch gates new admissions only — it never aborts admitted work.

    The scheduler never reads `enabled`, and disable calls nothing that fails waiters, so a
    waiter queued on a saturated server is still handed the slot when it frees even though the
    server was disabled in between. The disappearance paths (tunnel close / revoke / delete →
    `fail_all`) are the only cut (pinned in test_routing_units.py); new admissions are gated by
    eligibility (pinned above).
    """

    async def _go() -> None:
        scheduler_registry.clear()
        srv = Server(id=901, owner_id=1, name="drain-semantics", connect_mode=ConnectMode.direct,
                     engine_url="http://engine.invalid/901", max_concurrent=1)
        sched = scheduler_registry.get(srv)

        held = await acquire_slot(srv, user_id=1, rank=4)  # the only slot: "in flight"
        waiter = asyncio.create_task(acquire_slot(srv, user_id=1, rank=4))
        await asyncio.sleep(0.05)
        assert sched.queued == 1  # parked in the queue at disable time

        srv.enabled = False  # the operator flips the switch mid-traffic
        held.release()       # the in-flight holder is untouched; the freed slot hands on

        granted = await asyncio.wait_for(waiter, timeout=2)  # drain: dispatched despite disabled
        assert sched.active == 1
        granted.release()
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


# --------------------------------------------------------------------------- owner-disable cascade (#142)
def test_rest_disable_cascades_and_enable_blocked_behind_disabled_owner():
    """No user, no server (REST half): deactivating an account disables its live servers in the
    same transaction, both REST enable surfaces refuse them until the owner is active again, and
    reactivation never auto-restores a server — re-enabling is explicit."""
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c)
        sid = _seed_direct_server(uid)
        other = _seed_direct_server(_user_id_by_name(ADMIN_USER))  # another owner's fleet

        assert sid in _eligible_server_ids(uid)  # pre-state: live candidate for its owner

        r = c.patch(f"/admin/api/v1/users/{uid}", json={"is_active": False})
        assert r.status_code == 200

    assert _enabled_flag(sid) is False  # cascade flipped the owner's server…
    assert sid not in _eligible_server_ids(uid)  # …and it dropped out of routing at once

    with TestClient(app) as c:
        _login(c)
        # Both REST enable surfaces refuse while the owner's account is disabled…
        r = c.post(f"/admin/api/v1/servers/{sid}/enable")
        assert r.status_code == 409 and "owner" in r.json()["detail"].lower()
        r = c.patch(f"/admin/api/v1/servers/{sid}", json={"enabled": True})
        assert r.status_code == 409
        assert _enabled_flag(sid) is False

        # …disabling remains allowed (idempotent), and other owners' servers are untouched.
        assert c.patch(f"/admin/api/v1/servers/{sid}", json={"enabled": False}).status_code == 200
        assert _enabled_flag(other) is True

        # Reactivation unblocks a deliberate enable but does not auto-restore.
        assert c.patch(f"/admin/api/v1/users/{uid}", json={"is_active": True}).status_code == 200
        assert _enabled_flag(sid) is False
        on = c.post(f"/admin/api/v1/servers/{sid}/enable")
        assert on.status_code == 200 and on.json()["enabled"] is True

    assert sid in _eligible_server_ids(uid)  # candidate again after explicit enable


def test_ssr_toggle_cascades_and_web_enable_blocked_behind_disabled_owner():
    """No user, no server (web half): the users-page deactivation disables the account's
    servers, and the servers-page Enable form refuses to flip them back while the owner is
    disabled — the actor who disabled the account cannot keep running its fleet."""
    with TestClient(app) as c:
        _login(c)
        uid = _create_user(c)
        sid = _seed_direct_server(uid)

        r = c.post(f"/users/{uid}/toggle-active", data={"csrf_token": _csrf(c)},
                   follow_redirects=False)
        assert r.status_code == 303
        assert _enabled_flag(sid) is False  # deactivation cascaded to their server

        # The Enable form is blocked behind the disabled account and says why.
        r = c.post(f"/servers/{sid}/enabled", data={"enabled": "true", "csrf_token": _csrf(c)},
                   follow_redirects=True)
        assert _enabled_flag(sid) is False
        assert "Owner account is disabled" in r.text
