"""#999: a tunnel link that is cancelled mid-cleanup still leaves the row and the registry correct.

`tunnel_ws`'s `finally` is the only place that runs the six things a machine's disappearance has to
cause: `registry.unregister`, `conn.fail_all`, `scheduler_registry.fail_server`,
`pin_table.invalidate_server`, `close_server_clients` and `_set_status(..., offline)`. Two of them are
awaits, and an await is an interruption point. The interruption is not hypothetical: Starlette's
websocket test session queues `close(1000)` and then cancels the handler's task group back to back, and
an ASGI server cancels a handler when its own link dies — which is #948's test file saying plainly that
leaving a session while its handler is mid-cleanup "is not a wait the harness resolves".

A cancellation delivered at the first of those awaits aborts the rest of the `finally`, so the
statements that make the fleet's picture true are precisely the ones that never run: the row goes on
reading `online` for a socket that is gone, the registry keeps holding the dead connection, and callers
parked in that machine's queue are never failed. #703's close-code rule and #175's shielded teardown
both live on this path.

The fix is #175's shape from `db.py`'s session teardown: each awaitable step runs inside a shielded
anyio scope with a bounded guard. The shield moves the step out of anyio's cancellation-delivery reach,
and the deadline bounds a step that cannot finish, so a handler always leaves and the row is never left
wrong. Each step gets its own guard rather than one scope over both: a stalled outbound close must not
starve the status write, which is the statement the whole fleet reads.

Pinned in this order, with the cancellation delivered through a real `anyio.CancelScope` — the shape
Starlette and uvicorn produce — rather than `Task.cancel()`, which bypasses anyio's delivery loop and
would let a shield pass a test the production path still fails:

* **cancelled while the outbound-client close is parked** — the status write still lands `offline`, the
  registry no longer holds the connection, and the handler finishes;
* **cancelled while the receive loop is still running** — the same, because the cleanup is shielded as a
  whole and not only its last statement;
* **the normal path** (an agent's own disconnect) is unchanged: row offline, registry empty;
* **a cleanup step that never returns** ends with the row `offline` once the guard expires, instead of
  the handler waiting forever.
"""
from __future__ import annotations

import asyncio
import json
import uuid

import anyio
import pytest
from fastapi import WebSocketDisconnect

from buncha_ai.auth.tokens import generate_tunnel_token
from buncha_ai.db import get_session_factory
from buncha_ai.models import ConnectMode, Server, ServerStatus, User
from buncha_ai.security import hash_password, sha256_hex
from buncha_ai.tunnel import endpoint
from buncha_ai.tunnel.registry import registry

HELLO = {"type": "hello", "engine_url": "http://127.0.0.1:1"}
_DISCONNECT = object()


class _FakeWS:
    """The four methods the handler touches, with the disconnect and the cancel fed in by the test.

    Deliberately not `WebSocketTestSession`: that harness runs the handler on its own portal thread and
    leaves the task with it, which is how #999 was first seen — a hang, not a measurement.
    """

    def __init__(self, token: str) -> None:
        self.incoming: asyncio.Queue[object] = asyncio.Queue()
        self.sent: list[dict] = []
        self.accepted = False
        self.close_code: int | None = None
        # The handler authenticates from the header before it accepts, so the fake carries the bearer
        # string the seeded row's stored hash describes.
        self.headers = {"authorization": f"Bearer {token}"}

    async def accept(self) -> None:
        self.accepted = True

    async def receive_text(self) -> str:
        item = await self.incoming.get()
        if item is _DISCONNECT:
            raise WebSocketDisconnect(code=1000)
        return json.dumps(item)  # type: ignore[arg-type]

    async def send_json(self, msg: dict) -> None:
        self.sent.append(msg)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.close_code = code


