"""#111: the Gotify provider + notification configurability.

The contract under test: the Gotify provider shapes catalog events into Gotify's
documented ``POST {url}/message`` shape (headline title, payload body, configured
priority, ``extras`` metadata for recipient-side filtering), and re-reads its URL, token
and priority per send — the URL and token became runtime settings with #325, so a value
saved on the Settings page takes effect on the next event. The provider is always on the
bus and skips an event with one named line while either half is empty, which is what
#111's boot-time check used to achieve by not registering at all. The bus gates events:
per-type enable flags and a server-name allowlist for server-scoped events, while events
without a server binding (spikes, signups) and future catalog entries pass by default.
Gotify failures stay contained in the provider, like every other #110 isolation rule.

#390 added the two halves an operator can act on. `gotify_url_problems` names the URL shapes that
save cleanly and deliver nothing — above all `https://host/#/applications`, the address Gotify's own
application screen shows, which #325's write-time guard does not refuse because that guard asks about
the token reaching the log, not about the request arriving. `GotifyProvider.probe` states the same
skip reasons `send` acts on, so the Settings page's *Send a test* can report `skipped` for a channel
that would never have dialled, instead of reading `send`'s silent log-and-return as a success.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import select
from structlog.testing import capture_logs

from llm_router import models
from llm_router.config import get_settings
from llm_router.db import get_engine, get_session_factory
from llm_router.logging_config import configure_logging
from llm_router.main import app
from llm_router.models import User
from llm_router.notify import (
    NotificationManager,
    ServerStatusChanged,
    TrafficSpike,
    UserRegistrationPending,
)
from llm_router.notify.providers import (
    GotifyProvider,
    gotify_setup,
    gotify_url_problems,
    maybe_register_gotify,
    reset_gotify_skip_log,
)
from llm_router.security import hash_password
from llm_router.settings_runtime import (
    MASK_SENTINEL,
    RUNTIME_SETTINGS,
    reset_runtime_settings,
    stored_credential,
)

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
        seen["headers"] = request.headers
        seen["json"] = json.loads(request.content)
        return httpx.Response(status, json={"id": 1, "app": 1})

    return httpx.MockTransport(handler), seen


def _gotify(status: int = 200) -> tuple[GotifyProvider, dict]:
    """A provider wired to a fake Gotify.

    It takes no credentials of its own (#325): the URL and the token are read from the live
    settings on every send, which is the whole point of making them runtime settings.
    """
    transport, seen = _mock_transport(status)
    return GotifyProvider(transport=transport), seen


@contextlib.contextmanager
def _gotify_configured(url: str = "http://gotify.test", token: str = "app-token-123"):
    """Settings as a configured deployment leaves them: URL plaintext, token as its stored row.

    The token goes through `stored_credential`, so a send exercises the real decrypt path rather
    than a plaintext shortcut. The skip-log cooldown is cleared on both sides: a skip reason that
    has already spoken once in this process would otherwise stay silent for every later test.
    """
    reset_gotify_skip_log()
    with _settings(
        notify_gotify_url=url,
        notify_gotify_token=stored_credential("notify_gotify_token", token),
    ):
        yield
    reset_gotify_skip_log()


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

    with _gotify_configured(url="http://gotify.test/"):
        asyncio.run(provider.send(_status_event("alpha")))

    assert seen["method"] == "POST"
    assert seen["url"].path == "/message"
    assert not seen["url"].params, "no credential in the URL: it is query-visible in the log (#274)"
    assert seen["headers"]["x-gotify-key"] == "app-token-123"  # Gotify's other documented auth form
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

    with _gotify_configured():
        with _settings(notify_gotify_priority=9):
            asyncio.run(provider.send(_spike_event()))
            assert seen["json"]["priority"] == 9
        asyncio.run(provider.send(_spike_event()))
        assert seen["json"]["priority"] == get_settings().notify_gotify_priority  # edit reverted live


def test_gotify_url_and_token_are_re_read_per_send_so_a_page_edit_applies(monkeypatch):
    """#325's whole point: neither half is captured at construction or at registration.

    The fake Gotify answers whichever URL is live when the event is delivered, so a value typed on
    the Settings page reaches the next event without a restart, and a cleared half stops delivery
    instead of posting to the server it was pointed at before.
    """
    provider, seen = _gotify()

    with _gotify_configured(url="http://first.test"):
        asyncio.run(provider.send(_status_event("alpha")))
        assert seen["url"].host == "first.test"

        with _settings(notify_gotify_url="http://second.test"):
            asyncio.run(provider.send(_status_event("alpha")))
            assert seen["url"].host == "second.test", "a saved URL applies to the next event"

        with _settings(notify_gotify_token=""):
            with capture_logs() as events:
                asyncio.run(provider.send(_status_event("alpha")))
            assert seen["url"].host == "second.test", "the cleared half posted nothing"
            skips = [e for e in events if e.get("event") == "gotify_not_configured"]
            assert [e["reason"] for e in skips] == ["no app token is set"]


# --------------------------------------------------------------------------- registration semantics
def test_gotify_is_always_on_the_bus_and_needs_no_credentials_to_join(monkeypatch):
    """#325 replaces the boot-time credential check with an unconditional register.

    Registering only when both env halves were present is what made the page useless: a provider
    that is not on the bus cannot hear an event saved later. So registration answers "the provider
    is on the bus" for every credential state, and a half-configured provider skips deliveries
    rather than failing them.
    """
    bus = _fresh_bus(monkeypatch)

    with _settings(notify_gotify_url="", notify_gotify_token=""):
        assert maybe_register_gotify(bus) is True
        assert maybe_register_gotify(bus) is True  # idempotent: no duplicate provider
    names = [p.name for p in bus.providers()]
    assert names.count("gotify") == 1
    assert "log" in names  # built-ins keep working

    reset_gotify_skip_log()
    with _settings(notify_gotify_url="", notify_gotify_token=""):
        bus.emit(_status_event("alpha"))
        with capture_logs() as events:
            processed = asyncio.run(bus.drain())
        skipped = [e for e in events if e.get("event") == "gotify_not_configured"]
        assert [e["reason"] for e in skipped] == ["no URL is set"]
        assert processed == 1 and bus.provider_errors == 0, "a skip is not a failed delivery"
    reset_gotify_skip_log()


def test_gotify_activation_and_silencing_need_no_new_settings(monkeypatch):
    """Configuring the two halves activates it (#325); the #110 name-based disable list silences
    it again — the provider set is complete without any setting beyond notify_disabled_providers."""
    bus = _fresh_bus(monkeypatch)
    cap = Capture()
    bus.register(cap)
    provider, seen = _gotify()
    bus.register(provider)

    with _gotify_configured():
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

    with _gotify_configured():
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

    with _gotify_configured():
        bus.emit(UserRegistrationPending(username="newbie"))
        delivered = asyncio.run(bus.drain())

    assert delivered == 1
    assert seen["json"]["title"] == "New signup awaiting approval: 'newbie'"
    assert seen["json"]["extras"] == {"llm_router_event": "user_registration_pending", "username": "newbie"}


# --------------------------------------------------------------------------- settings surface
def test_new_knobs_are_runtime_editable_and_the_token_never_reads_back():
    """#111's knobs, and #325's amendment to the secret rule.

    The priority, the gates and the allowlist stay runtime-editable as before. Gotify's URL and
    token moved from env-only to runtime rows — that is what makes the page able to point alerts at
    a server — and the token is the one runtime key that carries a credential, so it reads back as a
    marker rather than as a value on both surfaces.
    """
    assert "notify_gotify_priority" in RUNTIME_SETTINGS
    assert "notify_status_enabled" in RUNTIME_SETTINGS
    assert "notify_signup_enabled" in RUNTIME_SETTINGS
    assert "notify_servers" in RUNTIME_SETTINGS
    assert "notify_gotify_url" in RUNTIME_SETTINGS
    assert "notify_gotify_token" in RUNTIME_SETTINGS

    _ensure_admin()
    with TestClient(app) as c:
        _login(c)
        r = c.put("/admin/api/v1/settings", json={
            "notify_status_enabled": False,
            "notify_servers": "alpha, beta",  # comma string coerces to a name list
            "notify_gotify_priority": 8,
            "notify_gotify_url": "http://gotify.example:8080",
        })
        assert r.status_code == 200
        effective = r.json()["effective"]
        assert effective["notify_status_enabled"] is False
        assert effective["notify_servers"] == ["alpha", "beta"]
        assert effective["notify_gotify_priority"] == 8
        assert effective["notify_gotify_url"] == "http://gotify.example:8080"
        assert r.json()["masked_keys"] == ["notify_gotify_token"]
        assert effective["notify_gotify_token"] == "", "unset reads as unset, not as a fake value"

        r = c.put("/admin/api/v1/settings", json={"notify_gotify_token": "app-token-123"})
        assert r.status_code == 200
        body = r.json()
        assert body["effective"]["notify_gotify_token"] == MASK_SENTINEL
        assert body["overrides"]["notify_gotify_token"] == MASK_SENTINEL
        assert MASK_SENTINEL not in str(body["defaults"]["notify_gotify_token"])
        assert "app-token-123" not in r.text

        page = c.get("/settings").text
        for key in ("notify_status_enabled", "notify_signup_enabled", "notify_servers",
                    "notify_gotify_priority", "notify_gotify_url", "notify_gotify_token"):
            assert key in page  # the generic table renders the knobs and the secret control
        assert "app-token-123" not in page  # and the value is nowhere on the page
    asyncio.run(reset_runtime_settings())  # overrides must not leak into later tests


# --------------------------------------------------------------------------- the token never reaches the log (#274)
class _LineCapture(logging.Handler):
    """Records what a stdlib logger actually writes — a level assertion is not proof."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


async def _query_token_request(url: str, token: str) -> httpx.Response:
    """The pre-#274 request shape: the app token as ``?token=``, as Gotify documents.

    Kept here rather than deleted so the leak is *measured* in both states — printed while the
    request-line logger is at INFO, and not printed once `configure_logging()` holds it at WARNING.
    """
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"id": 1}))
    ) as client:
        return await client.post(url, params={"token": token}, json={})


