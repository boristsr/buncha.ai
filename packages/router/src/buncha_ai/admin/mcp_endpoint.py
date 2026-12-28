"""The router serves MCP itself at `/mcp` (#1160): point your harness at the router's own URL.

The standalone MCP package (`buncha-ai-mcp`, #62) is a process beside the router that calls its REST
API with an operator's token. That is two things to run and two secrets: the token the *server*
presents upstream (`BUNCHA_AI_ADMIN_TOKEN`) and the token callers present to *it*
(`BUNCHA_AI_MCP_AUTH_TOKEN`, #272). Mounted here, the endpoint has one credential — the router's own
`lr-admin-…` token — and the caller's identity is that token, so what an agent may do through MCP is
exactly what it may do through REST, decided once by the routes.

Three pieces make that work, and each needs the running router, so each lives here rather than in the
MCP package:

1. **`CallerAuth`** refuses a request that presents no admin API token, and before MCP does anything
   asks this router's own `get_current_user` whether the token is real. It is the same dependency the
   REST routes run, including the expiry rule (#60), the password-change retirement (#347) and the
   deleted-account rule (#292), so this door cannot drift from them and cannot be looser than them.
2. **`CURRENT_CALLER`** carries the accepted credential and the caller's own address into the tool
   handlers. Anyio copies the current context when it spawns a task (`_asyncio.py:2820`), and the SDK
   spawns the per-request server task inside `handle_request`
   (`streamable_http_manager.py:_handle_stateless_request`), so a value set here is visible to the tool
   that runs later in the same request. That is what lets one `RouterClient` serve every caller instead
   of rebuilding 36 tool definitions per request.
3. **`InProcessTransport`** answers those calls by handing them to this app through `httpx.ASGITransport`
   — no socket, no second port, no CORS question — with the caller's bearer re-attached and the caller's
   Host kept, so a snippet card still prints the public address its operator published (#450) rather
   than an internal one.

The session manager is opened by the router's own lifespan (`McpEndpoint.run`), because Starlette does
not run the lifespan of a delegated sub-app: `streamable_http_app()` needs `run()` around it or every
request raises "Task group is not initialized". `run()` is once-per-instance in this SDK, so a fresh
endpoint is built on each startup — which is also what lets a process restart its own app, as the test
suite does, without inheriting a closed task group.

A caller gets **one JSON object per POST**, not an SSE stream (`json_response` in `run()`): the reason is
a process-global in `sse_starlette` that has nothing to do with this endpoint's own state.
"""
from __future__ import annotations

import contextvars
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from buncha_ai_mcp.client import RouterClient
from buncha_ai_mcp.server import build_server

from ..auth.deps import get_current_user
from ..db import get_session_factory

MCP_PATH = "/mcp"
# The address the in-process calls are written against. Nothing is dialled: `InProcessTransport`
# rewrites it to the caller's own scheme and Host before handing the request to this app, so it only
# has to be a well-formed URL for httpx to build a request out of.
INTERNAL_BASE = "http://buncha.internal"
# Tool calls can be slow: `import_config` applies a whole document, and `get_server` is polled while a
# tunnel agent connects. The standalone package uses 30 s against a remote router; these calls are this
# process's own database reads, so a longer ceiling costs nothing and a shorter one cuts off work.
CALL_TIMEOUT_S = 120.0
_REALM = 'Bearer realm="buncha-ai"'


@dataclass(frozen=True)
class Caller:
    """The credential to act as, and the address the caller reached it on."""

    token: str
    scheme: str
    host: str

    @property
    def port(self) -> int | None:
        """The port the Host header names, or None when it names none."""
        return urlsplit(f"//{self.host}").port


CURRENT_CALLER: contextvars.ContextVar[Caller | None] = contextvars.ContextVar(
    "buncha_mcp_caller", default=None
)


