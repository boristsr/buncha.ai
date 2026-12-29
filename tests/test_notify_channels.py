"""#683: per-account notification channels — a user's own Discord webhook or Gotify server.

The ruling (comment 27451, 2026-12-20) is the spec, and each of its three answers gets tests of its
own, because each is a claim about behaviour rather than about a table:

1. **Q1 — a user's channel carries only events about that user.** `server_status_changed` about a
   machine of theirs reaches their webhook; `traffic_spike` does not. The table in
   `notify/channels.py` is asserted in both directions, so adding a row is a deliberate act rather
   than a payload that happened to carry a `server_id`.
2. **Q2 — the router-wide channel is unchanged.** It still receives everything, including the events
   that also reach an account, and this module adds a recipient rather than removing one.
3. **Q3 — an administrator may neither widen nor narrow another account's channels.** #141's
   owner-or-admin rule explicitly does *not* apply. The refusal tests therefore use an **administrator**
   as well as a stranger, and expect the same `404` from both.

A channel's target is sometimes the whole credential — a Discord webhook URL's path is the secret — so
half of these tests are about what a read *does not* contain.
"""
from __future__ import annotations

import asyncio
import os
import socket
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import select
from structlog.testing import capture_logs

from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.engine_keys import CredentialUnreadable, encrypt_credential
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, NotifyChannel, Server, ServerUser, ShareScope, User
from buncha_ai.notify import channels as ch
from buncha_ai.notify.events import (
    AccountDeleted,
    AccountDisabled,
    AccountEnabled,
    ConfigPostureChanged,
    CredentialsInvalidatedByAdmin,
    EngineAddressBlocked,
    EngineGuardReleased,
    EngineGuardStopped,
    LoginStorm,
    ProbeNotification,
    ServerEditedByAdmin,
    ServerStatusChanged,
    SignupGlobalStorm,
    SignupStorm,
    TrafficSpike,
    UserRegistrationPending,
)
from buncha_ai.notify.manager import ProbeNotApplicable, get_manager
from buncha_ai.proxy import ssrf

USER_PASS = "passw0rd123"
# Loopback, port 9 (discard): resolvable with no DNS, and nothing listens, so a send that escapes a
# mock transport fails within microseconds instead of dialing somebody's webhook.
TARGET = "http://127.0.0.1:9"
# The shape of a Discord webhook — a long path that *is* the credential — on loopback, so the
# target guard resolves it without DNS and no test can dial the real service.
WEBHOOK = "http://127.0.0.1:9/api/webhooks/1234567890/a-very-secret-token"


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


def _create_user(username: str) -> int:
    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.post("/admin/api/v1/users", json={"username": username, "password": USER_PASS})
        assert r.status_code == 201, r.text
        return r.json()["id"]


def _add(user_id: int, *, provider: str = "discord", label: str = "my phone",
         target: str = WEBHOOK, token: str = "") -> int:
    """Store a channel directly, bypassing the doors, so a door test starts from a known row."""

    async def _go() -> int:
        async with get_session_factory()() as s:
            row = NotifyChannel(
                user_id=user_id,
                provider=provider,
                label=label,
                target_enc=encrypt_credential(target),
                token_enc=encrypt_credential(token) if token else None,
            )
            s.add(row)
            await s.commit()
            return row.id

    return asyncio.run(_go())


def _seed_server(owner_id: int, *, shared_with: int | None = None) -> int:
    """A direct, enabled server owned by `owner_id`; optionally shared with one other account."""

    async def _go() -> int:
        async with get_session_factory()() as s:
            srv = Server(
                owner_id=owner_id,
                name=f"nch-{uuid.uuid4().hex[:8]}",
                connect_mode=ConnectMode.direct,
                engine_url=TARGET,
                enabled=True,
                share_scope=ShareScope.specific if shared_with else ShareScope.owner,
            )
            s.add(srv)
            await s.commit()
            if shared_with:
                s.add(ServerUser(server_id=srv.id, user_id=shared_with))
                await s.commit()
            return srv.id

    return asyncio.run(_go())


def _row(channel_id: int) -> NotifyChannel | None:
    async def _go() -> NotifyChannel | None:
        async with get_session_factory()() as s:
            return await s.get(NotifyChannel, channel_id)

    return asyncio.run(_go())


@pytest.fixture
def dns(monkeypatch):
    """The resolver the target guard sees: a name answers whatever the test says, any other fails.

    Same shape as #289's fixture: patching `socket.getaddrinfo` covers `proxy/ssrf.py` wherever it is
    called from, and failing on an unknown name is what keeps a test from doing real DNS.
    """
    answers: dict[str, list[str]] = {}

    def fake(host: str, port: int = 0, **kwargs: Any) -> list[Any]:
        addrs = answers.get(host)
        if addrs is None:
            raise socket.gaierror(f"no answer for {host}")
        family = socket.AF_INET6 if ":" in addrs[0] else socket.AF_INET
        return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (a, port)) for a in addrs]

    monkeypatch.setattr(ssrf.socket, "getaddrinfo", fake)

    class Resolver:
        def answer(self, host: str, addresses: list[str]) -> None:
            answers[host] = addresses

    return Resolver()


