"""#1011's amendment: notification delivery is enforced on the socket it opens, not on a lookup.

The review of the shipped guard (comment 30056) found that re-resolving before connecting is not
enforcement. `proxy/ssrf.py::notification_delivery_verdict` asks the resolver a question and returns;
httpx then asks the resolver its own question when it opens the connection. Two questions can get two
answers — a DNS server that answers a permitted address to the verdict and a private or metadata
address to the dial turns the guard into advice.

`notify/transport.py` therefore checks the peer address of the socket that exists, before any byte of
the alert or of a Gotify app token has been written. These tests are that claim, in three parts: the
backend refuses the tiers it is supposed to and hands through what it is supposed to; the end-to-end
delivery through `deliver()` fails when the two lookups disagree; and production delivery is the one
that builds this transport, with the switch read per send.
"""
from __future__ import annotations

import asyncio
import socket
import uuid
from typing import Any

import httpcore
import httpx
import pytest
from structlog.testing import capture_logs

from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.engine_keys import encrypt_credential
from buncha_ai.models import NotifyChannel, User
from buncha_ai.notify import channels as ch
from buncha_ai.notify import providers as pr
from buncha_ai.notify import transport as tp
from buncha_ai.notify.events import ServerStatusChanged
from buncha_ai.proxy import ssrf
from buncha_ai.security import hash_password

METADATA = "169.254.169.254"
PUBLIC = "8.8.8.8"
LAN = "192.168.1.9"
HOST = "webhook.example.invalid"
WEBHOOK = f"http://{HOST}/api/webhooks/123/secret"


def _event() -> ServerStatusChanged:
    return ServerStatusChanged(server_id=1, server_name="gpu1", old_status="online",
                               new_status="offline")


def _channel(*, target: str = WEBHOOK, provider: str = "discord") -> NotifyChannel:
    """A stored channel, written directly: the door is not what these tests are about."""

    async def _go() -> NotifyChannel:
        async with get_session_factory()() as s:
            user = User(username=f"peer-{uuid.uuid4().hex[:10]}",
                        password_hash=hash_password("not-the-point"))
            s.add(user)
            await s.commit()
            row = NotifyChannel(user_id=user.id, provider=provider, label="l",
                                target_enc=encrypt_credential(target))
            s.add(row)
            await s.commit()
            return row

    return asyncio.run(_go())


@pytest.fixture
def dns(monkeypatch):
    """The resolver the pre-connect verdict sees — the same shape #289's fixture uses."""
    answers: dict[str, list[str]] = {}

    def fake(host: str, port: int = 0, **kwargs: Any) -> list[Any]:
        addrs = answers.get(host)
        if addrs is None:
            raise socket.gaierror(f"no answer for {host}")
        family = socket.AF_INET6 if ":" in addrs[0] else socket.AF_INET
        return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (a, port)) for a in addrs]

    monkeypatch.setattr(ssrf.socket, "getaddrinfo", fake)

    class _Named:
        def answer(self, host: str, addresses: list[str]) -> None:
            answers[host] = addresses

    return _Named()


class _FakeStream(httpcore.AsyncNetworkStream):
    """A connected socket: it reports the peer the test names, and records anything written to it."""

    def __init__(self, peer: Any) -> None:
        self._peer = peer
        self.writes: list[bytes] = []
        self.closed = False

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:  # noqa: ASYNC109 — httpcore stream protocol
        return b""

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:  # noqa: ASYNC109 — httpcore stream protocol
        self.writes.append(bytes(buffer))

    async def aclose(self) -> None:
        self.closed = True

    async def start_tls(
        self, ssl_context, server_hostname: str | None = None,
        timeout: float | None = None,  # noqa: ASYNC109 — httpcore stream protocol
    ):
        return self

    def get_extra_info(self, info: str) -> Any:
        return self._peer if info == "server_addr" else None


class _FakeBackend(httpcore.AsyncNetworkBackend):
    """A dial that succeeds and lands on one fixed address, whatever `host` was asked for."""

    def __init__(self, peer: Any) -> None:
        self.peer = peer
        self.streams: list[_FakeStream] = []

    async def connect_tcp(self, host: str, port: int, timeout: float | None = None,  # noqa: ASYNC109 — httpcore backend protocol
                          local_address: str | None = None,
                          socket_options: Any = None) -> httpcore.AsyncNetworkStream:
        stream = _FakeStream(self.peer)
        self.streams.append(stream)
        return stream

    async def connect_unix_socket(self, path: str, timeout: float | None = None,  # noqa: ASYNC109 — httpcore backend protocol
                                  socket_options: Any = None) -> httpcore.AsyncNetworkStream:
        raise AssertionError("notification delivery does not dial a unix socket")

    async def sleep(self, seconds: float) -> None:
        pass


def _guard(peer: Any, *, allow_private: bool) -> tuple[tp.PeerAddressGuard, _FakeBackend]:
    inner = _FakeBackend(peer)
    return tp.PeerAddressGuard(inner, allow_private=allow_private, surface="discord"), inner


# ------------------------------------------------------------- what the guard refuses on a socket
def test_a_permitted_peer_is_handed_through_unchanged() -> None:
    """The control, so the refusals below are not vacuous: a public socket is used."""
    guard, inner = _guard((PUBLIC, 80), allow_private=False)
    stream = asyncio.run(guard.connect_tcp(HOST, 80))
    assert stream is inner.streams[0]
    assert stream.closed is False


