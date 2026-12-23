"""#948: a tunnel credential is checked again at `hello`, so revocation is a kill switch.

`/tunnel` authenticates by hashing the bearer token and looking the server up **before** `accept()`, then
waits up to ten seconds for the agent's `hello` frame and registers the connection without re-checking
anything. That gap is the whole defect: `regenerate-token` and `revoke` clear or replace the stored hash
and then close whatever is in the registry — and a socket that has authenticated but not yet said `hello`
is not in the registry, so nothing closes it. Within those ten seconds the peer sends `hello`,
`registry.register()` succeeds, and the server is marked online.

What that gives a peer holding a credential that has been taken away:

* after a **revoke**, the machine keeps receiving callers' prompts and the per-request engine key, which
  is the opposite of what the operator pressed;
* after a **rotation**, the old holder can register *after* the legitimate agent, and `register()` is
  one-connection-per-server — it closes the connection it replaces. So the attacker does not merely keep
  their own link: they knock the agent the new token was minted for off the machine.

Pinned here, in this order:

* **a token revoked while its socket is still silent cannot register** — the socket is refused at `hello`
  with 1008, nothing enters the registry, and the row is not flipped to `online`;
* **a token rotated while its socket is still silent cannot register either**, and the newly minted token
  still connects and gets its `welcome` — the check must not become "the tunnel no longer works";
* **the old holder cannot displace the agent the rotation was minted for**: the legitimate connection is
  still in the registry and unclosed after the refused one spoke;
* **an honest agent is unaffected** — `hello` in, `welcome` out, registry online, row online.

The socket is deliberately left silent before the revocation lands, because that silence is the state the
close-on-revoke path cannot see. `TestClient`'s websocket session runs the handler on its own portal
thread, so a REST call issued from the same client really does commit while the handler is waiting. A
socket that *does* register is closed inside the context and its status write waited for before the context
is left: leaving a session while its handler is mid-cleanup is not a wait the harness resolves, and
`_expect_refusal` tears down on the vulnerable path for the same reason, so a red run reads as three
refusals rather than as a hang.
"""
from __future__ import annotations

import asyncio
import os
import time
import uuid

import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.auth.tokens import generate_tunnel_token, hash_token
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, Server, ServerStatus, User
from buncha_ai.tunnel import endpoint
from buncha_ai.tunnel.registry import registry

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

HELLO = {"type": "hello", "engine_url": "http://127.0.0.1:1"}


