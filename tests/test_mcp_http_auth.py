"""#272: the MCP server's HTTP transports authenticate their caller and keep the Host check on.

The package authenticates *itself* to the router (`client.py`'s outbound bearer header) and used to
authenticate nobody connecting *to it* — while its tools are admin-API calls, two of which mint
shown-once tunnel credentials. It also relied on the SDK's Host/Origin protection, which the SDK
switches on only when the bind string is literally `127.0.0.1`, `localhost` or `::1`: `--host 0.0.0.0`
(and even `--host 127.0.0.2`) answered every `Host` and `Origin`.

Both halves are exercised against the real transport apps, on loopback ports only: `127.0.0.2` is
inside the loopback range but outside the SDK's three names, so it is the same class of bind as the
documented `0.0.0.0` without reaching a public interface. stdio keeps its trust model — the local
harness that spawned the process — and is asserted to need no inbound credential.

#383 adds the third shape: a bind that names *nothing*. `--host ""` binds `0.0.0.0` like the wildcard
the guard already refused, and used to get away with it while interpolating its way into the `:*`
pattern that switches the Host check off, so it is refused at startup and cannot reach that pattern
by any route.
"""
from __future__ import annotations

import asyncio
import socket
import sys
from pathlib import Path

import httpx
import uvicorn
from mcp.server.mcpserver import MCPServer

from buncha_ai_mcp.client import RouterClient
from buncha_ai_mcp.http_guard import (
    ALLOWED_HOSTS_ENV,
    AUTH_TOKEN_ENV,
    WILDCARD_HOSTS,
    BearerAuthMiddleware,
    _default_hosts,
    allowed_hosts_from_env,
    binds_every_interface,
    build_http_app,
    caller_token,
    transport_security,
)
from buncha_ai_mcp.server import build_server, main

CALLER_TOKEN = "mcp-caller-token-abc"
AUTH = {"authorization": f"Bearer {CALLER_TOKEN}"}

INITIALIZE = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "probe", "version": "1"},
    },
}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _start(app, port: int, bind: str = "127.0.0.1"):
    config = uvicorn.Config(app, host=bind, port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            return server, task
        await asyncio.sleep(0.05)
    raise RuntimeError(f"server on port {port} failed to start")


async def _shutdown(server, task) -> None:
    server.should_exit = True
    try:
        await asyncio.wait_for(task, timeout=5)
    except (TimeoutError, asyncio.CancelledError, Exception):
        pass


async def _post(url: str, *, headers: dict[str, str] | None = None,
                body: dict | None = None) -> httpx.Response:
    async with httpx.AsyncClient(timeout=10.0) as client:
        return await client.post(
            url, json=INITIALIZE if body is None else body,
            headers={"content-type": "application/json",
                     "accept": "application/json, text/event-stream", **(headers or {})},
        )


async def _initialize(url: str, *, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], str]:
    """An `initialize` POST's status, response headers and first SSE `data:` payload.

    #862: this transport answers `initialize` with `text/event-stream` and **no** `Content-Length` —
    the response headers go out as soon as the response starts (`sse.py:401`) and the events follow.
    A non-streaming `client.post()` buffers until the stream ends and hands back `.text`, so an
    assertion on that string cannot tell a stream that produced nothing from one that was cut short:
    both read as `''`, and the failure printed `assert ('serverInfo' in '')` with nothing in it.

    Reading one event at a time under a bound is what separates them. A stream that ends with no
    event says the server sent headers and nothing else; a stream that never ends raises httpx's own
    read timeout, which names the client giving up. Either way the evidence below carries the status,
    the content type and the byte count rather than an empty string.
    """
    async with httpx.AsyncClient(timeout=10.0) as client:
        async with client.stream(
            "POST", url, json=INITIALIZE,
            headers={"content-type": "application/json",
                     "accept": "application/json, text/event-stream", **(headers or {})},
        ) as response:
            status, seen = response.status_code, dict(response.headers)
            event = ""
            async for line in response.aiter_lines():
                if line.startswith("data:"):
                    event = line[len("data:"):].strip()
                    break
            return status, seen, event


def _inner_app(status: int = 200):
    """A stand-in for the SDK app, so a middleware test can see whether it was entered."""
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"inner"})
    return app


