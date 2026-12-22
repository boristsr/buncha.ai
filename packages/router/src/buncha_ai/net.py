"""Client-address extraction and CIDR allow-list matching (§11).

The IP allow list gates which client addresses may use the ``/v1`` inference API. An
entry is a single address (IPv4 or IPv6) or a CIDR range — ``203.0.113.7``,
``203.0.113.7/32``, ``192.168.0.0/16``, ``2001:db8::/32``. An empty list (the default)
accepts every address, so enabling the feature is purely additive.

Entries belong to one family each. ``::1/128`` admits the caller on the IPv6 loopback and
refuses the caller on ``127.0.0.1``; ``127.0.0.1/32`` is the reverse (#349, measured on both
families of one dual-stack listener). A deployment that serves both families therefore lists
both, the way it would list two networks.

Matching fails closed: once a list is configured, a request whose address cannot be
determined is rejected rather than waved through.

`client_ip` decides what "the client address" is (#443, ruling of 2026-12-13). A caller may write
``X-Forwarded-For``, so a header is believed only when the connection came from a proxy the
operator listed in `trusted_proxy_cidrs`, and then the chain is read from the right — the entry
the proxy saw, not the entry the client typed. An empty list is the default and trusts nothing.
`client_scheme` applies the same rule to ``X-Forwarded-Proto`` for the public URLs this router
generates (#982): uvicorn's own forwarded-header middleware is off at launch, so nothing else can
turn a caller's header into the scheme.
"""
from __future__ import annotations

import ipaddress
from typing import Any

from starlette.requests import Request
from starlette.websockets import WebSocket


