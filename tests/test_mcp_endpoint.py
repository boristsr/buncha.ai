"""#1160: the router serves MCP itself at `/mcp`.

Three things are locked, in the order a caller meets them:

1. **The door.** A request with no bearer, or with a bearer this router does not accept, is refused
   before any MCP method is handled — and the refusal says how to get a token. `/mcp` is reachable
   through no other credential: a browser session cookie does not open it.
2. **The caller.** A tool runs as the account that presented the token, because the tool's REST call is
   answered by this router's own routes with that bearer. That is the whole security argument for
   hosting MCP here instead of beside the router, so it is checked as behaviour: an ordinary account
   sees its own servers through MCP and gets the router's refusal for somebody else's row.
3. **The lifespan.** The SDK's session manager must be opened by the router's own startup, and rebuilt
   on each startup rather than reused — Starlette does not run a delegated sub-app's lifespan, and this
   SDK's `run()` is once-per-instance. Two sequential startups answering `/mcp` proves both halves.

Requests are raw JSON-RPC over the SDK's streamable-HTTP transport in stateless mode, which is what an
MCP client sends: one POST, one JSON answer, no session id to carry between them.
"""
from __future__ import annotations

import json
import os
import uuid
from contextlib import asynccontextmanager
from typing import Any

import httpx
from sqlmodel import select
from sse_starlette.sse import AppStatus

from buncha_ai.auth.session_epoch import current_epoch
from buncha_ai.auth.sessions import SESSION_COOKIE, create_session_token
from buncha_ai.auth.tokens import hash_token
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import AdminApiToken, ConnectMode, Server, ServerStatus, User
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
# A version the SDK's handshake path knows, so the request is answered by the transport this endpoint
# is built on rather than by the modern-protocol dispatcher beside it.
PROTOCOL_VERSION = "2025-06-18"


async def _mint_token(username: str, *, is_admin: bool) -> tuple[int, str]:
    """Plant one account and one admin API token of its own; return the id and the raw secret."""
    raw = f"lr-admin-mcp-{uuid.uuid4().hex}"
    async with get_session_factory()() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None, "bootstrap admin missing (no lifespan)"
        user = User(username=username, password_hash=hash_password("mcppwd1234"),
                    is_admin=is_admin, is_active=True)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        session.add(AdminApiToken(user_id=user.id, created_by=admin.id, name="mcp-endpoint",
                                  token_hash=hash_token(raw)))
        await session.commit()
        assert user.id is not None
        return user.id, raw


@asynccontextmanager
async def started_app():
    """The router with its lifespan open — the state a running deployment is in."""
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver", timeout=30.0
        ) as client:
            yield client


def _post(method: str, params: dict[str, Any] | None = None, *, token: str | None = None,
          id_: int = 1) -> dict[str, str]:
    """One JSON-RPC request as an MCP client sends it."""
    headers = {"Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": PROTOCOL_VERSION}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        body["params"] = params
    return {"json": body, "headers": headers}


def _answer(response: httpx.Response) -> dict[str, Any]:
    """The JSON-RPC message out of the answer.

    The endpoint answers with one JSON object (`json_response=True`), so there is no framing to read
    past. A `data:` line is still accepted: the same message arriving streamed is the same result, and
    a test about *which account answered* should not fail on framing.
    """
    text = response.text
    if text.lstrip().startswith("{"):
        return json.loads(text)
    for line in text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    raise AssertionError(
        f"no JSON-RPC message in {response.status_code} "
        f"content-type={response.headers.get('content-type')!r} "
        f"length={len(text)} body={text[:300]!r}"
    )


def _tool_result(response: httpx.Response) -> tuple[bool, str]:
    """`(isError, text)` for a `tools/call` answer."""
    message = _answer(response)
    result = message.get("result") or {}
    text = " ".join(part.get("text", "") for part in result.get("content") or [])
    return bool(result.get("isError")), text


def _tool_rows(response: httpx.Response) -> list[dict[str, Any]]:
    """The rows a tool returned, parsed rather than searched as text.

    A substring check here would pass on `"2"` inside an engine URL and fail on nothing, which says nothing
    about ownership. A list-returning tool answers with one content part per row, so each part is parsed on
    its own and a part that is itself a list is flattened.
    """
    err, text = _tool_result(response)
    assert not err, text
    message = _answer(response)
    rows: list[dict[str, Any]] = []
    for part in (message.get("result") or {}).get("content") or []:
        payload = json.loads(part.get("text", ""))
        rows.extend(payload if isinstance(payload, list) else [payload])
    return rows


