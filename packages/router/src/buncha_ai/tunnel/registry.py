"""In-memory server registry + per-connection request multiplexing (§4, §2.3).

The registry maps server_id -> live TunnelConnection. Liveness (offline after 45 s
of silence) is enforced by the endpoint's receive timeout. This is the hot-path
lookup the transport uses; it never touches the DB (§2.3).

It also holds the answer-side memory bound (#266): each in-flight request counts the answer
bytes the router is holding *but has not handed on yet*, and one that outgrows
`max_response_body_bytes` is failed rather than buffered. See `PendingRequest`.
"""
from __future__ import annotations

import asyncio
import itertools
import time
from dataclasses import dataclass

from ..config import get_settings
from ..proxy.body_limit import AnswerBufferOverflow
from ..proxy.errors import fmt_cap
from .protocol import HEARTBEAT_INTERVAL_S, AgentBuild


@dataclass
class PendingRequest:
    id: int
    head: asyncio.Future  # resolves to (status, headers)
    data_queue: asyncio.Queue  # yields bytes; None sentinel = end of body
    error: BaseException | None = None
    # Answer bytes queued and not yet handed to a reader, plus the ceiling for this request
    # (`max_response_body_bytes`, read at dispatch so a boot-time value cannot shift mid-flight).
    # The count is of *unread* bytes, not of the answer's total: a reader consumes as it yields,
    # so a long stream that is being relayed stays near zero however long the generation runs.
    # What grows is a queue behind a client that has stopped reading — the shape #106 measured at
    # 120 MB with no refusal anywhere. The limit is per request, so N slow clients cannot each
    # hold the full cap.
    unread_bytes: int = 0
    limit_bytes: int = 0
    overflowed: bool = False

    def consume(self, nbytes: int) -> None:
        """Called by the body stream when it hands a chunk on, so the bound tracks queued bytes."""
        self.unread_bytes = max(0, self.unread_bytes - nbytes)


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
        # What the agent said it is running, from its `hello` (#626). None until a hello has been read,
        # and None forever for an agent older than the field: display-only, and never an input to a
        # routing or admission decision — see `protocol.AgentBuild` for why a self-reported value cannot
        # carry that weight.
        self.agent_build: AgentBuild | None = None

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
            limit_bytes=get_settings().max_response_body_bytes,
        )
        self.pending[rid] = pr
        return pr

    def resolve_head(self, rid: int, status: int, headers: list[list[str]]) -> None:
        pr = self.pending.get(rid)
        if pr and not pr.head.done():
            pr.head.set_result((status, [(k, v) for k, v in headers]))

    def push_data(self, rid: int, data: bytes, fin: bool) -> PendingRequest | None:
        """Queue one `res_data` frame for one request; returns the request this frame overflowed.

        The return value is the #266 memory bound firing. A tunneled answer arrives at the router's
        own read speed and no faster: `websockets` would apply TCP backpressure to the agent, but the
        router's receive loop keeps draining frames into the queue, so an agent whose client has
        stopped reading can push an unlimited answer into RAM — #106 measured 120 MB of it, with
        nothing on either side refusing. Waiting inside this method instead would be the obvious
        fix and the wrong one: the receive loop is shared by every request multiplexed on this
        connection, so blocking on one slow client is what #263 and #265 exist to stop — one client's
        stall answered 500 to other accounts' calls.

        So the request whose unread bytes pass `max_response_body_bytes` is the one that fails, and
        it fails as the upstream fault it is (`AnswerBufferOverflow`, an `httpx.ReadError`, which
        `proxy.body_limit.read_answer` renders as the same `502 response_too_large` a direct-mode
        answer of that size gets). The offending frame is not queued, later frames for the same
        request are dropped, and the caller sends `cancel` so the agent stops generating an answer
        nobody will read. `None` on every normal frame.
        """
        pr = self.pending.get(rid)
        if pr is None or pr.overflowed:
            return None
        if data:
            pr.unread_bytes += len(data)
            if pr.unread_bytes > pr.limit_bytes:
                pr.overflowed = True
                self._fail(pr, AnswerBufferOverflow(
                    f"Upstream answer exceeds the {fmt_cap(pr.limit_bytes)} limit"))
                return pr
            pr.data_queue.put_nowait(data)
        if fin:
            pr.data_queue.put_nowait(None)
        return None

    def fail(self, rid: int, code: str, message: str) -> bool:
        """Fail the one request this connection issued; False when `rid` is not ours (#263).

        The caller decides what to do with a frame that names nothing this connection issued. It used
        to be the same thing as a connection teardown — fail every pending request — so one `error`
        frame from an agent answered 500 to requests another account's call was carrying on a shared
        fleet, and burned the queue slots they held. `fail_all` stays for the teardown, where failing
        everything *is* correct.
        """
        pr = self.pending.get(rid)
        if pr is None:
            return False
        self._fail(pr, ConnectionError(f"tunnel error {code}: {message}"))
        return True

    @staticmethod
    def _fail(pr: PendingRequest, exc: BaseException) -> None:
        pr.error = exc
        if not pr.head.done():
            pr.head.set_exception(exc)
        pr.data_queue.put_nowait(None)

    def fail_all(self, exc: BaseException) -> None:
        for pr in list(self.pending.values()):
            self._fail(pr, exc)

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

    def agent_build(self, server_id: int) -> AgentBuild | None:
        """What this server's live agent reported about its own build (#626), or None for nobody saying.

        The two absences are worth keeping apart when the card is drawn, so the read distinguishes them:
        `None` is no tunnel, an agent older than the field, or a connection that has closed, while an agent
        that reported an unstamped image arrives as an `AgentBuild` displaying the literal `unknown`.
        Nothing is remembered about a connection that has closed — an operator asking while the link is
        down gets no answer, which is true, rather than the build that was connected last hour, which is
        not.

        Display-only. This is not the router's own build identity: that one was written by the builder and
        may settle what is serving, this one was written by the machine it runs on.
        """
        conn = self._conns.get(server_id)
        return conn.agent_build if conn is not None and not conn.closed else None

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