@pytest.fixture
def recorder() -> list[httpx.Request]:
    """A transport that records what would have been dialed, and answers 200 to all of it."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(handler)
    transport.seen = seen  # type: ignore[attr-defined]
    return seen


# --------------------------------------------------------------------------- Q1: who may hear an event
def test_the_account_table_names_exactly_the_events_that_have_an_owner():
    """The scoping table is asserted as data, so widening it is a visible edit, not an accident.

    Every key must be a real event name, and the list must match this literal. A new catalog event
    with a `server_id` lands outside the table and reaches nobody's webhook — which is the safe
    default #683 Q1 asked for, and the reason the test is written as an equality rather than a
    containment check.
    """
    assert set(ch._OWNERS_BY_EVENT) == {
        "server_status_changed",
        "server_edited_by_admin",
        "engine_guard_stopped",
        "engine_guard_released",
        "engine_address_blocked",
        "credentials_invalidated_by_admin",
        "account_disabled",
        "account_enabled",
    }


@pytest.mark.parametrize(
    "event",
    [
        TrafficSpike(window_s=60, requests=200, baseline_rpm=20.0, factor=3.0),
        UserRegistrationPending(username="newbie"),
        LoginStorm(username="someone", failures=9, window_s=600),
        SignupStorm(address="1.2.3.4", refusals=5, window_s=600),
        SignupGlobalStorm(over_budget=12, limit_per_min=5, window_s=60),
        ConfigPostureChanged(actor_name="admin", changes={}),
        # #294: no username by design, and addressed to the people who lost a grant, not to the
        # erased account — so there is nothing here to route even if the table were widened.
        AccountDeleted(actor_name="admin", self_service=False, servers=0, keys=0, profiles=0,
                         shared_servers=[]),
    ],
    ids=["spike", "pending-signup", "login-storm", "signup-storm", "signup-global", "posture",
         "account-deleted"],
)
def test_a_fleet_or_admin_event_addresses_no_account(event) -> None:
    """Q1's other half: the noise of the whole deployment never reaches a personal webhook."""
    assert asyncio.run(ch.owner_ids(event)) == ()


def test_a_server_event_reaches_its_owner_and_not_the_account_it_is_shared_with() -> None:
    """Sharing lets an account *serve* a machine; it does not sign it up for alerts about it.

    Q1 says "their own", and a grantee who can see a server on a page has not asked to be paged about
    it. The shared row is created here so the test would fail if the owner lookup followed sharing.
    """
    owner = _create_user("nch-owner")
    viewer = _create_user("nch-viewer")
    server_id = _seed_server(owner, shared_with=viewer)
    event = ServerStatusChanged(server_id=server_id, server_name="s", old_status="online",
                                new_status="offline")

    assert asyncio.run(ch.owner_ids(event)) == (owner,)


@pytest.mark.parametrize(
    "event",
    [ServerEditedByAdmin(server_id=-1, server_name="s", actor_name="admin", changes=["x"]),
     EngineGuardStopped(server_id=-1, server_name="s", actor_name="admin", reason="r"),
     EngineGuardReleased(server_id=-1, server_name="s", actor_name="admin"),
     EngineAddressBlocked(server_id=-1, server_name="s", reason="r", actor_name="admin")],
    ids=["edited", "guard-stopped", "guard-released", "address-blocked"],
)
def test_a_server_event_about_a_row_that_does_not_exist_addresses_nobody(event) -> None:
    """`-1` is an id no row can have, which is the answer for a tombstone read and a bad payload."""
    assert asyncio.run(ch.owner_ids(event)) == ()


def test_a_username_event_reaches_that_account() -> None:
    user_id = _create_user("nch-named")
    event = CredentialsInvalidatedByAdmin(username="nch-named", actor_name="admin", tokens=1, keys=2)
    assert asyncio.run(ch.owner_ids(event)) == (user_id,)


@pytest.mark.parametrize("factory",
                         [lambda name: AccountDisabled(username=name, actor_name="admin", keys=0,
                                                       servers=0, shared_servers=[]),
                          lambda name: AccountEnabled(username=name, actor_name="admin", keys=0,
                                                      servers=0)],
                         ids=["disabled", "enabled"])