class NoCaller(RuntimeError):
    """A tool was called outside an authenticated `/mcp` request.

    Not a `RouterAPIError`: no route refused anything — there was no caller to act as. It can only mean
    a bug (a tool invoked from outside `CallerAuth`), and naming that beats sending an anonymous
    request into the admin API and reporting its confusing 401.
    """


class InProcessTransport(httpx.AsyncBaseTransport):
    """Routes an admin-API call into this app, as the caller of the MCP request that asked for it.

    The bearer is attached per call rather than baked into the client, and the scheme and Host are the
    caller's, for two reasons: `snippets.client_base_url` derives a snippet's public base from the
    request it is answering (#450), and an agent reading a card back through MCP should see the address
    it would actually call — not `buncha.internal`.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._inner = httpx.ASGITransport(app=app)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        caller = CURRENT_CALLER.get()
        if caller is None:
            raise NoCaller(
                "this MCP tool call has no authenticated caller. Tools run inside a request to "
                f"{MCP_PATH} that presented an admin API token; anything else is a bug, not a refusal."
            )
        request.url = request.url.copy_with(scheme=caller.scheme, host=caller.host, port=caller.port)
        request.headers["authorization"] = f"Bearer {caller.token}"
        return await self._inner.handle_async_request(request)


def _bearer(scope: Scope) -> str | None:
    """The raw token in `Authorization: Bearer …`, or None for anything else.

    Only this form is accepted: `get_current_user`'s cookie path is deliberately unreachable from
    `/mcp`, because an MCP client presents a bearer and a browser cookie riding along would make a
    web page's session the credential an agent's tools act on.
    """
    headers: list[tuple[bytes, bytes]] = list(scope.get("headers", []))
    for name, value in headers:
        if name != b"authorization":
            continue
        scheme, _, token = value.decode("latin-1").strip().partition(" ")
        if scheme.lower() == "bearer" and token.strip():
            return token.strip()
    return None


def _host_of(scope: Scope) -> str:
    """The Host header, or the internal name when a transport sent none.

    Kept verbatim (port included) because `client_base_url` composes `scheme://netloc` from it.
    """
    headers: list[tuple[bytes, bytes]] = list(scope.get("headers", []))
    for name, value in headers:
        if name == b"host" and value:
            return value.decode("latin-1").strip()
    return urlsplit(INTERNAL_BASE).netloc


def _refusal(detail: str | None) -> JSONResponse:
    """The one 401 this door answers with, or the router's own sentence when it has one.

    A token with no account behind it gets the generic instruction, which is the actionable text: mint a
    token and send it. A token that exists but was retired (#347) gets the router's sentence, because
    that is the one telling the caller to re-mint rather than to retry.
    """
    return JSONResponse(
        {"detail": detail or (
            "MCP needs an admin API token. Send 'Authorization: Bearer lr-admin-…' — mint one on the "
            "Tokens page or with POST /admin/api/v1/tokens, and note that it is shown once "
            "(docs/admin-api.md). Every tool here calls the admin API as that account, so this endpoint "
            "grants exactly what that token grants and no more."
        )},
        status_code=401,
        headers={"WWW-Authenticate": _REALM},
    )


class CallerAuth:
    """Refuse the request unless this router accepts its bearer, then run it as that account."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        raw = _bearer(scope)
        if raw is None:
            await _refusal(None)(scope, receive, send)
            return
        account, refused = await self._accept(raw, scope)
        if account is None:
            await _refusal(refused)(scope, receive, send)
            return
        held = CURRENT_CALLER.set(Caller(token=raw, scheme=scope.get("scheme", "http"),
                                         host=_host_of(scope)))
        try:
            await self.app(scope, receive, send)
        finally:
            CURRENT_CALLER.reset(held)

    @staticmethod
    async def _accept(raw: str, scope: Scope) -> tuple[str | None, str | None]:
        """Ask the REST API's own dependency whether this bearer names an account.

        The session is closed before this returns, so the tool call that follows opens its own: #183's
        single-writer SQLite slot must not be held across a handler by a dependency nobody is awaiting.
        `Request(scope)` is only ever read for cookies, which the bearer branch never reaches.
        """
        try:
            factory = get_session_factory()
            async with factory() as session:
                user = await get_current_user(
                    Request(scope), db=session,
                    credentials=HTTPAuthorizationCredentials(scheme="Bearer", credentials=raw),
                )
        except HTTPException as refused:
            detail = refused.detail if isinstance(refused.detail, str) else str(refused.detail)
            return None, detail
        return (None if user is None else str(user.username)), None


class McpEndpoint:
    """The `/mcp` surface of one running router process.

    Built at `create_app()` and delegated to by the route registered beside it; opened by the router's
    lifespan, which is the only place the SDK's task group can be entered. Before startup it answers 503
    with the reason: "no route" would say the feature is absent, and the SDK's own "Task group is not
    initialized" says something an operator cannot act on.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app
        self._target: ASGIApp | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self._target is None:
            await JSONResponse(
                {"detail": f"{MCP_PATH} is not open in this process: startup has not finished, or the "
                           "router is shutting down."},
                status_code=503,
            )(scope, receive, send)
            return
        await self._target(scope, receive, send)

    @property
    def started(self) -> bool:
        """Whether the session manager is open."""
        return self._target is not None

    @asynccontextmanager
    async def run(self) -> AsyncGenerator[None]:
        """Open the session manager for this process's lifetime; close it on shutdown.

        Stateless HTTP: one request, one transport, no session id carried between them. That is the
        right shape here, and it is what makes `CURRENT_CALLER` safe — a session that outlived its
        request would carry one caller's credential into another caller's tool call.

        A startup nested inside another one shares the manager the outer frame opened: several of the
        suite's helpers open the app's lifespan inside a client's own, and only the outer frame closes
        what it opened. Sequential startups are different — a fresh endpoint is built each time, because
        this SDK's `run()` is once-per-instance — which is what lets a process restart its own app.
        """
        if self._target is not None:
            yield
            return
        client = RouterClient(
            httpx.AsyncClient(
                transport=InProcessTransport(self._app),
                base_url=INTERNAL_BASE,
                timeout=CALL_TIMEOUT_S,
            ),
            # One client for the process, a different bearer per request: `InProcessTransport`
            # substitutes whatever credential `CURRENT_CALLER` holds. `cache_role=False` (#1218) is what
            # keeps the config route that choice belongs to the caller rather than to whoever asked
            # first — a remembered role here answered an admin with one account's rows, and answered an
            # ordinary account with the admin route's 403.
            cache_role=False,
        )
        server = build_server(client)
        # The SDK's Host/Origin guard is off deliberately. It exists to stop a browser being tricked
        # into calling a loopback service it should not reach; here the gate is the router's own admin
        # token, which a hostile page does not have, and the router already owns the public-address
        # question (`public_url` #450, the cookie-write origin floor #964, `log_public_posture` #1034).
        # Checking Host against the bind address would break the deployment behind a TLS proxy, where
        # the Host an agent sends is the published name and not the socket's.
        self._target = CallerAuth(server.streamable_http_app(
            streamable_http_path=MCP_PATH,
            stateless_http=True,
            # One JSON-RPC answer per POST, not an SSE stream. The spec allows either for a response
            # that is a single message, and every MCP client reads both; the router's tools answer with
            # one result each, so streaming buys nothing here and costs a dependency on
            # `sse_starlette.AppStatus.should_exit`, a **process-global** drain flag that uvicorn's own
            # signal handler sets. Any other server in this process asking to exit (the suite starts
            # dozens, and a router mounted under another ASGI app has one beside it) made every later
            # `/mcp` answer headers with an empty body: the response's exit-signal listener returned at
            # once and cancelled its own task group, so the caller got a 200 with nothing to parse. A
            # JSON body is written by the route, so a caller now gets the answer or a failed request,
            # never a silence that looks like success.
            json_response=True,
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        ))
        try:
            async with server.session_manager.run():
                yield
        finally:
            self._target = None
            await client.aclose()
