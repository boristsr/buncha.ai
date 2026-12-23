"""Uniform transport selection: every server is an httpx.AsyncBaseTransport (§7).

Tunnel mode → TunnelTransport (HTTP ↔ tunnel req/res). Direct mode → stock httpx
HTTP transport dialing the engine URL, adding the optional upstream API key header in the
shape the wire adapter says the engine expects (#163 Phase 2).

**This module builds; `proxy/upstream_clients.py` owns the lifetime.** `build_client` is a
constructor, not an acquisition: it decides what a client for this server looks like (transport, base
URL, credential shape, timeouts, connection ceiling) and hands it over unclosed. Who *holds* one, who
reuses it, and who closes it is the other module's rule (#529), because building one per dispatch
attempt was measured as the largest single piece of per-request work on the path — 89.6 → 180.9 req/s
and −49 % CPU per request without it (#529's ruling).
"""
from __future__ import annotations

import asyncio
import ssl

import httpcore
import httpx

from ..config import get_settings
from ..engine_keys import decrypt_engine_key
from ..logging_config import get_logger
from ..models import ConnectMode, Server
from ..tunnel.transport import TunnelTransport
from .protocols import OPENAI
from .ssrf import engine_address_check
from .wire import wire_for

log = get_logger("proxy")

# What the router sends to one engine that §6.2 never admitted, and which therefore must not queue
# behind admitted inference for a connection (#529's obstacle 2). The chain relays (`_relay_to` has no
# slot by design, §6.8), the health/discovery/load-state probes, a warm probe, a benchmark run, and the
# realtime turn's own error paths all dial an engine outside the admission count.
#
# Eight, because these callers are one-request-each and per server per interval, and the number that
# matters is that it is *not zero*: with a head of 0 a health probe arriving on a saturated machine
# would wait for a pool connection and time out, and the router would call a healthy engine ill because
# it was busy. A ceiling derived from `max_concurrent` is only honest if the traffic the operator did
# not count cannot be mistaken for the machine failing.
PROBE_HEADROOM = 8


def upstream_limits(server: Server) -> httpx.Limits:
    """The outbound connection ceiling for one server, derived from what the operator configured.

    #529's second obstacle: a reused client owns a connection pool, and a pool has a ceiling. What
    every per-attempt client actually had was **httpx's `DEFAULT_LIMITS` — 100 connections, 20 idle** —
    because `AsyncHTTPTransport.__init__` applies that default even when nobody passes a `limits=`
    (`_transports/default.py:139`, verified against `httpx 0.28.1`). Per attempt it never bound: one
    request, one connection, and the client was thrown away. Shared, `100` is a ceiling the Settings
    page says nothing about and no request log explains, and `20` idle sockets is a second one — a
    server busier than twenty concurrent keepalives would re-dial and reload the TLS context on the
    requests above it, which is the cost #628 removed. So the ceiling is derived from the number the
    operator did set:

    * `max_concurrent > 0` → that plus :data:`PROBE_HEADROOM`. Admitted traffic to one engine never
      exceeds `max_concurrent` in flight (§6.2 counts it, and a slot is held until the stream ends), so
      the inference pool cannot be the thing that blocks; the headroom is the unadmitted traffic above.
    * `max_concurrent == 0` → unlimited, which is what #697 ruled for that value ("the router stops
      counting against this row and admits whatever the engine answers for"). A transport cap invented
      here would be a *tighter* ceiling than today's 100, and #697 refused to emulate any. `None` is
      what httpcore reads as unlimited (`sys.maxsize`, `_async/connection_pool.py:94`), so this branch
      really is the no-change branch and not a default.

    The tunnel arm ignores the result: `TunnelTransport` has no pool (it multiplexes onto the agent's
    one WebSocket), so `max_concurrent` is already the only ceiling such a server has ever had.
    """
    if server.max_concurrent <= 0:
        return httpx.Limits(max_connections=None, max_keepalive_connections=None)
    ceiling = server.max_concurrent + PROBE_HEADROOM
    # Idle sockets die on httpx's own 5 s keepalive expiry, so keeping as many idle as the ceiling does
    # not mean holding a fleet's worth of open sockets open: it means a burst does not have to re-dial
    # for the five seconds it is running.
    return httpx.Limits(max_connections=ceiling, max_keepalive_connections=ceiling)