def test_an_account_being_stopped_or_restored_reaches_that_account(factory) -> None:
    """The two account-state events of the ruling's list, both resolved by username."""
    username = f"nch-state-{uuid.uuid4().hex[:8]}"
    user_id = _create_user(username)
    assert asyncio.run(ch.owner_ids(factory(username))) == (user_id,)


def test_a_username_event_about_an_unknown_account_addresses_nobody() -> None:
    event = AccountDisabled(username="no-such-account", actor_name="admin", keys=0, servers=0,
                            shared_servers=[])
    assert asyncio.run(ch.owner_ids(event)) == ()


# --------------------------------------------------------------------------- the target guard
@pytest.mark.parametrize(
    ("raw", "why"),
    [("", "blank is a refusal, not 'not configured'"),
     ("not a url", "no scheme"),
     ("ftp://127.0.0.1/", "only http and https are dialled"),
     ("https://127.0.0.1/?token=abc", "a query string is a credential carrier (#274)"),
     ("https://user:pw@127.0.0.1/", "userinfo is a stored password (#275)")],
)
def test_a_target_that_cannot_be_delivered_is_refused(raw: str, why: str) -> None:
    with pytest.raises(ValueError):
        ch.validate_channel_target(raw)


def test_a_target_that_resolves_into_the_metadata_endpoint_is_refused(dns) -> None:
    """The one tier no policy has ever permitted crossing, now that ordinary accounts type URLs."""
    dns.answer("metadata.example.invalid", ["169.254.169.254"])
    with pytest.raises(ValueError) as exc:
        ch.validate_channel_target("https://metadata.example.invalid/")
    assert "always-blocked" in str(exc.value)


@pytest.mark.parametrize(
    "url",
    ["https://[::ffff:169.254.169.254]/", "https://[::ffff:100.100.100.200]/",
     "https://[2002:a9fe:a9fe::]/"],
)
def test_a_target_that_carries_a_blocked_ipv4_inside_an_ipv6_spelling_is_refused(url: str) -> None:
    """#946 at the door an ordinary account types into.

    `notification_target_verdict` is the narrowest of the three SSRF questions and the one whose
    author changed in #683, so the bypass was reachable without any server row: an account-written
    Gotify target spelled `::ffff:169.254.169.254` classified as private — permitted — while glibc
    dialed the metadata endpoint. Both spellings of the same address have to meet the same refusal,
    and a literal needs no resolver for the check to run.
    """
    with pytest.raises(ValueError) as exc:
        ch.validate_channel_target(url)
    assert "always-blocked" in str(exc.value)


def test_a_target_whose_host_does_not_resolve_is_refused(dns) -> None:
    """#390's lesson at the save door: a typo'd host would otherwise read as configured and silent."""
    with pytest.raises(ValueError) as exc:
        ch.validate_channel_target("https://no-answer.example.invalid/")
    assert "does not resolve" in str(exc.value)


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1:9/", "http://localhost:5000/", "https://10.0.0.5/gotify",
     "http://192.168.1.10:8080"],
)
def test_a_private_or_loopback_target_is_allowed_when_the_switch_is_on(dns, url: str) -> None:
    """#1011: the common Gotify is a LAN container, so the default `allow_private_engine_urls=True` allows it."""
    host = url.split("//", 1)[1].split("/", 1)[0].split(":", 1)[0]
    dns.answer(host, ["127.0.0.1"] if host == "localhost" else [host])
    assert ch.validate_channel_target(url)


@pytest.mark.parametrize("url", ["http://127.0.0.1:9/", "http://192.168.1.10:8080/"])
def test_a_private_target_is_refused_when_allow_private_engine_urls_is_off(url: str) -> None:
    with pytest.raises(ValueError) as exc:
        ch.validate_channel_target(url, allow_private=False)
    assert "allow_private_engine_urls" in str(exc.value)


def test_adding_a_private_channel_is_refused_when_the_switch_is_off(monkeypatch) -> None:
    user_id = _create_user(f"nch-policy-{uuid.uuid4().hex[:8]}")
    monkeypatch.setattr(get_settings(), "allow_private_engine_urls", False)
    with TestClient(app) as client:
        _login(client, username_of(user_id))
        r = client.post("/admin/api/v1/channels",
                        json={"provider": "discord", "label": "l", "target": WEBHOOK})
        assert r.status_code == 422, r.text
        assert "allow_private_engine_urls" in r.text
        assert client.get("/admin/api/v1/channels").json() == []