# --------------------------------------------------------------------------- the caller's credential
async def test_an_unauthenticated_caller_never_reaches_the_mcp_app() -> None:
    """401 with a `WWW-Authenticate` header, and the wrapped app is not entered at all: an
    unauthenticated caller must not get as far as the tool layer, where the admin token lives.
    """
    entered = []

    async def inner(scope, receive, send):
        entered.append(scope["path"])

    wrapped = BearerAuthMiddleware(inner, CALLER_TOKEN)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=wrapped),
                                 base_url="http://testserver") as c:
        r = await c.post("/mcp", json=INITIALIZE)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == 'Bearer realm="buncha-ai-mcp"'
    assert AUTH_TOKEN_ENV in r.text
    assert entered == [], "the refusal must happen before the tool layer, not inside it"


async def test_the_scheme_is_part_of_the_comparison() -> None:
    """A raw token without `Bearer `, and a wrong token, are both refusals: the comparison is against
    the whole header value, so there is no shorter form a client can stumble into.
    """
    wrapped = BearerAuthMiddleware(_inner_app(), CALLER_TOKEN)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=wrapped),
                                 base_url="http://testserver") as c:
        assert (await c.post("/mcp", json=INITIALIZE, headers={"authorization": CALLER_TOKEN})).status_code == 401
        assert (await c.post("/mcp", json=INITIALIZE,
                             headers={"authorization": "Bearer wrong"})).status_code == 401
        assert (await c.post("/mcp", json=INITIALIZE,
                             headers={"authorization": f"Bearer {CALLER_TOKEN}"})).status_code == 200


async def test_only_http_scopes_are_gated() -> None:
    """uvicorn has to reach the SDK app's lifespan to start its session manager, so the guard covers
    `http` scopes only — refusing `lifespan.startup` would leave the endpoint unable to serve anything
    at all, which reads as a broken server rather than a secured one.
    """
    entered = []

    async def inner(scope, receive, send):
        entered.append(scope["type"])
        await send({"type": "lifespan.startup.complete"})

    sent: list[dict] = []

    async def receive():
        return {"type": "lifespan.startup"}

    async def send(message):
        sent.append(message)

    await BearerAuthMiddleware(inner, CALLER_TOKEN)({"type": "lifespan"}, receive, send)
    assert entered == ["lifespan"] and sent == [{"type": "lifespan.startup.complete"}]


def test_the_guard_refuses_to_be_constructed_with_an_empty_token() -> None:
    """An empty token is #272 itself, so the constructor rejects it rather than silently matching "".
    """
    try:
        BearerAuthMiddleware(_inner_app(), "")
    except ValueError as exc:
        assert "#272" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected ValueError for an empty caller token")


# --------------------------------------------------------------------------- refusing to start open
def test_an_http_transport_refuses_to_start_without_a_caller_token(monkeypatch) -> None:
    """`RouterClient.from_env` already refuses to run without the router token; the inbound half has
    the same shape, because starting an open MCP port is the bug this ticket is about."""
    monkeypatch.delenv(AUTH_TOKEN_ENV, raising=False)
    try:
        caller_token("127.0.0.1")
    except RuntimeError as exc:
        assert AUTH_TOKEN_ENV in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected RuntimeError with no caller token")


def test_a_stdio_server_needs_no_inbound_credential(monkeypatch) -> None:
    """The stdio trust model is unchanged: the caller is the harness that spawned the process, and it
    can already read the environment. `main()` must not demand the inbound token on that path.
    """
    monkeypatch.setenv("BUNCHA_AI_ADMIN_TOKEN", "lr-admin-whatever")
    monkeypatch.delenv(AUTH_TOKEN_ENV, raising=False)
    started = {}

    def fake_run(self, transport="stdio", **kwargs):  # replacing MCPServer.run
        started["transport"] = transport
        started["kwargs"] = kwargs

    monkeypatch.setattr(MCPServer, "run", fake_run)
    main(["--transport", "stdio"])
    assert started == {"transport": "stdio", "kwargs": {}}