class NoStoreCookieJar(httpx.Cookies):
    """A cookie jar that never remembers (#529).

    httpx keeps a cookie jar per client. While a client was built per attempt that jar was
    unobservable: it died with the attempt, so an engine's `Set-Cookie` went into an object nothing
    reused. Reuse one client per server and the jar becomes shared state between the callers riding it
    — a cookie the engine set for caller A would be sent on caller B's next request to that machine,
    on the router's own origin and beside the router's own engine credential. The response allow-list
    already stops an engine's cookie reaching a *caller* (#267); this stops one travelling sideways,
    between callers.

    One method is overridden because that is the whole mechanism: nothing is ever stored, so the jar
    stays empty, and httpx's `_merge_cookies` (`_client.py:413`) then leaves a request's own `Cookie`
    header alone. The jar is therefore not the place where a caller's cookies are stopped — #950 drops
    `cookie` at `_forward_headers`, one gate earlier — and `tests/test_upstream_clients.py` asserts both
    halves: that this jar stores nothing, and that it does not *strip* what it is given. A jar that
    stripped would look identical here while forwarding less than the transport promises.
    """

    def extract_cookies(self, response: httpx.Response) -> None:
        """Ignore whatever the engine offered to set."""


class ServerClient(httpx.AsyncClient):
    """An `AsyncClient` shaped for one inference server (#529): stateless about who is riding it.

    The only thing this subclass does is install :class:`NoStoreCookieJar`. It has to be a subclass
    because `httpx.Client.__init__` builds its own `Cookies(cookies)` from its argument, so passing a
    no-store jar to `cookies=` gets copied into a real one (`_client.py:211`).
    """

    def __init__(self, *args: object, **kwargs: object) -> None:
        kwargs.pop("cookies", None)  # the jar below is the whole argument; nothing seeds it
        super().__init__(*args, **kwargs)
        self._cookies = NoStoreCookieJar()


def upstream_timeout() -> httpx.Timeout:
    """The four timeouts every dispatch attempt to an engine runs under.

    A **construction-time read** (#529): it is stamped into the client, so an edit on the Settings page
    reaches a live client through `config.TRANSPORT_CONSTRUCTION_SETTINGS` and the revision counter
    beside it, not by this function being called again per request. Add a settings read here and that
    list has to gain the key in the same commit — one guard test checks the two agree.
    """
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


class _EngineAddressGuardedBackend(httpcore.AsyncNetworkBackend):
    """Connect-time address range check for a direct row the health cycle saw as public (#1037).

    Wraps httpcore's AnyIO backend at the **connection** layer, so the lookup happens when a new
    connection is dialled — not per request on a reused keepalive socket, and never for a row that
    was private/LAN at its last health cycle (#289's dispatch-path rule for those rows is untouched).
    If the host now resolves into the private/loopback/metadata tiers, the dial is refused before any
    socket opens: a public-tier row that suddenly answers privately is a DNS-rebinding attempt or an
    unexpected move, and it is logged as `engine_address_rebind_refused` and recorded as a failed
    attempt by the dispatch walk (it surfaces as a ConnectError/transport_error).
    """

    def __init__(self, inner: httpcore.AsyncNetworkBackend, *, server_id: int,
                 server_name: str, engine_url: str) -> None:
        self._inner = inner
        self._server_id = server_id
        self._server_name = server_name
        self._engine_url = engine_url

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 — httpcore protocol signature

        local_address: str | None = None,
        socket_options: object = None,
    ) -> httpcore.AsyncNetworkStream:
        check = await asyncio.to_thread(
            engine_address_check, self._engine_url, allow_private=False
        )
        if check.verdict is not None:
            log.warning(
                "engine_address_rebind_refused",
                server_id=self._server_id,
                server_name=self._server_name,
                tier=check.verdict.tier,
                address=check.verdict.address,
                reason=check.verdict.reason,
            )
            raise httpcore.ConnectError(
                f"engine address refused at connect time: {check.verdict.reason}"
            )
        return await self._inner.connect_tcp(
            host=host, port=port, timeout=timeout, local_address=local_address,
            socket_options=socket_options,  # type: ignore[arg-type]
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109 — httpcore protocol signature

        socket_options: object = None,
    ) -> httpcore.AsyncNetworkStream:
        return await self._inner.connect_unix_socket(
            path=path, timeout=timeout,
            socket_options=socket_options,  # type: ignore[arg-type]
        )

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def _direct_transport(server: Server) -> httpx.AsyncHTTPTransport:
    """The direct-mode transport, with the #1037 connect-time guard on public-tier rows."""
    limits = upstream_limits(server)
    if not server.engine_address_public:
        return httpx.AsyncHTTPTransport(
            retries=0, verify=upstream_ssl_context(), limits=limits,
        )
    transport = httpx.AsyncHTTPTransport(
        retries=0, verify=upstream_ssl_context(), limits=limits,
    )
    # Rebuild the pool (same settings httpx just made) with the guarded network backend. httpx's
    # transport has no `network_backend=` parameter, so replacing the private pool is the smallest
    # seam that keeps its request/TLS handling intact.
    transport._pool = httpcore.AsyncConnectionPool(
        ssl_context=upstream_ssl_context(),
        max_connections=limits.max_connections,
        max_keepalive_connections=limits.max_keepalive_connections,
        keepalive_expiry=limits.keepalive_expiry,
        network_backend=_EngineAddressGuardedBackend(
            httpcore.AnyIOBackend(),
            server_id=server.id or 0,
            server_name=server.name,
            engine_url=server.engine_url,
        ),
    )
    return transport


