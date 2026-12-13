"""#277: `allow_private_engine_urls` is a revocation switch, pinned end to end.

The sentence an operator read before changing the switch — "setting it `false` closes
private/loopback engine URLs without a restart" (`docs/deployment.md`) — was false: the switch was
read only where an engine URL is *saved*, so every row stored while it said `true` stayed enabled,
online, routable and answerable. Turning it off changed nothing about the running fleet (measured,
ticket comment 7178). These tests pin the promise now attached to that sentence.

What is pinned, in the order a reader needs it:

* **the predicate** (`proxy/ssrf.policy_violation`) answers only the switch's question. It agrees
  with the save-time guard about which addresses are private, and returns None for everything the
  switch never forbade — the always-blocked metadata tier, credentials (#275), an unparseable URL
  (#260), a host that no longer resolves — because a machine that went dark for one of those reasons
  must not be reported as the switch's doing;
* **the stop**: writing the switch off takes each stored `direct` row whose URL resolves into the
  private tier out of rotation, marks the cause, logs and notifies with the actor's name, and makes
  the model refuse rather than answer. A public row, a tunnel row (#283: the agent dials that URL,
  on the engine's own machine), a tombstoned row and a row a person had already switched off are all
  left exactly as they were;
* **the release**: lifting the switch restores **only the rows it stopped** (#194 — putting a
  machine back is its owner's decision, so a blanket re-enable would spend other people's hardware),
  holds a row whose owner account is parked (#292) instead of restoring it, and stops claiming a row
  whose URL has since moved outside the tier;
* **the three enable surfaces** (REST `/enable`, the PATCH `enabled` field, the panel toggle) refuse
  to put a private row back while the switch is off, in both ownership directions;
* **every path that can move the switch** reaches the fleet: the Settings page (which flashes what
  moved, once), a per-field Reset, a Reset of everything, a config import (counted apart from
  `servers_updated`, because the document named none of those servers), and the boot that loads
  persisted overrides;
* **the marker is a cause, not a second switch** — routing reads `enabled` and nothing else, so a
  marked row that is enabled still routes;
* the two events are **not muteable**, and the docs plus the Settings tooltip tell the revocation
  story rather than the old save-only story.

The last test is the ticket's own repro: a real engine on loopback behind a real router, answering
200 before the switch move and refusing after it.
"""
from __future__ import annotations

import asyncio
import os
import re
import socket
import uuid
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, select
from structlog.testing import capture_logs

from buncha_ai import settings_catalog
from buncha_ai.admin.engine_policy import (
    PRIVATE_ENGINE_URLS_KEY,
    GuardReport,
    GuardRow,
    cleared_on_enable,
)
from buncha_ai.admin.servers import _set_enabled
from buncha_ai.auth.keys import KeyPrincipal
from buncha_ai.auth.tokens import (
    generate_admin_token,
    generate_client_key,
    generate_tunnel_token,
    hash_token,
)
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    GUARD_PRIVATE_ENGINE_URLS,
    AdminApiToken,
    ClientKey,
    ConnectMode,
    KeyPriority,
    Server,
    ServerModel,
    User,
    utcnow,
)
from buncha_ai.notify import EngineGuardReleased, EngineGuardStopped
from buncha_ai.notify.manager import _EVENT_FLAGS, NotificationManager
from buncha_ai.proxy.eligibility import authorized_servers, clear_owner_gate_cache
from buncha_ai.proxy.ssrf import policy_violation, validate_engine_url
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import (
    load_runtime_settings,
    reset_runtime_settings,
    set_runtime_setting,
)

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"
KEY = PRIVATE_ENGINE_URLS_KEY

SRC = Path(__file__).resolve().parents[1] / "packages" / "router" / "src" / "buncha_ai"
REPO = Path(__file__).resolve().parents[1]

# Addresses chosen so no test needs a resolver: an IP literal is classified without a DNS round trip,
# and `.invalid` is guaranteed not to resolve (RFC 6761). The "public" addresses are real global
# unicast ones on purpose: Python's `is_private` also covers the RFC 5737 documentation ranges
# (203.0.113.0/24 among them), so a documentation prefix classifies as *private* here — the guard is
# conservative, and a test leaning on that would be pinning an accident. IPv6 loopback is here now
# (#302): `is_reserved` used to put `::1` in the always-blocked tier because CPython's reserved list
# starts at `::/8`, which meant this switch could not see an IPv6 loopback row at all.
LOOPBACK = "http://127.0.0.1:59999"
V6_LOOPBACK = "http://[::1]:8080"  # the loopback the reserved band used to swallow (#302)
LAN = "http://192.168.1.40:8080"
V6_LAN = "http://[fd00:1234:5678::1]:8080"  # unique-local: the policy tier's, not the block list's
PUBLIC = "http://8.8.8.8:8080"
PUBLIC_ALT = "http://1.1.1.1:9090"
METADATA = "http://169.254.169.254/latest/meta-data/"
AWS_V6 = "http://[fd00:ec2::254]/latest/meta-data/"
DEAD_HOST = "http://engine.invalid:8080"


# --------------------------------------------------------------------------- world helpers
async def _admin_exists() -> None:
    """Seeds the bootstrap admin, as startup would. Awaitable, so the uvicorn test can call it."""
    async with get_engine().begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    async with get_session_factory()() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        if admin is None:
            session.add(User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                             is_admin=True))
            await session.commit()


def _ensure_admin() -> None:
    asyncio.run(_admin_exists())


def _login(client: TestClient) -> None:
    client.get("/login")
    r = client.post("/login", data={"username": ADMIN_USER, "password": ADMIN_PASS,
                                    "csrf_token": client.cookies.get("lr_csrf")},
                    follow_redirects=False)
    assert r.status_code == 303


def _login_as(client: TestClient, username: str) -> None:
    client.get("/login")
    r = client.post("/login", data={"username": username, "password": USER_PASS,
                                    "csrf_token": client.cookies.get("lr_csrf")},
                    follow_redirects=False)
    assert r.status_code == 303, f"login failed for {username}"


def _csrf(client: TestClient) -> str:
    client.get("/servers")
    return client.cookies.get("lr_csrf")