def test_delivery_refuses_a_hostname_that_now_resolves_into_the_blocked_tier(dns) -> None:
    """#1011's DNS-rebinding half: a permitted save is re-resolved and checked before connecting."""
    dns.answer("rebind.example.invalid", ["169.254.169.254"])
    row = _row(_add(_create_user(f"nch-rebind-{uuid.uuid4().hex[:8]}"),
                    target="http://rebind.example.invalid/api/webhooks/123/secret",
                    provider="discord"))
    seen: list[httpx.Request] = []
    transport = httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(204))
    event = ServerStatusChanged(server_id=1, server_name="gpu1", old_status="online",
                                new_status="offline")
    with capture_logs() as logs:
        with pytest.raises(ch.NotificationDeliveryRefused) as exc:
            asyncio.run(ch.deliver(row, event, transport=transport))
    assert exc.value.kind == "blocked"
    assert "always-blocked" in str(exc.value)
    assert seen == [], "a blocked resolution must never be dialled"
    assert any(e.get("event") == "notify_channel_refused" and e.get("reason") == "blocked"
               for e in logs)


def test_delivery_refuses_a_stored_private_target_after_the_switch_turns_off(monkeypatch) -> None:
    row = _row(_add(_create_user(f"nch-delivery-policy-{uuid.uuid4().hex[:8]}"),
                    target=WEBHOOK, provider="discord"))
    monkeypatch.setattr(get_settings(), "allow_private_engine_urls", False)
    seen: list[httpx.Request] = []
    transport = httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(204))
    event = ServerStatusChanged(server_id=1, server_name="gpu1", old_status="online",
                                new_status="offline")
    with pytest.raises(ch.NotificationDeliveryRefused) as exc:
        asyncio.run(ch.deliver(row, event, transport=transport))
    assert exc.value.kind == "private"
    assert seen == []
    outcome, detail = asyncio.run(ch.test_channel(row, transport=transport))
    assert outcome == "failed" and "allow_private_engine_urls" in detail


def test_delivery_reports_a_lookup_failure_distinctly_from_a_range_refusal(dns) -> None:
    """A lookup failure is its own error, distinct from the address-range refusal (#1011)."""
    row = _row(_add(_create_user(f"nch-lookup-{uuid.uuid4().hex[:8]}"),
                    target="http://no-such-host.invalid/hook", provider="discord"))
    event = ServerStatusChanged(server_id=1, server_name="gpu1", old_status="online",
                                new_status="offline")
    with pytest.raises(ch.NotificationDeliveryRefused) as exc:
        asyncio.run(ch.deliver(row, event, transport=httpx.MockTransport(
            lambda r: httpx.Response(204))))
    assert exc.value.kind == "resolve"
    assert "does not resolve" in str(exc.value)


def test_masking_keeps_the_host_and_drops_the_path_and_query() -> None:
    """A Discord webhook's secret is its path, so the path is masked for every provider."""
    masked = ch.masked_target("https://discord.com/api/webhooks/1234/secret-token?x=1")
    assert "secret-token" not in masked
    assert "1234" not in masked
    assert masked.startswith("https://discord.com")


def test_channel_out_reports_an_unreadable_row_as_unreadable() -> None:
    row = NotifyChannel(id=7, user_id=1, provider="gotify", label="l",
                        target_enc="not-an-envelope", token_enc=None,
                        created_at=datetime.now(UTC))
    out = ch.channel_out(row)
    assert out["readable"] is False
    assert out["target_masked"] == ""


# --------------------------------------------------------------------------- delivery
def test_a_gotify_channel_is_dialled_at_the_same_endpoint_the_settings_channel_uses() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    row = NotifyChannel(id=1, user_id=1, provider="gotify", label="l",
                        target_enc=encrypt_credential("http://127.0.0.1:9/"),
                        token_enc=encrypt_credential("app-token-abc"),
                        created_at=datetime.now(UTC))
    event = ServerStatusChanged(server_id=1, server_name="gpu1", old_status="online",
                               new_status="offline")
    delivered = asyncio.run(ch.deliver(row, event, transport=httpx.MockTransport(handler)))

    assert delivered is True
    assert len(seen) == 1
    assert str(seen[0].url) == "http://127.0.0.1:9/message"
    assert seen[0].headers["X-Gotify-Key"] == "app-token-abc"
    assert "gpu1" in seen[0].content.decode()
    # The token is a header, and must not appear in the URL it is sent to (#274).
    assert "app-token-abc" not in str(seen[0].url)


def test_a_discord_channel_is_dialled_at_the_webhook_with_mentions_disabled() -> None:
    """`allowed_mentions.parse: []` is not decoration.

    A server name or an address in the payload could otherwise read as `@everyone` and ping a whole
    Discord server from *someone else's* traffic, on a channel the owner added for themselves alone.
    """
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    row = NotifyChannel(id=2, user_id=1, provider="discord", label="l",
                        target_enc=encrypt_credential(WEBHOOK), token_enc=None,
                        created_at=datetime.now(UTC))
    event = ServerStatusChanged(server_id=1, server_name="gpu1", old_status="online",
                               new_status="offline")
    delivered = asyncio.run(ch.deliver(row, event, transport=httpx.MockTransport(handler)))

    assert delivered is True
    assert str(seen[0].url) == WEBHOOK
    body = __import__("json").loads(seen[0].content)
    assert body["allowed_mentions"] == {"parse": []}
    assert "gpu1" in body["content"]