def build_client(server: Server, protocol: str = OPENAI) -> ServerClient:
    """Construct the client addressed at one server through its transport.

    ``protocol`` (#163 Phase 2) selects the credential shape the engine is handed: the wire
    adapter's ``engine_auth_headers`` decides the header names, so a stored key reaches an
    Anthropic-speaking engine as ``x-api-key`` too. Callers that only speak OpenAI (health
    probes, realtime, responses relays) keep the default.

    **Callers do not call this.** Ask `proxy/upstream_clients.client_for` for a client and
    :meth:`ClientHandle.release` when done with it: this returns a live client with a connection pool
    and no owner, and the whole point of #529 is that the owner is not whoever happens to be dispatching
    a request. It is public because the construction shape is what several tests assert on directly
    (the credential header, the TLS context, the timeouts), and because the cache itself is its only
    other user.

    Two things a per-attempt client got for free and a reused one has to be told: how many connections
    it may hold, and that it may not keep cookies between the callers that share it
    (:class:`NoStoreCookieJar`). The ceiling is :func:`upstream_limits`, and it goes to the
    **transport**, not to the client: `AsyncClient(limits=...)` only configures the default transport
    httpx builds when it is *not* given one, so passing it beside `transport=` would be a number that
    binds nothing — which is why the argument is absent below.
    """
    # The engine's own credential (if configured) rides on the outbound request. The
    # caller's router key was already stripped by _forward_headers, so this is the engine's
    # key, not the client's. For tunnel mode it travels with the request down the tunnel
    # (TunnelTransport forwards request.headers) and the agent relays it to the local
    # engine — so the agent never needs to store it.
    headers: dict[str, str] = {}
    if server.engine_api_key_enc:
        # `EngineKeyUnreadable` propagates on purpose: the proxy turns it into an OpenAI-shaped
        # `server_misconfigured`, and the probe paths log it naming the server (#247). Since #529 the
        # exception travels out of the cache's build step, so a call site catches it exactly where it
        # caught it before: at the moment it asked for a client.
        key = decrypt_engine_key(
            server.engine_api_key_enc, server_id=server.id, server_name=server.name
        )
        headers.update(wire_for(protocol).engine_auth_headers(key))
    if server.connect_mode == ConnectMode.tunnel:
        # No `limits=` here: TunnelTransport has no connection pool to bound (§ `upstream_limits`).
        return ServerClient(
            transport=TunnelTransport(server.id),
            base_url="http://tunnel.invalid",
            headers=headers,
            timeout=upstream_timeout(),
        )
    return ServerClient(
        # `retries=0` is per-client on purpose; the TLS context is per-process (#628) and is passed in
        # rather than rebuilt — see the note above `_ssl_context`. Without it httpx would build a fresh
        # OpenSSL context here for every server this process has ever cached a client for.
        transport=_direct_transport(server),
        base_url=server.engine_url,
        headers=headers,
        timeout=upstream_timeout(),
    )
