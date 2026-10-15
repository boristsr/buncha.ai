"""Uniform transport selection: every server is an httpx.AsyncBaseTransport (§7).

Tunnel mode → TunnelTransport (HTTP ↔ tunnel req/res). Direct mode → stock httpx
HTTP transport dialing the engine URL, adding the optional upstream API key header.
"""
from __future__ import annotations

import httpx

from ..config import get_settings
from ..models import ConnectMode, Server
from ..security import decrypt_secret
from ..tunnel.transport import TunnelTransport


def upstream_timeout() -> httpx.Timeout:
    settings = get_settings()
    return httpx.Timeout(
        connect=settings.upstream_connect_timeout,
        read=settings.upstream_read_timeout,
        write=settings.upstream_connect_timeout,
        pool=settings.upstream_connect_timeout,
    )


def build_client(server: Server) -> httpx.AsyncClient:
    """Return an AsyncClient addressed at the server via its transport."""
    settings = get_settings()
    if server.connect_mode == ConnectMode.tunnel:
        return httpx.AsyncClient(
            transport=TunnelTransport(server.id),
            base_url="http://tunnel.invalid",
            timeout=upstream_timeout(),
        )
    headers: dict[str, str] = {}
    if server.engine_api_key_enc:
        key = decrypt_secret(settings.secret_key, server.engine_api_key_enc)
        headers["Authorization"] = f"Bearer {key}"
    return httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(retries=0),
        base_url=server.engine_url,
        headers=headers,
        timeout=upstream_timeout(),
    )