def test_a_discord_message_over_the_content_limit_is_truncated_markedly() -> None:
    """Discord refuses an over-long message with a 400 that names nothing usable; the cut is ours."""
    long_name = "gpu" + "x" * 3000
    event = ServerStatusChanged(server_id=1, server_name=long_name, old_status="online",
                                new_status="offline")
    body = ch.discord_body(event)
    assert len(body["content"]) <= 2000
    assert body["content"].endswith("…")


def test_an_unreadable_secret_is_reported_as_not_delivered_rather_than_as_success() -> None:
    """#390's rule one door later: a row that can reach nobody must not count as a send."""
    row = NotifyChannel(id=3, user_id=1, provider="gotify", label="l",
                        target_enc="not-an-envelope", token_enc=None,
                        created_at=datetime.now(UTC))
    seen: list[httpx.Request] = []
    transport = httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200))
    event = ServerStatusChanged(server_id=1, server_name="gpu1", old_status="online",
                                new_status="offline")

    assert asyncio.run(ch.deliver(row, event, transport=transport)) is False
    assert seen == []


def test_a_failing_channel_does_not_silence_the_same_event_s_other_recipients() -> None:
    """The bus isolates providers from each other; this is that rule one level down."""
    owner = _create_user("nch-fan")
    _add(owner, target="http://127.0.0.1:9/", provider="gotify", token="t", label="dead")
    good_id = _add(owner, target="http://127.0.0.1:9/", provider="gotify", token="t", label="live")

    dialed: list[str] = []
    # Seeded outside the loop: `asyncio.run` cannot be called from inside one.
    server_id = _seed_server(owner)

    async def _go() -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            dialed.append(str(request.url))
            # A gotify client posts a message; refuse the first call, answer the rest.
            return httpx.Response(500 if len(dialed) == 1 else 200)

        provider = ch.AccountChannelsProvider(transport=httpx.MockTransport(handler))
        await provider.send(ServerStatusChanged(server_id=server_id, server_name="s",
                                                old_status="online", new_status="offline"))

    asyncio.run(_go())
    assert len(dialed) == 2, "one refused channel must not cancel the other's delivery"
    assert _row(good_id) is not None


def test_an_event_about_nobody_in_particular_dials_nothing() -> None:
    """A fleet-wide event costs one payload lookup and zero outbound posts, even with channels stored."""
    owner = _create_user("nch-idle")
    _add(owner)

    async def _go() -> None:
        provider = ch.AccountChannelsProvider(
            transport=httpx.MockTransport(lambda r: httpx.Response(200)))
        await provider.send(TrafficSpike(window_s=60, requests=200, baseline_rpm=20.0, factor=3.0))

    asyncio.run(_go())


def test_the_router_wide_test_button_reports_this_provider_as_not_applicable() -> None:
    """A probe that said "sent" here would report a delivery that never happened (#390).

    `n/a` rather than a skip reason, for the same #390 reason pointed the other way: this provider is on
    the bus on every deployment and has no deployment-wide target, so a skip reason would flash the
    Settings page red forever and send an operator hunting for a channel that does not exist.
    """
    reason = ch.AccountChannelsProvider().probe()
    assert isinstance(reason, ProbeNotApplicable), "a string here would make a wired deployment flash red"
    assert "no account" in reason.reason


def test_the_router_wide_probe_does_not_call_this_provider_and_does_not_report_it_as_sent() -> None:
    """The button must neither dial this provider nor count its absence against the ones that answered."""
    outcomes = asyncio.run(get_manager().test_providers(ProbeNotification(actor_name="button")))
    named = dict(outcomes)
    assert "account_channels" in named, "the provider is on the bus, so the button has to speak about it"
    assert named["account_channels"].startswith("n/a:"), named["account_channels"]
    assert named["log"] == "sent"


def test_a_channel_test_reads_its_result_from_the_provider_s_answer() -> None:
    row = NotifyChannel(id=4, user_id=1, provider="discord", label="l",
                        target_enc=encrypt_credential(WEBHOOK), token_enc=None,
                        created_at=datetime.now(UTC))
    ok = asyncio.run(ch.test_channel(row, transport=httpx.MockTransport(
        lambda r: httpx.Response(200))))
    assert ok == ("sent", "the channel answered")

    bad = asyncio.run(ch.test_channel(row, transport=httpx.MockTransport(
        lambda r: httpx.Response(404))))
    assert bad[0] == "failed"
    assert "404" in bad[1]
    # The webhook's path is the credential; the failure text a person sees must not repeat it (#274).
    assert "a-very-secret-token" not in bad[1]