def test_a_wildcard_bind_demands_the_host_allow_list(monkeypatch) -> None:
    """`--host 0.0.0.0` cannot be Host-checked without knowing which names serve the port, so it is
    refused at startup rather than served with the check silently off."""
    monkeypatch.setenv(AUTH_TOKEN_ENV, CALLER_TOKEN)
    monkeypatch.delenv(ALLOWED_HOSTS_ENV, raising=False)
    try:
        caller_token("0.0.0.0")
    except RuntimeError as exc:
        assert ALLOWED_HOSTS_ENV in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected RuntimeError for a wildcard bind with no allow-list")
    assert caller_token("127.0.0.1") == CALLER_TOKEN  # loopback needs no allow-list

    monkeypatch.setenv(ALLOWED_HOSTS_ENV, "router.example:8081, gpu.internal:8081")
    assert allowed_hosts_from_env() == ["router.example:8081", "gpu.internal:8081"]
    settings = transport_security("0.0.0.0", allowed_hosts_from_env())
    assert settings.enable_dns_rebinding_protection is True
    assert settings.allowed_hosts == ["router.example:8081", "gpu.internal:8081"]
    assert "http://router.example:8081" in settings.allowed_origins


def test_the_empty_bind_is_a_wildcard_and_is_refused_at_startup(monkeypatch) -> None:
    """#383: uvicorn binds an empty `--host` to `0.0.0.0` (checked with `ss -ltn`), so it is the same
    wildcard as `--host 0.0.0.0` in a spelling the guard did not know. #365 made the empty value the
    router's documented default bind, so carrying that habit across to the MCP server is the easy way
    to reach this, and the MCP default (`127.0.0.1`) means it is never an accident.
    """
    monkeypatch.setenv(AUTH_TOKEN_ENV, CALLER_TOKEN)
    monkeypatch.delenv(ALLOWED_HOSTS_ENV, raising=False)
    assert "" in WILDCARD_HOSTS
    for wildcard in ("", "   ", "0.0.0.0", "::"):
        assert binds_every_interface(wildcard), wildcard
        try:
            caller_token(wildcard)
        except RuntimeError as exc:
            assert ALLOWED_HOSTS_ENV in str(exc)
        else:  # pragma: no cover
            raise AssertionError(f"expected RuntimeError for the wildcard bind {wildcard!r}")
    # an operator who did write the names down gets the server they asked for
    monkeypatch.setenv(ALLOWED_HOSTS_ENV, "router.example:8081")
    assert caller_token("") == CALLER_TOKEN
    settings = transport_security("", allowed_hosts_from_env())
    assert settings.enable_dns_rebinding_protection is True
    assert settings.allowed_hosts == ["router.example:8081"]


def test_no_bind_ever_produces_the_open_host_pattern() -> None:
    """The other half of #383, and the one that keeps it from coming back. The wildcard refusal is one
    tuple entry and could be undone by anyone; interpolating the bind into `:*` is what made the empty
    value dangerous, because that is the pattern this module calls the opt-out. So: no input that has a
    default answer yields a pattern with an empty host part, and the wildcards get no answer at all.
    """
    named = ["127.0.0.1", "localhost", "::1", "127.0.0.2", "10.0.0.5", "router.example"]
    wildcards = ["", "   ", "0.0.0.0", "::"]
    for host in named + wildcards:
        try:
            hosts = _default_hosts(host)
        except ValueError as exc:
            assert binds_every_interface(host), f"{host!r} was refused but names one interface"
            assert ALLOWED_HOSTS_ENV in str(exc)
            continue
        assert not binds_every_interface(host), f"{host!r} has a default but binds everything"
        assert ":*" not in hosts, f"{host!r} yielded the opt-out pattern"
        for pattern in hosts:
            assert pattern.split(":")[0].strip(), f"{host!r} yielded a pattern with no host: {pattern}"
    assert _default_hosts("10.0.0.5") == ["10.0.0.5:*", "127.0.0.1:*", "localhost:*", "[::1]:*"]
    assert _default_hosts("127.0.0.1") == ["127.0.0.1:*", "localhost:*", "[::1]:*"]


def test_a_named_non_loopback_bind_allows_that_address_only() -> None:
    settings = transport_security("10.0.0.5")
    assert settings.enable_dns_rebinding_protection is True
    assert "10.0.0.5:*" in settings.allowed_hosts
    assert "127.0.0.1:*" in settings.allowed_hosts  # a same-box reverse proxy keeps working


