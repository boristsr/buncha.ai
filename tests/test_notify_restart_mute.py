"""#703: restarting the router must not read as N machines coming and going.

A tunnel server's liveness is its WebSocket to this process (§4, §11). Restart the router and every
such link drops, then re-forms seconds later, and the status bus would announce each of those twice —
once for the link ending, once for the machine "coming back". Two cause-based rules are under test: a
link closed by the ASGI server with close code 1012 (service restarted) is this process going away,
and the first return of a machine this process **inherited** — registered, and connected at least once
before it started — is this process's beginning rather than that machine's recovery. A flip *away*
from online is never muted by the second rule, a direct server is never muted by it either, and the
status **write** happens whatever the bus does.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient

from buncha_ai import models
from buncha_ai.auth.tokens import generate_tunnel_token, hash_token
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, Server, ServerStatus, User, utcnow
from buncha_ai.notify import ServerStatusChanged, restart
from buncha_ai.notify.manager import NotificationManager
from buncha_ai.proxy import upstream_clients
from buncha_ai.proxy.discovery import discover_server, set_server_status
from buncha_ai.security import hash_password
from buncha_ai.tunnel.endpoint import _set_status


# --------------------------------------------------------------------------- test scaffolding
class Capture:
    """A provider that records everything it receives."""

    name = "capture"

    def __init__(self) -> None:
        self.events: list = []

    async def send(self, event) -> None:
        self.events.append(event)


@contextlib.contextmanager
def _bus(monkeypatch):
    """A fresh bus wired as the process bus, with one capture provider on it.

    The capture is handed back by reference, not looked up by index: the constructor may add its own
    providers, and a test that reads the wrong one silently passes by reading an empty list.
    """
    manager = NotificationManager()
    monkeypatch.setattr("buncha_ai.notify.manager._MANAGER", manager)
    cap = Capture()
    manager.register(cap)
    yield manager, cap


def _ensure_tables() -> None:
    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)

    asyncio.run(_go())


@pytest.fixture(autouse=True)
def _fresh_restart_state():
    """App up (schema + bootstrap admin), and no inherited set handed to the next test.

    The app is started *before* a test seeds its rows, so the inherited set a test relies on is one
    it took itself: the startup snapshot here sees nothing.
    """
    with TestClient(app) as client:
        restart.reset()
        yield client
        restart.reset()


def _server(
    mode: ConnectMode,
    status: ServerStatus,
    *,
    seen: bool = True,
) -> Server:
    """A server row. `seen=False` is a machine whose agent has never connected once."""
    name = f"rs-{uuid.uuid4().hex[:8]}"

    async def _go() -> Server:
        factory = get_session_factory()
        async with factory() as session:
            owner = User(username=f"own{uuid.uuid4().hex[:8]}",
                         password_hash=hash_password("owner-pass-123"))
            session.add(owner)
            await session.commit()
            await session.refresh(owner)
            server = Server(
                owner_id=owner.id, name=name, connect_mode=mode,
                engine_url="http://127.0.0.1:1", status=status,
                last_seen_at=utcnow() if seen else None,
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            return server

    return asyncio.run(_go())


def _snapshot() -> int:
    return asyncio.run(restart.snapshot_fleet_at_start())


def _status(server_id: int) -> ServerStatus:
    async def _go() -> ServerStatus:
        async with get_session_factory()() as session:
            return (await session.get(Server, server_id)).status

    return asyncio.run(_go())


def _link(server_id: int, status: ServerStatus) -> None:
    """The tunnel endpoint's status write (what a reconnecting agent produces)."""
    async def _go() -> None:
        await _set_status(server_id, status)

    asyncio.run(_go())


def _discover(server_id: int, status: ServerStatus) -> None:
    """The health/discovery cycle's status write."""
    async def _go() -> None:
        await set_server_status(server_id, status)

    asyncio.run(_go())