class _Handler:
    """The handler running inside a cancel scope the test can cancel, as an ASGI server would.

    `CancelScope` rather than `Task.cancel()`: anyio re-delivers a scope's cancellation at every await,
    which is the behaviour #175 documents and the reason a plain shield on the statement is not enough.
    """

    def __init__(self, ws: _FakeWS) -> None:
        self.ws = ws
        self.scope: anyio.CancelScope | None = None
        self.task: asyncio.Task | None = None
        self.cancelled_caught = False

    async def _coro(self) -> None:
        with anyio.CancelScope() as scope:
            self.scope = scope
            await endpoint.tunnel_ws(self.ws)
        self.cancelled_caught = scope.cancelled_caught

    def start(self) -> None:
        self.task = asyncio.create_task(self._coro())

    async def cancel(self) -> None:
        """Cancel the way an ASGI server does: through the scope wrapping the handler."""
        assert self.scope is not None, "the handler had not reached its scope"
        self.scope.cancel()

    async def stop(self) -> None:
        """Best-effort end for a handler the test had to leave running, so no task outlives the case."""
        if self.task is None or self.task.done():
            return
        self.task.cancel()
        for _ in range(200):
            if self.task.done():
                return
            await asyncio.sleep(0.01)

    async def settle(self, within: float = 5.0) -> None:
        """The handler ended — normally or by cancellation — within `within` seconds.

        Polled rather than awaited, and that distinction is load-bearing. Awaiting a task that ignores
        cancellation makes `wait_for` hang: on its own deadline it cancels the inner task and then waits
        for it, and #175's livelock is exactly a teardown that swallows the re-delivered cancellation and
        never leaves. #999 is that bug on a different path, so the check has to be able to report it.
        """
        assert self.task is not None
        for _ in range(int(within / 0.01)):
            if self.task.done():
                break
            await asyncio.sleep(0.01)
        assert self.task.done(), "the handler task never finished"
        try:
            exc = self.task.exception()
        except asyncio.CancelledError:
            return  # a cancelled link is an accepted ending
        if exc is not None:
            raise exc  # an exception out of the cleanup is a result, not a warning


async def _seed_tunnel_server() -> tuple[int, str]:
    """A tunnel row whose agent has not connected, plus the token it would connect with."""
    token = generate_tunnel_token()
    tag = uuid.uuid4().hex[:10]
    factory = get_session_factory()
    async with factory() as session:
        owner = User(username=f"t999-{tag}", password_hash=hash_password("passw0rd123"),
                     is_admin=False)
        session.add(owner)
        await session.flush()
        srv = Server(owner_id=owner.id, name=f"t999-{tag}", connect_mode=ConnectMode.tunnel,
                     engine_url="http://127.0.0.1:1", tunnel_token_hash=sha256_hex(token),
                     status=ServerStatus.offline)
        session.add(srv)
        await session.commit()
        return srv.id, token


async def _status_of(server_id: int) -> ServerStatus:
    factory = get_session_factory()
    async with factory() as session:
        srv = await session.get(Server, server_id)
        assert srv is not None
        return srv.status


async def _wait_for_sent(ws: _FakeWS, mtype: str) -> dict:
    for _ in range(500):
        for msg in ws.sent:
            if msg.get("type") == mtype:
                return msg
        await asyncio.sleep(0.01)
    raise AssertionError(f"no {mtype!r} frame sent; saw {[m.get('type') for m in ws.sent]}")


async def _connected(monkeypatch) -> tuple[int, _FakeWS, _Handler]:
    """A live tunnel: `hello` in, `welcome` out, registry online, row online."""
    server_id, token = await _seed_tunnel_server()

    # Discovery is not what #999 is about, and its real body waits for tunnel replies that never come.
    async def _never(server_id: int, *, force_reprobe: bool = False) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(endpoint, "discover_server", _never)
    ws = _FakeWS(token)
    handler = _Handler(ws)
    handler.start()
    await ws.incoming.put(HELLO)
    welcome = await asyncio.wait_for(_wait_for_sent(ws, "welcome"), 5)
    assert welcome["server_id"] == server_id
    assert await _status_of(server_id) is ServerStatus.online, (
        "the setup is not the state the ticket describes: a registered link"
    )
    assert registry.is_online(server_id)
    return server_id, ws, handler


