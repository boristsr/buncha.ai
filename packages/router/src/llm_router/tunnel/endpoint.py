"""GET /tunnel WebSocket endpoint (§4, §2.1).

Handshake: ``Authorization: Bearer tun-…`` (SHA-256 looked up). One connection per
server (a second closes the first). App-level ping/pong every 15 s; a server is
marked offline after 45 s of silence (half-open detection).
"""
from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status
from sqlmodel import select

from ..db import get_session_factory
from ..logging_config import get_logger
from ..models import Server, ServerStatus, utcnow
from ..monitor.health import reset_server
from ..notify import ServerStatusChanged, emit
from ..proxy.discovery import discover_server
from ..routing import warmth
from ..routing.pins import pin_table
from ..routing.scheduler import scheduler_registry
from ..security import sha256_hex
from .protocol import OFFLINE_TIMEOUT_S, b64d, decode
from .registry import TunnelConnection, registry

router = APIRouter()


async def _lookup_server(raw_token: str) -> Server | None:
    factory = get_session_factory()
    async with factory() as session:
        return (
            await session.exec(
                select(Server).where(
                    Server.tunnel_token_hash == sha256_hex(raw_token),
                    Server.deleted_at.is_(None),
                )
            )
        ).first()


async def _set_status(server_id: int, new_status: ServerStatus) -> ServerStatusChanged | None:
    factory = get_session_factory()
    change: ServerStatusChanged | None = None
    async with factory() as session:
        server = await session.get(Server, server_id)
        if server is not None:
            old_status = server.status
            server.status = new_status
            server.last_seen_at = utcnow()
            session.add(server)
            await session.commit()
            if old_status != new_status:
                change = ServerStatusChanged(
                    server_id=server_id, server_name=server.name,
                    old_status=old_status.value, new_status=new_status.value,
                )
    if change is not None:  # #110: tunnel link up/down is a server status event
        emit(change)
    return change


async def _heartbeat(conn: TunnelConnection) -> None:
    try:
        while not conn.closed:
            await asyncio.sleep(conn.heartbeat_interval)
            if conn.closed:  # may flip during the await above (reader task closes it)
                break  # type: ignore[unreachable]
            await conn.send({"type": "ping", "ts": time.time()})
    except (ConnectionError, WebSocketDisconnect, asyncio.CancelledError):
        pass
    except Exception:  # pragma: no cover - defensive
        pass


async def _receive_loop(conn: TunnelConnection, log) -> None:
    ws = conn.websocket
    while True:
        try:
            raw = await asyncio.wait_for(ws.receive_text(), timeout=OFFLINE_TIMEOUT_S)
        except TimeoutError:
            log.warning("tunnel_silence_timeout", server_id=conn.server_id)
            await conn.close(1000, "silence timeout")
            return
        conn.touch()
        msg = decode(raw)
        mtype = msg.get("type")
        if mtype == "ping":
            await conn.send({"type": "pong", "ts": msg.get("ts")})
        elif mtype == "pong":
            pass
        elif mtype == "res":
            conn.resolve_head(msg["id"], msg["status"], msg.get("headers", []))
        elif mtype == "res_data":
            conn.push_data(msg["id"], b64d(msg.get("data", "")), bool(msg.get("fin")))
        elif mtype == "error":
            # Fail only the request this frame names (#263). An `error` frame with no id, a
            # non-integer id, or one this connection never issued used to fall through to
            # failing *every* pending request — a plaintext 500 to calls other accounts were
            # carrying on a shared server, and their queue slots burned with them. Nothing else
            # on this connection is harmed by such a frame, so the honest response is to record
            # the misbehaviour and carry on: the agent asked for something that is not ours.
            rid = msg.get("id")
            code = msg.get("code", "error")
            message = msg.get("message", "")
            if not (isinstance(rid, int) and conn.fail(rid, code, message)):
                log.warning(
                    "tunnel_error_frame_unattributed",
                    server_id=conn.server_id,
                    request_id=rid,
                    code=code,
                    pending=len(conn.pending),
                )
        elif mtype == "hello":
            pass  # duplicate hello — ignore
        else:
            # Echo the offending frame's id (#263): the reply is about a specific request, and an
            # agent that sent `req` and gets back an anonymous `error` has nothing to correlate it
            # with. The id travels as it arrived — a malformed one is echoed verbatim rather than
            # coerced, since the point is to tell the agent which of *its* frames was unreadable.
            await conn.send({
                "type": "error",
                "code": "unknown_type",
                "message": str(mtype),
                "id": msg.get("id"),
            })


@router.websocket("/tunnel")
async def tunnel_ws(websocket: WebSocket) -> None:
    log = get_logger("tunnel")

    auth = websocket.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    raw_token = auth[len("bearer ") :].strip()
    server = await _lookup_server(raw_token)
    if server is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await websocket.accept()
    conn = TunnelConnection(websocket, server.id)

    # Expect hello before welcome.
    try:
        hello = decode(await asyncio.wait_for(websocket.receive_text(), timeout=10))
    except (TimeoutError, WebSocketDisconnect):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    if hello.get("type") != "hello":
        await conn.send({"type": "error", "code": "expected_hello", "message": "expected hello"})
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await registry.register(conn)
    status_change = await _set_status(server.id, ServerStatus.online)
    reset_server(server.id)  # a fresh connection clears any stale health-failure count (§11)
    if status_change is not None:
        # #132: link down→up means the agent reconnected — typically after its engine or
        # host restarted. Warmth learned before the drop is not trustworthy anymore.
        warmth.invalidate_server(server.id)
    log.info("tunnel_connected", server_id=server.id, engine_url=hello.get("engine_url"))

    await conn.send({
        "type": "welcome",
        "server_id": server.id,
        "heartbeat_interval": conn.heartbeat_interval,
    })

    # Discover models over the live tunnel; runs alongside the receive loop that
    # carries its res/res_data frames (§6.6). A reconnect is a recovery (#132): re-read
    # native load state for every advertised model, not just newly listed ones, so a
    # rebooted engine cannot be republished as `ready` from its model list alone.
    discover_task = asyncio.create_task(
        discover_server(server.id, force_reprobe=status_change is not None)
    )

    ping_task = asyncio.create_task(_heartbeat(conn))
    try:
        await _receive_loop(conn, log)
    except WebSocketDisconnect:
        pass
    finally:
        ping_task.cancel()
        discover_task.cancel()
        registry.unregister(server.id, conn)
        conn.closed = True
        conn.fail_all(ConnectionError("tunnel closed"))
        # Fail queued requests and drop pins for a server that just went offline (§6.2, §6.4).
        scheduler_registry.fail_server(server.id, ConnectionError("tunnel closed"))
        pin_table.invalidate_server(server.id)
        await _set_status(server.id, ServerStatus.offline)
        log.info("tunnel_disconnected", server_id=server.id)