async def test_the_endpoint_is_not_there_before_startup_is():
    """No lifespan, so no session manager: `/mcp` says it is not open, and does not look like a 404.

    "No route" would tell an operator the feature is missing; the SDK's own "Task group is not
    initialized" would name something they cannot act on. Startup ordering is the only reason this
    answer exists, so it is checked rather than described.
    """
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", timeout=10.0
    ) as client:
        response = await client.post("/mcp", **_post("tools/list"))
        assert response.status_code == 503
        assert "not open" in response.json()["detail"]


async def test_a_caller_with_no_credential_is_refused_with_the_instruction():
    async with started_app() as client:
        response = await client.post("/mcp", **_post("tools/list"))
        assert response.status_code == 401
        assert "Bearer" in response.headers["WWW-Authenticate"]
        detail = response.json()["detail"]
        assert "lr-admin-" in detail and "/admin/api/v1/tokens" in detail


async def test_a_token_the_router_does_not_accept_is_refused():
    """Not a tool error: nothing is listed, and no MCP method runs, for a bearer with no account."""
    async with started_app() as client:
        response = await client.post("/mcp", **_post("tools/list", token="lr-admin-not-a-token"))
        assert response.status_code == 401
        assert "tools" not in response.text


async def _session_cookie(username: str) -> str:
    """A cookie this router accepts on its own pages: signed, current epoch (#247), real account."""
    async with get_session_factory()() as session:
        user = (await session.exec(select(User).where(User.username == username))).first()
        assert user is not None and user.id is not None, "bootstrap admin missing (no lifespan)"
        return create_session_token(user.id, await current_epoch(session))


async def test_a_browser_session_cookie_does_not_open_the_endpoint():
    """`get_current_user` also accepts a session cookie; `/mcp` deliberately reaches only its bearer branch.

    The cookie here is one the web panel would accept, so the refusal is this door's own rule and not a bad
    signature. Otherwise a page the operator is browsing could become the credential an agent's tools act
    on, with the operator's wider rights and no prompt in between.
    """
    async with started_app() as client:
        client.cookies.set(SESSION_COOKIE, await _session_cookie(ADMIN_USER))
        response = await client.post("/mcp", **_post("tools/list"))
        assert response.status_code == 401


async def test_the_endpoint_lists_the_admin_tools_it_is_built_from():
    """Same 36 tools as the stdio and standalone servers, reached over the router's own port."""
    async with started_app() as client:
        _, token = await _mint_token("mcp-list-admin", is_admin=True)
        response = await client.post("/mcp", **_post("tools/list", token=token))
        # One JSON object per POST, so an agent's client parses the answer without an SSE reader.
        assert response.headers["content-type"].startswith("application/json")
        listed = _answer(response)
        names = {tool["name"] for tool in listed["result"]["tools"]}
        assert {"create_server", "get_server", "list_models", "create_client_key"} <= names
        assert len(names) >= 30, f"only {len(names)} tools reached the client"


async def test_initialize_answers_with_the_servers_name():
    async with started_app() as client:
        _, token = await _mint_token("mcp-init-admin", is_admin=True)
        message = _answer(await client.post("/mcp", **_post(
            "initialize",
            {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
             "clientInfo": {"name": "test-harness", "version": "0"}},
            token=token)))
        assert message["result"]["serverInfo"]["name"] == "buncha-ai-admin"
        assert message["result"]["protocolVersion"] == PROTOCOL_VERSION


async def _plant_server(session_owner: int, tag: str) -> int:
    """One server belonging to `session_owner`, and its id."""
    async with get_session_factory()() as session:
        server = Server(owner_id=session_owner, name=f"mcp{tag}{uuid.uuid4().hex[:6]}",
                        connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:8000",
                        status=ServerStatus.online)
        session.add(server)
        await session.commit()
        await session.refresh(server)
        assert server.id is not None
        return server.id


async def _drop_server(server_id: int) -> None:
    async with get_session_factory()() as session:
        server = await session.get(Server, server_id)
        if server is not None:
            await session.delete(server)
            await session.commit()