# --------------------------------------------------------------------------- the starting half
def test_a_tunnel_return_after_a_router_restart_is_not_announced(monkeypatch) -> None:
    """The reported storm: the agent of a machine that was up reconnects after the deploy."""
    _ensure_tables()
    server = _server(ConnectMode.tunnel, ServerStatus.online)
    assert _snapshot() >= 1  # this process inherits it

    with _bus(monkeypatch) as (bus, cap):
        _link(server.id, ServerStatus.offline)   # the link drops (retiring process, or a blip)
        _link(server.id, ServerStatus.online)    # the agent reconnects to the new process
        asyncio.run(bus.drain())

        assert cap.events == [
            # the fault is news; the return after a restart is the router's own doing
            ServerStatusChanged(server_id=server.id, server_name=server.name,
                                old_status="online", new_status="offline"),
        ]
        # and the row still records the truth, muted notice or not
        assert _status(server.id) == ServerStatus.online


def test_the_next_return_of_that_machine_is_news_again(monkeypatch) -> None:
    """The pardon is one per machine per process: a later flap is a real recovery."""
    _ensure_tables()
    server = _server(ConnectMode.tunnel, ServerStatus.online)
    _snapshot()

    with _bus(monkeypatch) as (bus, cap):
        _link(server.id, ServerStatus.offline)
        _link(server.id, ServerStatus.online)   # muted: the restart
        _link(server.id, ServerStatus.offline)
        _link(server.id, ServerStatus.online)   # a genuine second recovery
        asyncio.run(bus.drain())

        returns = [e for e in cap.events if e.new_status == "online"]
        assert len(returns) == 1
        assert len(cap.events) == 3  # down, (muted up), down, up


def test_a_machine_that_was_already_down_loses_only_its_first_notice(monkeypatch) -> None:
    """The ruled cost of the rule (#703): it keys on "was here before the restart", not on health.

    A machine that was down when the router restarted is muted on its return too — the operator was
    already told it went down, and the next flap notifies — because the retiring process usually
    writes `offline` on the way out, so a status-based rule would not fire at all after a restart.
    """
    _ensure_tables()
    server = _server(ConnectMode.tunnel, ServerStatus.offline)
    _snapshot()

    with _bus(monkeypatch) as (bus, cap):
        _link(server.id, ServerStatus.online)
        asyncio.run(bus.drain())
        assert cap.events == []

        _link(server.id, ServerStatus.offline)
        _link(server.id, ServerStatus.online)
        asyncio.run(bus.drain())
        returns = [e for e in cap.events if e.new_status == "online"]
        assert len(returns) == 1


def test_a_fault_is_never_muted(monkeypatch) -> None:
    """Only a return to online can be muted; a machine going away is always announced."""
    _ensure_tables()
    server = _server(ConnectMode.tunnel, ServerStatus.online)
    _snapshot()

    with _bus(monkeypatch) as (bus, cap):
        _discover(server.id, ServerStatus.degraded)
        asyncio.run(bus.drain())

        assert cap.events == [
            ServerStatusChanged(server_id=server.id, server_name=server.name,
                                old_status="online", new_status="degraded"),
        ]


def test_the_discovery_path_shares_the_same_single_pardon(monkeypatch) -> None:
    """Whichever site writes the return, the restart excuse is spent once."""
    _ensure_tables()
    server = _server(ConnectMode.tunnel, ServerStatus.online)
    _snapshot()

    with _bus(monkeypatch) as (bus, cap):
        _discover(server.id, ServerStatus.degraded)
        _discover(server.id, ServerStatus.online)   # muted: still this process's restart
        _discover(server.id, ServerStatus.degraded)
        _discover(server.id, ServerStatus.online)   # announced: no pardon left
        asyncio.run(bus.drain())

        returns = [e for e in cap.events if e.new_status == "online"]
        assert len(returns) == 1
        assert len(cap.events) == 3


