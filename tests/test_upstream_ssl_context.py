"""#628: one verifying TLS context per process, not one per dispatch attempt.

`httpx.AsyncHTTPTransport.__init__` calls `create_ssl_context(...)` unconditionally, and
`build_client()` constructed a transport per dispatch attempt, so until #628 every direct-mode request
loaded a CA bundle and built an OpenSSL context — including for `http://` engine URLs, where the
context is never used. #529 has since made the client one per server rather than one per attempt, so
the transport is built far less often; that reduces the cost of a regression here without removing it
(one context per process is still what these tests assert, and per-attempt construction is exactly what
`proxy/upstream_clients.py` now exists to prevent).
Measured on this tree against `httpx 0.28.1`, construction only (no load offered to anything):
**4.428 ms** per `AsyncHTTPTransport(retries=0)`, **0.002 ms** with a context passed in, and
`create_ssl_context(verify=True)` alone is **4.587 ms** — the context is effectively the entire cost
of constructing the transport. #530 measured the same thing end to end as 86.2 → 153.7 req/s (+78 %).

Caching it is a two-line change, which is exactly why these tests exist rather than a code comment.
A change whose whole diff is "build this once, pass it everywhere" fails in one direction only, and
catastrophically: the future edit that reaches for `ssl.SSLContext(PROTOCOL_TLS_CLIENT)` — or that
rebuilds per server and gets `verify=False` wrong once — ships a router that accepts any certificate
and still returns 200s. So the file asserts the two properties that matter, and never a duration:

* **the expensive construction happens once**, counted as calls to the factory rather than timed, so
  a loaded CI box cannot make it red for the right reason;
* **what gets cached is a verifying context** — `CERT_REQUIRED`, hostname checking on — carried all
  the way into the pool the requests actually go through.

The third group is the honest scope of the change: `create_ssl_context` appears **zero** times in
#530's tunnel-mode profile (against 197 samples on the direct arm), because `TunnelTransport` carries
the request over the agent's WebSocket and never builds an HTTP transport. A tunnel-mode
`build_client` must therefore build nothing at all, and that is asserted rather than assumed.
"""
from __future__ import annotations

import ssl

import httpx
import pytest

from buncha_ai.models import ConnectMode, Server
from buncha_ai.proxy import transport as transport_mod
from buncha_ai.proxy.transport import build_client, upstream_ssl_context


@pytest.fixture(autouse=True)
def _cold_context(monkeypatch):
    """Every test starts with no context built, and leaves the process the same way.

    The cache is process-global by design, so a test that ran first would silently supply another
    test's context and its count would read zero for the wrong reason.
    """
    monkeypatch.setattr(transport_mod, "_ssl_context", None)
    yield
    monkeypatch.setattr(transport_mod, "_ssl_context", None)


def _server(*, url: str = "http://127.0.0.1:1", mode: ConnectMode = ConnectMode.direct) -> Server:
    """An unsaved `Server` row: `build_client` reads only these fields."""
    return Server(owner_id=1, name="gpu1", connect_mode=mode, engine_url=url)


def _close(client: httpx.AsyncClient) -> None:
    """`AsyncClient` has no sync close; drop it and let the pool's objects go out of scope.

    Nothing here opens a socket — the transport is constructed, never driven — so there is no real
    connection to leak, and awaiting `aclose()` would need an event loop these tests do not have.
    """
    del client


# ------------------------------------------------------------------ the construction happens once


def test_the_context_is_built_once_across_many_clients(monkeypatch):
    """The cost property, asserted as a count of constructions rather than a stopwatch.

    Three clients were what #432's per-attempt construction meant on a three-request run, and are what
    #529's cache means for three servers: however many clients this process builds, the expensive part
    is built once. Counted rather than timed, so a loaded CI box cannot make it red for the right
    reason.
    """
    real = httpx.create_ssl_context
    built: list[bool] = []

    def counting(verify=True, cert=None, trust_env=True):
        built.append(True)
        return real(verify=verify, cert=cert, trust_env=trust_env)

    monkeypatch.setattr(httpx, "create_ssl_context", counting)

    for _ in range(3):
        client = build_client(_server())
        _close(client)

    assert len(built) == 1, (
        f"build_client constructed the TLS context {len(built)} times across 3 clients; it costs "
        "4.4 ms each and is built inside every AsyncHTTPTransport unless it is passed in"
    )