def parse_allowlist(raw: Any) -> list[str]:
    """Normalize a runtime allow-list value into a list of CIDR strings.

    Accepts a list/tuple/set of entries or a single string with entries separated by
    newlines, commas, or spaces (the shape a textarea or a config document produces).
    A bare address becomes a host network (``/32`` or ``/128``); a CIDR is kept as a
    network. Raises ``ValueError`` on any entry that is not a valid address or range.
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        parts: list[str] = raw.replace(",", " ").split()
    elif isinstance(raw, (list, tuple, set, frozenset)):
        parts = [piece for item in raw for piece in str(item).replace(",", " ").split()]
    else:
        raise ValueError("allow list must be a list of IP addresses or CIDR ranges")

    out: list[str] = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        try:
            net = ipaddress.ip_network(part, strict=False)
        except ValueError as exc:
            raise ValueError(f"invalid IP or CIDR range: {part!r}") from exc
        entry = str(net)
        if entry not in out:
            out.append(entry)
    return out


def _matchable(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> tuple:
    """An address plus, for IPv4-mapped IPv6 (``::ffff:127.0.0.1``), its IPv4 form.

    This is not the router's own listener talking. Each family is a separate socket there — an
    empty ``host`` binds two and ``::`` binds one that asyncio keeps ``IPV6_V6ONLY`` — so a TCP
    peer is plain ``127.0.0.1`` or plain ``::1`` and never the mapped form (#349, measured: a v4
    caller on a dual-stack bind is logged as ``127.0.0.1``). What does hand this shape over is a
    trusted proxy's ``X-Forwarded-For`` (#443): a front proxy can say ``::ffff:a.b.c.d``, and a v4
    allow list has to keep matching it (measured on a live instance against ``127.0.0.1/32``: that
    address admitted, ``::ffff:8.8.8.8`` refused).
    """
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return (addr.ipv4_mapped, addr)
    return (addr,)


def _in_networks(addr: ipaddress.IPv4Address | ipaddress.IPv6Address, entries: list[str]) -> bool:
    """Whether the address falls inside any entry. Empty entries match nothing.

    `ip_in_allowlist` has the opposite empty rule — an empty allow list is "allow every client" —
    and keeping the two apart is the whole difference between "no proxy is trusted" and "every
    peer is one" (#443).
    """
    for candidate in _matchable(addr):
        for entry in entries:
            try:
                if candidate in ipaddress.ip_network(entry, strict=False):
                    return True
            except (ValueError, TypeError):
                continue
    return False


def ip_in_allowlist(ip: str | None, allowlist: list[str]) -> bool:
    """True when the list is empty (allow all) or the address falls inside an entry.

    With a non-empty list, an unknown or unparseable address is rejected.
    """
    if not allowlist:
        return True
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(ip.strip())
    except ValueError:
        return False
    return _in_networks(addr, allowlist)


def client_ip(request: Request | WebSocket, *, trusted_proxies: list[str]) -> str | None:
    """Resolve the client address for allow-list checks and request logging (#443).

    Accepts an HTTP request or a WebSocket handshake (both expose ``headers`` and
    ``client``); the realtime path (#100) resolves the peer at the upgrade.

    ``X-Forwarded-For`` is believed **only when the TCP peer is a proxy the operator listed**, and
    then the chain is read **from the right**: the first entry that is not itself one of those
    proxies is the answer. Reading from the right is what makes a forged leftmost entry impossible,
    because a front proxy appends its own peer to whatever arrived — so the entry the client typed
    sits leftmost, and the entry the proxy saw sits rightmost. An empty list (the default) reads the
    direct peer, which a client cannot forge.

    **Every** header of that name is read, in the order they arrived, and joined into one chain
    before the walk (#965). HTTP lets a header repeat, and a front proxy that appends a second one
    rather than comma-merging into the first produces exactly that shape; taking only the first
    header handed the entry the caller typed to the allow list, the sign-in and sign-up caps, the
    unauthenticated limiter and the request log, because the order of the headers is the order of
    the chain and the caller's entry is the first of them.

    Entries the router cannot parse as an address are skipped rather than returned: a caller who
    writes ``X-Forwarded-For: unknown`` gets the peer it is really connected from, not a string the
    address-based controls would key on nothing. When every entry is a listed proxy — a chain that
    only hops between them — the peer is the answer too.
    """
    peer = request.client.host if request.client is not None and request.client.host else None
    if not trusted_proxies or peer is None or not ip_in_allowlist(peer, trusted_proxies):
        return peer
    chain = ",".join(request.headers.getlist("x-forwarded-for"))
    for part in reversed(chain.split(",")):
        candidate = part.strip()
        if not candidate:
            continue
        try:
            addr = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if not _in_networks(addr, trusted_proxies):
            return candidate
    return peer


#: What an `X-Forwarded-Proto` value may say, folded to the two schemes this router advertises.
_FORWARDED_SCHEMES = {"http": "http", "https": "https", "ws": "http", "wss": "https"}


def client_scheme(request: Request | WebSocket, *, trusted_proxies: list[str]) -> str:
    """The scheme to advertise to a caller: a forwarded one only from a proxy the operator listed (#982).

    The two places that build a public URL (`command.tunnel_ws_url`, `admin/snippets.client_base_url`)
    read the scheme off the request, and behind a TLS proxy that was correct only because uvicorn's
    `ProxyHeadersMiddleware` rewrote it from `X-Forwarded-Proto` for any peer in its
    `forwarded_allow_ips` — loopback by default, and on by default. `main.serve()` turns that middleware
    off, because the same middleware rewrites the *peer* from `X-Forwarded-For` and would defeat
    `client_ip` above. So the scheme needs the rule that already decides the address: a listed proxy's
    header is believed, read from the right (each proxy appends what it saw), and anything else keeps the
    scheme of the connection itself. An unrecognized value is skipped rather than advertised.
    """
    peer = request.client.host if request.client is not None and request.client.host else None
    if trusted_proxies and peer is not None and ip_in_allowlist(peer, trusted_proxies):
        for part in reversed(request.headers.get("x-forwarded-proto", "").split(",")):
            scheme = _FORWARDED_SCHEMES.get(part.strip())
            if scheme is not None:
                return scheme
    return "https" if request.url.scheme in ("https", "wss") else "http"
