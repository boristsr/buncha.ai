"""#95: servers-page ergonomics — status filter, collapsed deleted list, collapsed register form.

The live-server filter is exactly All / Online / Offline (the row-level "Active"/"Deleted"
chips were obsolete: tombstones always render in their own collapsed section). The register
form and the deleted-servers list start collapsed (details elements — no-JS collapse).
"""
from __future__ import annotations

import asyncio
import os
import uuid

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router.admin.web import _status_label
from llm_router.db import get_session_factory
from llm_router.main import app
from llm_router.models import ConnectMode, Server, ServerStatus, User

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]
# Port 9 (discard): direct discovery probes it and fails fast.
DEAD_ENGINE = "http://127.0.0.1:9/"


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def _seed_servers(statuses: list[ServerStatus]) -> list[str]:
    """Insert direct servers with fixed statuses; returns their unique names."""
    names = [f"f95-{s.value}-{uuid.uuid4().hex[:8]}" for s in statuses]

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(
                select(User).where(User.username == ADMIN_USER)
            )).first()
            assert admin is not None
            for name, status in zip(names, statuses, strict=True):
                session.add(Server(
                    owner_id=admin.id, name=name, connect_mode=ConnectMode.direct,
                    engine_url=DEAD_ENGINE, status=status,
                ))
            await session.commit()

    asyncio.run(_go())
    return names


# --------------------------------------------------------------------------- filter chips
def test_filter_bar_is_exactly_all_online_offline():
    with TestClient(app) as c:
        _login(c)
        page = c.get("/servers").text
        assert 'href="/servers?status=all"' in page
        assert 'href="/servers?status=online"' in page
        assert 'href="/servers?status=offline"' in page
        # Obsolete row-level filter is gone from the page.
        assert "?deleted=" not in page
        # Default view is All, and its chip is marked active.
        assert 'class="chip chip-active" href="/servers?status=all"' in page


# --------------------------------------------------------------------------- collapsed sections
def test_register_form_collapsed_by_default():
    with TestClient(app) as c:
        _login(c)
        page = c.get("/servers").text
        assert '<details class="register-server">' in page
        assert '<details class="register-server" open' not in page
        # The form fields live inside the collapsed details (contract unchanged).
        assert page.index('<details class="register-server">') < page.index('name="connect_mode"')
        assert page.index('name="connect_mode"') < page.index("</details>")


def test_deleted_servers_collapsed_by_default():
    with TestClient(app) as c:
        _login(c)
        name = f"f95del-{uuid.uuid4().hex[:8]}"
        server_id = c.post(
            "/admin/api/v1/servers",
            json={"name": name, "connect_mode": "direct", "engine_url": DEAD_ENGINE},
        ).json()["id"]
        assert c.delete(f"/admin/api/v1/servers/{server_id}").status_code == 204
        page = c.get("/servers").text
        assert f"<strong>{name}</strong>" in page
        assert '<details class="deleted-servers">' in page
        assert '<details class="deleted-servers" open' not in page
        assert "Deleted servers (" in page  # count shown in the summary


# --------------------------------------------------------------------------- status filtering
def test_status_filter_splits_live_servers():
    online, offline, degraded = _seed_servers(
        [ServerStatus.online, ServerStatus.offline, ServerStatus.degraded]
    )
    with TestClient(app) as c:
        _login(c)
        live_all = c.get("/servers").text
        assert all(f"<strong>{n}</strong>" in live_all for n in (online, offline, degraded))

        only_online = c.get("/servers?status=online").text
        assert f"<strong>{online}</strong>" in only_online
        assert f"<strong>{offline}</strong>" not in only_online
        assert f"<strong>{degraded}</strong>" not in only_online

        # Offline groups degraded servers too.
        only_offline = c.get("/servers?status=offline").text
        assert f"<strong>{offline}</strong>" in only_offline
        assert f"<strong>{degraded}</strong>" in only_offline
        assert f"<strong>{online}</strong>" not in only_offline

        # An unknown value clamps to All (and says so by activating the All chip).
        clamped = c.get("/servers?status=bogus").text
        assert 'class="chip chip-active" href="/servers?status=all"' in clamped
        assert all(f"<strong>{n}</strong>" in clamped for n in (online, offline, degraded))


# --------------------------------------------------------------------------- #115 status wording
def test_status_label_filter_maps_degraded_to_unreachable():
    assert _status_label(ServerStatus.degraded) == "unreachable"
    assert _status_label("degraded") == "unreachable"
    assert _status_label(ServerStatus.online) == "online"
    assert _status_label(ServerStatus.offline) == "offline"
    assert _status_label(None) == ""


def test_degraded_badge_reads_unreachable_everywhere():
    online, unreachable = _seed_servers([ServerStatus.online, ServerStatus.degraded])
    with TestClient(app) as c:
        _login(c)
        page = c.get("/servers").text
        zone = page[page.index(f"<strong>{unreachable}</strong>") :][:400]
        assert ">unreachable</span>" in zone      # the operator-facing word
        assert ">degraded<" not in zone            # internal term never shows as badge text
        assert "status-degraded" in zone           # CSS class (and stored value) unchanged
        assert 'title="degraded' in zone           # ...kept where diagnostics can see it
        assert "retried automatically" in zone     # tooltip explains the recovery mechanism
        assert f"<strong>{online}</strong>" in page

        # The dashboard table uses the same wording.
        dash = c.get("/").text
        dzone = dash[dash.index(unreachable) :][:300]
        assert ">unreachable</span>" in dzone
        assert ">degraded<" not in dzone