def test_a_direct_server_is_never_pardoned(monkeypatch) -> None:
    """A direct row is the health loop's finding about an engine; a restart says nothing about it."""
    _ensure_tables()
    server = _server(ConnectMode.direct, ServerStatus.online)
    _snapshot()

    with _bus(monkeypatch) as (bus, cap):
        _discover(server.id, ServerStatus.offline)
        _discover(server.id, ServerStatus.online)
        asyncio.run(bus.drain())

        returns = [e for e in cap.events if e.new_status == "online"]
        assert len(returns) == 1


# --------------------------------------------------------------------------- what the snapshot takes
def test_the_snapshot_takes_registered_tunnel_machines_that_have_connected_once() -> None:
    """Tunnel + previously seen: the machines whose link this process's start interrupts."""
    _ensure_tables()
    others = _snapshot()  # rows left by earlier tests in this data dir
    up = _server(ConnectMode.tunnel, ServerStatus.online)
    down = _server(ConnectMode.tunnel, ServerStatus.offline)
    fresh = _server(ConnectMode.tunnel, ServerStatus.online, seen=False)  # never connected once
    direct = _server(ConnectMode.direct, ServerStatus.online)             # not a link to this process

    assert _snapshot() == others + 2
    return_of = lambda server: restart.muted_by_restart(  # noqa: E731
        ServerStatusChanged(server_id=server.id, server_name=server.name,
                            old_status="offline", new_status="online"))
    assert return_of(up) is True and return_of(down) is True
    assert return_of(fresh) is False and return_of(direct) is False


def test_a_health_cycle_recovery_of_an_inherited_machine_is_muted_too(monkeypatch) -> None:
    """The recovery a health cycle announces goes through discovery, not the tunnel handler.

    That is the path a restart takes when the engine inside the tunnel was briefly unreachable: the
    new process probes it, the probe succeeds, and discovery is the site that would announce it.
    """
    _ensure_tables()
    server = _server(ConnectMode.tunnel, ServerStatus.degraded)
    _snapshot()

    def fake_client(_server, protocol=None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url="http://engine.invalid",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"data": [{"id": "stub/return"}]})
            ),
        )

    monkeypatch.setattr(upstream_clients, "build_client", fake_client)

    with _bus(monkeypatch) as (bus, cap):
        async def _go() -> None:
            assert await discover_server(server.id) is True

        asyncio.run(_go())
        asyncio.run(bus.drain())
        assert cap.events == []
        assert _status(server.id) == ServerStatus.online


def test_the_same_recovery_is_announced_without_a_pardon(monkeypatch) -> None:
    """Undo the witness above: with no snapshot, that very call is what announces the recovery."""
    _ensure_tables()
    server = _server(ConnectMode.tunnel, ServerStatus.degraded)

    def fake_client(_server, protocol=None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url="http://engine.invalid",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"data": [{"id": "stub/return2"}]})
            ),
        )

    monkeypatch.setattr(upstream_clients, "build_client", fake_client)

    with _bus(monkeypatch) as (bus, cap):
        async def _go() -> None:
            assert await discover_server(server.id) is True

        asyncio.run(_go())
        asyncio.run(bus.drain())
        assert cap.events == [
            ServerStatusChanged(server_id=server.id, server_name=server.name,
                                old_status="degraded", new_status="online"),
        ]


# --------------------------------------------------------------------------- the stopping half
def test_a_tunnel_closed_by_the_router_shutting_down_is_not_announced(monkeypatch) -> None:
    """The other half of the same deploy: uvicorn drops the link with 1012 and says why."""
    _ensure_tables()
    server = _server(ConnectMode.tunnel, ServerStatus.online)

    with _bus(monkeypatch) as (bus, cap):

        async def _go() -> None:
            await _set_status(server.id, ServerStatus.offline, closed_by_code=1012)

        asyncio.run(_go())
        asyncio.run(bus.drain())

        assert cap.events == []
        assert _status(server.id) == ServerStatus.offline  # the row is still written