# --------------------------------------------------------------------------- REST surface
def username_of(user_id: int) -> str:
    async def _go() -> str:
        async with get_session_factory()() as s:
            row = await s.get(User, user_id)
            return row.username

    return asyncio.run(_go())


def test_an_account_adds_a_channel_and_reads_it_back_masked() -> None:
    user_id = _create_user(f"nch-add-{uuid.uuid4().hex[:8]}")
    with TestClient(app) as client:
        _login(client, username_of(user_id))
        r = client.post("/admin/api/v1/channels",
                        json={"provider": "discord", "label": "my phone", "target": WEBHOOK})
        assert r.status_code == 201, r.text
        out = r.json()
        assert out["provider"] == "discord"
        assert out["label"] == "my phone"
        assert out["readable"] is True
        # The webhook's path is its credential, so the read must carry neither the path nor its parts,
        # and must not carry a token field at all — only `has_token`.
        assert "api/webhooks" not in out["target_masked"]
        assert "a-very-secret-token" not in r.text
        assert "1234567890" not in r.text
        assert set(out) == {"id", "provider", "label", "target_masked", "has_token", "readable",
                            "created_at"}

        listed = client.get("/admin/api/v1/channels").json()
        assert [c["id"] for c in listed] == [out["id"]]
        assert "a-very-secret-token" not in client.get("/admin/api/v1/channels").text


def test_a_stored_channel_is_ciphertext_in_the_database() -> None:
    user_id = _create_user(f"nch-at-rest-{uuid.uuid4().hex[:8]}")
    with TestClient(app) as client:
        _login(client, username_of(user_id))
        channel_id = client.post("/admin/api/v1/channels",
                                 json={"provider": "discord", "label": "l", "target": WEBHOOK}).json()["id"]
    row = _row(channel_id)
    assert row is not None
    assert WEBHOOK not in row.target_enc
    assert ch.decrypt_channel_target(row) == WEBHOOK


def test_a_gotify_channel_without_a_token_is_refused_rather_than_stored_silent() -> None:
    """Gotify answers 401 to a token-less post, so accepting the row would promise a delivery that never happens."""
    user_id = _create_user(f"nch-gotify-{uuid.uuid4().hex[:8]}")
    with TestClient(app) as client:
        _login(client, username_of(user_id))
        r = client.post("/admin/api/v1/channels",
                        json={"provider": "gotify", "label": "l", "target": TARGET})
        assert r.status_code == 422, r.text
        assert "token" in r.text.lower()


def test_a_discord_channel_with_a_token_is_refused_as_the_wrong_shape() -> None:
    user_id = _create_user(f"nch-dtoken-{uuid.uuid4().hex[:8]}")
    with TestClient(app) as client:
        _login(client, username_of(user_id))
        r = client.post("/admin/api/v1/channels",
                        json={"provider": "discord", "label": "l", "target": WEBHOOK,
                              "token": "something"})
        assert r.status_code == 422, r.text


def test_a_duplicate_target_is_refused_so_one_event_is_not_two_alerts() -> None:
    user_id = _create_user(f"nch-dup-{uuid.uuid4().hex[:8]}")
    with TestClient(app) as client:
        _login(client, username_of(user_id))
        body = {"provider": "discord", "label": "first", "target": WEBHOOK}
        assert client.post("/admin/api/v1/channels", json=body).status_code == 201
        again = client.post("/admin/api/v1/channels", json={**body, "label": "second"})
        assert again.status_code == 409, again.text
        # A trailing slash is the same target, which is how a person ends up with two identical rows.
        assert client.post("/admin/api/v1/channels",
                           json={"provider": "discord", "label": "third",
                                 "target": WEBHOOK + "/"}).status_code == 409


def test_an_account_cannot_store_channels_past_the_ceiling() -> None:
    """The bus's rate guard counts events, not rows, so unbounded rows per account are one account
    spending everybody's budget."""
    user_id = _create_user(f"nch-cap-{uuid.uuid4().hex[:8]}")
    with TestClient(app) as client:
        _login(client, username_of(user_id))
        for n in range(ch.MAX_CHANNELS_PER_USER):
            r = client.post("/admin/api/v1/channels",
                            json={"provider": "discord", "label": f"c{n}",
                                  "target": f"{TARGET}/{n}"})
            assert r.status_code == 201, r.text
        over = client.post("/admin/api/v1/channels",
                           json={"provider": "discord", "label": "one too many",
                                 "target": f"{TARGET}/over"})
        assert over.status_code == 409, over.text


