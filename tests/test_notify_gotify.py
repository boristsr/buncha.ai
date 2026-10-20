"""#111: the Gotify provider + notification configurability.

The contract under test: the Gotify provider shapes catalog events into Gotify's
documented ``POST {url}/message`` shape (headline title, payload body, configured
priority, ``extras`` metadata for recipient-side filtering), re-reads its runtime
priority per send, and registers on the bus only when its env-only credentials are
present — never from Setting rows. The bus gates events: per-type enable flags and a
server-name allowlist for server-scoped events, while events without a server binding
(spikes, signups) and future catalog entries pass by default. Gotify failures stay
contained in the provider, like every other #110 isolation rule.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os

import httpx
from fastapi.testclient import TestClient
from sqlmodel import select

from llm_router import models
from llm_router.config import get_settings
from llm_router.db import get_engine, get_session_factory
from llm_router.main import app
from llm_router.models import User
from llm_router.notify import (
    NotificationManager,
    ServerStatusChanged,
    TrafficSpike,
    UserRegistrationPending,
)
from llm_router.notify.providers import GotifyProvider, maybe_register_gotify
from llm_router.security import hash_password
from llm_router.settings_runtime import RUNTIME_SETTINGS, reset_runtime_settings

ADMIN_USER = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["LLM_ROUTER_BOOTSTRAP_ADMIN_PASSWORD"]


# --------------------------------------------------------------------------- test scaffolding
class Capture:
    """A provider that records everything it receives."""

    def __init__(self, name: str = "capture") -> None:
        self.name = name
        self.events: list = []

    async def send(self, event) -> None:
        self.events.append(event)


class FutureEvent:
    """A catalog entry the router's gates do not know yet: gates must not swallow
    unknown events, but an event that *names* a server is still scoped by the
    generic allowlist."""

    def __init__(self, server_name: str | None = None) -> None:
        self._server_name = server_name

    @property
    def event_name(self) -> str:
        return "future_event"

    def payload(self) -> dict[str, object]:
        payload: dict[str, object] = {"detail": "some new event"}
        if self._server_name is not None:
            payload["server_name"] = self._server_name
        return payload

    def headline(self) -> str:
        return "A future event happens"


def _fresh_bus(monkeypatch) -> NotificationManager:
    """A fresh bus, wired as the process bus so module-level emit() feeds it."""
    manager = NotificationManager()
    monkeypatch.setattr("llm_router.notify.manager._MANAGER", manager)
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


def _mock_transport(status: int = 200) -> tuple[httpx.MockTransport, dict]:
    """An httpx transport that records the request Gotify would receive."""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = request.url
        seen["json"] = json.loads(request.content)
        return httpx.Response(status, json={"id": 1, "app": 1})

    return httpx.MockTransport(handler), seen


def _gotify(status: int = 200) -> tuple[GotifyProvider, dict]:
    transport, seen = _mock_transport(status)
    provider = GotifyProvider(url="http://gotify.test/", token="app-token-123", transport=transport)
    return provider, seen


def _status_event(name: str) -> ServerStatusChanged:
    return ServerStatusChanged(server_id=1, server_name=name, old_status="online", new_status="degraded")


def _spike_event() -> TrafficSpike:
    return TrafficSpike(window_s=60, requests=42, baseline_rpm=5.0, factor=3.0)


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


# --------------------------------------------------------------------------- Gotify delivery shape
def test_gotify_send_posts_the_documented_message_shape():
    provider, seen = _gotify()

    asyncio.run(provider.send(_status_event("alpha")))

    assert seen["method"] == "POST"
    assert seen["url"].path == "/message"
    assert seen["url"].params["token"] == "app-token-123"  # Gotify's documented auth style
    body = seen["json"]
    assert body["title"] == "Server 'alpha' online → degraded"  # headline
    assert "server_name=alpha" in body["message"] and "new_status=degraded" in body["message"]
    assert body["priority"] == get_settings().notify_gotify_priority
    # extras: the per-recipient targeting hook — event name + full payload, filterable Gotify-side
    assert body["extras"]["llm_router_event"] == "server_status_changed"
    assert body["extras"]["server_id"] == 1
    assert body["extras"]["new_status"] == "degraded"


def test_gotify_priority_is_re_read_per_send_so_runtime_edits_apply(monkeypatch):
    provider, seen = _gotify()

    with _settings(notify_gotify_priority=9):
        asyncio.run(provider.send(_spike_event()))
        assert seen["json"]["priority"] == 9
    asyncio.run(provider.send(_spike_event()))
    assert seen["json"]["priority"] == get_settings().notify_gotify_priority  # edit reverted live


# --------------------------------------------------------------------------- registration semantics
def test_gotify_registers_only_with_both_env_creds_and_is_idempotent(monkeypatch):
    bus = _fresh_bus(monkeypatch)

    with _settings(notify_gotify_url="", notify_gotify_token=""):
        assert maybe_register_gotify(bus) is False
    with _settings(notify_gotify_url="http://gotify.test", notify_gotify_token=""):
        assert maybe_register_gotify(bus) is False  # url alone is not enough
    with _settings(notify_gotify_url="http://gotify.test", notify_gotify_token="tok"):
        assert maybe_register_gotify(bus) is True
        assert maybe_register_gotify(bus) is True  # idempotent: no duplicate provider
    names = [p.name for p in bus.providers()]
    assert names.count("gotify") == 1
    assert "log" in names  # built-ins keep working


def test_gotify_activation_and_silencing_need_no_new_settings(monkeypatch):
    """Creds activate it; the #110 name-based disable list silences it again — the
    provider set is complete without any setting beyond notify_disabled_providers."""
    bus = _fresh_bus(monkeypatch)
    cap = Capture()
    bus.register(cap)
    provider, seen = _gotify()
    bus.register(provider)

    with _settings(notify_disabled_providers=["gotify"]):
        cap.events.clear()
        bus.emit(_status_event("alpha"))
        asyncio.run(bus.drain())
        assert seen == {}  # gotify silenced by name only
        assert len(cap.events) == 1  # the other providers keep receiving
    bus.emit(_status_event("beta"))
    asyncio.run(bus.drain())
    assert seen["json"]["extras"]["server_name"] == "beta"  # back on, nothing else changed


# --------------------------------------------------------------------------- event-type gating
def test_event_type_flags_gate_delivery_independently(monkeypatch):
    bus = _fresh_bus(monkeypatch)
    cap = Capture()
    bus.register(cap)

    with _settings(notify_status_enabled=False):
        cap.events.clear()
        bus.emit(_status_event("alpha"))
        bus.emit(_spike_event())
        bus.emit(UserRegistrationPending(username="newbie"))
        asyncio.run(bus.drain())
        assert [e.event_name for e in cap.events] == ["traffic_spike", "user_registration_pending"]

    with _settings(notify_signup_enabled=False):
        cap.events.clear()
        bus.emit(UserRegistrationPending(username="newbie"))
        bus.emit(_status_event("alpha"))
        asyncio.run(bus.drain())
        assert [e.event_name for e in cap.events] == ["server_status_changed"]

    with _settings(notify_spike_enabled=False):
        cap.events.clear()
        bus.emit(_spike_event())
        bus.emit(UserRegistrationPending(username="newbie"))
        asyncio.run(bus.drain())
        assert [e.event_name for e in cap.events] == ["user_registration_pending"]


def test_server_allowlist_scopes_only_server_bound_events(monkeypatch):
    bus = _fresh_bus(monkeypatch)
    cap = Capture()
    bus.register(cap)

    with _settings(notify_servers=["alpha"]):
        bus.emit(_status_event("alpha"))
        bus.emit(_status_event("beta"))
        bus.emit(_spike_event())  # not bound to one server: always passes
        bus.emit(UserRegistrationPending(username="newbie"))
        asyncio.run(bus.drain())
        names = [e.event_name for e in cap.events]
        assert names == ["server_status_changed", "traffic_spike", "user_registration_pending"]
        assert cap.events[0].server_name == "alpha"

    with _settings(notify_servers=[]):  # empty allowlist = every server (default)
        bus.emit(_status_event("beta"))
        asyncio.run(bus.drain())
        assert cap.events[-1].server_name == "beta"


def test_unknown_catalog_events_pass_the_gates_by_default(monkeypatch):
    bus = _fresh_bus(monkeypatch)
    cap = Capture()
    bus.register(cap)

    with _settings(notify_status_enabled=False, notify_servers=["alpha"]):
        bus.emit(FutureEvent())  # no server binding, no gate knows it: delivered
        bus.emit(FutureEvent("beta"))  # names a server: the generic allowlist scopes it
        asyncio.run(bus.drain())
        assert [e.event_name for e in cap.events] == ["future_event"]


# --------------------------------------------------------------------------- isolation + end-to-end
def test_gotify_failure_is_contained_and_counted(monkeypatch):
    bus = _fresh_bus(monkeypatch)
    cap = Capture()
    bus.register(cap)
    provider, _ = _gotify(status=500)
    bus.register(provider)

    bus.emit(_status_event("alpha"))
    asyncio.run(bus.drain())
    assert len(cap.events) == 1  # healthy providers still delivered
    assert bus.provider_errors == 1  # Gotify's 500 is counted, not swallowed
    bus.emit(_status_event("beta"))
    asyncio.run(bus.drain())
    assert len(cap.events) == 2  # a failing provider never wedges the bus


def test_bus_end_to_end_delivers_to_gotify(monkeypatch):
    bus = _fresh_bus(monkeypatch)
    provider, seen = _gotify()
    bus.register(provider)

    bus.emit(UserRegistrationPending(username="newbie"))
    delivered = asyncio.run(bus.drain())

    assert delivered == 1
    assert seen["json"]["title"] == "New signup awaiting approval: 'newbie'"
    assert seen["json"]["extras"] == {"llm_router_event": "user_registration_pending", "username": "newbie"}


# --------------------------------------------------------------------------- settings surface
def test_new_knobs_are_runtime_editable_and_secrets_stay_env_only():
    assert "notify_gotify_priority" in RUNTIME_SETTINGS
    assert "notify_status_enabled" in RUNTIME_SETTINGS
    assert "notify_signup_enabled" in RUNTIME_SETTINGS
    assert "notify_servers" in RUNTIME_SETTINGS
    # the #110 design rule: provider secrets never become Setting rows / admin API keys
    assert "notify_gotify_url" not in RUNTIME_SETTINGS
    assert "notify_gotify_token" not in RUNTIME_SETTINGS

    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        r = c.put("/admin/api/v1/settings", json={
            "notify_status_enabled": False,
            "notify_servers": "alpha, beta",  # comma string coerces to a name list
            "notify_gotify_priority": 8,
        })
        assert r.status_code == 200
        effective = r.json()["effective"]
        assert effective["notify_status_enabled"] is False
        assert effective["notify_servers"] == ["alpha", "beta"]
        assert effective["notify_gotify_priority"] == 8
        assert "notify_gotify_token" not in effective and "notify_gotify_url" not in effective

        page = c.get("/settings").text
        for key in ("notify_status_enabled", "notify_signup_enabled", "notify_servers", "notify_gotify_priority"):
            assert key in page  # the generic table renders the new knobs
        assert "notify_gotify_token" not in page  # and the secrets are nowhere on the page
    asyncio.run(reset_runtime_settings())  # overrides must not leak into later tests