def test_a_tunnel_closed_for_any_other_reason_is_announced(monkeypatch) -> None:
    """1012 is the router saying so; every other close is a link that genuinely went away."""
    _ensure_tables()
    server = _server(ConnectMode.tunnel, ServerStatus.online)
    _snapshot()  # even with a pardon available, a fault is never muted by it

    with _bus(monkeypatch) as (bus, cap):

        async def _go() -> None:
            await _set_status(server.id, ServerStatus.offline, closed_by_code=1006)

        asyncio.run(_go())
        asyncio.run(bus.drain())

        assert cap.events == [
            ServerStatusChanged(server_id=server.id, server_name=server.name,
                                old_status="online", new_status="offline"),
        ]


def test_the_close_code_rule_only_answers_for_the_restart_code() -> None:
    """`None` (no close frame: silence timeout, cancellation) is not an excuse."""
    assert restart.muted_by_close_code(1012) is True
    assert restart.muted_by_close_code(1006) is False
    assert restart.muted_by_close_code(1000) is False
    assert restart.muted_by_close_code(None) is False


# --------------------------------------------------------------------------- the handler wiring
def _tunnel_row() -> tuple[int, str]:
    """A tunnel server whose status is `online`, plus the token its agent connects with."""
    name = f"ws-{uuid.uuid4().hex[:8]}"
    token = generate_tunnel_token()

    async def _go() -> int:
        factory = get_session_factory()
        async with factory() as session:
            owner = User(username=f"own{uuid.uuid4().hex[:8]}",
                         password_hash=hash_password("owner-pass-123"))
            session.add(owner)
            await session.commit()
            await session.refresh(owner)
            server = Server(
                owner_id=owner.id, name=name, connect_mode=ConnectMode.tunnel,
                engine_url="http://127.0.0.1:1", status=ServerStatus.online,
                tunnel_token_hash=hash_token(token), last_seen_at=utcnow(),
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            return int(server.id)

    return asyncio.run(_go()), token


def _wait_for_status(server_id: int, expected: ServerStatus, timeout_s: float = 5.0) -> None:
    """Wait for a status write made on the app's portal thread to become visible here."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if _status(server_id) is expected:
            return
        time.sleep(0.02)
    raise AssertionError(f"server {server_id} never reached {expected.value}")


@contextlib.contextmanager
def _agent(client: TestClient, token: str):
    """A connected tunnel agent: hello in, welcome out, leaving the caller to choose the close code.

    Starlette's TestClient hands the handler the same `{"type": "websocket.disconnect", "code": …}`
    message that uvicorn puts in its queue when it shuts down — which is the message this rule reads,
    so the wiring is exercised and not only the helper.
    """
    with client.websocket_connect("/tunnel", headers={"authorization": f"Bearer {token}"}) as ws:
        ws.send_json({"type": "hello", "engine_url": "http://127.0.0.1:1"})
        assert ws.receive_json()["type"] == "welcome"
        yield ws


@pytest.mark.parametrize(
    "code,announced",
    [(1012, False), (1006, True), (1000, True)],
)
def test_the_tunnel_handler_announces_a_link_loss_unless_the_router_ended_it(
    monkeypatch, _fresh_restart_state: TestClient, code: int, announced: bool
) -> None:
    """The end-to-end half: close 1012 is this process restarting; any other end is the machine's."""
    client = _fresh_restart_state
    server_id, token = _tunnel_row()

    with _bus(monkeypatch) as (bus, cap):
        with _agent(client, token) as ws:
            ws.close(code)
            # Wait inside the agent context: the portal thread has to stay alive for the handler to
            # run its cleanup, and the status write is that cleanup.
            _wait_for_status(server_id, ServerStatus.offline)
        asyncio.run(bus.drain())

        mine = [e for e in cap.events if getattr(e, "server_id", None) == server_id]
        assert len(mine) == (1 if announced else 0), mine
        if announced:
            assert (mine[0].old_status, mine[0].new_status) == ("online", "offline")
        # the row records what the link did whatever the bus did
        assert _status(server_id) == ServerStatus.offline