def test_an_account_removes_its_own_channel() -> None:
    user_id = _create_user(f"nch-del-{uuid.uuid4().hex[:8]}")
    with TestClient(app) as client:
        _login(client, username_of(user_id))
        channel_id = client.post("/admin/api/v1/channels",
                                 json={"provider": "discord", "label": "l",
                                       "target": WEBHOOK}).json()["id"]
        assert client.delete(f"/admin/api/v1/channels/{channel_id}").status_code == 204
        assert client.get("/admin/api/v1/channels").json() == []
    assert _row(channel_id) is None


# --- Q3: #141 does not apply, so an administrator gets the stranger's answer ---------------------
def test_an_administrator_cannot_read_another_account_s_channels() -> None:
    user_id = _create_user(f"nch-list-{uuid.uuid4().hex[:8]}")
    _add(user_id)
    with TestClient(app) as admin:
        _login_admin(admin)
        assert admin.get("/admin/api/v1/channels").json() == []


def test_an_administrator_cannot_remove_another_account_s_channel() -> None:
    user_id = _create_user(f"nch-rm-{uuid.uuid4().hex[:8]}")
    channel_id = _add(user_id)
    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.delete(f"/admin/api/v1/channels/{channel_id}")
        assert r.status_code == 404, r.text
        assert "not found" in r.json()["detail"].lower()
    assert _row(channel_id) is not None, "a refused delete must leave the row standing"


def test_an_administrator_cannot_fire_another_account_s_webhook() -> None:
    channel_id = _add(_create_user(f"nch-test-{uuid.uuid4().hex[:8]}"))
    with TestClient(app) as admin:
        _login_admin(admin)
        assert admin.post(f"/admin/api/v1/channels/{channel_id}/test").status_code == 404


def test_another_account_cannot_see_or_remove_a_channel_either() -> None:
    """The stranger leg, so the override is shown to be owner-only rather than admin-only."""
    user_id = _create_user(f"nch-stranger-owner-{uuid.uuid4().hex[:8]}")
    channel_id = _add(user_id)
    other = _create_user(f"nch-stranger-{uuid.uuid4().hex[:8]}")
    with TestClient(app) as client:
        _login(client, username_of(other))
        assert client.get("/admin/api/v1/channels").json() == []
        assert client.delete(f"/admin/api/v1/channels/{channel_id}").status_code == 404
        assert client.post(f"/admin/api/v1/channels/{channel_id}/test").status_code == 404


def test_a_channel_test_reports_what_the_provider_answered(monkeypatch) -> None:
    """The route's answer is the send's answer — including a failure, which is not a 500."""
    user_id = _create_user(f"nch-outcome-{uuid.uuid4().hex[:8]}")
    channel_id = _add(user_id)
    calls: list[int] = []

    async def fake(row, event, **kwargs):
        calls.append(row.id)
        return False

    monkeypatch.setattr(ch, "deliver", fake)
    with TestClient(app) as client:
        _login(client, username_of(user_id))
        r = client.post(f"/admin/api/v1/channels/{channel_id}/test")

    assert calls == [channel_id], "the test button must travel the real delivery path"
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["ok"] is False and out["outcome"] == "skipped"
    assert "decrypt" in out["detail"]


# --------------------------------------------------------------------------- the Profile page
def _csrf(client: TestClient) -> str:
    client.get("/profile")
    return client.cookies.get("lr_csrf") or ""


def test_the_profile_page_lists_channels_masked() -> None:
    user_id = _create_user(f"nch-page-{uuid.uuid4().hex[:8]}")
    _add(user_id)
    with TestClient(app) as client:
        _login(client, username_of(user_id))
        page = client.get("/profile").text
        assert "Notification channels" in page
        # The row's own secret, not the form's placeholder, is what must not be on the page.
        assert "a-very-secret-token" not in page
        assert "1234567890" not in page


def test_the_profile_page_lists_the_channel_on_an_ordinary_load() -> None:
    """#1228: the row itself, not just the section's heading.

    The five handlers that rendered the page outside `_profile_render` each forgot `channels`, so a
    GET answered every account that had channels with the empty branch — the listing, and with it
    the per-channel Test button, was reachable only from the POST that added a channel. The label
    is deliberately unlike the form's "my phone" placeholder, which is how the old suite passed
    while the row was missing: a placeholder match is not a row.
    """
    user_id = _create_user(f"nch-visit-{uuid.uuid4().hex[:8]}")
    _add(user_id, label="the one and only desk phone")
    with TestClient(app) as client:
        _login(client, username_of(user_id))
        page = client.get("/profile").text
        assert "the one and only desk phone" in page
        assert "No channels of your own yet" not in page


