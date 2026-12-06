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
    caller on a dual-stack bind is logged as ``127.0.0.1``). What does hand this shape over is
    ``trust_forwarded_for``: a front proxy's ``X-Forwarded-For`` can say
    ``::ffff:a.b.c.d``, and a v4 allow list has to keep matching it (measured on a live instance
    against ``127.0.0.1/32``: that address admitted, ``::ffff:8.8.8.8`` refused).
    """
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return (addr.ipv4_mapped, addr)
    return (addr,)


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
    for candidate in _matchable(addr):
        for entry in allowlist:
            try:
                if candidate in ipaddress.ip_network(entry, strict=False):
                    return True
            except (ValueError, TypeError):
                continue
    return False


def client_ip(request: Request | WebSocket, *, trust_forwarded_for: bool) -> str | None:
    """Resolve the client address for allow-list checks and request logging.

    Accepts an HTTP request or a WebSocket handshake (both expose ``headers`` and
    ``client``); the realtime path (#100) resolves the peer at the upgrade.

    With ``trust_forwarded_for`` set, the leftmost ``X-Forwarded-For`` entry is used —
    the standard layout behind one or more reverse proxies. Otherwise the direct TCP peer
    is used, which a client cannot forge. Returns ``None`` when no address is available.
    """
    if trust_forwarded_for:
        for part in request.headers.get("x-forwarded-for", "").split(","):
            candidate = part.strip()
            if candidate:
                return candidate
    if request.client is not None and request.client.host:
        return request.client.host
    return None