def test_a_tunnel_client_builds_no_context_at_all(monkeypatch):
    """The scope of #628, asserted: tunnel mode never reaches the HTTP transport.

    Every server on the live fleet is `connect_mode: tunnel`, and #530's tunnel-mode profile shows
    `create_ssl_context` **zero** times against 197 samples on the direct arm. So the claim here is
    not "tunnel mode is a bit cheaper" — it is that this code path is not in tunnel mode at all, and
    a change that started building a context on it would be paying for an object nothing uses.
    """
    real = httpx.create_ssl_context
    built: list[bool] = []

    def counting(verify=True, cert=None, trust_env=True):
        built.append(True)
        return real(verify=verify, cert=cert, trust_env=trust_env)

    monkeypatch.setattr(httpx, "create_ssl_context", counting)

    client = build_client(_server(url="http://tunnel.invalid", mode=ConnectMode.tunnel))
    _close(client)

    assert built == [], "tunnel mode constructed a TLS context it never uses"
    assert transport_mod._ssl_context is None


# --------------------------------------------------------- and what gets cached still verifies


def test_the_cached_context_verifies_the_peer():
    """The failure mode of this change, tested rather than trusted.

    Caching an SSL context is the kind of edit that invites `ssl.SSLContext(PROTOCOL_TLS_CLIENT)`,
    which has `verify_mode == CERT_NONE` and `check_hostname == False`: the router would then accept
    any certificate an engine host presents, over `https://`, and every status code would stay 200.
    Nothing downstream notices. So the two flags that make the difference are asserted here.
    """
    ctx = upstream_ssl_context()

    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED, (
        "the cached upstream context does not require a verified peer certificate"
    )
    assert ctx.check_hostname is True, (
        "the cached upstream context does not check the hostname against the certificate"
    )


def test_the_verifying_context_reaches_the_pool_that_dials_the_engine():
    """The context has to be the one the connection is made with, not one that was built and dropped.

    `AsyncHTTPTransport` hands its context to `httpcore.AsyncConnectionPool`, which keeps it. This is
    the boundary between "we cached a context" and "the request used it", and identity — not equality,
    which two contexts could fake — is what proves the cache is wired through.
    """
    ctx = upstream_ssl_context()
    client = build_client(_server(url="https://engine.example:8000"))
    try:
        pool = client._transport._pool  # type: ignore[attr-defined]
        assert pool._ssl_context is ctx, "the engine transport built its own context"
        assert pool._ssl_context.verify_mode == ssl.CERT_REQUIRED
    finally:
        _close(client)


def test_the_scheme_does_not_change_what_is_verified(monkeypatch):
    """An `http://` engine URL must not become the reason verification is switched off.

    The original cost was paid on `http://` too — the context was built and never used. The fix must
    not swing the other way and pass a disabled context when the scheme says TLS is irrelevant; the
    one context serves both, and a later `https://` engine on the same router gets the same trust.
    """
    real = httpx.create_ssl_context
    built: list[bool] = []

    def counting(verify=True, cert=None, trust_env=True):
        built.append(True)
        return real(verify=verify, cert=cert, trust_env=trust_env)

    monkeypatch.setattr(httpx, "create_ssl_context", counting)

    plain = build_client(_server(url="http://127.0.0.1:1"))
    tls = build_client(_server(url="https://engine.example:8000"))
    try:
        assert upstream_ssl_context().verify_mode == ssl.CERT_REQUIRED
        assert plain._transport._pool._ssl_context is tls._transport._pool._ssl_context  # type: ignore[attr-defined]
    finally:
        _close(plain)
        _close(tls)
    assert len(built) == 1


def test_each_client_is_still_its_own_object():
    """`build_client` is a constructor, not a cache: the reuse lives in `proxy/upstream_clients.py`.

    Worth keeping after #529 for the direction of the sharing. The TLS context is shared *into* each
    transport; nothing else is. Were `build_client` itself to start memoising, the cache above it would
    stop being the place lifetime is decided — and the freshness checks in
    `tests/test_upstream_clients.py` (row identity, settings revision) would no longer be what guards a
    live client.
    """
    first = build_client(_server())
    second = build_client(_server())
    try:
        assert first is not second
        assert first.timeout == second.timeout == transport_mod.upstream_timeout()
        assert first._transport is not second._transport  # type: ignore[attr-defined]
        assert first._transport._pool is not second._transport._pool  # type: ignore[attr-defined]
        assert (first._transport._pool._ssl_context  # type: ignore[attr-defined]
                is second._transport._pool._ssl_context)  # type: ignore[attr-defined]
    finally:
        _close(first)
        _close(second)