def test_a_private_peer_is_allowed_when_the_switch_is_on_and_refused_when_it_is_off() -> None:
    """`allow_private_engine_urls` governs this dial exactly as it governs the save (#1011's ruling)."""
    guard, _inner = _guard((LAN, 80), allow_private=True)
    assert asyncio.run(guard.connect_tcp(HOST, 80)) is not None

    guard, inner = _guard((LAN, 80), allow_private=False)
    with capture_logs() as logs:
        with pytest.raises(httpcore.ConnectError) as got:
            asyncio.run(guard.connect_tcp(HOST, 80))
    assert "private or loopback" in str(got.value)
    assert inner.streams[0].writes == [], "a refused socket still carried bytes"
    assert inner.streams[0].closed is True, "the refused socket was left open"
    refused = [e for e in logs if e.get("event") == "notify_delivery_peer_refused"]
    assert len(refused) == 1 and refused[0]["surface"] == "discord"
    assert refused[0]["host"] == HOST and refused[0]["port"] == 80


@pytest.mark.parametrize("peer", [(METADATA, 80), ("::ffff:169.254.169.254", 80)],
                         ids=["ipv4", "ipv4-inside-ipv6"])
def test_the_always_blocked_tier_is_refused_whatever_the_switch_says(peer) -> None:
    """#260/#262: link-local and the metadata endpoints are never a target, on either side of the switch.

    The mapped spelling is the #946 case: a socket that reports `[::ffff:169.254.169.254]` is the same
    address as the plain IPv4 one, and the sentence says which spelling it was seen in.
    """
    for allow_private in (True, False):
        guard, inner = _guard(peer, allow_private=allow_private)
        with pytest.raises(httpcore.ConnectError) as got:
            asyncio.run(guard.connect_tcp(HOST, 80))
        assert "always-blocked" in str(got.value)
        assert inner.streams[0].writes == []
        assert inner.streams[0].closed is True


def test_a_socket_that_reports_no_peer_address_is_refused() -> None:
    """Fail closed: a stream whose peer this module cannot classify is not a stream that was checked."""
    guard, inner = _guard(None, allow_private=True)
    with pytest.raises(httpcore.ConnectError) as got:
        asyncio.run(guard.connect_tcp(HOST, 80))
    assert "no peer address" in str(got.value)
    assert inner.streams[0].closed is True


# ------------------------------------------------------------- the two lookups disagreeing
def test_a_target_that_answers_differently_to_the_two_lookups_is_refused(dns, monkeypatch) -> None:
    """The review's repro: DNS answers the verdict publicly and the connection privately (#1011).

    The resolver says `8.8.8.8`, so `notification_delivery_verdict` passes and delivery proceeds. The
    socket that then opens lands on the cloud metadata address. Nothing may be written to it, and the
    delivery must fail rather than report a send.
    """
    dns.answer(HOST, [PUBLIC])
    monkeypatch.setattr(httpcore, "AnyIOBackend", lambda: _FakeBackend((METADATA, 80)))
    row = _channel()
    with capture_logs() as logs:
        with pytest.raises(httpx.ConnectError):
            asyncio.run(ch.deliver(row, _event()))
    refused = [e for e in logs if e.get("event") == "notify_delivery_peer_refused"]
    assert len(refused) == 1, logs
    assert "always-blocked" in refused[0]["reason"]
    assert refused[0]["surface"] == "discord"


def test_the_guard_is_on_the_dial_for_both_provider_paths(dns, monkeypatch) -> None:
    """Both delivery paths build the guard when the test seam is unused, from the switch they read.

    Discord builds it in `deliver()` with `allow_private_engine_urls`; the deployment-wide Gotify builds
    its own with #955's exemption, because that URL is the operator's own target.
    """
    dns.answer(HOST, [PUBLIC])
    dns.answer("gotify.example.invalid", [PUBLIC])
    seen: list[dict] = []
    monkeypatch.setattr(ch, "delivery_transport",
                        lambda **kw: seen.append(kw) or httpx.MockTransport(
                            lambda r: httpx.Response(204)))
    asyncio.run(ch.deliver(_channel(), _event()))
    assert seen[-1] == {"allow_private": True, "surface": "discord"}

    gotify: list[dict] = []
    monkeypatch.setattr(pr, "delivery_transport",
                        lambda **kw: gotify.append(kw) or httpx.MockTransport(
                            lambda r: httpx.Response(204)))
    asyncio.run(pr.send_gotify_message("http://gotify.example.invalid", "token", _event(),
                                       priority=1))
    assert gotify[-1] == {"allow_private": True, "surface": "gotify"}


def test_the_switch_off_reaches_the_account_channel_build(dns, monkeypatch) -> None:
    """A settings write changes the next delivery's guard, not only the next save (#325's rule)."""
    dns.answer(HOST, [PUBLIC])
    seen: list[dict] = []
    monkeypatch.setattr(get_settings(), "allow_private_engine_urls", False)
    monkeypatch.setattr(ch, "delivery_transport",
                        lambda **kw: seen.append(kw) or httpx.MockTransport(
                            lambda r: httpx.Response(204)))
    asyncio.run(ch.deliver(_channel(), _event()))
    assert seen[-1] == {"allow_private": False, "surface": "discord"}


def test_the_built_transport_carries_the_guard(monkeypatch) -> None:
    """Production's transport is the guarded one, not a plain httpx transport with a guard named in a log."""
    monkeypatch.setattr(tp, "upstream_ssl_context", lambda: None)
    backend = tp.delivery_transport(allow_private=False, surface="discord")._pool._network_backend
    assert isinstance(backend, tp.PeerAddressGuard)
    assert backend._allow_private is False  # the policy the dial enforces