def _park_client_close(monkeypatch) -> tuple[asyncio.Event, asyncio.Event]:
    """An outbound-client close that parks until the test releases it, so the cancel has a target."""
    reached = asyncio.Event()
    release = asyncio.Event()

    async def _slow(server_id: int) -> None:
        reached.set()
        await release.wait()

    monkeypatch.setattr(endpoint, "close_server_clients", _slow)
    return reached, release


# The two cancellation cases come last on purpose. #999's red state does not merely fail an # assertion: a handler cancelled mid-DB-await can leave the SQLite worker wedged, and the next # case in the file then blocks instead of reporting. Ordering the destructive cases after the # ordinary ones keeps a regression readable.

@pytest.mark.asyncio
async def test_the_normal_disconnect_path_is_unchanged(monkeypatch):
    """The fix must cost the ordinary case nothing: the agent disconnects, the row goes offline."""
    server_id, ws, handler = await _connected(monkeypatch)
    reached, release = _park_client_close(monkeypatch)

    await ws.incoming.put(_DISCONNECT)
    await asyncio.wait_for(reached.wait(), 5)
    release.set()
    await handler.settle()

    assert await _status_of(server_id) is ServerStatus.offline
    assert registry.get(server_id) is None


@pytest.mark.asyncio
async def test_a_cleanup_step_that_never_returns_still_ends_with_the_row_offline(monkeypatch):
    """The guard is why the shield alone is not enough.

    An outbound close parked on a link that will never answer must not hold the teardown open forever,
    and must not take the row write with it: the guard expires, the status write runs, and the handler
    finishes.
    """
    server_id, ws, handler = await _connected(monkeypatch)
    release = asyncio.Event()

    async def _parked_forever(server_id: int) -> None:
        await release.wait()

    monkeypatch.setattr(endpoint, "close_server_clients", _parked_forever)
    # The guard is retuned for the case rather than waited out: waiting the production 10 s would make
    # this a slow-set test and would prove the same rule, and the assertion below is what keeps the
    # retuned value from hiding a guard that has been cut to nothing.
    assert endpoint.TEARDOWN_GUARD_S > 0, "the teardown must be bounded (#999)"
    guard = 0.25
    monkeypatch.setattr(endpoint, "TEARDOWN_GUARD_S", guard)

    await ws.incoming.put(_DISCONNECT)
    try:
        await handler.settle(within=2.0)
        assert await _status_of(server_id) is ServerStatus.offline, (
            "the guard expired and the status write went with it"
        )
        assert registry.get(server_id) is None
    finally:
        # A red run has to leave. The step is parked on purpose, so releasing it here is what keeps a
        # failure a failure instead of a hung session.
        release.set()
        await handler.stop()


@pytest.mark.asyncio
async def test_a_cancel_mid_cleanup_still_leaves_the_row_offline(monkeypatch):
    """The statement a cancellation must not be able to skip is the one that writes the row."""
    server_id, ws, handler = await _connected(monkeypatch)
    reached, release = _park_client_close(monkeypatch)

    await ws.incoming.put(_DISCONNECT)
    await asyncio.wait_for(reached.wait(), 5)
    # The link is gone and the server stops the handler — here, at the moment it is parked inside its
    # own cleanup, which is where #948's harness first saw it never return.
    await handler.cancel()
    release.set()
    await handler.settle()

    assert await _status_of(server_id) is ServerStatus.offline, (
        "the row reads online for a socket that is gone"
    )
    assert registry.get(server_id) is None, "the registry still holds a dead connection"


@pytest.mark.asyncio
async def test_a_cancel_during_the_receive_loop_still_leaves_the_row_offline(monkeypatch):
    """Cancelling before the cleanup begins is the same fault: the whole cleanup must survive it."""
    server_id, _ws, handler = await _connected(monkeypatch)
    # Parked so the cleanup has an await to be interrupted at; released immediately, because this case
    # is about the cancellation that arrives before the cleanup, not about a stalled step.
    _reached, release = _park_client_close(monkeypatch)
    await handler.cancel()
    release.set()
    await handler.settle()

    assert await _status_of(server_id) is ServerStatus.offline
    assert registry.get(server_id) is None


