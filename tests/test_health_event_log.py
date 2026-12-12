"""#739: every real health-status transition leaves exactly one named line in the log.

The ask: an operator should be able to answer "when did this machine's health change, and why?"
from the logs. The mechanism is one event, `server_health_changed`, written at the three places
that write a status the router routes on (the health loop's `set_server_status`, the recovery
inside `discover_server`, and the tunnel endpoint's link writes), carrying the old and new status,
a `cause` from a fixed vocabulary, and whatever detail that cause holds — the failure count and
threshold on a degradation, the WebSocket close code on a tunnel link.

The other half of what the tests pin: the record is **independent of the announcement**. #703's
restart mutes decide who gets notified; a muted flip still happened, so it still gets its line —
that is what makes a router restart readable in the logs instead of erased from them.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
import uuid

import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlmodel import select
from structlog.testing import capture_logs

from buncha_ai import models
from buncha_ai.auth.tokens import generate_tunnel_token, hash_token
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import ConnectMode, Server, ServerStatus, User, utcnow
from buncha_ai.monitor.health import clear_health_state, health_check_cycle
from buncha_ai.notify import restart
from buncha_ai.notify.manager import NotificationManager
from buncha_ai.proxy.discovery import (
    HEALTH_CAUSE_DISCOVERY_RECOVERY,
    HEALTH_CAUSE_PROBE_FAILURES,
    HEALTH_CAUSE_TUNNEL_LINK_DOWN,
    set_server_status,
)
from buncha_ai.security import hash_password


def _flips(logs: list[dict]) -> list[dict]:
    """Only the #739 lines from a captured log run."""
    return [e for e in logs if e.get("event") == "server_health_changed"]


@contextlib.contextmanager
def _bus(monkeypatch):
    """A fresh notification bus with one capture provider (so mute tests can say "nothing sent")."""
    manager = NotificationManager()
    monkeypatch.setattr("buncha_ai.notify.manager._MANAGER", manager)

    class Capture:
        name = "capture"

        def __init__(self) -> None:
            self.events: list = []

        async def send(self, event) -> None:
            self.events.append(event)

    cap = Capture()
    manager.register(cap)
    yield manager, cap


async def _ensure_tables() -> None:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(models.SQLModel.metadata.create_all)


def _row(
    status: ServerStatus,
    *,
    mode: ConnectMode = ConnectMode.tunnel,
    seen: bool = True,
    with_token: bool = False,
) -> tuple[int, str, str]:
    """A server row; returns (id, name, tunnel token or "")."""
    name = f"heal-{uuid.uuid4().hex[:8]}"
    token = generate_tunnel_token() if with_token else ""

    async def _go() -> None:
        await _ensure_tables()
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
                tunnel_token_hash=hash_token(token) if with_token else None,
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)

    asyncio.run(_go())
    return _row_ids(name, token)


def _row_ids(name: str, token: str) -> tuple[int, str, str]:
    async def _go() -> int:
        async with get_session_factory()() as session:
            return int((await session.exec(select(Server).where(Server.name == name))).one().id)

    return asyncio.run(_go()), name, token


def _status(server_id: int) -> ServerStatus:
    async def _go() -> ServerStatus:
        async with get_session_factory()() as session:
            return (await session.get(Server, server_id)).status

    return asyncio.run(_go())


# --------------------------------------------------------------------------- the one-line rule
def test_a_real_flip_writes_one_line_with_cause_and_detail(monkeypatch) -> None:
    """The line names old/new status, its cause, and the detail the cause holds."""
    with TestClient(app):
        server_id, name, _ = _row(ServerStatus.offline)
        with capture_logs() as logs:
            asyncio.run(set_server_status(
                server_id, ServerStatus.degraded,
                cause=HEALTH_CAUSE_PROBE_FAILURES,
                consecutive_failures=3, threshold=3,
            ))
        flips = _flips(logs)
        assert len(flips) == 1
        flip = flips[0]
        assert flip["server_id"] == server_id
        assert flip["server_name"] == name
        assert (flip["old_status"], flip["new_status"]) == ("offline", "degraded")
        assert flip["cause"] == HEALTH_CAUSE_PROBE_FAILURES
        assert flip["consecutive_failures"] == 3
        assert flip["threshold"] == 3


def test_a_write_of_the_status_a_server_already_has_records_nothing() -> None:
    """No flip, no line — the same rule the notification bus already follows."""
    with TestClient(app):
        server_id, _, _ = _row(ServerStatus.degraded)
        with capture_logs() as logs:
            asyncio.run(set_server_status(server_id, ServerStatus.degraded))
        assert _flips(logs) == []