# --------------------------------------------------------------------------- world
def _login(client: TestClient) -> None:
    """Sign in as the bootstrap admin, who is also the server's owner for these cases."""
    client.get("/login")
    r = client.post(
        "/login",
        data={"username": ADMIN_USER, "password": ADMIN_PASS,
              "csrf_token": client.cookies.get("lr_csrf")},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text


def _tunnel_row() -> tuple[int, str]:
    """A tunnel server whose agent has never connected, plus the token it would connect with.

    The row is written directly rather than through `POST /servers` because the create response is the
    only place the token appears, and these tests need the *same* token the stored hash describes.
    """
    token = generate_tunnel_token()

    async def _go() -> int:
        async with get_session_factory()() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None, "the bootstrap admin is not seeded"
            server = Server(
                owner_id=admin.id, name=f"rt{uuid.uuid4().hex[:8]}",
                connect_mode=ConnectMode.tunnel, engine_url="http://127.0.0.1:1",
                status=ServerStatus.offline, tunnel_token_hash=hash_token(token),
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            return int(server.id)

    return asyncio.run(_go()), token


def _status(server_id: int) -> ServerStatus:
    async def _go() -> ServerStatus:
        async with get_session_factory()() as session:
            return (await session.get(Server, server_id)).status

    return asyncio.run(_go())


def _wait_for_status(server_id: int, expected: ServerStatus, timeout_s: float = 8.0) -> None:
    """Wait for the handler's own cleanup write, so leaving the socket context is not the wait."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if _status(server_id) is expected:
            return
        time.sleep(0.02)
    raise AssertionError(f"server {server_id} never reached {expected.value}")


@pytest.fixture(autouse=True)
def _no_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer the model-list question the router asks on connect with nothing at all.

    Not the subject of these cases: a real agent replies, and this fake socket does not, so the
    discovery task would sit waiting for a `req` response that never comes and its cancellation is what
    makes leaving the websocket context slow. The rule under test — does a token that has been taken away
    still register — is decided before discovery is started, so stubbing it changes nothing about the
    branch each case exercises.
    """
    async def _skip(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(endpoint, "discover_server", _skip)


def _expect(ws, wanted: str) -> dict:
    """Read frames until the one asked for arrives.

    The heartbeat sends the agent a `ping` of its own, so a frame that is not the expected one is not a
    failure — it is the link being healthy while this test looks for a specific reply.
    """
    for _ in range(8):
        msg = ws.receive_json()
        if msg.get("type") == wanted:
            return msg
    raise AssertionError(f"never saw a {wanted!r} frame")


def _expect_refusal(ws, server_id: int) -> None:
    """Assert the socket is refused at `hello`, and leave a harness that can still shut down.

    On the fixed tree the handler closes the socket and returns, so nothing about the machine moved. On
    the unfixed tree this peer *registers*: it is handed a `welcome`, the row goes online, and with a
    rotation in play the honest agent has just been closed by `register()`. That is precisely the state
    the ticket is about — but it is also a live tunnel that has to be closed and waited out before the
    socket context can be left, so the failure is raised after the teardown rather than instead of it.
    """
    welcome: dict | None = None
    close_code: int | None = None
    try:
        welcome = ws.receive_json()
    except WebSocketDisconnect as exc:
        close_code = exc.code

    if welcome is not None:
        ws.close(1000)
        _wait_for_status(server_id, ServerStatus.offline)
        # A replaced agent is unwinding its own handler at the same moment. Leaving a socket context while
        # its handler is mid-cleanup is not a wait a test should make, so give that second handler the
        # same chance to finish before the failure is raised.
        time.sleep(0.25)
        pytest.fail("a credential that had been taken away registered its machine")

    assert close_code == 1008, f"expected a 1008 refusal, saw {close_code}"


# --------------------------------------------------------------------------- the two kill switches
def test_a_revoked_token_cannot_register_a_socket_opened_before_the_revoke() -> None:
    """The ticket's exploit: authenticate, stay silent, have the owner press Revoke, then say hello."""
    server_id, token = _tunnel_row()

    with TestClient(app) as client:
        _login(client)
        with client.websocket_connect(
            "/tunnel", headers={"authorization": f"Bearer {token}"}
        ) as ws:
            # Accepted, and invisible to `_close_live`: nothing is registered yet.
            assert registry.get(server_id) is None
            r = client.post(f"/admin/api/v1/servers/{server_id}/revoke")
            assert r.status_code == 200, r.text

            ws.send_json(HELLO)
            _expect_refusal(ws, server_id)

        assert registry.get(server_id) is None, "a revoked credential registered the machine"
        assert _status(server_id) is ServerStatus.offline


def test_a_rotated_token_cannot_register_a_socket_opened_before_the_rotation() -> None:
    """Rotation replaces the hash; the old holder's socket must not become a live agent.

    The second half of this one is the assertion that stops the fix from being a door slam: the token the
    rotation returned still connects.
    """
    server_id, old_token = _tunnel_row()

    with TestClient(app) as client:
        _login(client)
        with client.websocket_connect(
            "/tunnel", headers={"authorization": f"Bearer {old_token}"}
        ) as ws:
            r = client.post(f"/admin/api/v1/servers/{server_id}/regenerate-token")
            assert r.status_code == 200, r.text
            new_token = r.json()["tunnel_token"]

            ws.send_json(HELLO)
            _expect_refusal(ws, server_id)

        assert registry.get(server_id) is None

        with client.websocket_connect(
            "/tunnel", headers={"authorization": f"Bearer {new_token}"}
        ) as fresh:
            fresh.send_json(HELLO)
            assert _expect(fresh, "welcome")["type"] == "welcome"
            assert registry.is_online(server_id)
            fresh.close(1000)
            _wait_for_status(server_id, ServerStatus.offline)


def test_the_old_holder_cannot_displace_the_agent_a_rotation_was_minted_for() -> None:
    """`register()` closes the connection it replaces, so registering late evicts the honest agent.

    This is the harm rotation was supposed to prevent: the new token's agent is dropped and the machine
    answers to whoever was holding the leaked one. The refused arrival must leave the live connection
    untouched, not merely refuse itself.
    """
    server_id, old_token = _tunnel_row()

    with TestClient(app) as client:
        _login(client)
        # The leaked token opens its socket *first*, and stays silent: that is the state a rotation
        # cannot reach, because nothing is registered for `_close_live` to close.
        with client.websocket_connect(
            "/tunnel", headers={"authorization": f"Bearer {old_token}"}
        ) as ghost:
            r = client.post(f"/admin/api/v1/servers/{server_id}/regenerate-token")
            assert r.status_code == 200, r.text
            new_token = r.json()["tunnel_token"]

            with client.websocket_connect(
                "/tunnel", headers={"authorization": f"Bearer {new_token}"}
            ) as agent:
                agent.send_json(HELLO)
                assert _expect(agent, "welcome")["type"] == "welcome"
                live = registry.get(server_id)
                assert live is not None and live.closed is False

                ghost.send_json(HELLO)
                _expect_refusal(ghost, server_id)

                # The displacement this guards is `register()` closing the row's current connection:
                # the honest agent is still the one the router dispatches to.
                assert registry.get(server_id) is live
                assert registry.get(server_id).closed is False
                agent.send_json({"type": "ping", "ts": 1})
                assert _expect(agent, "pong")["type"] == "pong"
                agent.close(1000)
                _wait_for_status(server_id, ServerStatus.offline)


# --------------------------------------------------------------------------- control
def test_an_agent_that_holds_the_current_token_still_gets_its_welcome() -> None:
    """The re-check reads the same token the socket authenticated with, so an honest link is unchanged."""
    server_id, token = _tunnel_row()

    with TestClient(app) as client:
        with client.websocket_connect(
            "/tunnel", headers={"authorization": f"Bearer {token}"}
        ) as ws:
            ws.send_json(HELLO)
            welcome = _expect(ws, "welcome")
            assert welcome["server_id"] == server_id
            assert registry.is_online(server_id)
            ws.close(1000)
            _wait_for_status(server_id, ServerStatus.offline)
        assert not registry.is_online(server_id)
