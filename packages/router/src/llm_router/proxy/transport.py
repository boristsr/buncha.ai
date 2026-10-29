"""Uniform transport selection: every server is an httpx.AsyncBaseTransport (§7).

Tunnel mode → TunnelTransport (HTTP ↔ tunnel req/res). Direct mode → stock httpx
HTTP transport dialing the engine URL, adding the optional upstream API key header in the
shape the wire adapter says the engine expects (#163 Phase 2).
"""
from __future__ import annotations

import httpx

from ..config import get_settings
from ..engine_keys import decrypt_engine_key
from ..models import ConnectMode, Server
from ..tunnel.transport import TunnelTransport
from .protocols import OPENAI
from .wire import wire_for


def upstream_timeout() -> httpx.Timeout:
    settings = get_settings()
    return httpx.Timeout(
        connect=settings.upstream_connect_timeout,
        read=settings.upstream_read_timeout,
        write=settings.upstream_connect_timeout,
        pool=settings.upstream_connect_timeout,
    )


def build_client(server: Server, protocol: str = OPENAI) -> httpx.AsyncClient:
    """Return an AsyncClient addressed at the server via its transport.

    ``protocol`` (#163 Phase 2) selects the credential shape the engine is handed: the wire
    adapter's ``engine_auth_headers`` decides the header names, so a stored key reaches an
    Anthropic-speaking engine as ``x-api-key`` too. Callers that only speak OpenAI (health
    probes, realtime, responses relays) keep the default.
    """
    # The engine's own credential (if configured) rides on the outbound request. The
    # caller's router key was already stripped by _forward_headers, so this is the engine's
    # key, not the client's. For tunnel mode it travels with the request down the tunnel
    # (TunnelTransport forwards request.headers) and the agent relays it to the local
    # engine — so the agent never needs to store it.
    headers: dict[str, str] = {}
    if server.engine_api_key_enc:
        # `EngineKeyUnreadable` propagates on purpose: the proxy turns it into an OpenAI-shaped
        # `server_misconfigured`, and the probe paths log it naming the server (#247).
        key = decrypt_engine_key(
            server.engine_api_key_enc, server_id=server.id, server_name=server.name
        )
        headers.update(wire_for(protocol).engine_auth_headers(key))
    if server.connect_mode == ConnectMode.tunnel:
        return httpx.AsyncClient(
            transport=TunnelTransport(server.id),
            base_url="http://tunnel.invalid",
            headers=headers,
            timeout=upstream_timeout(),
        )
    return httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(retries=0),
        base_url=server.engine_url,
        headers=headers,
        timeout=upstream_timeout(),
    )