async def test_a_tool_runs_as_the_account_that_presented_the_token():
    """The claim this endpoint rests on, as behaviour: the tool's call carries the caller's bearer.

    The account is ordinary, so `list_servers` is answered by the router's owner-or-admin rule (#141)
    rather than by a wider credential the server holds — which is the whole argument for hosting MCP
    here instead of beside the router. Two rows are planted, one per account, and the caller sees one.
    """
    caller_id, caller_token = await _mint_token("mcpcaller", is_admin=False)
    other_id, _ = await _mint_token("mcpother", is_admin=False)
    mine = await _plant_server(caller_id, "own")
    theirs = await _plant_server(other_id, "for")
    try:
        async with started_app() as client:
            rows = _tool_rows(await client.post(
                "/mcp", **_post("tools/call", {"name": "list_servers", "arguments": {}},
                                token=caller_token)))
            ids = {row["id"] for row in rows}
            assert mine in ids, "the caller's own server did not come back through MCP"
            assert theirs not in ids, f"MCP showed a row the caller does not own: {rows}"

            # The same tool, the same token, two rows: the caller's own answers and the other account's
            # does not. #141 answers a row outside the caller's scope with `404 Server not found` rather
            # than a 403, so the refusal hides the row instead of confirming it exists. #1163's wrapper
            # turns that into a `ToolError`, so the failed call carries the route's own sentence and the
            # caller's harness can read which rule answered rather than seeing a bare "tool failed".
            err, text = _tool_result(await client.post(
                "/mcp", **_post("tools/call", {"name": "get_server",
                                               "arguments": {"server_id": mine}},
                                token=caller_token)))
            assert not err, text
            err, refused = _tool_result(await client.post(
                "/mcp", **_post("tools/call", {"name": "get_server",
                                               "arguments": {"server_id": theirs}},
                                token=caller_token)))
            assert err, "the endpoint answered a tool call about a row its caller does not own"
            assert "router refused 404" in refused and "Server not found" in refused, \
                f"hiding, not confirming, and the sentence the caller reads: {refused!r}"
    finally:
        await _drop_server(mine)
        await _drop_server(theirs)


async def _server_name(server_id: int) -> str:
    async with get_session_factory()() as session:
        server = await session.get(Server, server_id)
        assert server is not None
        return server.name


def _tool_document(response: httpx.Response) -> dict[str, Any]:
    """The object a `tools/call` returned, parsed rather than searched as text.

    The SDK answers a dict result as JSON text (and, on the versions that carry it, a
    `structuredContent` copy of the same object). Reading the object is what lets this file assert on
    *which keys came back* — the distinction #336 draws between a whole-fleet document and a scoped one
    is a key's presence, not a substring.
    """
    err, text = _tool_result(response)
    assert not err, text
    structured = (_answer(response).get("result") or {}).get("structuredContent")
    return structured if isinstance(structured, dict) else json.loads(text)


async def test_an_ordinary_accounts_export_covers_only_its_own_rows():
    """#1218: the config route is chosen by the caller, not once per process.

    `RouterClient` remembers whether its credential is an administrator's (#336), which is correct for
    the standalone package — one process, one `BUNCHA_AI_ADMIN_TOKEN` — and wrong for the hosted
    endpoint, which builds one client for the process and substitutes a different bearer per request.
    The remembered role was then whichever caller asked first, in both directions: an ordinary account
    exporting first answered an admin's later call with one account's rows and no `settings` at all, and
    an admin exporting first answered an ordinary account with the admin route's `403` — nothing leaked,
    because the route still enforced the caller's own bearer, but the tool returned a refusal the
    caller could not act on.

    Admin first, ordinary second, admin third in one process is the order that shows both halves and
    proves neither caller poisons the other.
    """
    _admin_id, admin_token = await _mint_token("mcpadminrole", is_admin=True)
    caller_id, caller_token = await _mint_token("mpccallerrole", is_admin=False)
    other_id, _ = await _mint_token("mcpotherrole", is_admin=False)
    mine = await _plant_server(caller_id, "own")
    theirs = await _plant_server(other_id, "for")
    mine_name, theirs_name = await _server_name(mine), await _server_name(theirs)
    try:
        async with started_app() as client:
            admin_first = _tool_document(await client.post(
                "/mcp", **_post("tools/call", {"name": "export_config", "arguments": {}},
                                token=admin_token)))
            assert admin_first.get("scoped") is not True
            assert "settings" in admin_first, "an admin's document carries the instance section (#336)"
            names = {row["name"] for row in admin_first["servers"]}
            assert {mine_name, theirs_name} <= names, f"the fleet document omitted rows: {names}"

            ordinary = _tool_document(await client.post(
                "/mcp", **_post("tools/call", {"name": "export_config", "arguments": {}},
                                token=caller_token)))
            assert ordinary.get("scoped") is True, (
                "the caller after an admin was answered with the fleet document: "
                f"{sorted(ordinary)}"
            )
            assert "settings" not in ordinary, "instance settings are admin-only"
            names = {row["name"] for row in ordinary["servers"]}
            assert mine_name in names and theirs_name not in names, (
                f"a scoped export crossed accounts: {names}"
            )

            # Third call, same admin as the first: the ordinary answer in between must not have moved
            # the role the other way either.
            admin_again = _tool_document(await client.post(
                "/mcp", **_post("tools/call", {"name": "export_config", "arguments": {}},
                                token=admin_token)))
            assert admin_again.get("scoped") is not True and "settings" in admin_again, (
                f"an ordinary caller changed what an admin is answered with: {sorted(admin_again)}"
            )
    finally:
        await _drop_server(mine)
        await _drop_server(theirs)


