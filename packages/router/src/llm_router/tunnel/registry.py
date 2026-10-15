"""In-memory server registry + per-connection request multiplexing (§4, §2.3).

The registry maps server_id -> live TunnelConnection. Liveness (offline after 45 s
of silence) is enforced by the endpoint's receive timeout. This is the hot-path
lookup the transport uses; it never touches the DB (§2.3).
"""
from __future__ import annotations

import asyncio
import itertools
import time
from dataclasses import dataclass, field

from .protocol import HEARTBEAT_INTERVAL_S


@dataclass
class PendingRequest:
    id: int
    head: asyncio.Future  # resolves to (status, headers)
    data_queue: asyncio.Queue  # yields bytes; None sentinel = end of body
    error: BaseException | None = None


class TunnelConnection:
    def __init__(self, websocket, server_id: int,
                 heartbeat_interval: float = HEARTBEAT_INTERVAL_S) -> None:
        self.websocket = websocket
        self.server_id = server_id
        self.heartbeat_interval = heartbeat_interval
        self.pending: dict[int, PendingRequest] = {}
        self._ids = itertools.count(1)
        self.last_seen = time.monotonic()
        self.closed = False
        self._send_lock = asyncio.Lock()

    async def send(self, msg: dict) -> None:
        if self.closed:
            raise ConnectionError("tunnel connection closed")
        async with self._send_lock:
            await self.websocket.send_json(msg)

    def touch(self) -> None:
        self.last_seen = time.monotonic()

    def new_pending(self) -> PendingRequest:
        rid = next(self._ids)
        pr = PendingRequest(
            id=rid,
            head=asyncio.get_running_loop().create_future(),
            data_queue=asyncio.Queue(),
        )
        self.pending[rid] = pr
        return pr

    def resolve_head(self, rid: int, status: int, headers: list[list[str]]) -> None:
        pr = self.pending.get(rid)
        if pr and not pr.head.done():
            pr.head.set_result((status, [(k, v) for k, v in headers]))

    def push_data(self, rid: int, data: bytes, fin: bool) -> None:
        pr = self.pending.get(rid)
        if pr is None:
            return
        if data:
            pr.data_queue.put_nowait(data)
        if fin:
            pr.data_queue.put_nowait(None)

    def fail(self, rid: int | None, code: str, message: str) -> None:
        exc = ConnectionError(f"tunnel error {code}: {message}")
        targets = [self.pending[rid]] if rid in self.pending else list(self.pending.values())
        for pr in targets:
            pr.error = exc
            if not pr.head.done():
                pr.head.set_exception(exc)
            pr.data_queue.put_nowait(None)

    def fail_all(self, exc: BaseException) -> None:
        for pr in list(self.pending.values()):
            pr.error = exc
            if not pr.head.done():
                pr.head.set_exception(exc)
            pr.data_queue.put_nowait(None)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        try:
            await self.websocket.close(code=code, reason=reason)
        except Exception:
            pass


class ServerRegistry:
    def __init__(self) -> None:
        self._conns: dict[int, TunnelConnection] = {}

    def get(self, server_id: int) -> TunnelConnection | None:
        return self._conns.get(server_id)

    def is_online(self, server_id: int) -> bool:
        conn = self._conns.get(server_id)
        return conn is not None and not conn.closed

    def online_ids(self) -> list[int]:
        return [sid for sid, c in self._conns.items() if not c.closed]

    async def register(self, conn: TunnelConnection) -> None:
        # one-conn-per-server: a second connection closes the first (§4)
        existing = self._conns.get(conn.server_id)
        if existing is not None and existing is not conn:
            existing.closed = True
            existing.fail_all(ConnectionError("replaced by a newer connection"))
            await existing.close(1000, "replaced by a newer connection")
        self._conns[conn.server_id] = conn

    def unregister(self, server_id: int, conn: TunnelConnection) -> None:
        if self._conns.get(server_id) is conn:
            del self._conns[server_id]


# Process-wide singleton (single-worker v1 — §2.3, §13).
registry = ServerRegistry()
