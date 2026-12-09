"""Uniform transport selection: every server is an httpx.AsyncBaseTransport (§7).

Tunnel mode → TunnelTransport (HTTP ↔ tunnel req/res). Direct mode → stock httpx
HTTP transport dialing the engine URL, adding the optional upstream API key header in the
shape the wire adapter says the engine expects (#163 Phase 2).
"""
from __future__ import annotations

import ssl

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


# One verifying TLS context per process (#628).
#
# `httpx.AsyncHTTPTransport.__init__` calls `create_ssl_context(...)` unconditionally, and `build_client`
# below constructs a transport per dispatch attempt, so every direct-mode request was loading a CA
# bundle and building an OpenSSL context — for `http://` engine URLs too, where the context is never
# used. Measured on this tree against httpx 0.28.1, construction-only (no load offered to anything):
# 4.428 ms per `AsyncHTTPTransport(retries=0)`, 0.002 ms with a context passed in, and
# `create_ssl_context(verify=True)` alone is 4.587 ms of that — the context is effectively the whole
# cost of building the transport. #530 measured the same thing end to end as 86.2 -> 153.7 req/s (+78 %).
#
# The context is built by httpx's own `create_ssl_context(verify=True)` rather than by
# `ssl.create_default_context()` directly, because that function decides the trust store
# (`SSL_CERT_FILE`, then `SSL_CERT_DIR`, then certifi) and calling it here keeps this a caching change
# rather than a silent change to which CAs a deployment trusts. Passing an `ssl.SSLContext` to
# `verify=` is not a shortcut httpx happens to tolerate — `create_ssl_context` returns that object
# untouched (`else: ctx = verify`), so nothing else is built.
#
# Lazily, so a router serving only tunnel-mode servers never builds one. router.example's fleet is all tunnel
# (`TunnelTransport` carries the request over the agent's WebSocket, and #530's tunnel-mode profile
# shows `create_ssl_context` zero times), which makes this a win for the direct-mode deployments the
# docs and `deploy/` examples point a new operator at, not a speed-up of this fleet.
#
# The first two callers to race here would each build a context and one would win; both verify, and the
# loser is discarded, so the race costs one redundant construction at boot and no correctness. That is
# cheaper than holding a lock across a 4 ms OpenSSL build.
_ssl_context: ssl.SSLContext | None = None


def upstream_ssl_context() -> ssl.SSLContext:
    """The process-wide TLS context direct-mode dispatches are built with (#628)."""
    global _ssl_context
    if _ssl_context is None:
        _ssl_context = httpx.create_ssl_context(verify=True)
    return _ssl_context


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
        # `retries=0` is per-attempt on purpose; the context above is not. See the note on
        # `_ssl_context`: httpx would otherwise build one here on every dispatch attempt (#628).
        transport=httpx.AsyncHTTPTransport(retries=0, verify=upstream_ssl_context()),
        base_url=server.engine_url,
        headers=headers,
        timeout=upstream_timeout(),
    )
