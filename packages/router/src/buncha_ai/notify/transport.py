"""The transport notification delivery dials with, and what it refuses (#1011).

#1011's amendment is that a re-resolve *before* connecting is not enforcement.
`proxy/ssrf.py::notification_delivery_verdict` asks the resolver one question and returns; httpx then
asks the resolver its own question when it opens the connection. Those are two questions, and a DNS
server — or an answer with a short TTL and a second record — can answer them differently. The review's
repro is exactly that: the verdict sees a permitted address and the client's connection lands on a
private one.

So the rule is enforced where the socket exists. This wraps httpcore's network backend at the
connection layer and asks what the socket actually connected to: if that peer is in the always-blocked
tier, or in the private tier while `allow_private_engine_urls` is off, the socket is closed and the
delivery fails before a byte of the alert — or of a Gotify app token (#274) — has been written. The
pre-connect verdict stays as the friendly half: it names the refusal for the operator's log while the
person is still looking at the channel form, and this is the half that cannot be outrun.

**What it cannot see is stated rather than pretended away.** A peer address is only the target's when
nothing is in front. httpx honours `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY` from the environment on a
client built without a transport, and passing one here means the router dials the target itself, the
same rule `proxy/transport.py`'s engine clients already follow: the peer the tiers govern is the peer
this process opens, and an unvalidated proxy address would be a second hop nobody checked.
"""
from __future__ import annotations

import contextlib
import ipaddress
import typing

import httpcore
import httpx

from ..logging_config import get_logger
from ..proxy.ssrf import peer_address_violation
from ..proxy.transport import upstream_ssl_context

log = get_logger("notify")


class PeerAddressGuard(httpcore.AsyncNetworkBackend):
    """Close a socket whose peer address the notification policy forbids, before writing to it (#1011).

    ``surface`` names what is being dialled — a channel provider or the deployment-wide Gotify — so the
    refusal line says which path was stopped without naming the target URL: a Discord webhook's secret
    is in its path (#274), and `connect_tcp` is handed only a host and a port.
    """

    def __init__(self, inner: httpcore.AsyncNetworkBackend, *, allow_private: bool, surface: str) -> None:
        self._inner = inner
        self._allow_private = allow_private
        self._surface = surface

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 — httpcore protocol signature
        local_address: str | None = None,
        socket_options: typing.Iterable[object] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        stream = await self._inner.connect_tcp(
            host=host, port=port, timeout=timeout, local_address=local_address,
            socket_options=socket_options,  # type: ignore[arg-type]
        )
        reason = _peer_violation(stream, allow_private=self._allow_private)
        if reason is None:
            return stream
        # The socket is open and nothing has been sent on it. Closing it is the whole remedy, and the
        # refusal is a `ConnectError` because that is what httpx reports for a dial that did not happen:
        # the caller already records transport failures as the delivery outcome (#1003's shape).
        log.warning(
            "notify_delivery_peer_refused", surface=self._surface, host=host, port=port, reason=reason,
        )
        with contextlib.suppress(Exception):
            await stream.aclose()
        raise httpcore.ConnectError(f"notification target refused at connect time: {reason}")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109 — httpcore protocol signature
        socket_options: typing.Iterable[object] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        # No IP to classify, and notification targets are HTTP URLs: the transport is never built with
        # `uds=`, so this exists to keep the backend complete rather than to permit anything.
        return await self._inner.connect_unix_socket(
            path=path, timeout=timeout, socket_options=socket_options,  # type: ignore[arg-type]
        )

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def _peer_violation(stream: httpcore.AsyncNetworkStream, *, allow_private: bool) -> str | None:
    """Why this connected socket must not be used, or None when it may.

    `server_addr` is what httpcore's own backends report for the remote end (anyio and trio both
    implement it, and an IPv6 answer arrives as a 4-tuple whose first item is the address). An answer of
    None is refused rather than allowed: a stream this module cannot classify is not a stream whose
    address the tiers were consulted about, and a guard that fails open would be the finding again.
    """
    peer = stream.get_extra_info("server_addr")
    raw = peer[0] if isinstance(peer, tuple) and peer else None
    if raw is None:
        return "the connected socket reported no peer address, so its tier could not be checked"
    try:
        ip = ipaddress.ip_address(str(raw))
    except ValueError:
        return f"the connected socket reported {raw!r}, which is not an address to classify"
    return peer_address_violation(ip, allow_private=allow_private)


def delivery_transport(*, allow_private: bool, surface: str) -> httpx.AsyncHTTPTransport:
    """Build the outbound transport for one notification delivery (#1011).

    httpx exposes no `network_backend=` argument on its transport, so the pool it just made is
    replaced with the same settings plus the guarded backend — the seam #1037 uses for engine dials.
    The TLS context is #628's process-wide one, passed in rather than rebuilt: an alert is not a
    reason to make a new OpenSSL context.
    """
    transport = httpx.AsyncHTTPTransport(retries=0)
    transport._pool = httpcore.AsyncConnectionPool(
        ssl_context=upstream_ssl_context(),
        # httpx's own defaults, restated because httpcore's pool would read them as unlimited
        # (`_async/connection_pool.py:94`): the point is to rebuild what httpx just made, plus a backend.
        max_connections=100,
        max_keepalive_connections=20,
        keepalive_expiry=5.0,
        network_backend=PeerAddressGuard(
            httpcore.AnyIOBackend(), allow_private=allow_private, surface=surface,
        ),
    )
    return transport