async def test_a_bind_outside_the_sdk_s_three_names_still_refuses_a_foreign_host() -> None:
    """127.0.0.2 is loopback but not one of `127.0.0.1` / `localhost` / `::1`, so the SDK used to turn
    protection off for it — the same class of bind as the documented `--host 0.0.0.0`. With the caller's
    credential present, a foreign `Host` is still 421 and a foreign `Origin` still 403.
    """
    port = _free_port()
    mcp = build_server(RouterClient(httpx.AsyncClient()))
    app = build_http_app(mcp, transport="sse", host="127.0.0.2", token=CALLER_TOKEN)
    server, task = await _start(app, port, bind="127.0.0.2")
    messages = f"http://127.0.0.2:{port}/messages/"
    try:
        anonymous = await _post(messages, body={})
        assert anonymous.status_code == 401, anonymous.text

        bad_host = await _post(messages, headers={**AUTH, "host": "evil.example"}, body={})
        assert bad_host.status_code == 421, bad_host.text

        evil_origin = await _post(messages, headers={**AUTH, "origin": "http://evil.example"}, body={})
        assert evil_origin.status_code == 403, evil_origin.text

        allowed = await _post(messages, headers=AUTH, body={})
        assert allowed.status_code not in (401, 421, 403), allowed.text  # reached the SDK handler
    finally:
        await _shutdown(server, task)


async def test_the_streamable_http_endpoint_answers_only_for_a_credentialed_caller() -> None:
    """The pen pass' headline case, now a test: `initialize` used to answer 200 with no credential and
    hand out the tool surface — including `create_server` and `regenerate_token`, which mint shown-once
    tunnel tokens. The loopback bind keeps its Host check too.
    """
    port = _free_port()
    mcp = build_server(RouterClient(httpx.AsyncClient()))
    app = build_http_app(mcp, transport="streamable-http", host="127.0.0.1", token=CALLER_TOKEN)
    server, task = await _start(app, port)
    url = f"http://127.0.0.1:{port}/mcp"
    try:
        anonymous = await _post(url)
        assert anonymous.status_code == 401, anonymous.text

        status, seen, event = await _initialize(url, headers=AUTH)
        # #862: the evidence travels with the assertion, so a failure names which side went quiet
        # instead of printing an empty string.
        evidence = (f"status={status} content-type={seen.get('content-type')} "
                    f"content-length={seen.get('content-length')} "
                    f"mcp-session-id={seen.get('mcp-session-id')} event={event[:160]!r}")
        assert status == 200, evidence
        assert "serverInfo" in event and "buncha-ai-admin" in event, evidence

        foreign_host = await _post(url, headers={**AUTH, "host": "evil.example"})
        assert foreign_host.status_code == 421, foreign_host.text
    finally:
        await _shutdown(server, task)


# --------------------------------------------------------------------------- what an operator is told
def test_the_help_text_names_the_inbound_credential(capsys) -> None:
    """An operator who only reads `--help` has to learn that the HTTP transports need a caller token;
    that variable used to exist nowhere but in the source.
    """
    try:
        main(["--help"])
    except SystemExit as exc:
        assert exc.code == 0
    out = capsys.readouterr().out
    assert AUTH_TOKEN_ENV in out and ALLOWED_HOSTS_ENV in out


def test_main_serves_the_guarded_app_rather_than_calling_mcp_run(monkeypatch) -> None:
    """`mcp.run()` builds and serves the app itself, so it cannot be wrapped — `main()` must build the
    app and hand *that* to uvicorn, or the caller check is not in front of anything.
    """
    seen = {}

    def fake_run(app, **kwargs):
        seen["app"] = app
        seen["kwargs"] = kwargs

    monkeypatch.setenv("BUNCHA_AI_ADMIN_TOKEN", "lr-admin-whatever")
    monkeypatch.setenv(AUTH_TOKEN_ENV, CALLER_TOKEN)
    monkeypatch.setattr(sys.modules["uvicorn"], "run", fake_run)
    main(["--transport", "streamable-http", "--port", "8123"])
    assert isinstance(seen["app"], BearerAuthMiddleware)
    assert seen["kwargs"]["port"] == 8123


def test_the_documented_0_0_0_0_form_is_no_longer_an_open_endpoint() -> None:
    """`docs/mcp.md` used to ship `--host 0.0.0.0` with no caveat, which is exactly the bind that
    switched the Host check off. The example now carries both credentials it needs."""
    text = (Path(__file__).resolve().parents[1] / "docs" / "mcp.md").read_text(encoding="utf-8")
    example = next(block for block in text.split("```") if "--host 0.0.0.0" in block)
    assert AUTH_TOKEN_ENV in example, example
    assert ALLOWED_HOSTS_ENV in example, example