def test_a_failed_send_logs_the_status_and_not_the_token(monkeypatch):
    """#274's evidence line, reproduced and then refused.

    Measured against a fake Gotify answering 401, the router wrote:

        {"provider": "gotify", "error": "Client error '401 Unauthorized' for url
         'http://127.0.0.1:8152/message?token=gotify-app-token-ZQxk7' …",
         "event": "notify_provider_error"}

    `raise_for_status()` puts the full request URL in its message and the bus logs that message
    verbatim, so a Gotify outage — the very moment an operator opens the log — printed the token.
    """
    bus = _fresh_bus(monkeypatch)
    bus.register(Capture())
    provider, _seen = _gotify(status=401)
    bus.register(provider)

    with _gotify_configured():
        bus.emit(_status_event("alpha"))
        with capture_logs() as events:
            asyncio.run(bus.drain())

        errs = [e for e in events if e.get("event") == "notify_provider_error"]
        assert len(errs) == 1, [e.get("event") for e in events]
        assert bus.provider_errors == 1, "the failure is still counted, only its text changed"
        rendered = json.dumps(errs[0])
        assert "app-token-123" not in rendered, rendered
        assert "token=" not in rendered, rendered
        assert "401" in errs[0]["error"], errs[0]["error"]
        assert "gotify.test/message" in errs[0]["error"], "which host failed is still worth knowing"

        with pytest.raises(httpx.HTTPStatusError) as caught:  # same class as raise_for_status()
            asyncio.run(provider.send(_status_event("alpha")))
        assert "app-token-123" not in str(caught.value)
        assert caught.value.response.status_code == 401