def _flash(html: str) -> str:
    """The page's flash sentence, so an assertion cannot be satisfied by the same words elsewhere.

    A flash is set on a redirect and read on the next page; the wording under test is what an
    operator actually sees, so the tests follow the redirect and pull this one element out.
    """
    match = re.search(r'<div class="flash flash-\w+">(.*?)</div>', html, re.S)
    assert match, "no flash on the page"
    return match.group(1)


def _card(html: str, server_id: int) -> str:
    """One server card's markup, so a badge assertion cannot read another card (#140's helper)."""
    i = html.index(f'</strong> <span class="muted">#{server_id}</span>')
    start = html.rindex('class="card server-card server-row"', 0, i)
    end = html.find('class="card server-card server-row"', i)
    return html[start:end if end != -1 else len(html)]


def _user_id(username: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as session:
            row = (await session.exec(select(User).where(User.username == username))).first()
            assert row is not None and row.id is not None
            return row.id

    return asyncio.run(_go())


def _admin_id() -> int:
    return _user_id(ADMIN_USER)


def _add_user(username: str, *, active: bool = True) -> int:
    """An account to own servers, created out of band so a test can also suspend it (#292)."""
    async def _go() -> int:
        async with get_session_factory()() as session:
            row = User(username=username, password_hash=hash_password(USER_PASS), is_active=active)
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row.id

    return asyncio.run(_go())


def _suspend(user_id: int, active: bool) -> None:
    """Hand-write the flag, so hand-flush the parked-owner set the guard reads (#395).

    Both production write paths for account liveness flush it; a hand-write is the third shape and is
    bounded by that cache's TTL instead. Same reason this suite already calls `clear_key_cache()`
    after changing a credential out of band.
    """
    async def _go() -> None:
        async with get_session_factory()() as session:
            row = await session.get(User, user_id)
            assert row is not None
            row.is_active = active
            session.add(row)
            await session.commit()

    asyncio.run(_go())
    clear_owner_gate_cache()


def _server(name: str, url: str, *, owner_id: int | None = None,
            mode: ConnectMode = ConnectMode.direct, enabled: bool = True,
            marked: str | None = None, deleted: bool = False) -> int:
    """A stored row, written the way an earlier release would have written it.

    No create path is involved on purpose: the whole point is rows that already exist when the
    switch moves, including rows carrying a guard marker from a previous boot.
    """
    owner = owner_id if owner_id is not None else _admin_id()

    async def _go() -> int:
        async with get_session_factory()() as session:
            srv = Server(owner_id=owner, name=name, connect_mode=mode, engine_url=url,
                         enabled=enabled, disabled_by_guard=marked,
                         deleted_at=utcnow() if deleted else None)
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            assert srv.id is not None
            return srv.id

    return asyncio.run(_go())


def _model(server_id: int, model_id: str) -> None:
    """A discovered model row, so the server is a routing candidate and its model is listed."""
    async def _go() -> None:
        async with get_session_factory()() as session:
            session.add(ServerModel(server_id=server_id, model_id=model_id))
            await session.commit()

    asyncio.run(_go())


def _flags(server_id: int) -> tuple[bool, str | None]:
    """`(enabled, disabled_by_guard)` as stored — the two facts this ticket is about."""
    async def _go() -> tuple[bool, str | None]:
        async with get_session_factory()() as session:
            srv = await session.get(Server, server_id)
            assert srv is not None
            return srv.enabled, srv.disabled_by_guard

    return asyncio.run(_go())


async def _eligible_ids(user_id: int) -> list[int]:
    principal = KeyPrincipal(
        key_id=1, user_id=user_id, priority=KeyPriority.medium, privacy_mode=False, is_admin=False
    )
    async with get_session_factory()() as session:
        return [s.id for s in await authorized_servers(session, principal)]


def _eligible(user_id: int) -> list[int]:
    return asyncio.run(_eligible_ids(user_id))


def _reconcile(actor_name: str = "op", *, on: bool) -> GuardReport:
    """Moves the switch and returns the report for that write — the write *is* the reconcile.

    Reading the report afterwards would report nothing: the pass has already moved the rows, so a
    second pass finds nothing left to move. Every assertion about "what this write did" goes through
    the accumulator the caller handed it.
    """
    reports: list[GuardReport] = []
    asyncio.run(set_runtime_setting(KEY, on, actor_name=actor_name, guard_reports=reports))
    assert reports, "writing the switch produced no report at all"
    return reports[0]


@pytest.fixture
def notify_bus(monkeypatch):
    """A notification bus whose provider records everything delivered (#243's pattern)."""
    captured: list = []

    class Capture:
        name = "capture"

        async def send(self, event) -> None:
            captured.append(event)

    bus = NotificationManager()
    bus.register(Capture())  # type: ignore[arg-type]
    monkeypatch.setattr("buncha_ai.notify.manager._MANAGER", bus)

    class Bus:
        events = captured

        def drain(self) -> int:
            return asyncio.run(bus.drain())

    return Bus()


@pytest.fixture(autouse=True)
def _posture_restored():
    """The switch is process-wide state; every test starts and ends at the shipped default.

    A leaked `false` would make the *next* module's startup reconcile disable its loopback servers —
    the cross-module leak #148 exists to prevent.
    """
    asyncio.run(reset_runtime_settings())
    yield
    asyncio.run(reset_runtime_settings())


# --------------------------------------------------------------------------- the predicate
def test_the_predicate_names_the_private_tier_and_nothing_else():
    """It answers one question — is a resolved address in the tier the switch forbids — and no other.

    Everything listed under "not this switch's decision" is a URL the save-time guard refuses for a
    different reason; crediting the switch for those would tell an owner a falsehood about why their
    machine went dark.
    """
    for url in (LOOPBACK, V6_LOOPBACK, LAN, V6_LAN, "http://10.10.0.5:9", "http://127.0.0.1:8000"):
        verdict = policy_violation(url)
        assert verdict is not None, url
        assert "private or loopback" in verdict, url
    for url in (PUBLIC, "http://8.8.4.4", "https://1.0.0.1:443"):
        assert policy_violation(url) is None, url

    # Always blocked, therefore never this switch's decision (#262 included).
    for url in (METADATA, AWS_V6, "http://100.100.100.200/", "http://[fe80::1]/"):
        assert policy_violation(url) is None, url
    # Refused on save for reasons the switch has no opinion about (#275, #260, a dead host).
    for url in ("http://user:secret@127.0.0.1:9/", "127.0.0.1:9", "ftp://127.0.0.1:9/",
                DEAD_HOST, "", "http://"):
        assert policy_violation(url) is None, url


def test_the_predicate_and_the_save_guard_never_disagree_about_what_is_private():
    """One classifier behind both entry points, pinned from each side.

    The equivalence is the property: `allow_private=False` refusing a URL on save and the stored-row
    pass calling it a violation are the same verdict, so a row can never be saved and then blamed on
    the switch, or stopped although the switch would let it be saved.
    """
    for url in (LOOPBACK, V6_LOOPBACK, LAN, V6_LAN):
        with pytest.raises(ValueError, match="private/loopback"):
            validate_engine_url(url, allow_private=False)
        assert policy_violation(url) is not None, url
        validate_engine_url(url, allow_private=True)  # the default posture admits it

    # Reserved but not loopback: still the always-blocked tier's, so the switch owns neither the save
    # refusal nor a stored row (#302's boundary — the carve-out is loopback, not the whole band).
    for url in ("http://[::2]/", "http://240.0.0.1/", "http://255.255.255.255/", "http://[100::1]/"):
        with pytest.raises(ValueError, match="blocked address"):
            validate_engine_url(url, allow_private=True)
        assert policy_violation(url) is None, url

    for url in (PUBLIC, PUBLIC_ALT):
        validate_engine_url(url, allow_private=False)  # savable while the switch is off
        assert policy_violation(url) is None, url

    for url in (METADATA, AWS_V6, "http://user:secret@127.0.0.1:9/", DEAD_HOST):
        with pytest.raises(ValueError):
            validate_engine_url(url, allow_private=False)
        assert policy_violation(url) is None, url  # not the switch's to report


# --------------------------------------------------------------------------- the stop
def test_turning_the_switch_off_takes_a_stored_loopback_engine_out_of_rotation():
    """The ticket's defect, closed on the REST surface: the write the promise names really stops it.

    Two-sided on purpose — the row leaves rotation *and* the traffic stops being a candidate —
    because `enabled = false` alone would not prove anything was refused, which is what was measured.
    """
    _ensure_admin()
    name = f"g-stop-{uuid.uuid4().hex[:8]}"
    owner = _admin_id()
    sid = _server(name, LOOPBACK, owner_id=owner)
    _model(sid, "m")
    assert sid in _eligible(owner)  # pre-state: dialable while the switch says so

    with TestClient(app) as c:
        _login(c)
        with capture_logs() as logs:
            r = c.put("/admin/api/v1/settings", json={KEY: False})
        assert r.status_code == 200, r.text
        assert get_settings().allow_private_engine_urls is False

        row = c.get(f"/admin/api/v1/servers/{sid}").json()
        assert row["enabled"] is False and row["routable"] is False
        assert row["disabled_by_guard"] == GUARD_PRIVATE_ENGINE_URLS
        listing = {s["id"]: s for s in c.get("/admin/api/v1/servers").json()}
        assert listing[sid]["disabled_by_guard"] == GUARD_PRIVATE_ENGINE_URLS

    assert _flags(sid) == (False, GUARD_PRIVATE_ENGINE_URLS)
    assert sid not in _eligible(owner)

    stopped = [e for e in logs if e["event"] == "engine_guard_stopped"]
    assert [e["server_name"] for e in stopped] == [name]
    assert stopped[0]["actor"] == ADMIN_USER  # who moved the switch, not a bare "the router"
    assert "private or loopback" in stopped[0]["reason"]
    summary = [e for e in logs if e["event"] == "engine_guard_reconciled"]
    assert summary and summary[0]["stopped"] == 1 and summary[0]["released"] == 0
    assert summary[0]["allow_private_engine_urls"] is False


def test_the_owner_hears_about_it_and_neither_notice_is_muteable(notify_bus):
    """A machine leaving the fleet is news to its owner, who is not the person editing settings.

    One event per server rather than one per write, and no entry in `_EVENT_FLAGS`: the switch is a
    global setting, so that owner has no page from which to mute the notice about their own server —
    the same reasoning #244 and #294 apply to their events.
    """
    _ensure_admin()
    name = f"g-evt-{uuid.uuid4().hex[:8]}"
    owner = _add_user(f"g-own-{uuid.uuid4().hex[:8]}")
    sid = _server(name, LOOPBACK, owner_id=owner)
    try:
        asyncio.run(set_runtime_setting(KEY, False, actor_name=ADMIN_USER))
        notify_bus.drain()
        events = notify_bus.events
        assert [type(e) for e in events] == [EngineGuardStopped]
        event = events[0]
        assert event.event_name == "engine_guard_stopped"
        payload = event.payload()
        assert payload["server_id"] == sid and payload["server_name"] == name
        assert payload["actor_name"] == ADMIN_USER
        assert payload["fix"] == "turn allow_private_engine_urls back on, or re-point the engine URL"
        assert "private or loopback" in payload["reason"]
        assert name in event.headline() and "#277" in event.headline()

        released = EngineGuardReleased(server_id=sid, server_name=name, actor_name=ADMIN_USER)
        assert released.event_name == "engine_guard_released"
        assert "back in routing" in released.headline() and "#277" in released.headline()

        for event_name in ("engine_guard_stopped", "engine_guard_released"):
            assert event_name not in _EVENT_FLAGS, f"{event_name} can be muted from Settings"
    finally:
        asyncio.run(reset_runtime_settings())


def test_the_stop_touches_only_what_the_switch_actually_forbids():
    """Four rows the pass must leave alone, each for a different recorded reason.

    A public row (the switch permits it either way), a tunnel row (#283: the router never dials that
    URL), a tombstoned row (already gone), and a row a person had already switched off (no marker, so
    a later release must not claim it as something the switch restored).
    """
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    loop = _server(f"g-lo-{tag}", LOOPBACK)
    public = _server(f"g-pu-{tag}", PUBLIC)
    tunnel = _server(f"g-tu-{tag}", LOOPBACK, mode=ConnectMode.tunnel)
    held_by_owner = _server(f"g-ho-{tag}", LOOPBACK, enabled=False)
    gone = _server(f"g-de-{tag}", LOOPBACK, deleted=True)

    report = _reconcile(on=False)
    assert [row.server_name for row in report.stopped] == [f"g-lo-{tag}"]
    assert report.released == [] and report.held == []
    assert _flags(loop) == (False, GUARD_PRIVATE_ENGINE_URLS)
    assert _flags(public) == (True, None), "the switch permits public addresses either way"
    assert _flags(tunnel) == (True, None), "#283: a tunnel URL is dialed by the agent, not the router"
    assert _flags(held_by_owner) == (False, None), "a person's disable keeps its own cause"
    assert _flags(gone) == (True, None), "a tombstoned row is not this pass's to rewrite"


def test_a_config_import_reports_servers_it_never_named():
    """`servers_guard_stopped` exists because `servers_updated` would read 0 while machines go dark.

    Both directions are pinned, with #279's posture rule keeping its own shape: loosening the switch
    through an import is refused without the acknowledgement, and a refused row restores no server.
    """
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    sid = _server(f"g-imp-{tag}", LOOPBACK)
    _reconcile(on=False)

    with TestClient(app) as c:
        _login(c)
        assert _flags(sid) == (False, GUARD_PRIVATE_ENGINE_URLS)

        refused = c.post("/admin/api/v1/config?format=json", json={"settings": {KEY: True}})
        assert refused.status_code == 200, refused.text
        assert refused.json()["posture_skipped"] == 1
        assert refused.json()["servers_guard_released"] == 0
        assert _flags(sid) == (False, GUARD_PRIVATE_ENGINE_URLS), "a refused row moved a server"

        applied = c.post("/admin/api/v1/config?format=json&acknowledge_posture=true",
                         json={"settings": {KEY: True}})
        assert applied.status_code == 200, applied.text
        assert applied.json()["posture_applied"] == 1
        assert applied.json()["servers_guard_released"] == 1
        assert applied.json()["servers_updated"] == 0, "the document named no server"
        assert _flags(sid) == (True, None)

        hardened = c.post("/admin/api/v1/config?format=json", json={"settings": {KEY: False}})
        assert hardened.json()["servers_guard_stopped"] == 1
        assert hardened.json()["servers_updated"] == 0
        assert _flags(sid) == (False, GUARD_PRIVATE_ENGINE_URLS)


# --------------------------------------------------------------------------- the release
def test_lifting_the_switch_restores_exactly_the_rows_it_stopped():
    """#194 is why the marker exists: an enable is the owner's call, so a release is an un-apply.

    The row the guard stopped comes back by itself; the row its owner had switched off stays off and
    is not reported as restored; the public row is never touched.
    """
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    stopped = _server(f"g-r1-{tag}", LOOPBACK)
    hand_off = _server(f"g-r2-{tag}", LOOPBACK, enabled=False)
    public = _server(f"g-r3-{tag}", PUBLIC)
    _reconcile(on=False)
    assert _flags(stopped)[0] is False

    back = _reconcile(on=True)
    assert [row.server_name for row in back.released] == [f"g-r1-{tag}"]
    assert back.stopped == [] and back.held == []
    assert f"g-r1-{tag}" in (back.notice() or "")
    assert "g-r2" not in (back.notice() or ""), "#194: a person's switch is not this to undo"

    assert _flags(stopped) == (True, None)
    assert _flags(hand_off) == (False, None)
    assert _flags(public) == (True, None)
    assert _reconcile(on=True).moved == 0, "a second pass invented a release"


def test_a_parked_owners_row_waits_for_the_owner_not_for_the_switch():
    """#292's rule on the release path: putting load back on a locked-out owner's machine is not free.

    The row stays stopped and keeps its marker, `held` says why, and the way back is a reactivation
    plus the owner's own switch — not the global one.
    """
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    username = f"g-pk-{tag}"
    owner = _add_user(username)
    sid = _server(username, LOOPBACK, owner_id=owner)
    _reconcile(actor_name=ADMIN_USER, on=False)
    assert _flags(sid) == (False, GUARD_PRIVATE_ENGINE_URLS)

    _suspend(owner, False)
    back = _reconcile(actor_name=ADMIN_USER, on=True)
    assert back.released == [] and [row.server_name for row in back.held] == [username]
    assert "deactivated" in back.held[0].detail and "'" not in back.held[0].detail
    assert "stayed out of rotation" in (back.notice() or "")
    assert _flags(sid) == (False, GUARD_PRIVATE_ENGINE_URLS), "the release restored a parked owner"

    _suspend(owner, True)
    assert _flags(sid) == (False, GUARD_PRIVATE_ENGINE_URLS), "reactivation rewrote the guard's row"

    async def _owner_enable() -> None:
        async with get_session_factory()() as session:
            row = await session.get(User, owner)
            assert row is not None
            await _set_enabled(sid, row, session, True)

    asyncio.run(_owner_enable())
    assert _flags(sid) == (True, None)


def test_an_owners_own_enable_ends_the_guards_claim_on_the_row():
    """`cleared_on_enable`: a row its owner switched back on is theirs, not the guard's.

    The state is a stopped row whose owner moved the engine URL outside the private tier and then
    switched it on themselves — the switch is still off, so no release has run, and the enable is
    allowed because the URL no longer breaks the rule. Without the clear the next release reports
    that row as something the switch put back. It runs through `_set_enabled`, the shared core of all
    three enable surfaces, rather than through the app: opening the app would boot the startup
    reconcile, which is #277's boot half and is pinned separately below.
    """
    _ensure_admin()
    username = f"g-cl-{uuid.uuid4().hex[:8]}"
    owner = _add_user(username)
    sid = _server(username, LOOPBACK, owner_id=owner)
    _reconcile(on=False)
    assert _flags(sid) == (False, GUARD_PRIVATE_ENGINE_URLS)

    async def _repoint() -> None:
        async with get_session_factory()() as session:
            srv = await session.get(Server, sid)
            assert srv is not None
            srv.engine_url = PUBLIC  # an owner's own edit: the switch governs enabling, not saving
            session.add(srv)
            await session.commit()

    asyncio.run(_repoint())
    assert _flags(sid) == (False, GUARD_PRIVATE_ENGINE_URLS), "an engine URL edit rewrote the cause"

    async def _owner_enable() -> None:
        async with get_session_factory()() as session:
            row = await session.get(User, owner)
            assert row is not None
            await _set_enabled(sid, row, session, True)

    asyncio.run(_owner_enable())
    assert _flags(sid) == (True, None)
    assert _reconcile(on=True).moved == 0, "the release claimed a row it never stopped"

    draft = Server(owner_id=owner, name="x", connect_mode=ConnectMode.direct, engine_url=LOOPBACK,
                   enabled=True, disabled_by_guard=GUARD_PRIVATE_ENGINE_URLS)
    cleared_on_enable(draft)
    assert draft.disabled_by_guard is None


def test_the_pass_stops_claiming_a_row_whose_url_has_moved_outside_the_tier():
    """A marked row whose URL is now public keeps the disable but loses the guard's credit for it.

    The row stays out of rotation — that switch is a person's now — and the report says the URL
    moved rather than inventing a release nobody asked for.
    """
    _ensure_admin()
    username = f"g-mv-{uuid.uuid4().hex[:8]}"
    sid = _server(username, LOOPBACK, enabled=False, marked=GUARD_PRIVATE_ENGINE_URLS)

    async def _repoint() -> None:
        async with get_session_factory()() as session:
            srv = await session.get(Server, sid)
            assert srv is not None
            srv.engine_url = PUBLIC
            session.add(srv)
            await session.commit()

    asyncio.run(_repoint())
    report = _reconcile(on=False)
    assert [row.server_name for row in report.unmarked] == [username]
    assert report.stopped == [] and report.released == []
    assert report.notice() is None, "an un-marking is reported as a traffic change"
    assert _flags(sid) == (False, None)


# --------------------------------------------------------------------------- enable surfaces
def test_no_enable_surface_puts_a_private_row_back_while_the_switch_is_off():
    """All three surfaces, both ownership directions, and a refusal that names both fixes.

    Without this the revocation the switch performed would be undone one card at a time. #194 stays
    in front of it: an admin is refused as a non-owner, and must not be told to turn the switch on as
    though that would let them enable somebody else's machine.
    """
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    username = f"g-en-{tag}"
    owner = _add_user(username)
    sid = _server(username, LOOPBACK, owner_id=owner)
    foreign = _server(f"g-en2-{tag}", LOOPBACK, owner_id=owner)
    _reconcile(actor_name=ADMIN_USER, on=False)
    assert _flags(sid) == (False, GUARD_PRIVATE_ENGINE_URLS)

    with TestClient(app) as c:
        _login(c)
        # The off direction stays an admin lever even on a row the guard has already stopped, and it
        # leaves the cause alone: `disabled` here is still the switch's doing, not an admin's.
        assert c.post(f"/admin/api/v1/servers/{sid}/disable").status_code == 200
        assert _flags(sid) == (False, GUARD_PRIVATE_ENGINE_URLS)

        denied = c.post(f"/admin/api/v1/servers/{sid}/enable")
        assert denied.status_code == 403 and "owner" in denied.json()["detail"].lower()
        assert "allow_private_engine_urls" not in denied.json()["detail"]  # #194 first: the owner rule, not the switch rule
        assert c.patch(f"/admin/api/v1/servers/{foreign}", json={"enabled": True}).status_code == 403

    with TestClient(app) as o:
        _login_as(o, username)
        endpoint = o.post(f"/admin/api/v1/servers/{sid}/enable")
        assert endpoint.status_code == 409, endpoint.text
        detail = endpoint.json()["detail"]
        assert "allow_private_engine_urls" in detail and "is off" in detail
        assert "re-point the engine URL" in detail
        assert o.patch(f"/admin/api/v1/servers/{sid}", json={"enabled": True}).status_code == 409

        toggled = o.post(f"/servers/{sid}/enabled", data={"enabled": "true", "csrf_token": _csrf(o)},
                         follow_redirects=True)
        assert toggled.status_code == 200
        assert "allow_private_engine_urls" in _flash(toggled.text)
        assert _flags(sid) == (False, GUARD_PRIVATE_ENGINE_URLS)

        # The row is still editable: the switch governs enabling, not managing the record.
        renamed = o.patch(f"/admin/api/v1/servers/{sid}", json={"display_name": "waiting on the switch"})
        assert renamed.status_code == 200 and renamed.json()["display_name"] == "waiting on the switch"

    # Turning the switch back on is the fix the refusal names, and it restores the row by itself.
    with TestClient(app) as c:
        _login(c)
        c.post("/settings", data={"csrf_token": _csrf(c), KEY: "true"}, follow_redirects=False)
    assert _flags(sid) == (True, None)
    assert _flags(foreign) == (True, None), "the release restored the other row the switch had stopped"


def test_the_card_says_which_guard_left_the_row_off():
    """`guard off` is a badge of its own, because the two disables have different fixes.

    A guard-stopped row returns by itself when the switch returns and cannot be enabled by hand while
    it is off; a hand-disabled row needs its owner. Reading `enabled: false` alone cannot tell those
    apart, which is the whole reason the marker column exists.
    """
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    guard = _server(f"g-card1-{tag}", LOOPBACK)
    hand = _server(f"g-card2-{tag}", LOOPBACK, enabled=False)
    # Stopped by the switch itself, so the marker is the real thing: a row seeded with a marker while
    # the switch is on would be released again by the app's startup reconcile, and the card would
    # then be showing a row that is simply enabled.
    _reconcile(on=False)
    assert _flags(guard) == (False, GUARD_PRIVATE_ENGINE_URLS)
    assert _flags(hand) == (False, None)

    with TestClient(app) as c:
        _login(c)
        page = c.get("/servers").text

        first = _card(page, guard)
        assert "guard off" in first
        assert "turned off by the private-engine URL guard" in first
        assert "cannot be enabled by hand" in first
        assert "Enable is refused while the private-engine URL switch is off" in first
        assert "disabled by its owner" not in first

        second = _card(page, hand)
        assert "guard off" not in second
        assert "disabled by its owner" in second


# --------------------------------------------------------------------------- cause, not switch
def test_the_marker_is_a_cause_and_not_a_second_switch():
    """Routing reads `enabled` and never reads this column, so a marked row that is on still routes.

    The source scan is the other half of the pin: nothing on the routing or proxy path may start
    consulting the cause, or the column quietly becomes a second switch nobody asked for.
    """
    _ensure_admin()
    owner = _admin_id()
    sid = _server(f"g-route-{uuid.uuid4().hex[:8]}", LOOPBACK, owner_id=owner,
                  marked=GUARD_PRIVATE_ENGINE_URLS)
    assert sid in _eligible(owner), "the marker disabled a row by itself"
    assert _flags(sid) == (True, GUARD_PRIVATE_ENGINE_URLS)

    for rel in ("proxy/eligibility.py", "proxy/router.py", "routing/scheduler.py"):
        text = (SRC / rel).read_text(encoding="utf-8")
        assert "disabled_by_guard" not in text, rel


def test_the_marker_column_is_nullable_and_carries_no_default():
    """A row written before #277 has no verdict, and inventing one would claim a cause it never had.

    Pinned against the migration and the response shape together: #66's rule that a new column is
    nullable with no server_default.
    """
    migrations = list((REPO / "packages" / "router" / "alembic" / "versions").glob("*.py"))
    # Match the column's **definition**, not the word: #289's revision explains its own marker by
    # naming this column in prose, and a docstring mention is not a second ALTER of the same column.
    this = [m for m in migrations if "sa.Column('disabled_by_guard'" in m.read_text(encoding="utf-8")]
    assert len(this) == 1, "the column is added by exactly one revision"
    text = this[0].read_text(encoding="utf-8")
    assert "nullable=True" in text and "server_default" not in text

    _ensure_admin()
    sid = _server(f"g-null-{uuid.uuid4().hex[:8]}", PUBLIC)  # written the way an older release would
    with TestClient(app) as c:
        _login(c)
        assert c.get(f"/admin/api/v1/servers/{sid}").json()["disabled_by_guard"] is None


# --------------------------------------------------------------------------- every path that moves the switch
def test_a_boot_with_the_switch_off_does_not_leave_stored_rows_dialable():
    """The environment can move the switch without a write, so startup has to enforce it too.

    Otherwise the deployment.md promise is true only until the next restart: rows stored while the
    switch said `true` would come back up dialable under an environment that says `false`.
    """
    _ensure_admin()
    sid = _server(f"g-boot-{uuid.uuid4().hex[:8]}", LOOPBACK)
    assert _flags(sid) == (True, None)
    try:
        get_settings().allow_private_engine_urls = False  # what the environment says on this boot
        asyncio.run(load_runtime_settings())
        assert _flags(sid) == (False, GUARD_PRIVATE_ENGINE_URLS)
    finally:
        asyncio.run(reset_runtime_settings())
    assert get_settings().allow_private_engine_urls is True


def test_a_reset_applies_the_switch_like_a_write_does():
    """Both Reset surfaces restore the *environment's* value, which may be the stricter one.

    A per-field Reset and a Reset of everything have to close what the override was holding open, or
    an operator can restore the guard and keep the traffic. The second Reset moves nothing — the rows
    are already stopped — so its flash must not claim a move it did not make.
    """
    _ensure_admin()
    sid = _server(f"g-reset-{uuid.uuid4().hex[:8]}", LOOPBACK)
    saved = os.environ.get("BUNCHA_AI_ALLOW_PRIVATE_ENGINE_URLS")
    try:
        asyncio.run(set_runtime_setting(KEY, True, actor_name="op"))  # the override keeps it open
        assert _flags(sid) == (True, None)

        os.environ["BUNCHA_AI_ALLOW_PRIVATE_ENGINE_URLS"] = "false"
        with TestClient(app) as c:
            _login(c)
            r = c.post("/settings/reset/allow_private_engine_urls", data={"csrf_token": _csrf(c)},
                       follow_redirects=True)
            assert r.status_code == 200
            flash = _flash(r.text)
            assert "reset to its env default" in flash
            assert "took 1 server(s) out of rotation" in flash
        assert _flags(sid) == (False, GUARD_PRIVATE_ENGINE_URLS)

        with TestClient(app) as c:
            _login(c)
            r = c.post("/settings/reset", data={"csrf_token": _csrf(c)}, follow_redirects=True)
            assert r.status_code == 200
            assert "Settings reset to defaults." in _flash(r.text)
            assert "rotation" not in _flash(r.text), "the flash claimed a move nothing made"
        assert _flags(sid) == (False, GUARD_PRIVATE_ENGINE_URLS)
    finally:
        if saved is None:
            os.environ.pop("BUNCHA_AI_ALLOW_PRIVATE_ENGINE_URLS", None)
        else:
            os.environ["BUNCHA_AI_ALLOW_PRIVATE_ENGINE_URLS"] = saved
        asyncio.run(reset_runtime_settings())


def test_the_settings_page_says_what_the_guard_moved_and_says_it_once():
    """The flash is the operator's only notice of servers that moved on a page they are not on.

    Three things matter as much as the sentence: it names the servers, it is appended to the
    handler's own "Saved" rather than stacked as a second message each claiming the save, and it
    carries no apostrophe — the notice arrives as a template variable, where one becomes an entity.
    """
    _ensure_admin()
    tag = uuid.uuid4().hex[:8]
    _server(f"g-flash1-{tag}", LOOPBACK)
    _server(f"g-flash2-{tag}", LAN)
    _server(f"g-flash3-{tag}", PUBLIC)
    try:
        with TestClient(app) as c:
            _login(c)
            r = c.post("/settings", data={"csrf_token": _csrf(c), KEY: "false"},
                       follow_redirects=True)
            flash = _flash(r.text)
            assert flash.count("Saved") == 1, flash
            # #372: the flash names the key that moved, because that is the only honest thing this
            # save can claim — the page posts every card, and the other 97 fields changed nothing.
            assert "Saved: updated allow_private_engine_urls" in flash
            assert "took 2 server(s) out of rotation" in flash
            assert "private-engine URL guard" in flash
            assert f"g-flash1-{tag}" in flash and f"g-flash2-{tag}" in flash
            assert f"g-flash3-{tag}" not in flash, "a public row was reported as stopped"
            assert "'" not in flash, "an apostrophe reaches the browser as an entity"

            # Putting it back says the undo, and only about the rows it had stopped.
            r = c.post("/settings", data={"csrf_token": _csrf(c), KEY: "true"},
                       follow_redirects=True)
            flash = _flash(r.text)
            assert flash.count("Saved") == 1
            assert "the guard put 2 server(s) back into rotation" in flash
            assert "'" not in flash

            # A save that moves no row says nothing about the guard.
            r = c.post("/settings", data={"csrf_token": _csrf(c), KEY: "true"},
                       follow_redirects=True)
            assert "guard" not in _flash(r.text)
    finally:
        asyncio.run(reset_runtime_settings())


def test_a_save_that_restates_the_switch_does_not_re_read_the_fleet():
    """#372: #277's pass runs because the switch moved, not because the page posted it.

    The page posts every card on every Save, so `allow_private_engine_urls` used to join a document
    aimed at the instance name — and reconciling the whole fleet for it logged and notified about
    rows nobody touched. A row the switch had already stopped stays stopped, and the flash of an
    unrelated save says nothing about a guard it did not move.
    """
    _ensure_admin()
    sid = _server(f"g-rest-{uuid.uuid4().hex[:8]}", LOOPBACK)
    try:
        with TestClient(app) as c:
            _login(c)
            assert c.put("/admin/api/v1/settings", json={KEY: False}).status_code == 200
            assert _flags(sid) == (False, GUARD_PRIVATE_ENGINE_URLS)

            with capture_logs() as logs:
                saved = c.post(
                    "/settings",
                    data={"csrf_token": _csrf(c), KEY: "false",  # restated with the value it holds
                          "server_name": "Renamed instance"},
                    follow_redirects=True,
                )
            assert _flash(saved.text) == "Saved: updated server_name", _flash(saved.text)
            for event in ("engine_guard_stopped", "engine_guard_released", "engine_guard_reconciled"):
                assert [e for e in logs if e["event"] == event] == [], f"{event} on an unrelated save"
            assert _flags(sid) == (False, GUARD_PRIVATE_ENGINE_URLS), "the stopped row moved on its own"
    finally:
        asyncio.run(reset_runtime_settings())


def test_the_report_wording_keeps_its_three_answers_distinct():
    """`stopped`, `released`, `held` are three different facts, and a report that blurs them lies.

    Unit-level so the sentence shape stays pinned with no browser rendering it: the notice lists
    names, caps how many it prints, and never claims a save of its own.
    """
    rows = [GuardRow(server_id=i, server_name=f"s{i}", detail="resolves to a private address")
            for i in range(9)]
    notice = GuardReport(switch_on=False, actor_name="op", stopped=rows).notice()
    assert notice is not None and "9 server(s)" in notice and "3 more" in notice
    assert not notice.startswith("Saved") and "'" not in notice

    both = GuardReport(
        switch_on=True, actor_name="op",
        released=[GuardRow(1, "back1", "the switch permits private engine URLs again")],
        held=[GuardRow(2, "held1", "the account that owns it is deactivated")],
    )
    notice = both.notice()
    assert "the guard put 1 server(s) back into rotation: back1" in notice
    assert "1 stayed out of rotation (held1:" in notice and "deactivated)" in notice
    assert "'" not in notice

    assert GuardReport(switch_on=True, actor_name="op").notice() is None
    unmarked = GuardReport(switch_on=False, actor_name="op",
                           unmarked=[GuardRow(3, "x", "its engine URL no longer aims at the tier")])
    assert unmarked.notice() is None, "an un-marking reads to an operator as a traffic change"


# --------------------------------------------------------------------------- the docs and the tooltip
def _flow(text: str) -> str:
    """A doc's prose with line wrapping and markup removed, so assertions read as sentences."""
    return " ".join(text.replace("**", "").replace("`", "").split())


def test_the_docs_tell_the_revocation_story_not_the_save_only_story():
    """Three signposts said "closes those URLs"; they now say how, and what the undo restores.

    `docs/security.md` is the rule's home, `docs/deployment.md` is the flag row an operator reads,
    and `docs/admin-api.md` is what a scripted caller reads — the counters and the 409 belong there.
    """
    security = _flow((REPO / "docs" / "security.md").read_text(encoding="utf-8"))
    deployment = _flow((REPO / "docs" / "deployment.md").read_text(encoding="utf-8"))
    admin_api = _flow((REPO / "docs" / "admin-api.md").read_text(encoding="utf-8"))

    for fragment in ("revocation switch as well as a rule about what may be saved",
                     "disabled_by_guard = private_engine_urls", "badging the card guard off",
                     "engine_guard_stopped", "servers_guard_stopped",
                     "exactly those rows and no others", "tunnel row is never touched",
                     "cannot be enabled by hand while the switch is off"):
        assert fragment in security, fragment
    assert "BUNCHA_AI_ALLOW_PRIVATE_ENGINE_URLS=false" in security, "the hardened value went missing"

    assert "revocation switch" in deployment and "guard off" in deployment
    assert "The same rule is enforced at startup" in deployment

    for fragment in ("disabled_by_guard", "servers_guard_stopped", "servers_guard_released",
                     "engine_guard_stopped and engine_guard_released",
                     "docs/security.md §6 is the full rule"):
        assert fragment in admin_api, fragment
    assert "409" in admin_api


def test_the_settings_tooltip_says_the_switch_is_a_revocation():
    """The tooltip is where an operator reads the consequence *before* clicking, so it carries it.

    #194 belongs in the same sentence because "turning it back on restores what it stopped" is the
    half that surprises people, and it must not be a caveat bolted onto the other two posture keys.
    """
    tooltip = settings_catalog.POSTURE_HELP[KEY]
    # What the switch actually rules, in its own words: it is an eviction as well as a save-time rule,
    # and the servers it evicts are not left in a state an operator has to rediscover. (#277 and #194
    # are where those two halves were ruled; the tooltip is not the place to cite them, so the guard
    # quotes the sentences instead of the numbers.)
    assert "revocation as well as a rule about what may be saved" in tooltip
    assert "none of them can be switched back on by hand while this is off" in tooltip
    assert "revocation" in tooltip
    assert "puts exactly those servers back and nothing else" in tooltip
    assert "Checked whenever an engine URL is saved" not in tooltip  # the old save-only sentence
    # #279 moved this key out of the deployment card; the posture card is its only home, so the
    # revocation sentence cannot end up written twice with different wording.
    assert KEY not in settings_catalog.DEPLOYMENT_HELP


# --------------------------------------------------------------------------- the ticket's own repro
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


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


async def _completion(port: int, key: str, model: str) -> httpx.Response:
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=20) as client:
        return await client.post(
            "/v1/chat/completions",
            headers={"authorization": f"Bearer {key}"},
            json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
        )


