"""#110: the modular notification framework — event catalog, bus semantics, providers.

The framework-wide contract under test: status changes land on the bus exactly once per
real change from every status-mutating site (health setter, discovery recovery, tunnel
link); the enable/disable semantics (master switch + per-provider disable by name);
provider isolation; the storm guard and the bounded queue; the traffic-spike detector's
surge/floor/cooldown rules; a pending signup queuing a user_registration_pending event;
the notification settings being runtime-editable and visible on the Settings page; and
`test_providers` — the probe behind the Settings page's *Send a test* (#390), which skips
the bus entirely and has to report a skip, a disable and a failure as three different
answers rather than one silence.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import time
import uuid
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete
from sqlmodel import select

from buncha_ai import models, notify
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, RequestLog, Server, ServerStatus, User, utcnow
from buncha_ai.notify import (
    LoginStorm,
    ProbeNotification,
    ServerEditedByAdmin,
    ServerStatusChanged,
    TrafficSpike,
    UserRegistrationPending,
    notification_loop,
)
from buncha_ai.notify.detector import TrafficSpikeDetector, spike_cooldown_stats
from buncha_ai.notify.manager import NotificationManager
from buncha_ai.notify.providers import LogProvider
from buncha_ai.proxy import upstream_clients
from buncha_ai.proxy.discovery import discover_server, set_server_status
from buncha_ai.security import hash_password
from buncha_ai.settings_runtime import reset_runtime_settings
from buncha_ai.tunnel.endpoint import _set_status

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]


# --------------------------------------------------------------------------- test scaffolding
class Capture:
    """A provider that records everything it receives."""

    def __init__(self, name: str = "capture") -> None:
        self.name = name
        self.events: list = []

    async def send(self, event) -> None:
        self.events.append(event)


class Boom:
    """A provider that dies on every send — the isolation case."""

    name = "boom"

    async def send(self, event) -> None:
        raise RuntimeError("this provider is dead")


def _fresh_bus(monkeypatch) -> NotificationManager:
    """A fresh bus, wired as the process bus so module-level emit() feeds it."""
    manager = NotificationManager()
    monkeypatch.setattr("buncha_ai.notify.manager._MANAGER", manager)
    return manager


@contextlib.contextmanager
def _settings(**values):
    """Temporarily set Settings fields, restoring them after the block."""
    settings = get_settings()
    old = {key: getattr(settings, key) for key in values}
    for key, value in values.items():
        setattr(settings, key, value)
    try:
        yield
    finally:
        for key, value in old.items():
            setattr(settings, key, value)


def _ensure_tables() -> None:
    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)

    asyncio.run(_go())


def _seed_server(status: ServerStatus, *, engine_type: str | None = None) -> Server:
    name = f"notify-{uuid.uuid4().hex[:8]}"

    async def _go() -> Server:
        factory = get_session_factory()
        async with factory() as session:
            owner = User(username=f"own{uuid.uuid4().hex[:8]}", password_hash=hash_password("owner-pass-123"))
            session.add(owner)
            await session.commit()
            await session.refresh(owner)
            server = Server(
                owner_id=owner.id, name=name, connect_mode=ConnectMode.direct,
                engine_url="http://127.0.0.1:1", status=status, engine_type=engine_type,
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            return server

    return asyncio.run(_go())


def _status_event(name: str) -> ServerStatusChanged:
    return ServerStatusChanged(server_id=1, server_name=name, old_status="online", new_status="degraded")


def _ensure_admin() -> None:
    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                session.add(User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS), is_admin=True))
                await session.commit()

    asyncio.run(_go())


def _login(client: TestClient) -> None:
    client.get("/login")
    token = client.cookies.get("lr_csrf")
    assert client.post(
        "/login", data={"username": ADMIN_USER, "password": ADMIN_PASS, "csrf_token": token},
        follow_redirects=False,
    ).status_code == 303


# --------------------------------------------------------------------------- status events
def test_status_flip_lands_on_the_bus_once_per_real_change(monkeypatch):
    _ensure_tables()
    bus = _fresh_bus(monkeypatch)
    cap = Capture()
    bus.register(cap)
    server = _seed_server(ServerStatus.online)

    async def _go() -> int:
        await set_server_status(server.id, ServerStatus.degraded)
        await set_server_status(server.id, ServerStatus.degraded)  # same status: no event
        await set_server_status(server.id, ServerStatus.offline)
        return await bus.drain()

    assert asyncio.run(_go()) == 2  # only the two real transitions reached the bus
    assert cap.events == [
        ServerStatusChanged(server_id=server.id, server_name=server.name, old_status="online", new_status="degraded"),
        ServerStatusChanged(server_id=server.id, server_name=server.name, old_status="degraded", new_status="offline"),
    ]


def test_discovery_recovery_and_tunnel_link_changes_are_events(monkeypatch):
    _ensure_tables()
    bus = _fresh_bus(monkeypatch)
    cap = Capture()
    bus.register(cap)

    def fake_client(server, protocol=None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url="http://engine.invalid",
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"data": [{"id": "stub/recovery"}]})),
        )

    monkeypatch.setattr(upstream_clients, "build_client", fake_client)
    server = _seed_server(ServerStatus.degraded, engine_type="openai")

    async def _go() -> None:
        assert await discover_server(server.id) is True  # engine answers: back to online…
        assert await discover_server(server.id) is True  # …already online: no second event

    asyncio.run(_go())
    asyncio.run(bus.drain())
    assert cap.events == [
        ServerStatusChanged(server_id=server.id, server_name=server.name, old_status="degraded", new_status="online")
    ]

    async def _link() -> None:
        await _set_status(server.id, ServerStatus.offline)  # tunnel link down…
        await _set_status(server.id, ServerStatus.offline)  # …no repeat event

    asyncio.run(_link())
    asyncio.run(bus.drain())
    assert len(cap.events) == 2
    assert cap.events[1] == ServerStatusChanged(
        server_id=server.id, server_name=server.name, old_status="online", new_status="offline"
    )


# --------------------------------------------------------------------------- enable/disable semantics
def test_master_switch_stops_every_provider(monkeypatch):
    _ensure_tables()
    bus = _fresh_bus(monkeypatch)
    cap = Capture()
    bus.register(cap)
    server = _seed_server(ServerStatus.online)

    async def _go() -> int:
        await set_server_status(server.id, ServerStatus.degraded)
        await set_server_status(server.id, ServerStatus.offline)
        return await bus.drain()

    with _settings(notify_enabled=False):
        assert asyncio.run(_go()) == 0  # dropped at emit(): the bus never even queued
    assert cap.events == []


def test_providers_disable_independently_by_name(monkeypatch):
    bus = _fresh_bus(monkeypatch)
    quiet, loud = Capture("quiet"), Capture("loud")
    bus.register(quiet)
    bus.register(loud)

    with _settings(notify_disabled_providers=["quiet"]):
        bus.emit(_status_event("a"))
        asyncio.run(bus.drain())
    assert quiet.events == []  # the named provider is silenced…
    assert [e.server_name for e in loud.events] == ["a"]  # …the others keep receiving


def test_dead_provider_is_isolated_and_counted(monkeypatch):
    bus = _fresh_bus(monkeypatch)
    bus.register(Boom())
    cap = Capture()
    bus.register(cap)

    bus.emit(_status_event("flap"))
    asyncio.run(bus.drain())
    assert len(cap.events) == 1  # the healthy provider still received the event
    assert bus.provider_errors == 1  # the failure is counted, not swallowed


# --------------------------------------------------------------------------- the probe (#390)
class Misconfigured:
    """A provider configured wrong enough that `send` would log a reason and do nothing.

    That log-and-return is right for the bus — a provider that raises per event is worse than one
    that skips — and unreadable from outside it, which is the whole reason #390's button needs
    `probe`: ask afterwards whether it sent and the answer is silence, which a page would render as
    a success.
    """

    name = "misconfigured"

    def __init__(self, reason: str = "no app token is set") -> None:
        self.reason = reason
        self.sent: list = []

    def probe(self) -> str | None:
        return self.reason

    async def send(self, event) -> None:
        self.sent.append(event)


def _probe(bus: NotificationManager) -> dict[str, str]:
    """`provider name -> outcome`, the shape the Settings page renders."""
    outcomes = asyncio.run(bus.test_providers(ProbeNotification(actor_name="admin")))
    return dict(outcomes)


def test_the_probe_reports_a_skip_rather_than_a_send_that_did_nothing(monkeypatch):
    """A channel that would refuse to send has to answer *skipped*, because "sent" over a provider
    that never dialled is the exact lie this button exists to prevent (#390)."""
    bus = _fresh_bus(monkeypatch)
    quiet = Misconfigured()
    bus.register(quiet)

    outcomes = _probe(bus)

    assert outcomes["misconfigured"] == "skipped: no app token is set"
    assert quiet.sent == []  # the probe asked first, so it never called a provider that would skip
    assert bus.provider_errors == 0  # and a skip is a configuration fact, not a failure to count


def test_the_probe_names_why_a_provider_was_never_called(monkeypatch):
    """Both disable paths (#110) are answers an operator needs on the page, and neither is a lie
    about the channel being wired: the master switch is off, or this provider is named off."""
    bus = _fresh_bus(monkeypatch)
    bus.register(Capture("quiet"))

    with _settings(notify_enabled=False):
        outcomes = _probe(bus)
    assert outcomes["quiet"] == "disabled: notifications are off"

    with _settings(notify_disabled_providers=["quiet"]):
        outcomes = _probe(bus)
    assert outcomes["quiet"] == "disabled: turned off by name"
    assert outcomes["log"] == "sent"  # the other provider is still reached and still answers


def test_the_probe_reaches_a_provider_the_storm_guard_would_have_swallowed(monkeypatch):
    """The bus's guard caps *events per minute*; a probe is not an event and must not spend or be
    spent by it (#390). The failure the bypass prevents is the worst one to hit: testing your alerts
    during the storm that is supposed to send them, and reading nothing."""
    bus = _fresh_bus(monkeypatch)
    cap = Capture()
    bus.register(cap)

    with _settings(notify_rate_limit_per_min=1):
        for _ in range(3):
            bus.emit(_status_event("storm"))
        assert asyncio.run(bus.drain()) == 3  # all three processed…
        assert len(cap.events) == 1  # …and the guard swallowed two, exactly as designed
        outcomes = _probe(bus)

    assert outcomes["capture"] == "sent"  # the probe got through with the guard full
    assert len(cap.events) == 2


def test_a_provider_that_raises_is_reported_to_the_page_and_still_counted(monkeypatch):
    """`dispatch` logs a provider's failure and moves on; the probe hands the same text to the
    operator who asked, and counts it the same way (#110's isolation rule unchanged)."""
    bus = _fresh_bus(monkeypatch)
    bus.register(Boom())

    outcomes = _probe(bus)

    assert outcomes["boom"] == "failed: this provider is dead"
    assert bus.provider_errors == 1


def test_a_probe_event_carries_the_catalog_shape_a_real_one_would(monkeypatch):
    """The probe is a catalog event, not a hand-made dict: Gotify's provider reads its headline,
    body, priority and `extras` off these three methods, so an answer built on a shortcut would not
    be an answer about the real path (#390)."""
    bus = _fresh_bus(monkeypatch)
    cap = Capture()
    bus.register(cap)

    outcomes = _probe(bus)

    assert outcomes["capture"] == "sent"
    event = cap.events[0]
    assert event.event_name == "test_notification"
    assert event.payload() == {"actor_name": "admin", "probe": True}
    assert "admin" in event.headline()
    # No mute flag: the per-event switches (#111) gate what the bus emits, and a probe never goes
    # near the bus, so turning one off must not make the button report a channel as unreachable.
    assert event.event_name not in notify.manager._EVENT_FLAGS


# --------------------------------------------------------------------------- storm guards
def test_storm_guard_caps_dispatch_per_minute(monkeypatch):
    bus = _fresh_bus(monkeypatch)
    cap = Capture()
    bus.register(cap)

    with _settings(notify_rate_limit_per_min=2):
        for i in range(5):
            bus.emit(_status_event(f"srv{i}"))
        assert asyncio.run(bus.drain()) == 5  # the loop processed every event…
    assert len(cap.events) == 2  # …but only two deliveries' worth of quota
    assert bus.dropped_rate_limited == 3


def test_saturated_bus_drops_the_oldest_event(monkeypatch):
    with _settings(notify_queue_max=2):
        bus = _fresh_bus(monkeypatch)  # built under the new max so the queue is bounded to 2
        cap = Capture()
        bus.register(cap)
        events = [_status_event(f"srv{i}") for i in range(3)]
        for event in events:
            bus.emit(event)
        asyncio.run(bus.drain())
    assert cap.events == events[1:]  # the oldest queued event was evicted to admit the newest
    assert bus.dropped_overflow == 1


# --------------------------------------------------------------------------- catalog + log provider
def test_log_provider_accepts_every_catalog_event():
    events = [
        ServerStatusChanged(1, "srv", "online", "degraded"),
        TrafficSpike(window_s=60, requests=42, baseline_rpm=7.0, factor=3.0),
        UserRegistrationPending(username="pending-user"),
        LoginStorm(username="operator", failures=12, window_s=900),  # #244
        # #243 D: tells a server's owner that an administrator changed it, and what changed.
        ServerEditedByAdmin(
            server_id=1, server_name="srv", actor_name="operator",
            changes=["max concurrent 8 to 3", "hid 1 model(s): qwen-2-7b"],
        ),
    ]
    assert [e.event_name for e in events] == [
        "server_status_changed", "traffic_spike", "user_registration_pending", "login_storm",
        "server_edited_by_admin",
    ]
    assert all(isinstance(e.payload(), dict) and e.headline() for e in events)

    provider = LogProvider()

    async def _go() -> None:
        for event in events:  # the built-in provider renders all of them, none raise
            await provider.send(event)

    asyncio.run(_go())


# --------------------------------------------------------------------------- traffic-spike detector
def _clear_request_logs() -> None:
    """The spike window counts all RequestLog rows, so the detector tests start from a
    known slate (the test DB is session scratch; every other test seeds its own rows)."""

    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            await session.exec(delete(RequestLog))
            await session.commit()

    asyncio.run(_go())


def _seed_logs(count: int, age_s: int) -> None:
    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            for _ in range(count):
                session.add(RequestLog(
                    ts=utcnow() - timedelta(seconds=age_s), model_requested="notify/spike", status=200
                ))
            await session.commit()

    asyncio.run(_go())


def test_traffic_spike_detector_fires_once_on_a_surge(monkeypatch):
    _ensure_tables()
    _clear_request_logs()
    bus = _fresh_bus(monkeypatch)
    cap = Capture()
    bus.register(cap)
    detector = TrafficSpikeDetector(bus)

    async def _tick() -> None:
        await detector.tick()
        await bus.drain()

    asyncio.run(_tick())  # quiet window → recorded as the baseline (0 requests)
    _seed_logs(30, 5)  # sudden 30 requests inside the current 60 s window
    asyncio.run(_tick())  # 30 vs baseline 0, above the absolute floor → spike
    asyncio.run(_tick())  # the rate is unchanged, so the baseline has caught up: not a surge again
    assert len(cap.events) == 1
    spike = cap.events[0]
    assert isinstance(spike, TrafficSpike)
    assert (spike.requests, spike.window_s) == (30, 60)
    # "No second alert" and "the window stopped a second alert" are different facts, and this run is
    # the first one (#718's counters exist to tell them apart: a surge the baseline swallowed is not
    # a surge the cooldown suppressed).
    assert (detector.alerts_fired, detector.alerts_suppressed) == (1, 0)


def test_the_spike_window_counts_the_alerts_it_suppressed(monkeypatch):
    """#718's instrument for `notify_spike_cooldown_s`: what the throttle prevented.

    A suppressed alert is a notification that was *not* sent, so there is no ledger row to query and
    the process is the only place the fact survives. The detector counts the ticks where the surge was
    real and only the cooldown stood between it and an alert, and reports `None`-shaped absence when
    no detector ran at all — a tick the event switch skipped is not a tick the window was consulted
    on, and must not read as "the window suppressed nothing" (#66).
    """
    _ensure_tables()
    _clear_request_logs()
    bus = _fresh_bus(monkeypatch)
    cap = Capture()
    bus.register(cap)
    detector = TrafficSpikeDetector(bus)

    async def _tick() -> None:
        await detector.tick()
        await bus.drain()

    asyncio.run(_tick())      # baseline
    _seed_logs(30, 5)
    asyncio.run(_tick())      # fires
    _seed_logs(45, 5)         # the surge is still rising: 75 rpm against a 15 rpm baseline
    asyncio.run(_tick())      # a real surge again, and the window is what stops the second alert
    assert (detector.alerts_fired, detector.alerts_suppressed) == (1, 1)
    assert detector.ticks == 3
    stats = detector.cooldown_stats()
    assert stats["alerts_suppressed"] == 1 and stats["alerts_fired"] == 1
    assert stats["hold_remaining_s"] > 0, "the window is still holding at this instant"
    assert datetime.fromisoformat(stats["since"]) <= utcnow(), (
        "the stamp says when this process began counting, so a figure spanning a restart reads as "
        "that restart's share")
    assert spike_cooldown_stats() == stats, "the cooldown report reads this detector's tally"

    with _settings(notify_spike_enabled=False):
        asyncio.run(_tick())
    assert detector.ticks == 3, "a tick the event switch skipped was never a tick on the window"


def test_spike_needs_both_the_absolute_floor_and_the_relative_factor(monkeypatch):
    _ensure_tables()
    _clear_request_logs()
    bus = _fresh_bus(monkeypatch)
    cap = Capture()
    bus.register(cap)
    detector = TrafficSpikeDetector(bus)

    async def _tick() -> None:
        await detector.tick()
        await bus.drain()

    asyncio.run(_tick())  # baseline 0
    _seed_logs(15, 5)  # a 15-request window: over factor, but under the 20-rpm floor…
    asyncio.run(_tick())
    assert cap.events == []  # …so quiet instances never alert

    with _settings(notify_spike_enabled=False):
        _seed_logs(60, 4)  # now over the floor, but the detector itself is switched off
        asyncio.run(_tick())
    assert cap.events == []


def test_the_floor_is_a_per_minute_rate_whatever_the_window(monkeypatch):
    """#235: widening the window steadies the reading instead of quietly softening the floor.

    60 rows inside a 300 s window is 12 requests per minute, so a 20 rpm floor must not alert
    on it. The old comparison tested the raw window count against `notify_spike_min_rpm`, so a
    deliberately widened window became exactly `window / 60` times more permissive than the
    setting's name promises — and the event's `baseline_rpm` reported a per-window count as a
    per-minute rate. The same settings still alert once the traffic really is above the floor.
    """
    _ensure_tables()
    _clear_request_logs()
    bus = _fresh_bus(monkeypatch)
    cap = Capture()
    bus.register(cap)
    detector = TrafficSpikeDetector(bus)

    async def _tick() -> None:
        await detector.tick()
        await bus.drain()

    with _settings(notify_spike_window_s=300, notify_spike_cooldown_s=0):
        asyncio.run(_tick())  # quiet window → baseline 0/min
        _seed_logs(60, 5)     # 60 rows over 300 s = 12 rpm, under the 20 rpm floor
        asyncio.run(_tick())
        assert cap.events == []  # this is what used to alert

        _clear_request_logs()
        _seed_logs(120, 5)    # 120 rows over the same window = 24 rpm: genuinely a spike
        asyncio.run(_tick())
        assert len(cap.events) == 1
        spike = cap.events[0]
        # The event still carries the raw count, which is truthful beside the window length.
        assert (spike.requests, spike.window_s) == (120, 300)


def test_a_runtime_window_change_leaves_the_baseline_on_one_scale(monkeypatch):
    """#235: the baseline deque holds rates, not raw counts, because it outlives a settings edit.

    `_history` is 15 windows held in memory, so counts taken over a 300 s window would be
    averaged and then read as a per-minute baseline after the operator shortens the window —
    a comparison wrong for up to fifteen windows after the edit. Normalising where the window
    is appended, rather than only where it is compared, is what makes the history safe.
    """
    _ensure_tables()
    _clear_request_logs()
    bus = _fresh_bus(monkeypatch)
    cap = Capture()
    bus.register(cap)
    detector = TrafficSpikeDetector(bus)

    async def _tick() -> None:
        await detector.tick()
        await bus.drain()

    with _settings(notify_spike_window_s=300, notify_spike_cooldown_s=0):
        asyncio.run(_tick())   # quiet → 0/min recorded as the baseline
        _seed_logs(150, 5)     # 150 rows over 300 s = 30 rpm, over the floor → spike
        asyncio.run(_tick())
        assert len(cap.events) == 1
        assert cap.events[0].baseline_rpm == 0.0  # nothing earlier to compare against
        _clear_request_logs()

    with _settings(notify_spike_window_s=60, notify_spike_cooldown_s=0):
        _seed_logs(90, 5)      # 90 rows over the new 60 s window = 90 rpm
        asyncio.run(_tick())
        assert len(cap.events) == 2
        spike = cap.events[1]
        # The carried baseline is the mean of 0/min and 30/min — not of 0 and 150 raw rows,
        # which would have demanded 225 rpm and alerted nothing.
        assert spike.baseline_rpm == 15.0
        assert (spike.requests, spike.window_s) == (90, 60)


# --------------------------------------------------------------------------- signup event
@pytest.mark.slow  # long set (#354): >= 1 s measured
def test_pending_signup_queues_a_registration_event(monkeypatch):
    bus = _fresh_bus(monkeypatch)
    cap = Capture()
    bus.register(cap)
    username = f"pend{uuid.uuid4().hex[:8]}"

    with TestClient(app) as c:
        c.get("/signup")
        token = c.cookies.get("lr_csrf")
        r = c.post(
            "/signup",
            data={"username": username, "password": "passw0rd123", "code": "",
                  "email": f"{username}@example.com", "csrf_token": token},
            follow_redirects=False,
        )
        assert r.status_code == 303  # §10.4: parked for approval
        deadline = time.monotonic() + 3
        while not cap.events and time.monotonic() < deadline:
            time.sleep(0.05)  # the app's bus loop dispatches on its own thread
    assert cap.events == [UserRegistrationPending(username=username)]


# --------------------------------------------------------------------------- bus loop
@pytest.mark.slow  # long set (#354): >= 1 s measured
def test_bus_loop_delivers_queued_events(monkeypatch):
    bus = _fresh_bus(monkeypatch)
    cap = Capture()
    bus.register(cap)

    async def _go() -> list:
        task = asyncio.create_task(notification_loop())
        notify.emit(_status_event("looped"))  # the module-level emitter path, via get_manager()
        for _ in range(60):
            if cap.events:
                break
            await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return cap.events

    assert [e.server_name for e in asyncio.run(_go())] == ["looped"]


# --------------------------------------------------------------------------- settings surface
def test_notification_settings_are_runtime_editable_and_on_the_page():
    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        r = c.put("/admin/api/v1/settings", json={
            "notify_enabled": False,
            "notify_disabled_providers": "log, gotify",  # comma string coerces to a name list
            "notify_spike_factor": 8,
        })
        assert r.status_code == 200
        effective = r.json()["effective"]
        assert effective["notify_enabled"] is False
        assert effective["notify_disabled_providers"] == ["log", "gotify"]
        assert effective["notify_spike_factor"] == 8.0

        page = c.get("/settings").text
        for key in ("notify_enabled", "notify_disabled_providers", "notify_rate_limit_per_min", "notify_spike_min_rpm"):
            assert key in page  # the generic table renders every notify knob
    asyncio.run(reset_runtime_settings())  # overrides must not leak into later tests