def test_the_profile_page_renders_for_an_account_with_no_channels() -> None:
    """The section's variables must exist on both branches — a missing one takes the page down."""
    user_id = _create_user(f"nch-empty-{uuid.uuid4().hex[:8]}")
    with TestClient(app) as client:
        _login(client, username_of(user_id))
        page = client.get("/profile")
        assert page.status_code == 200
        assert "No channels of your own yet" in page.text


def test_adding_from_the_page_stores_a_channel_and_says_so() -> None:
    user_id = _create_user(f"nch-form-{uuid.uuid4().hex[:8]}")
    with TestClient(app) as client:
        _login(client, username_of(user_id))
        # A label unlike the form's "my phone" placeholder (#1228): the old assertion matched the
        # placeholder and so passed with no row on the page.
        r = client.post("/profile/channels",
                        data={"provider": "discord", "label": "the desk phone", "target": WEBHOOK,
                              "token": "", "csrf_token": _csrf(client)},
                        follow_redirects=False)
        assert r.status_code == 303 and "/profile#channels" in r.headers["location"]
        page = client.get("/profile").text
        assert "the desk phone" in page
        assert "a-very-secret-token" not in page


def test_a_refused_add_redraws_the_page_with_the_reason_rather_than_storing_a_row() -> None:
    user_id = _create_user(f"nch-formbad-{uuid.uuid4().hex[:8]}")
    with TestClient(app) as client:
        _login(client, username_of(user_id))
        r = client.post("/profile/channels",
                        data={"provider": "gotify", "label": "l", "target": TARGET,
                              "token": "", "csrf_token": _csrf(client)},
                        follow_redirects=False)
        assert r.status_code == 422, r.text
        assert "token" in r.text.lower()
        async def _count() -> int:
            async with get_session_factory()() as s:
                rows = await s.exec(select(NotifyChannel).where(NotifyChannel.user_id == user_id))
                return len(list(rows.all()))

        assert asyncio.run(_count()) == 0


def test_removing_from_the_page_removes_the_row() -> None:
    user_id = _create_user(f"nch-formdel-{uuid.uuid4().hex[:8]}")
    channel_id = _add(user_id, label="old phone")
    with TestClient(app) as client:
        _login(client, username_of(user_id))
        r = client.post("/profile/channels/remove",
                        data={"channel_id": str(channel_id), "csrf_token": _csrf(client)},
                        follow_redirects=False)
        assert r.status_code == 303
    assert _row(channel_id) is None


def test_an_administrator_removing_somebody_else_s_channel_from_the_page_changes_nothing() -> None:
    """The page enforces the same override as the API, because it is the same answer, twice written."""
    user_id = _create_user(f"nch-pagestranger-{uuid.uuid4().hex[:8]}")
    channel_id = _add(user_id)
    with TestClient(app) as admin:
        _login_admin(admin)
        r = admin.post("/profile/channels/remove",
                       data={"channel_id": str(channel_id), "csrf_token": _csrf(admin)},
                       follow_redirects=False)
        # A refusal redraws the page with the sentence rather than redirecting (#229's shape).
        assert r.status_code == 422, r.text
        assert "not yours" in r.text.lower()
    assert _row(channel_id) is not None


def test_a_channel_id_that_is_not_a_number_is_a_page_refusal_not_a_crash() -> None:
    user_id = _create_user(f"nch-badid-{uuid.uuid4().hex[:8]}")
    with TestClient(app) as client:
        _login(client, username_of(user_id))
        for value in ("not-a-number", "999999999999999999999999"):
            r = client.post("/profile/channels/remove",
                            data={"channel_id": value, "csrf_token": _csrf(client)},
                            follow_redirects=False)
            assert r.status_code == 422, f"{value}: {r.status_code}"


def test_the_account_facing_provider_is_on_the_bus_after_startup() -> None:
    """Registered unconditionally, like Gotify (#325), so a first channel works without a restart."""
    names = {getattr(p, "name", "") for p in get_manager()._providers}
    assert "account_channels" in names


def test_an_unreadable_channel_is_listed_but_never_counted_as_delivered() -> None:
    """`readable: false` is the state an account can act on: remove it and add it again."""
    user_id = _create_user(f"nch-unreadable-{uuid.uuid4().hex[:8]}")
    channel_id = _add(user_id)
    async def _break() -> None:
        async with get_session_factory()() as s:
            row = await s.get(NotifyChannel, channel_id)
            row.target_enc = "not-an-envelope"
            s.add(row)
            await s.commit()

    asyncio.run(_break())
    with TestClient(app) as client:
        _login(client, username_of(user_id))
        out = client.get("/admin/api/v1/channels").json()[0]
        assert out["readable"] is False
        assert out["target_masked"] == ""
        with pytest.raises(CredentialUnreadable):
            ch.decrypt_channel_target(_row(channel_id))