# --------------------------------------------------------------------------- the health cycle
def _free_port() -> int:
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_the_health_cycle_lines_name_the_count_and_the_threshold() -> None:
    """Degradation says how many failures crossed which threshold; recovery names the cycle."""
    state = {"fail": True}
    engine = FastAPI()

    @engine.get("/v1/models")
    async def _models():
        if state["fail"]:
            return JSONResponse({"error": "engine down"}, status_code=500)
        return {"object": "list", "data": [{"id": f"hel-{uuid.uuid4().hex[:6]}", "object": "model"}]}

    port = _free_port()
    config = uvicorn.Config(engine, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)

    async def _run() -> list[dict]:
        task = asyncio.create_task(server.serve())
        for _ in range(200):
            if server.started:
                break
            await asyncio.sleep(0.05)
        clear_health_state()
        try:
            await _ensure_tables()
            factory = get_session_factory()
            async with factory() as session:
                owner = User(username=f"own{uuid.uuid4().hex[:8]}",
                             password_hash=hash_password("owner-pass-123"))
                session.add(owner)
                await session.commit()
                await session.refresh(owner)
                row = Server(
                    owner_id=owner.id, name=f"healc-{port}", connect_mode=ConnectMode.direct,
                    engine_url=f"http://127.0.0.1:{port}", status=ServerStatus.online,
                )
                session.add(row)
                await session.commit()
                await session.refresh(row)
                server_id = row.id

            threshold = get_settings().health_failure_threshold
            with capture_logs() as logs:
                for _ in range(threshold):
                    await health_check_cycle()
                state["fail"] = False
                await health_check_cycle()

            flips = _flips(logs)
            down = [f for f in flips if f["new_status"] == "degraded"]
            up = [f for f in flips if f["new_status"] == "online"]
            assert len(down) == 1, flips
            assert down[0]["cause"] == HEALTH_CAUSE_PROBE_FAILURES
            assert down[0]["consecutive_failures"] == threshold
            assert down[0]["threshold"] == threshold
            assert down[0]["old_status"] == "online"
            assert len(up) == 1, flips
            assert up[0]["cause"] == HEALTH_CAUSE_DISCOVERY_RECOVERY
            assert up[0]["old_status"] == "degraded"
            assert server_id is not None
        finally:
            clear_health_state()
            server.should_exit = True
            try:
                await asyncio.wait_for(task, timeout=5)
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass

    with TestClient(app):
        asyncio.run(_run())


# --------------------------------------------------------------------------- the tunnel link
def _wait_for_status(server_id: int, expected: ServerStatus, timeout_s: float = 5.0) -> None:
    """Wait for a status write made on the app's portal thread to become visible here."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if _status(server_id) is expected:
            return
        time.sleep(0.02)
    raise AssertionError(f"server {server_id} never reached {expected.value}")


def test_the_tunnel_link_records_both_edges_and_the_restart_close_code(
    monkeypatch,
) -> None:
    """A link the router itself ended is muted on the bus (#703) but fully recorded here (#739).

    The close code is what lets an operator read the difference out of the log alone: the down
    line says *why nothing was sent*.
    """
    with TestClient(app) as client:
        restart.reset()
        server_id, _, token = _row(ServerStatus.offline, with_token=True)
        with _bus(monkeypatch) as (bus, cap):
            with capture_logs() as logs:
                with client.websocket_connect(
                    "/tunnel", headers={"authorization": f"Bearer {token}"}
                ) as ws:
                    ws.send_json({"type": "hello", "engine_url": "http://127.0.0.1:1"})
                    assert ws.receive_json()["type"] == "welcome"
                    ws.close(1012)
                    # Wait inside the agent context: the portal thread runs the handler's
                    # cleanup, and the down edge is that cleanup.
                    _wait_for_status(server_id, ServerStatus.offline)
            asyncio.run(bus.drain())

        flips = _flips(logs)
        assert [(f["old_status"], f["new_status"]) for f in flips] == [
            ("offline", "online"),
            ("online", "offline"),
        ], flips
        up, down = flips
        assert up["cause"] == "tunnel_link_up"
        assert "close_code" not in up
        assert down["cause"] == HEALTH_CAUSE_TUNNEL_LINK_DOWN
        assert down["close_code"] == 1012
        # The 1012 down edge is muted on the bus (#703); the up edge is a real connect by a
        # machine the process did not inherit, so it is announced as normal.
        mine = [(e.old_status, e.new_status)
                for e in cap.events if getattr(e, "server_id", None) == server_id]
        assert mine == [("offline", "online")]


# --------------------------------------------------------------------------- record vs announcement
def test_a_muted_recovery_still_writes_its_line(monkeypatch) -> None:
    """The inherited-at-startup pardon silences the bus, not the record.

    This is the case #703 made deliberate: after a router restart, fifteen machines "returning"
    is one event (the restart), and the announcements are muted. #739 still wants the state
    transition visible to whoever reads the logs — with the cause naming the restart as the
    reason nothing was paged.
    """
    with TestClient(app):
        restart.reset()
        server_id, _, _ = _row(ServerStatus.offline)
        asyncio.run(restart.snapshot_fleet_at_start())  # row is seen → inherited
        with _bus(monkeypatch) as (bus, cap):
            with capture_logs() as logs:
                asyncio.run(set_server_status(server_id, ServerStatus.online))
            asyncio.run(bus.drain())
        flips = _flips(logs)
        assert len(flips) == 1
        assert (flips[0]["old_status"], flips[0]["new_status"]) == ("offline", "online")
        assert cap.events == []  # muted on the bus
        assert _status(server_id) == ServerStatus.online
