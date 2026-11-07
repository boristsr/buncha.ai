"""Caller authentication and Host/Origin checks for the MCP server's HTTP transports (#272).

The MCP server authenticates **itself** to the router with `LLM_ROUTER_ADMIN_TOKEN`
(`client.py:32-47`); nothing in the package used to authenticate the clients connecting **to it**.
The SDK offers no credential hook — `MCPServer.streamable_http_app()` and `sse_app()` take no auth
parameter — so the wrapper has to live here. Every tool is an admin-API call, and two of them
(`create_server`, `regenerate_token`) hand out shown-once tunnel credentials, so an open MCP port
means any caller can register a tunnel server and take its token, or re-mint somebody else's agent's
token and disconnect that agent.

The only inbound check the SDK provides is the Host/Origin allow-list, and it is switched on by a
literal string comparison: `host in ("127.0.0.1", "localhost", "::1")`. Any other bind string —
`0.0.0.0`, and even `127.0.0.2` — gets `TransportSecuritySettings(enable_dns_rebinding_protection=False)`
(`transport_security.py:48`), i.e. no Host check and no Origin check at all. Both checks are therefore
built here and passed down explicitly, so a foreign `Host` is 421 whatever was bound.

Trust model, stated once: **stdio** trusts the local harness that spawned the process (it can already
read the environment, so the admin token is in the same place); **HTTP transports authenticate the
caller** with `LLM_ROUTER_MCP_AUTH_TOKEN` and refuse to start without it — the same fail-closed-at-startup
shape as `RouterClient.from_env`, which refuses to run without the router token.
"""
from __future__ import annotations

import os
import secrets

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

AUTH_TOKEN_ENV = "LLM_ROUTER_MCP_AUTH_TOKEN"
ALLOWED_HOSTS_ENV = "LLM_ROUTER_MCP_ALLOWED_HOSTS"

LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
# #383: the empty string belongs in this tuple, not beside it. uvicorn binds an empty host to
# `0.0.0.0` — measured with `ss -ltn`, which shows `0.0.0.0:<port>` for `host=""` — so `--host ""` and
# `--host 0.0.0.0` are one wildcard in two spellings, and #365 made the empty value the *router's*
# documented default bind, which is how an operator comes to write it here. The MCP server's own
# default is `127.0.0.1` (`server.py:370`), so reaching for this value is always deliberate. It is
# also the spelling that used to slip past both halves of this module's guard: it is not a loopback
# name, and `_default_hosts` interpolated it into the literal `:*` that `transport_security` treats as
# the opt-out.
WILDCARD_HOSTS = ("0.0.0.0", "::", "")


def binds_every_interface(host: str) -> bool:
    """Whether `host` names no interface at all, so the bind answers every address on the box.

    Trimmed: a whitespace-only value is the same thing to the socket layer as the empty string, and
    both mean `0.0.0.0`. Both guards below ask this instead of testing the tuple, so a wildcard cannot
    get past one by being spelled a third way.
    """
    return host.strip() in WILDCARD_HOSTS

# One shared response: `Response.__call__` renders per call and mutates nothing, so a single
# instance is safe to hand to concurrent requests.
_REFUSED = Response(
    "This MCP endpoint requires a bearer credential. Send 'Authorization: Bearer <token>' with the "
    f"value of {AUTH_TOKEN_ENV} from the server's environment.",
    status_code=401,
    headers={"WWW-Authenticate": 'Bearer realm="llm-router-mcp"'},
)


class BearerAuthMiddleware:
    """Refuse every HTTP request whose `Authorization` header is not exactly the configured token.

    Compared with `secrets.compare_digest`, and compared against the full `Bearer <token>` string
    rather than the token alone, so a caller cannot present the raw value and skip the scheme.
    Lifespan and any non-HTTP scope pass straight through — uvicorn has to reach the SDK app's
    lifespan to start the session manager.
    """

    def __init__(self, app: ASGIApp, token: str) -> None:
        if not token:
            raise ValueError("BearerAuthMiddleware needs a non-empty token; an open endpoint is #272")
        self.app = app
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        presented = next((v for k, v in scope["headers"] if k == b"authorization"), None)
        if presented is not None and secrets.compare_digest(presented, self._expected):
            await self.app(scope, receive, send)
            return
        await _REFUSED(scope, receive, send)


def allowed_hosts_from_env() -> list[str] | None:
    """`LLM_ROUTER_MCP_ALLOWED_HOSTS`, split on commas; None when unset."""
    raw = os.environ.get(ALLOWED_HOSTS_ENV, "").strip()
    if not raw:
        return None
    return [part.strip() for part in raw.split(",") if part.strip()]


