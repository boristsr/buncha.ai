"""Direct-mode SSRF guard (§11).

A direct-mode server's ``engine_url`` is operator-supplied and the router dials it
server-side, so an unchecked URL could pivot the router into internal networks or the
cloud instance-metadata endpoint. This module validates a URL before it is stored:

* the scheme must be ``http`` or ``https``;
* the host must resolve (DNS-resolved IPs are checked, not just the literal string);
* every resolved address is tested against a block-list.

Two tiers of addresses are distinguished:

* **always blocked** — link-local (``169.254.0.0/16`` / ``fe80::/10``, which includes the
  ``169.254.169.254`` metadata endpoint), the Alibaba metadata address, AWS's IMDS-over-IPv6 address
  ``fd00:ec2::254`` (#262), unspecified, multicast and reserved ranges. These are never a legitimate
  engine target. The AWS address is worth calling out: it is a unique-local address, so
  ``is_private`` is True and the policy tier would otherwise *permit* it under the default
  ``allow_private_engine_urls=True`` — only the always-blocked set refuses it.
* **private / loopback** — ``10/8``, ``127/8``, ``172.16/12``, ``192.168/16``, ``::1``,
  ``fc00::/7``. Because this is a self-hosted router that dials your own engines, these
  are permitted by default (``allow_private_engine_urls=True``). Set that flag False to
  harden a hostile-admin / multi-tenant deployment, and they are rejected too.

Callers translate the raised :class:`ValueError` into the right surface (REST ``422``,
SSR flash, or a skipped import row).
"""
from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse

# Addresses that are never a legitimate inference-engine target, regardless of policy.
_ALWAYS_BLOCK_NETS = [
    ipaddress.ip_network("169.254.0.0/16"),  # IPv4 link-local (incl. cloud metadata)
    ipaddress.ip_network("fe80::/10"),  # IPv6 link-local
    ipaddress.ip_network("224.0.0.0/4"),  # IPv4 multicast
    ipaddress.ip_network("ff00::/12"),  # IPv6 multicast
    ipaddress.ip_network("0.0.0.0/8"),  # "this" network
]
_ALWAYS_BLOCK_IPS = {
    ipaddress.ip_address("100.100.100.200"),  # Alibaba Cloud metadata
    ipaddress.ip_address("::"),  # IPv6 unspecified
    # AWS's IMDS over IPv6, the counterpart of 169.254.169.254 on a Nitro instance in an
    # IPv6-enabled subnet (#262). AWS documents this one address rather than a range, so this is the
    # one address — not a subnet that would also swallow a site's own unique-local engines. It
    # matters precisely because it is a ULA address: `is_private` is True, so the policy tier
    # *permits* it under the default `allow_private_engine_urls=True`, and only this set refuses it.
    ipaddress.ip_address("fd00:ec2::254"),
}


def _always_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip in _ALWAYS_BLOCK_IPS:
        return True
    if ip.is_unspecified or ip.is_multicast or ip.is_link_local or ip.is_reserved:
        return True
    return any(ip in net for net in _ALWAYS_BLOCK_NETS)


def _private_or_loopback(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return ip.is_private or ip.is_loopback


def validate_engine_url(url: str, *, allow_private: bool = True) -> None:
    """Validate a direct-mode engine URL. Raises :class:`ValueError` if unsafe.

    ``allow_private`` mirrors ``Settings.allow_private_engine_urls``: when True (the
    default for a self-hosted router) private / loopback targets are permitted; when
    False they are rejected. Always-blocked ranges are rejected either way.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(
            f"engine_url scheme must be http or https (got {parsed.scheme or 'none'})"
        )
    host = parsed.hostname
    if not host:
        raise ValueError("engine_url must include a host")

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise ValueError(f"engine_url host does not resolve: {host}") from exc
    if not infos:
        raise ValueError(f"engine_url host does not resolve: {host}")

    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if _always_blocked(ip):
            raise ValueError(
                f"engine_url resolves to a blocked address ({ip}); internal or "
                "metadata ranges cannot be used as an engine target"
            )
        if not allow_private and _private_or_loopback(ip):
            raise ValueError(
                f"engine_url resolves to a private/loopback address ({ip}); "
                "set LLM_ROUTER_ALLOW_PRIVATE_ENGINE_URLS=true to permit self-hosted engines"
            )