async def test_the_endpoint_survives_a_restart_of_its_own_process():
    """Two startups, each answering: the session manager is rebuilt, not reused.

    `StreamableHTTPSessionManager.run()` raises on a second entry for one instance
    (`streamable_http_manager.py`), and the app object is module-level, so a single endpoint built at
    import time would serve the first startup in this process and then break every one after it — which
    is exactly how a suite that restarts the app would fail, and how a supervisor restart would too.
    """
    _, token = await _mint_token("mcp-restart-admin", is_admin=True)
    for attempt in (1, 2):
        async with started_app() as client:
            message = _answer(await client.post("/mcp", **_post("tools/list", token=token)))
            assert "tools" in message["result"], f"startup {attempt} did not open /mcp"


async def test_a_nested_startup_shares_the_manager_the_outer_one_opened():
    """Several of the suite's helpers open the app's lifespan inside a client's own (`admin_client`).

    The inner frame must not close the manager it did not open: that would leave the outer one answering
    503 while the process is still running, and the SDK refuses a second `run()` on the same instance
    anyway, so re-entering is not an option either.
    """
    _, token = await _mint_token("mcp-nested-admin", is_admin=True)
    async with started_app() as client:
        async with app.router.lifespan_context(app):
            message = _answer(await client.post("/mcp", **_post("tools/list", token=token)))
            assert "tools" in message["result"], "the nested startup did not answer"
        message = _answer(await client.post("/mcp", **_post("tools/list", token=token)))
        assert "tools" in message["result"], "the inner shutdown closed a manager it did not open"


async def test_the_answer_does_not_depend_on_the_process_wide_sse_drain_flag():
    """A shutdown signal from any other server in this process must not silence `/mcp`.

    `sse_starlette.AppStatus.should_exit` is a process-global, and uvicorn's signal handler sets it.
    Answered as an SSE stream, `/mcp` then returned `200` with an empty body: the response's exit-signal
    listener returned immediately and cancelled the task group that writes the stream, so the caller got
    a status that looks like success and nothing to parse. Measured this way in the full suite, where the
    modules that start live uvicorn servers run before this one. A JSON answer is written by the route,
    so the flag has nothing to cancel.
    """
    _, token = await _mint_token("mcp-drain-admin", is_admin=True)
    async with started_app() as client:
        AppStatus.should_exit = True
        try:
            message = _answer(await client.post("/mcp", **_post("tools/list", token=token)))
            assert "tools" in message["result"], "a process-wide drain flag silenced /mcp"
        finally:
            AppStatus.should_exit = False


async def test_the_endpoint_answers_post_only():
    """Stateless mode has one verb with something to do, so the route offers one (#1160).

    A GET opens the server-to-client stream that stateless mode has nothing to send on — measured as a
    connection held open until the client gave up — and DELETE ends a session id this endpoint never
    issues. The route refuses both before the door runs, so neither spends a token check or a task, and a
    caller cannot hold streams open with one valid token.
    """
    _, token = await _mint_token("mcp-verbs-admin", is_admin=True)
    async with started_app() as client:
        headers = {**_post("tools/list")["headers"], "Authorization": f"Bearer {token}"}
        for method in ("GET", "DELETE", "PUT"):
            response = await client.request(method, "/mcp", headers=headers)
            assert response.status_code == 405, f"{method} /mcp gave {response.status_code}"
        assert (await client.post("/mcp", **_post("tools/list", token=token))).status_code == 200