def caller_token(host: str) -> str:
    """The credential HTTP callers must present, or refuse to start (#272's fail-closed rule)."""
    token = os.environ.get(AUTH_TOKEN_ENV, "").strip()
    if not token:
        raise RuntimeError(
            f"{AUTH_TOKEN_ENV} is required for the HTTP transports. These tools call the admin API "
            "with an operator token, and two of them mint shown-once tunnel credentials, so an "
            "unauthenticated MCP port hands out the operator's powers. stdio does not need this "
            "variable: its caller is the local harness that spawned the process."
        )
    if binds_every_interface(host) and allowed_hosts_from_env() is None:
        raise RuntimeError(
            f"--host {host!r} binds every interface, and the Host header cannot be checked without "
            f"knowing which names actually serve this port: set {ALLOWED_HOSTS_ENV} to a "
            "comma-separated list such as 'router.example:8081'. An empty --host is not a shorter way "
            "of writing the loopback default — uvicorn binds it to 0.0.0.0. And ':*' is not the "
            "escape hatch: this SDK matches a wildcard-port pattern by prefix, so ':*' accepts a Host "
            "whose value starts with a colon and refuses every real name a client sends. Writing the "
            "names down is the only answer that works."
        )
    return token


def transport_security(host: str, allowed_hosts: list[str] | None = None) -> TransportSecuritySettings:
    """Always-on Host/Origin protection for whatever `host` was bound to.

    A loopback bind gets the SDK's own loopback patterns (kept in parity so a local client is not
    broken by this change). A bind to one named address allows that address plus loopback — a same-box
    reverse proxy keeps working, a foreign `Host` is 421. A wildcard bind allows exactly what
    `LLM_ROUTER_MCP_ALLOWED_HOSTS` lists; it gets no patterns of its own (`_default_hosts` refuses).

    Origins are derived from the host patterns. A pattern ending `:*` is matched by *prefix*: the SDK
    takes everything before the `:` and tests `Host` for `startswith(base + ":")`, so `':*'` accepts
    only a Host header whose value begins with a colon, and refuses `evil.com:8081` (#383 measured
    this against the installed SDK, because this docstring used to call `':*'` the Host opt-out). It
    stays skipped from the origin list for a related reason: `http://:*` is not a form the SDK can
    match, so any browser-sent `Origin` is still refused while a non-browser MCP client — which sends
    no `Origin` at all — is unaffected.
    """
    hosts = allowed_hosts if allowed_hosts is not None else _default_hosts(host)
    origins: list[str] = []
    for pattern in hosts:
        if pattern == ":*":
            continue
        origins.append(f"http://{pattern}")
        origins.append(f"https://{pattern}")
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )


def _default_hosts(host: str) -> list[str]:
    """The Host patterns a *named* bind may allow on its own, derived from that bind.

    Never reached for a wildcard on the normal path: `server.py:386` runs `caller_token` first, which
    refuses a wildcard bind until the operator writes the names into `LLM_ROUTER_MCP_ALLOWED_HOSTS`.
    This function refuses them too, because the interpolation *was* the second half of #383 — an empty
    `--host` became the pattern `:*`, so that bind started with the one entry nobody had asked for
    while `--host 0.0.0.0` on the same machine refused to start. A function answering "which names may
    serve this port" cannot invent the answer for a bind that answers every address on the box, so it
    raises instead of guessing, whatever the startup check above may or may not have caught.
    """
    if host in LOOPBACK_HOSTS:
        return ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    if binds_every_interface(host):
        raise ValueError(
            f"no default Host patterns for a wildcard bind ({host!r}): the names that serve this port "
            f"have to be written down in {ALLOWED_HOSTS_ENV}, because interpolating the bind yields a "
            "pattern that stops the Host check working"
        )
    return [f"{host}:*", "127.0.0.1:*", "localhost:*", "[::1]:*"]


def build_http_app(
    mcp: MCPServer,
    *,
    transport: str,
    host: str,
    token: str,
    allowed_hosts: list[str] | None = None,
) -> ASGIApp:
    """The SDK's transport app, wrapped in this module's checks.

    `mcp.run()` cannot wrap anything — it builds the app and serves it itself — so `main()` builds
    the app here and hands it to uvicorn instead. That is the only way the caller's credential can
    be enforced: the SDK has no auth hook for these two transports.
    """
    settings = transport_security(host, allowed_hosts)
    if transport == "sse":
        app = mcp.sse_app(host=host, transport_security=settings)
    else:
        app = mcp.streamable_http_app(host=host, transport_security=settings)
    return BearerAuthMiddleware(app, token)
