"""#95: servers-page ergonomics — status filter, collapsed deleted list, collapsed register form.

The live-server filter is exactly All / Online / Offline (the row-level "Active"/"Deleted"
chips were obsolete: tombstones always render in their own collapsed section). The register
form and the deleted-servers list start collapsed (details elements — no-JS collapse).

#114 extends the same filter bar with an orthogonal All/Enabled/Disabled group (operator
gate vs observed health); #115 renames the *displayed* degraded badge to "unreachable".
"""
from __future__ import annotations

import asyncio
import os
import uuid

from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router import models
from llm_router.admin.web import _status_label
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import ConnectMode, Server, ServerStatus, User
from llm_router.security import hash_password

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


def _seed_servers(
    statuses: list[ServerStatus], enabled: list[bool] | None = None
) -> list[str]:
    """Insert direct servers with fixed statuses (+ #114 enabled flags); returns their names."""
    names = [f"f95-{s.value}-{uuid.uuid4().hex[:8]}" for s in statuses]
    flags = enabled if enabled is not None else [True] * len(statuses)

    async def _go() -> None:
        # Bring up the schema if this file is the suite's first DB touch (conftest wipes it).
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(
                select(User).where(User.username == ADMIN_USER)
            )).first()
            if admin is None:
                # Same self-sufficiency as the file's create_all: the admin row exists before
                # the first TestClient startup bootstraps it.
                admin = User(
                    username=ADMIN_USER,
                    password_hash=hash_password(ADMIN_PASS),
                    is_admin=True,
                )
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            for name, status, en in zip(names, statuses, flags, strict=True):
                session.add(Server(
                    owner_id=admin.id, name=name, connect_mode=ConnectMode.direct,
                    engine_url=DEAD_ENGINE, status=status, enabled=en,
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
        # The form fields live inside the collapsed details (contract unchanged). Measured against
        # *this* section's own closing tag: the top bar's language switch (#353's follow-up) is a
        # `<details>` as well and renders before any page content, so a page-wide `</details>` now
        # belongs to the chrome and would make this assertion false without the section moving.
        start = page.index('<details class="register-server">')
        end = page.index("</details>", start)
        assert start < page.index('name="connect_mode"') < end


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


# --------------------------------------------------------------------------- #114 enabled filter
def test_state_chips_present_and_link_together():
    with TestClient(app) as c:
        _login(c)
        page = c.get("/servers").text
        # A second chip group (State: All/Enabled/Disabled) with its own hrefs.
        for v in ("all", "enabled", "disabled"):
            assert f'href="/servers?status=all&enabled={v}"' in page
        assert 'class="chip chip-active" href="/servers?status=all&enabled=all"' in page
        # The health group carries the enabled selection into its links when it is not "all".
        combo = c.get("/servers?status=online&enabled=disabled").text
        assert 'class="chip chip-active" href="/servers?status=online&enabled=disabled"' in combo
        assert "?deleted=" not in combo


def test_enabled_filter_splits_live_servers():
    turned_on, turned_off = _seed_servers(
        [ServerStatus.online, ServerStatus.online], enabled=[True, False]
    )
    with TestClient(app) as c:
        _login(c)
        all_page = c.get("/servers").text
        assert turned_on in all_page and turned_off in all_page

        only_enabled = c.get("/servers?enabled=enabled").text
        assert turned_on in only_enabled
        assert turned_off not in only_enabled

        only_disabled = c.get("/servers?enabled=disabled").text
        assert turned_off in only_disabled
        assert turned_on not in only_disabled

        # Orthogonal combination: health AND operator state at once.
        combo = c.get("/servers?status=online&enabled=disabled").text
        assert turned_off in combo
        assert turned_on not in combo

        # Unknown enabled values clamp to All (State All chip active, both servers visible).
        clamped = c.get("/servers?enabled=bogus").text
        assert 'class="chip chip-active" href="/servers?status=all&enabled=all"' in clamped
        assert turned_off in clamped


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

        # The dashboard table uses the same wording. (#120 added live-poll hooks to these
        # rows, so the slice window covers the extra attributes.)
        dash = c.get("/").text
        dzone = dash[dash.index(unreachable) :][:450]
        assert ">unreachable</span>" in dzone
        assert ">degraded<" not in dzone