async def _listed(port: int, key: str) -> list[str]:
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=20) as client:
        r = await client.get("/v1/models", headers={"authorization": f"Bearer {key}"})
        assert r.status_code == 200, r.text
        return [entry["id"] for entry in r.json()["data"]]


async def _stored_flags(server_id: int) -> tuple[bool, str | None]:
    async with get_session_factory()() as session:
        row = await session.get(Server, server_id)
        assert row is not None
        return row.enabled, row.disabled_by_guard


async def test_a_loopback_engine_answers_before_the_switch_and_refuses_after_it():
    """The measured defect, end to end over a real socket: 200, then a refusal, then 200 again.

    Nothing here is a stub: the engine is a real uvicorn app on loopback, the router is the real app,
    and the switch moves through the real REST route. Before #277 the second completion returned 200
    — that is the assertion this test exists to make red.
    """
    await _admin_exists()
    model = f"guard-{uuid.uuid4().hex[:8]}"
    name = f"g-live-{uuid.uuid4().hex[:8]}"
    engine_app = FastAPI()

    @engine_app.get("/v1/models")
    async def _models():  # the health probe and discovery both read this
        return {"object": "list", "data": [{"id": model, "object": "model", "owned_by": "test"}]}

    @engine_app.post("/v1/chat/completions")
    async def _chat(body: dict):
        assert body["model"] in (model, f"{name}/{model}"), f"engine asked for {body['model']}"
        return {
            "id": "chat-1", "object": "chat.completion", "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "pong"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    engine_port = _free_port()
    router_port = _free_port()
    engine_server, engine_task = await _start(engine_app, engine_port)
    router_server, router_task = await _start(app, router_port)
    advertised = f"{name}/{model}"
    server_id = 0

    try:
        admin_raw = generate_admin_token()
        client_raw = generate_client_key()
        async with get_session_factory()() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None and admin.id is not None
            session.add(AdminApiToken(user_id=admin.id, created_by=admin.id,
                                      name=f"g-{uuid.uuid4().hex[:6]}", token_hash=hash_token(admin_raw)))
            session.add(ClientKey(user_id=admin.id, name=f"g-{uuid.uuid4().hex[:6]}",
                                  key_hash=hash_token(client_raw), key_prefix="sk-lr-test",
                                  priority=KeyPriority.medium, privacy_mode=False))
            srv = Server(owner_id=admin.id, name=name, connect_mode=ConnectMode.direct,
                         engine_url=f"http://127.0.0.1:{engine_port}")
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            server_id = srv.id or 0
        bearer = {"authorization": f"Bearer {admin_raw}"}

        # Pre-state: a loopback engine the default posture dials. Discovery runs on a cadence
        # (`discovery_interval_s`), so waiting for the model to appear costs a poll interval for a
        # fact this test can ask for; the refresh route is the operator's own "discover now" button
        # and it returns the model count the catalog is built from.
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=20) as client:
            r = await client.post(f"/admin/api/v1/servers/{server_id}/refresh", headers=bearer)
            assert r.status_code == 200, r.text
            assert r.json()["model_count"] >= 1, r.text
            assert r.json()["routable"] is True, r.text
        assert advertised in await _listed(router_port, client_raw)
        first = await _completion(router_port, client_raw, advertised)
        assert first.status_code == 200, first.text
        assert first.json()["choices"][0]["message"]["content"] == "pong"

        # The switch move the deployment doc promises, through the route an operator's page posts to.
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=20) as client:
            r = await client.put("/admin/api/v1/settings", json={KEY: False}, headers=bearer)
            assert r.status_code == 200, r.text
        assert await _stored_flags(server_id) == (False, GUARD_PRIVATE_ENGINE_URLS)
        assert advertised not in await _listed(router_port, client_raw)
        refused = await _completion(router_port, client_raw, advertised)
        assert refused.status_code != 200, "a guard-forbidden engine still answered: #277's defect"
        # 503 `model_unavailable`, not 404: the guard takes the host out of rotation rather than
        # deleting the model row, and `docs/api.md` §4 orders those two refusals — a model whose
        # only host is disabled says "unavailable, retry later", a model hosted nowhere says 404.
        assert refused.status_code == 503, refused.text
        assert refused.json()["error"]["code"] == "model_unavailable"
        assert refused.headers["retry-after"]

        # The undo, and the promise about what the undo restores.
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}", timeout=20) as client:
            r = await client.put("/admin/api/v1/settings", json={KEY: True}, headers=bearer)
            assert r.status_code == 200, r.text
        assert await _stored_flags(server_id) == (True, None)
        assert advertised in await _listed(router_port, client_raw)
        again = await _completion(router_port, client_raw, advertised)
        assert again.status_code == 200, again.text
    finally:
        get_settings().allow_private_engine_urls = True
        router_server.should_exit = True
        engine_server.should_exit = True
        for task in (router_task, engine_task):
            try:
                await asyncio.wait_for(task, timeout=5)
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass


def test_a_tunnel_row_is_never_touched_even_aimed_at_loopback():
    """#283's reasoning, pinned as behaviour: the router dials nothing at a tunnel server's URL.

    The agent dials it, on the engine's own machine, so the router's SSRF posture says nothing about
    that row — stopping it would take a working server out of rotation to enforce a rule that does
    not apply to it.
    """
    _ensure_admin()
    sid = _server(f"g-tun-{uuid.uuid4().hex[:8]}", LOOPBACK, mode=ConnectMode.tunnel)

    async def _mint_token() -> None:
        async with get_session_factory()() as session:
            srv = await session.get(Server, sid)
            assert srv is not None
            srv.tunnel_token_hash = hash_token(generate_tunnel_token())
            session.add(srv)
            await session.commit()

    asyncio.run(_mint_token())

    report = _reconcile(on=False)
    assert report.stopped == [] and report.released == [] and report.held == []
    assert _flags(sid) == (True, None)