def test_the_token_is_never_printed_on_a_successful_send(monkeypatch):
    """The quieter half of the leak: httpx logs every request line, including a 200's.

    #275's companion pass caught the same logger printing an engine URL's password on a
    `200 OK`, which is why quieting it is the shared fix rather than a Gotify-only one. Asserted
    against the request-line logger itself, with a handler attached, so the proof is that nothing
    was written rather than that a level reads a certain number.
    """
    logger = logging.getLogger("httpx")
    handler = _LineCapture()
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)  # what production effectively is: root is INFO
    provider, _seen = _gotify(status=200)

    try:
        asyncio.run(_query_token_request("http://gotify.test/message", "app-token-123"))
        leaked = [line for line in handler.lines if "app-token-123" in line]
        assert leaked, "the old URL shape must print the token while the logger is at INFO"

        handler.lines.clear()
        configure_logging("INFO")  # the lifespan's call, which is what quiets it
        asyncio.run(_query_token_request("http://gotify.test/message", "app-token-123"))
        assert not [line for line in handler.lines if "app-token-123" in line], handler.lines

        handler.lines.clear()
        with _gotify_configured():
            asyncio.run(provider.send(_status_event("alpha")))  # the shipped header form
        assert handler.lines == [], handler.lines
    finally:
        logger.removeHandler(handler)
        # Deliberately not restored to INFO/NOTSET: WARNING is the state the router runs with, and
        # leaving it here keeps a credential-shaped test value from reaching the report stream.
        logger.setLevel(logging.WARNING)


# --------------------------------------------------------------------------- #390: the URL that saves and delivers nothing
def test_the_address_gotify_shows_its_operator_is_named_rather_than_saved_quietly():
    """The measurement that opened the ticket: Gotify's application screen displays the address of
    the application's **web page**, `https://host/#/applications`, and pasting it saves cleanly.

    #325's write-time guard is not in the way, because it asks a different question — whether the app
    token could reach the request-line log — so the shape that arrives is unguarded. A fragment is
    not a path: appending `/message` leaves the request at the web root, so every notification ends
    as `Gotify answered 404 Not Found for https://host/`. The refusal is not the fix (the operator's
    address is theirs to fix), so this is the reporting half, and it has to name the address that
    *would* deliver rather than describe the problem in the abstract.
    """
    problems = gotify_url_problems("https://gotify.test/#/applications")
    assert len(problems) == 1
    assert "ends in the fragment" in problems[0] and "#/applications" in problems[0]
    assert "https://gotify.test" in problems[0]  # the fix, not just the fault

    # An address that works produces no sentence at all — including one with a path or a port, which
    # a naive "is there anything after the host" test would wrongly flag.
    for good in ("http://gotify.test", "https://gotify.test:8080", "https://gotify.test/base",
                 "https://gotify.test:8080/gotify"):
        assert gotify_url_problems(good) == (), good

    # A query string is refused at the write (#325), so only an environment value can still carry
    # one. It is reported rather than assumed safe, because the provider strips it and the operator
    # would read a working URL out of a value that is not what gets dialled.
    problems = gotify_url_problems("https://gotify.test/?token=abc")
    assert any("query string" in p for p in problems)
    assert "https://gotify.test" in problems[0]

    # The two remaining shapes cannot be saved either, but an environment default is not validated at
    # all, so a deployment can boot with them and every send go nowhere.
    assert gotify_url_problems("gotify.test") != ()  # no scheme
    assert gotify_url_problems("https://") != ()  # no host
    assert gotify_url_problems("") != ()  # and blank is "not configured", not "mis-pointed"


def test_the_provider_probes_the_same_setup_its_send_uses():
    """`send` answers its three skip reasons by logging them; `probe` hands the same answer to the
    Settings page's *Send a test* (#390), so the two can never disagree about a channel.

    The agreement is the whole point of the seam. A button that called `send` and inferred success
    from it not raising would report a healthy channel for a URL with no token in it — which is the
    misreport this ticket exists to prevent — so the provider has to be able to say what it would do
    before it is asked to do it.
    """
    provider, _seen = _gotify()

    with _settings(notify_gotify_url="", notify_gotify_token=None):
        assert provider.probe() == "no URL is set"

    with _gotify_configured():
        assert provider.probe() is None  # configured: `send` would really dial

    with _settings(notify_gotify_url="https://gotify.test", notify_gotify_token=None):
        assert provider.probe() == "no app token is set"
        # Not a parallel implementation: the probe reads the very setup `send` computes, so the page
        # and the bus cannot drift apart about whether a channel is configured.
        assert provider.probe() == gotify_setup(get_settings()).skip

    # The probe reads live settings per call, exactly as `send` does (#325): a URL saved on the page
    # changes the answer for the next probe, with no restart and no cached state to invalidate.
    with _settings(notify_gotify_url="", notify_gotify_token=None):
        assert provider.probe() == "no URL is set"
        with _gotify_configured():
            assert provider.probe() is None
        assert provider.probe() == "no URL is set"


def test_a_send_that_would_skip_leaves_the_same_record_the_probe_promised(monkeypatch):
    """The skip the page reports is the skip the log writes — one reason, named the same way in both
    places, so an operator reading either gets the same diagnosis (#390)."""
    provider, seen = _gotify()
    bus = _fresh_bus(monkeypatch)
    bus.register(provider)
    reset_gotify_skip_log()

    with _settings(notify_gotify_url="https://gotify.test", notify_gotify_token=None):
        reason = provider.probe()
        with capture_logs() as logs:
            bus.emit(_status_event("alpha"))
            asyncio.run(bus.drain())
        reset_gotify_skip_log()

    assert reason == "no app token is set"
    skips = [e for e in logs if e["event"] == "gotify_not_configured"]
    assert skips and skips[0]["reason"] == reason
    assert seen == {}  # nothing left the process, in either path

